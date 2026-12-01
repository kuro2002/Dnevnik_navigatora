"""Страницы Библиотекаря: режимы «РГСУ» и «Контент»."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Session as DB

from . import librarian, model_warmup
from .config import settings
from .db import get_db
from .models import CONTENT_FORMATS, LIBRARIAN_MODES, AppSetting, LibrarianRequest
from .routes import back, get_or_404, render, s

router = APIRouter()
LAST_PROJECT = "librarian:project:{mode}"


def _remember_project(db: DB, mode: str, pid: int) -> None:
    key = LAST_PROJECT.format(mode=mode)
    row = db.get(AppSetting, key) or AppSetting(key=key)
    row.value = str(pid)
    db.add(row)


@router.get("/librarian")
def librarian_home(request: Request, mode: str = "rgsu", db: DB = Depends(get_db)):
    if mode not in LIBRARIAN_MODES:
        mode = "rgsu"
    projects, problem = [], ""
    try:
        projects = librarian.list_projects()
    except librarian.LibrarianUnavailable as e:
        problem = str(e)
    if projects:
        # пока психолог пишет вопрос, модель Библиотекаря уже грузится в видеокарту
        model_warmup.warm_async(settings.ollama_url, settings.librarian_model)
    last = db.get(AppSetting, LAST_PROJECT.format(mode=mode))
    history = db.scalars(
        select(LibrarianRequest).where(LibrarianRequest.mode == mode,
                                       or_(LibrarianRequest.thread_id.is_(None),
                                           LibrarianRequest.thread_id == LibrarianRequest.id))
        .order_by(LibrarianRequest.id.desc()).limit(30)).all()
    return render(request, "librarian.html", mode=mode, modes=LIBRARIAN_MODES, formats=CONTENT_FORMATS,
                  projects=projects, problem=problem, configured=librarian.configured(),
                  project_id=int(last.value) if last and last.value.isdigit() else None,
                  history=history)


@router.post("/librarian/ask")
async def librarian_ask(request: Request, background: BackgroundTasks, db: DB = Depends(get_db)):
    form = await request.form()
    mode = s(form, "mode")
    if mode not in LIBRARIAN_MODES:
        raise HTTPException(400, "Неизвестный режим")
    question = s(form, "question")
    if len(question) < 3:
        raise HTTPException(400, "Напишите вопрос или тему")
    thread = None
    tid = s(form, "thread_id")
    if tid.isdigit():
        thread = get_or_404(db, LibrarianRequest, int(tid))
        if any(x.status in ("queued", "running") and not librarian.is_stuck(x) for x in _thread(db, thread)):
            raise HTTPException(400, "Библиотекарь ещё отвечает на прошлый вопрос")
        pid, pname, mode = thread.project_id, thread.project_name, thread.mode
    else:
        pid_s = s(form, "project_id")
        if not pid_s.isdigit():
            raise HTTPException(400, "Выберите проект")
        pid, pname = int(pid_s), s(form, "project_name")[:300]
    fmt = s(form, "fmt")
    req = LibrarianRequest(mode=mode, project_id=pid, project_name=pname, question=question[:3000],
                           fmt=fmt if fmt in CONTENT_FORMATS else ("post" if mode == "content" else ""),
                           audience=s(form, "audience")[:300])
    db.add(req)
    db.flush()
    req.thread_id = (thread.thread_id or thread.id) if thread else req.id
    _remember_project(db, mode, pid)
    db.commit()
    background.add_task(librarian.run_request, req.id)
    return back(f"/librarian/requests/{req.thread_id}#bottom")


def _thread(db: DB, req: LibrarianRequest) -> list[LibrarianRequest]:
    root = req.thread_id or req.id
    return db.scalars(select(LibrarianRequest)
                      .where(or_(LibrarianRequest.thread_id == root, LibrarianRequest.id == root))
                      .order_by(LibrarianRequest.id)).all()


@router.get("/librarian/requests/{rid}")
def librarian_request(rid: int, request: Request, db: DB = Depends(get_db)):
    req = get_or_404(db, LibrarianRequest, rid)
    items = _thread(db, req)
    stuck = {x.id for x in items if librarian.is_stuck(x)}
    waiting = any(x.status in ("queued", "running") and x.id not in stuck for x in items)
    return render(request, "librarian_request.html", items=items, root=items[0], stuck=stuck,
                  waiting=waiting, st=model_warmup.librarian_status() if waiting else None, modes=LIBRARIAN_MODES, formats=CONTENT_FORMATS)


@router.post("/librarian/requests/{rid}/retry")
def librarian_retry(rid: int, background: BackgroundTasks, db: DB = Depends(get_db)):
    req = get_or_404(db, LibrarianRequest, rid)
    if req.status == "error" or librarian.is_stuck(req):
        req.status, req.error = "queued", ""
        db.commit()
        background.add_task(librarian.run_request, rid)
    return back(f"/librarian/requests/{req.thread_id or req.id}#bottom")


@router.post("/librarian/requests/{rid}/delete")
def librarian_delete(rid: int, db: DB = Depends(get_db)):
    req = get_or_404(db, LibrarianRequest, rid)
    mode = req.mode
    for x in _thread(db, req):
        db.delete(x)
    db.commit()
    return back(f"/librarian?mode={mode}")
