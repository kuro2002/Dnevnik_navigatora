import json

import httpx
import pytest

from app import librarian
from app.config import settings
from app.db import SessionLocal
from app.models import LibrarianRequest


class FakeLibrarian:
    def __init__(self):
        self.calls = []
        self.down = False

    def handler(self, request: httpx.Request):
        if self.down:
            raise httpx.ConnectError("no route")
        assert request.headers["authorization"] == "Bearer tok"
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        if request.url.path == "/api/projects":
            return httpx.Response(200, json=[{"id": 7, "name": "РГСУ: гендер", "sources_total": 12}])
        if request.url.path.endswith("/librarian/chat"):
            n = len([c for c in self.calls if c[1].endswith("/chat")])
            return httpx.Response(200, json={"answer": f"Ответ {n}", "conversation_id": "conv-1",
                                             "evidence_summary": {"references": ["source-3"]}})
        if request.url.path.endswith("/content/draft"):
            return httpx.Response(200, json={
                "title": "Дышим спокойно", "text": "Дыхание помогает [1].", "notice": "Сверьте с источниками.",
                "sources": [{"n": 1, "kind": "excerpt", "claim": "", "quote": "тревога снижалась", "pdf_page": 4, "pages": "4–5",
                             "source_title": "Тревога у взрослых", "authors": ["Иванова А."], "year": 2021}]})
        return httpx.Response(404, json={"detail": "нет"})


@pytest.fixture()
def lib(monkeypatch):
    fake = FakeLibrarian()
    monkeypatch.setattr(settings, "librarian_url", "http://pc:8010")
    monkeypatch.setattr(settings, "librarian_token", "tok")
    monkeypatch.setattr(librarian, "make_client", lambda timeout: httpx.Client(
        base_url="http://pc:8010", headers={"Authorization": "Bearer tok"},
        transport=httpx.MockTransport(fake.handler)))
    return fake


def test_not_configured(client, monkeypatch):
    monkeypatch.setattr(settings, "librarian_url", "")
    r = client.get("/librarian")
    assert r.status_code == 200 and "пока не подключён" in r.text


def test_pc_unreachable_shows_message(client, lib):
    lib.down = True
    r = client.get("/librarian?mode=content")
    assert "Компьютер с Библиотекарем недоступен" in r.text


def test_rgsu_thread_keeps_conversation(client, lib):
    r = client.get("/librarian")
    assert "РГСУ: гендер" in r.text and "Библиотекарь" in r.text
    r = client.post("/librarian/ask", data={"mode": "rgsu", "project_id": "7", "project_name": "РГСУ: гендер",
                                            "question": "Какие источники есть?"})
    assert r.status_code == 200 and "Ответ 1" in r.text and "source-3" in r.text
    with SessionLocal() as db:
        root = db.query(LibrarianRequest).one()
        assert root.thread_id == root.id and root.remote_conversation_id == "conv-1"
    r = client.post("/librarian/ask", data={"mode": "rgsu", "thread_id": str(root.id), "question": "А после 2015?"})
    assert "Ответ 2" in r.text
    chats = [c for c in lib.calls if c[1].endswith("/chat")]
    assert chats[0][2]["conversation_id"] is None and chats[1][2]["conversation_id"] == "conv-1"
    assert chats[1][1] == "/api/projects/7/librarian/chat"
    # в списке только корень ветки, проект запомнен
    r = client.get("/librarian")
    assert r.text.count("/librarian/requests/") == 1 and 'value="7" selected' in r.text


def test_content_draft_and_copywriter(client, lib):
    r = client.post("/librarian/ask", data={"mode": "content", "project_id": "7", "project_name": "РГСУ: гендер",
                                            "question": "тревога и дыхание", "fmt": "carousel", "audience": "подписчики"})
    assert "Дыхание помогает [1]." in r.text and "Тревога у взрослых" in r.text and "с. 4–5" in r.text and "фрагмент текста" in r.text
    draft = [c for c in lib.calls if c[1].endswith("/draft")][0][2]
    assert draft == {"topic": "тревога и дыхание", "format": "carousel", "audience": "подписчики"}
    with SessionLocal() as db:
        rid = db.query(LibrarianRequest).one().id
    r = client.get(f"/assistants/new?role=copywriter&librarian={rid}")
    assert "не добавляй фактов" in r.text and "Иванова А. 2021" in r.text


def test_error_then_retry(client, lib):
    lib.down = True
    r = client.post("/librarian/ask", data={"mode": "content", "project_id": "7", "question": "тревога"})
    assert "Компьютер с Библиотекарем недоступен" in r.text and "Повторить" in r.text
    lib.down = False
    with SessionLocal() as db:
        rid = db.query(LibrarianRequest).one().id
    r = client.post(f"/librarian/requests/{rid}/retry")
    assert "Дыхание помогает" in r.text
    r = client.post(f"/librarian/requests/{rid}/delete")
    with SessionLocal() as db:
        assert db.query(LibrarianRequest).count() == 0


def test_bad_input(client, lib):
    assert client.post("/librarian/ask", data={"mode": "x", "project_id": "7", "question": "abc"}).status_code == 400
    assert client.post("/librarian/ask", data={"mode": "rgsu", "question": "abc"}).status_code == 400
    assert client.post("/librarian/ask", data={"mode": "rgsu", "project_id": "7", "question": "a"}).status_code == 400
