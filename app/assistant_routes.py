"""Страницы помощников."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session as DB

from . import assistants, model_warmup
from .config import settings
from .db import get_db
from .models import ChatMessage, Client, Conversation, LibrarianRequest, Session, now
from .routes import back, get_or_404, render, s

router = APIRouter()

# Куда можно сохранить ответ помощника в прикреплённой сессии.
SAVE_TARGETS = {"supervision_question": "в «Вопрос к супервизии»",
                "pro_recommendations": "в «Рекомендации мне как специалисту»",
                "reflection": "в «Мою рефлексию»"}


def _all_sessions(db: DB):
    return db.scalars(select(Session).join(Client).order_by(Client.code, Session.number)).all()


@router.get("/assistants")
def assistants_home(request: Request, db: DB = Depends(get_db)):
    convs = db.scalars(select(Conversation).order_by(Conversation.updated_at.desc()).limit(30)).all()
    return render(request, "assistants.html", roles=assistants.ROLES, convs=convs)


@router.get("/assistants/new")
def assistant_new(request: Request, role: str = "supervisor", client_id: int | None = None,
                  session_id: int | None = None, librarian: int | None = None,
                  db: DB = Depends(get_db)):
    if role not in assistants.ROLES:
        role = "supervisor"
    ses = db.get(Session, session_id) if session_id else None
    if ses is not None:
        client_id = ses.client_id
    clients = db.scalars(select(Client).order_by(Client.code)).all()
    model_warmup.warm_async(settings.ollama_url, settings.ollama_model)
    return render(request, "assistant_new.html", roles=assistants.ROLES, role=role,
                  clients=clients, client_id=client_id, sessions=_all_sessions(db),
                  chosen={session_id} if session_id else set(),
                  analyzers=assistants.ASSISTANT_ANALYZERS,
                  profile=assistants.get_profile(db, role),
                  message=_from_librarian(db, librarian, role))


def _from_librarian(db: DB, rid: int | None, role: str) -> str:
    """Готовое первое сообщение по ответу Библиотекаря."""
    req = db.get(LibrarianRequest, rid) if rid else None
    if req is None or not req.answer:
        return ""
    lines = []
    for src in req.sources:
        if isinstance(src, dict):
            who = ", ".join(src.get("authors", [])[:2])
            lines.append(f"[{src.get('n')}] {who} {src.get('year') or ''} — {src.get('source_title')}, "
                         f"с. {src.get('pages') or src.get('pdf_page')}: «{src.get('quote')}»")
    sources = ("\n\nИсточники:\n" + "\n".join(lines)) if lines else ""
    if role == "copywriter":
        head = ("Доработай черновик: сделай живее и под мой стиль, но не добавляй фактов и не убирай "
                "ссылки [n] на источники.")
    else:
        head = f"Библиотекарь ответил на мой вопрос «{req.question}». Помоги разобраться, что из этого следует для моей работы."
    title = f"{req.title}\n\n" if req.title else ""
    return f"{head}\n\n{title}{req.answer}{sources}"


@router.post("/assistants/new")
async def assistant_create(request: Request, background: BackgroundTasks, db: DB = Depends(get_db)):
    form = await request.form()
    role = s(form, "role")
    if role not in assistants.ROLES:
        raise HTTPException(400, "Неизвестный помощник")
    text = s(form, "message")
    if not text:
        raise HTTPException(400, "Напишите первое сообщение")
    analyzer = s(form, "analyzer")
    if analyzer not in assistants.ASSISTANT_ANALYZERS:
        analyzer = "ollama"
    conv = Conversation(role=role, analyzer=analyzer, title=text[:120])
    if assistants.ROLES[role]["clients"]:
        cid = s(form, "client_id")
        conv.client_id = int(cid) if cid.isdigit() and db.get(Client, int(cid)) else None
        sids = [int(x) for x in form.getlist("session_ids") if str(x).isdigit()]
        sids = [x for x in sids if db.get(Session, x) is not None]
        conv.session_ids = ",".join(map(str, sids))
        conv.with_transcripts = bool(s(form, "with_transcripts"))
    if "profile" in form:
        assistants.set_profile(db, role, s(form, "profile"))
    db.add(conv)
    db.flush()
    reply_id = _add_turn(db, conv, text)
    db.commit()
    background.add_task(assistants.run_reply, reply_id)
    return back(f"/conversations/{conv.id}")


def _add_turn(db: DB, conv: Conversation, text: str) -> int:
    db.add(ChatMessage(conversation_id=conv.id, author="me", content=text))
    reply = ChatMessage(conversation_id=conv.id, author="assistant", status="queued")
    db.add(reply)
    conv.updated_at = now()
    db.flush()
    return reply.id


@router.get("/conversations/{cid}")
def conversation_view(cid: int, request: Request, db: DB = Depends(get_db)):
    conv = get_or_404(db, Conversation, cid)
    sessions = [x for x in (db.get(Session, i) for i in conv.session_id_list) if x is not None]
    waiting = any(m.status in ("queued", "running") for m in conv.messages)
    st = None
    if conv.analyzer == "ollama":
        if waiting:
            st = model_warmup.ollama_status()
        else:
            model_warmup.warm_async(settings.ollama_url, settings.ollama_model)
    return render(request, "conversation.html", conv=conv, role=assistants.ROLES[conv.role],
                  sessions=sessions, targets=SAVE_TARGETS,
                  analyzers=assistants.ASSISTANT_ANALYZERS, waiting=waiting, st=st)


@router.post("/conversations/{cid}")
async def conversation_send(cid: int, request: Request, background: BackgroundTasks,
                            db: DB = Depends(get_db)):
    conv = get_or_404(db, Conversation, cid)
    form = await request.form()
    text = s(form, "message")
    if not text:
        return back(f"/conversations/{cid}")
    if any(m.status in ("queued", "running") for m in conv.messages):
        raise HTTPException(400, "Помощник ещё отвечает на прошлое сообщение")
    reply_id = _add_turn(db, conv, text)
    db.commit()
    background.add_task(assistants.run_reply, reply_id)
    return back(f"/conversations/{cid}#bottom")


@router.post("/chat-messages/{mid}/retry")
def message_retry(mid: int, background: BackgroundTasks, db: DB = Depends(get_db)):
    msg = get_or_404(db, ChatMessage, mid)
    if msg.status == "error":
        msg.status = "queued"
        db.commit()
        background.add_task(assistants.run_reply, mid)
    return back(f"/conversations/{msg.conversation_id}#bottom")


@router.post("/chat-messages/{mid}/save")
async def message_save(mid: int, request: Request, db: DB = Depends(get_db)):
    """Дописывает ответ помощника в поле прикреплённой сессии."""
    msg = get_or_404(db, ChatMessage, mid)
    form = await request.form()
    field = s(form, "field")
    sid = s(form, "session_id")
    if field not in SAVE_TARGETS or not sid.isdigit() or int(sid) not in msg.conversation.session_id_list:
        raise HTTPException(400, "Некуда сохранить")
    ses = get_or_404(db, Session, int(sid))
    name = assistants.ROLES[msg.conversation.role]["name"]
    current = (getattr(ses, field) or "").rstrip()
    addition = f"[{name}] {msg.content.strip()}"
    setattr(ses, field, current + ("\n\n" if current else "") + addition)
    db.commit()
    return back(f"/sessions/{ses.id}")


@router.post("/conversations/{cid}/delete")
def conversation_delete(cid: int, db: DB = Depends(get_db)):
    conv = get_or_404(db, Conversation, cid)
    db.delete(conv)
    db.commit()
    return back("/assistants")


@router.post("/assistants/{role}/profile")
async def profile_save(role: str, request: Request, db: DB = Depends(get_db)):
    if role not in assistants.ROLES:
        raise HTTPException(404, "Нет такого помощника")
    form = await request.form()
    assistants.set_profile(db, role, s(form, "profile"))
    db.commit()
    return back(f"/assistants/new?role={role}")
