import json
import time

import httpx

from app import model_warmup
from app.analysis.backends import OllamaBackend
from app.db import SessionLocal
from app.models import LibrarianRequest


def ollama(loaded_names, calls):
    def handler(req: httpx.Request):
        calls.append(req.url.path)
        if req.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": n} for n in loaded_names]})
        if req.url.path == "/api/generate":
            body = json.loads(req.content)
            assert "keep_alive" not in body and "prompt" not in body  # выгрузка через 5 минут остаётся
            loaded_names.append(body["model"])
            return httpx.Response(200, json={"done": True})
        return httpx.Response(200, json={"message": {"content": "ответ"}})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_cold_model_is_loaded_before_chat():
    calls = []
    be = OllamaBackend(url="http://pc:11434", model="qwen3:14b", client=ollama([], calls))
    assert be.chat("s", [{"role": "user", "content": "a"}]) == "ответ"
    assert calls == ["/api/ps", "/api/generate", "/api/chat"]


def test_loaded_model_goes_straight_to_chat():
    calls = []
    be = OllamaBackend(url="http://pc:11434", model="qwen35-9b", client=ollama(["qwen35-9b:latest"], calls))
    be.complete("s", "u")
    assert calls == ["/api/ps", "/api/chat"]


def test_unclear_ollama_answer_does_not_block():
    def handler(req):
        if req.url.path == "/api/ps":
            return httpx.Response(404)
        return httpx.Response(200, json={"message": {"content": "ok"}})
    c = httpx.Client(transport=httpx.MockTransport(handler))
    assert model_warmup.loaded("http://pc", "m", c) is None
    assert OllamaBackend(url="http://pc", client=c).complete("s", "u") == "ok"


def test_status_shows_loading_minutes(monkeypatch):
    key = ("http://pc:11434", "qwen3:14b")
    monkeypatch.setitem(model_warmup._loading, key, time.time() - 125)
    assert model_warmup.status(*key) == {"state": "loading", "minutes": 2}


def test_librarian_page_shows_loading_indicator(client, monkeypatch):
    with SessionLocal() as db:
        r = LibrarianRequest(mode="content", project_id=1, question="тема", status="running")
        db.add(r); db.commit(); r.thread_id = r.id; db.commit(); rid = r.id
    monkeypatch.setattr(model_warmup, "librarian_status", lambda: {"state": "loading", "minutes": 3})
    page = client.get(f"/librarian/requests/{rid}").text
    assert "Модель загружается в видеокарту" in page and "прошло 3 мин" in page
    monkeypatch.setattr(model_warmup, "librarian_status", lambda: {"state": "ready", "minutes": 0})
    assert "Модель загружена и готовит ответ" in client.get(f"/librarian/requests/{rid}").text
