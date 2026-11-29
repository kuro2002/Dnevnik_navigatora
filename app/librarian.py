"""Библиотекарь: литература из проекта literature-analyzer на ПК психолога.

Два режима:
- «РГСУ» — вопросы по проекту исследования, Библиотекарь отвечает только по своей базе;
- «Контент» — черновик поста, карусели или статьи по проверенным цитатам из книг и статей.

Библиотекарь работает на ПК и доступен по Tailscale с токеном (см. docs в его репозитории).
Ответ локальной модели может идти несколько минут, поэтому запрос выполняется в фоне.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import timedelta

import httpx

from . import model_warmup
from .config import settings
from .db import SessionLocal
from .models import LibrarianRequest, now

log = logging.getLogger("navigator.librarian")
_lock = threading.Lock()

UNREACHABLE = ("Компьютер с Библиотекарем недоступен. Проверьте, что ПК включён, Библиотекарь "
               "запущен и Tailscale подключён.")


class LibrarianUnavailable(Exception):
    pass


def configured() -> bool:
    return bool(settings.librarian_url and settings.librarian_token)


def make_client(timeout: float) -> httpx.Client:
    return httpx.Client(base_url=settings.librarian_url.rstrip("/"),
                        headers={"Authorization": f"Bearer {settings.librarian_token}"},
                        timeout=httpx.Timeout(timeout, connect=10.0))


def _call(method: str, path: str, timeout: float, **kw):
    if not configured():
        raise LibrarianUnavailable("Библиотекарь не подключён: задайте NAV_LIBRARIAN_URL и NAV_LIBRARIAN_TOKEN.")
    try:
        with make_client(timeout) as c:
            r = c.request(method, path, **kw)
    except httpx.TimeoutException:
        raise LibrarianUnavailable("Библиотекарь не успел ответить. Попробуйте ещё раз чуть позже.")
    except httpx.HTTPError:
        raise LibrarianUnavailable(UNREACHABLE)
    if r.status_code == 401:
        raise LibrarianUnavailable("Библиотекарь не принял токен. Сверьте NAV_LIBRARIAN_TOKEN с INTEGRATION_TOKEN на ПК.")
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        if isinstance(detail, list):  # ошибки проверки полей
            detail = "; ".join(str(d.get("msg", d)) for d in detail)
        raise LibrarianUnavailable(str(detail or f"Библиотекарь ответил ошибкой {r.status_code}."))
    return r.json()


def list_projects() -> list[dict]:
    data = _call("GET", "/api/projects", 15)
    return [{"id": p["id"], "name": p.get("name") or f"Проект {p['id']}",
             "sources_total": p.get("sources_total")} for p in data if isinstance(p, dict) and "id" in p]


def run_request(request_id: int) -> None:
    with _lock:
        db = SessionLocal()
        try:
            req = db.get(LibrarianRequest, request_id)
            if req is None or req.status not in ("queued", "error"):
                return
            req.status, req.error = "running", ""
            req.updated_at = now()
            db.commit()
            # Библиотекарь ждёт модель не дольше нескольких минут; загружаем её заранее
            model_warmup.ensure_loaded(settings.ollama_url, settings.librarian_model)
            req.updated_at = now()
            db.commit()
            try:
                if req.mode == "content":
                    data = _call("POST", f"/api/projects/{req.project_id}/content/draft",
                                 settings.librarian_timeout,
                                 json={"topic": req.question, "format": req.fmt or "post",
                                       "audience": req.audience or None})
                    req.title = (data.get("title") or "")[:300]
                    req.answer = data.get("text") or ""
                    req.notice = data.get("notice") or ""
                    req.sources_json = json.dumps(data.get("sources") or [], ensure_ascii=False)
                else:
                    prev = None
                    if req.thread_id and req.thread_id != req.id:
                        prev = db.get(LibrarianRequest, req.thread_id)
                        # продолжаем тот же разговор Библиотекаря, что и последний ответ ветки
                        last = (db.query(LibrarianRequest)
                                .filter(LibrarianRequest.thread_id == req.thread_id,
                                        LibrarianRequest.id < req.id,
                                        LibrarianRequest.remote_conversation_id != "")
                                .order_by(LibrarianRequest.id.desc()).first())
                        prev = last or prev
                    cid = prev.remote_conversation_id if prev is not None else ""
                    data = _call("POST", f"/api/projects/{req.project_id}/librarian/chat",
                                 settings.librarian_timeout,
                                 json={"message": req.question, "conversation_id": cid or None})
                    req.answer = data.get("answer") or ""
                    req.remote_conversation_id = str(data.get("conversation_id") or "")[:40]
                    refs = (data.get("evidence_summary") or {}).get("references") or []
                    req.sources_json = json.dumps(refs, ensure_ascii=False)
                req.status = "done"
            except LibrarianUnavailable as e:
                req.status, req.error = "error", str(e)
            except Exception as e:  # noqa: BLE001
                log.exception("librarian request %s failed", request_id)
                req.status, req.error = "error", f"{type(e).__name__}: {e}"
            req.updated_at = now()
            db.commit()
        finally:
            db.close()


def is_stuck(req: LibrarianRequest) -> bool:
    """Запрос «висит» дольше таймаута — например, Дневник перезапускали во время ответа."""
    return req.status in ("queued", "running") and \
        now() - (req.updated_at or req.created_at) > timedelta(seconds=settings.librarian_timeout + settings.model_load_timeout + 120)
