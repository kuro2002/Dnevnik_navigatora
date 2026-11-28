import httpx

from app import assistants
from app.analysis.backends import OllamaBackend
from tests.conftest import FakeBackend
from tests.test_web import make_client, make_session


def _use(monkeypatch, fake):
    orig = assistants.run_reply
    monkeypatch.setattr(assistants, "run_reply", lambda mid: orig(mid, backend=fake))


def test_supervisor_sees_client_and_session(client, monkeypatch):
    cid = make_client(client)
    sid = make_session(client, cid)
    client.post(f"/sessions/{sid}", data={"session_date": "2026-09-21", "focus": "Привязанность",
                                          "pro_alliance": "Хочется спасать"})
    page = client.get(f"/assistants/new?session_id={sid}").text
    assert "Супервизор" in page and f'value="{sid}" selected' in page
    fake = FakeBackend(["Что вы чувствовали, когда клиентка плакала?", "Да, это похоже на контрперенос."])
    _use(monkeypatch, fake)
    r = client.post("/assistants/new", data={"role": "supervisor", "client_id": str(cid),
                                             "session_ids": [str(sid)], "with_transcripts": "1",
                                             "message": "Помоги разобрать сессию"}, follow_redirects=False)
    conv_url = r.headers["location"]
    system, messages, _ = fake.calls[0]
    assert "супервизор" in system and "К-014" in system and "Перестать думать о бывшем" in system
    assert "Хочется спасать" in system and "Здравствуйте" in system  # поля и транскрипт
    assert messages == [{"role": "user", "content": "Помоги разобрать сессию"}]
    page = client.get(conv_url).text
    assert "Что вы чувствовали" in page and "Сохранить ответ" in page
    # второй вопрос получает историю
    client.post(conv_url, data={"message": "Это контрперенос?"})
    _, messages, _ = fake.calls[1]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    # ответ сохраняется в сессию
    from app.db import SessionLocal
    from app.models import ChatMessage, Session
    with SessionLocal() as db:
        mid = db.query(ChatMessage).filter(ChatMessage.author == "assistant").order_by(ChatMessage.id).first().id
    client.post(f"/chat-messages/{mid}/save", data={"field": "supervision_question", "session_id": str(sid)})
    with SessionLocal() as db:
        assert db.get(Session, sid).supervision_question == "[Супервизор] Что вы чувствовали, когда клиентка плакала?"
    # в чужую сессию сохранить нельзя
    assert client.post(f"/chat-messages/{mid}/save",
                       data={"field": "reflection", "session_id": "999"}).status_code == 400


def test_nutritionist_is_personal_and_remembers_profile(client, monkeypatch):
    cid = make_client(client)
    fake = FakeBackend(["Начнём с завтрака."])
    _use(monkeypatch, fake)
    page = client.get("/assistants/new?role=nutritionist").text
    assert "Нутрициолог" in page and 'name="session_ids"' not in page
    client.post("/assistants/new", data={"role": "nutritionist", "client_id": str(cid),
                                         "profile": "6 сессий в день, пропускаю обед",
                                         "message": "Что мне есть между сессиями?"})
    system = fake.calls[0][0]
    assert "нутрициолог" in system and "пропускаю обед" in system
    assert "К-014" not in system  # личный помощник не получает клиентов
    assert "пропускаю обед" in client.get("/assistants/new?role=nutritionist").text
    assert "Нутрициолог" in client.get("/assistants").text


def test_pc_offline_shows_error_and_retry(client, monkeypatch):
    def handler(req):
        raise httpx.ConnectError("off")
    be = OllamaBackend(url="http://pc:1", client=httpx.Client(transport=httpx.MockTransport(handler)))
    _use(monkeypatch, be)
    r = client.post("/assistants/new", data={"role": "mentor", "message": "Как не выгореть?"},
                    follow_redirects=False)
    page = client.get(r.headers["location"]).text
    assert "Включён ли компьютер" in page and "Повторить" in page


def test_ollama_chat_sends_history():
    seen = {}

    def handler(req):
        import json
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"message": {"content": "ответ"}})
    be = OllamaBackend(url="http://pc:1", client=httpx.Client(transport=httpx.MockTransport(handler)))
    out = be.chat("sys", [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
                          {"role": "user", "content": "c"}])
    assert out == "ответ" and "format" not in seen
    assert [m["role"] for m in seen["messages"]] == ["system", "user", "assistant", "user"]
