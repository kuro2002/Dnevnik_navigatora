import json

from fastapi.testclient import TestClient

from app import jobs
from app.main import create_app
from tests.conftest import FakeBackend

SESSION_ANSWER = {
    "synopsis": "Клиентка рассказала о неделе.",
    "fields": {"focus": "Привязанность", "agreements": "Вести дневник"},
    "observations": [{"kind": "difficulty", "observation": "Психолог быстро предложила решение",
                      "evidence": "«Давайте попробуем...»", "possible_meaning": "спешка",
                      "alternative": "клиентка сама просила совет", "question": "Что было бы, если подождать?"}],
    "clarifying_questions": ["Какая шкала была названа в начале?"],
    "client_card": {"context": "Кризис после расставания", "request_words": "Перестать плакать по вечерам",
                    "request_process": "Снизить интенсивность горевания"},
}
PRO_ANSWER = json.dumps({"pro_fields": {"pro_strengths": "Выдержала паузу",
                                        "pro_alliance": "Возможно, контрперенос: желание спасти"}},
                        ensure_ascii=False)


def make_client(c, code="К-014"):
    r = c.post("/clients", data={"code": code, "client_type": "adult", "status": "active",
                                 "goal_words": "Перестать думать о бывшем",
                                 "goal_process": "Ослабить эмоциональную зависимость"},
               follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def make_session(c, cid, **extra):
    data = {"session_date": "2026-09-21", "number": "1", "methods": ["act", "hypnosis"],
            "reflection": "торопилась", "transcript": "Психолог: Здравствуйте.\nКлиент: Привет."}
    data.update(extra)
    r = c.post(f"/clients/{cid}/sessions", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_requires_login():
    app = create_app(start_background=False)
    with TestClient(app) as anon:
        r = anon.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        assert anon.post("/login", data={"password": "wrong"}).status_code == 401


def test_client_card_flow(client):
    cid = make_client(client)
    page = client.get(f"/clients/{cid}").text
    assert "К-014" in page and "Перестать думать о бывшем" in page
    # дубликат шифра
    r = client.post("/clients", data={"code": "К-014"})
    assert "уже занят" in r.text
    # шифр с пробелом не принимается
    assert "без пробелов" in client.post("/clients", data={"code": "Иван Петров"}).text
    # буквы, цифры, дефис и точка подходят
    assert client.post("/clients", data={"code": "АН-пара"}, follow_redirects=False).status_code == 303
    assert client.post("/clients", data={"code": "Гр.3"}, follow_redirects=False).status_code == 303
    # гипотеза и смена фазы попадают в карточку и хронологию
    client.post(f"/clients/{cid}/hypotheses", data={"text": "Страх одиночества", "grounds": "слова о пустоте"})
    client.post(f"/clients/{cid}/edit", data={"phase": "resource", "status": "active", "client_type": "adult"})
    assert "Страх одиночества" in client.get(f"/clients/{cid}").text
    assert "Фаза 2" in client.get(f"/clients/{cid}?tab=timeline").text


def test_markers_history(client):
    cid = make_client(client)
    client.post(f"/clients/{cid}/markers", data={"name": "Эмоциональная зависимость", "how": "шкала 0–10",
                                                 "start_value": "8", "start_date": "2026-09-01"})
    page = client.get(f"/clients/{cid}?tab=markers").text
    assert "Эмоциональная зависимость" in page
    from app.db import SessionLocal
    from app.models import Marker
    with SessionLocal() as db:
        mid = db.query(Marker).one().id
    client.post(f"/markers/{mid}/measure", data={"measured_on": "2026-09-21", "value": "5,5", "comment": "пример"})
    page = client.get(f"/clients/{cid}?tab=markers").text
    assert "8.0" in page and "5.5" in page and "<polyline" in page


def test_session_requires_explicit_date(client):
    cid = make_client(client)
    r = client.post(f"/clients/{cid}/sessions", data={"transcript": "текст"})
    assert "Укажите дату встречи" in r.text


def test_session_analysis_and_apply(client, monkeypatch):
    cid = make_client(client)
    sid = make_session(client, cid)
    fake = FakeBackend([json.dumps(SESSION_ANSWER, ensure_ascii=False), PRO_ANSWER])
    monkeypatch.setattr(jobs, "get_backend", lambda name: fake)
    r = client.post(f"/sessions/{sid}/analyze/ollama", follow_redirects=False)
    assert r.status_code == 303
    page = client.get(f"/sessions/{sid}").text
    assert "Психолог быстро предложила решение" in page
    assert "Какая шкала была названа" in page

    from app.db import SessionLocal
    from app.models import Analysis, Session
    with SessionLocal() as db:
        aid = db.query(Analysis).one().id
    client.post(f"/analyses/{aid}/apply", data={"take": ["synopsis", "focus"]})
    with SessionLocal() as db:
        s = db.get(Session, sid)
        assert s.focus == "Привязанность"
        assert s.synopsis.startswith("Клиентка")
        assert s.agreements == ""  # не выбрано — не перенесено
        assert s.review_status == "review"
        assert s.reflection == "торопилась"  # поле психолога не тронуто


def test_claude_manual_roundtrip(client):
    cid = make_client(client)
    sid = make_session(client, cid)
    r = client.post(f"/sessions/{sid}/analyze/claude", follow_redirects=False)
    url = r.headers["location"]
    page = client.get(url).text
    assert "=== ИНСТРУКЦИЯ ===" in page and "К-014" in page and "Здравствуйте" in page
    bad = client.post(url + "/import", data={"answer": "извините, не могу"})
    assert "Не удалось прочитать ответ" in bad.text
    answer = "Вот разбор:\n```json\n" + json.dumps(SESSION_ANSWER, ensure_ascii=False) + "\n```"
    client.post(url + "/import", data={"answer": answer})
    page = client.get(url).text
    assert "Перенести в запись сессии" in page and "Клиентка рассказала" in page


def test_analyzer_unavailable_shows_error(client, monkeypatch):
    from app.analysis.backends import OllamaBackend
    import httpx

    def handler(req):
        raise httpx.ConnectError("off")
    monkeypatch.setattr(jobs, "get_backend",
                        lambda name: OllamaBackend(url="http://pc:1", client=httpx.Client(transport=httpx.MockTransport(handler))))
    cid = make_client(client)
    sid = make_session(client, cid)
    client.post(f"/sessions/{sid}/analyze/ollama")
    assert "Включён ли компьютер" in client.get(f"/sessions/{sid}").text


def test_dynamics(client, monkeypatch):
    cid = make_client(client)
    sid = make_session(client, cid)
    client.post(f"/sessions/{sid}", data={"session_date": "2026-09-21", "focus": "Привязанность",
                                          "review_status": "checked"})
    fake = FakeBackend([json.dumps({"summary": "Есть движение", "by_goal": [
        {"goal": "Перестать думать о бывшем", "direction": "улучшение", "changes": "реже думает",
         "evidence": "сессия 1"}]}, ensure_ascii=False)])
    monkeypatch.setattr(jobs, "get_backend", lambda name: fake)
    client.post(f"/clients/{cid}/dynamics/yandex")
    page = client.get(f"/clients/{cid}?tab=dynamics").text
    assert "Есть движение" in page and "реже думает" in page
    assert "Привязанность" in fake.calls[0][1]


def test_audio_upload_and_transcription(client, monkeypatch):
    cid = make_client(client)
    calls = []

    def fake_transcriber(path):
        calls.append(path)
        return "Клиент: расшифрованный текст"
    orig = jobs.run_transcription
    monkeypatch.setattr(jobs, "run_transcription", lambda aid: orig(aid, transcriber=fake_transcriber))
    r = client.post(f"/clients/{cid}/sessions", data={"session_date": "2026-09-21"},
                    files={"audio": ("voice.ogg", b"OggS....", "audio/ogg")}, follow_redirects=False)
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    assert calls and calls[0].suffix == ".ogg"
    page = client.get(f"/sessions/{sid}").text
    assert "расшифрованный текст" in page and "Готово" in page


def test_audio_waits_when_pc_offline(client, monkeypatch):
    from app.transcription import TranscriberUnavailable
    cid = make_client(client)

    def offline(path):
        raise TranscriberUnavailable("Компьютер с транскрибатором недоступен, попробую позже.")
    orig = jobs.run_transcription
    monkeypatch.setattr(jobs, "run_transcription", lambda aid: orig(aid, transcriber=offline))
    r = client.post(f"/clients/{cid}/sessions", data={"session_date": "2026-09-21"},
                    files={"audio": ("voice.mp3", b"ID3", "audio/mpeg")}, follow_redirects=False)
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Ждёт компьютер" in client.get(f"/sessions/{sid}").text


def test_print_and_dashboard(client):
    cid = make_client(client)
    make_session(client, cid)
    assert "сессий всего" in client.get("/").text
    page = client.get(f"/clients/{cid}/print?transcripts=1").text
    assert "Здравствуйте" in page and "Перестать думать о бывшем" in page


def test_delete_client_needs_code(client):
    cid = make_client(client)
    assert client.post(f"/clients/{cid}/delete", data={"confirm": "нет"}).status_code == 400
    client.post(f"/clients/{cid}/delete", data={"confirm": "К-014"})
    assert client.get(f"/clients/{cid}").status_code == 404


def test_upload_page_single_form(client, monkeypatch):
    cid = make_client(client)
    page = client.get("/upload").text
    assert "Загрузить запись сессии" in page and "К-014" in page
    assert 'href="/upload"' in client.get("/").text
    assert f'/upload?client_id={cid}' in client.get(f"/clients/{cid}").text
    # без клиента — понятная ошибка
    assert "Выберите клиента" in client.post("/upload", data={"session_date": "2026-09-21"}).text
    calls = []
    orig = jobs.run_transcription
    monkeypatch.setattr(jobs, "run_transcription",
                        lambda aid: orig(aid, transcriber=lambda p: calls.append(p) or "Клиент: текст речи"))
    r = client.post("/upload", data={"client_id": str(cid), "session_date": "2026-09-21"},
                    files={"recording": ("Запись.m4a", b"....", "audio/mp4")}, follow_redirects=False)
    assert r.status_code == 303
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    assert calls and "текст речи" in client.get(f"/sessions/{sid}").text


def test_upload_txt_goes_to_transcript_and_bad_ext_rejected(client):
    cid = make_client(client)
    r = client.post("/upload", data={"client_id": str(cid), "session_date": "2026-09-21"},
                    files={"recording": ("t.txt", "Психолог: привет".encode(), "text/plain")},
                    follow_redirects=False)
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Психолог: привет" in client.get(f"/sessions/{sid}").text
    bad = client.post("/upload", data={"client_id": str(cid), "session_date": "2026-09-22"},
                      files={"recording": ("x.docx", b"PK", "application/octet-stream")})
    assert "не похож на запись" in bad.text


def test_old_new_session_link_redirects(client):
    cid = make_client(client)
    r = client.get(f"/clients/{cid}/sessions/new", follow_redirects=False)
    assert r.headers["location"] == f"/upload?client_id={cid}"


def _orig_from_page(html):
    import html as h
    import re
    return h.unescape(re.search(r'name="_orig" value="([^"]*)"', html).group(1))


def test_stale_page_does_not_erase_new_transcript(client):
    """Повтор бага: страница открыта до окончания расшифровки, потом «Сохранить»."""
    cid = make_client(client)
    sid = make_session(client, cid, transcript="")
    orig = _orig_from_page(client.get(f"/sessions/{sid}").text)
    from app.db import SessionLocal
    from app.models import Session
    with SessionLocal() as db:  # фоновая расшифровка дописала текст
        db.get(Session, sid).transcript = "Клиент: длинная расшифровка"
        db.commit()
    client.post(f"/sessions/{sid}", data={"_orig": orig, "session_date": "2026-09-21", "number": "1",
                                          "transcript": "", "focus": "Новый фокус\r\n"})
    with SessionLocal() as db:
        s = db.get(Session, sid)
        assert s.transcript == "Клиент: длинная расшифровка"
        assert s.focus == "Новый фокус"
    assert "Пока страница была открыта" not in client.get(f"/sessions/{sid}").text


def test_both_changed_keeps_both_and_warns(client):
    cid = make_client(client)
    sid = make_session(client, cid, transcript="старый")
    orig = _orig_from_page(client.get(f"/sessions/{sid}").text)
    from app.db import SessionLocal
    from app.models import Session
    with SessionLocal() as db:
        db.get(Session, sid).transcript = "старый\n\nновая расшифровка"
        db.commit()
    page = client.post(f"/sessions/{sid}", data={"_orig": orig, "session_date": "2026-09-21",
                                                 "transcript": "старый с моей правкой"}).text
    with SessionLocal() as db:
        t = db.get(Session, sid).transcript
    assert "новая расшифровка" in t and "старый с моей правкой" in t and "Ваша правка" in t
    assert "Пока страница была открыта" in page and "Транскрипт" in page
    # предупреждение показывается один раз
    assert "Пока страница была открыта" not in client.get(f"/sessions/{sid}").text


def test_normal_edit_still_saves(client):
    cid = make_client(client)
    sid = make_session(client, cid)
    orig = _orig_from_page(client.get(f"/sessions/{sid}").text)
    client.post(f"/sessions/{sid}", data={"_orig": orig, "session_date": "2026-09-21",
                                          "transcript": "исправленный текст", "reflection": "заметка"})
    from app.db import SessionLocal
    from app.models import Session
    with SessionLocal() as db:
        s = db.get(Session, sid)
        assert s.transcript == "исправленный текст" and s.reflection == "заметка"


def test_transcript_locked_and_status_while_audio_pending(client, monkeypatch):
    from app.transcription import TranscriberUnavailable
    cid = make_client(client)

    def offline(path):
        raise TranscriberUnavailable("недоступен")
    orig = jobs.run_transcription
    monkeypatch.setattr(jobs, "run_transcription", lambda aid: orig(aid, transcriber=offline))
    r = client.post("/upload", data={"client_id": str(cid), "session_date": "2026-09-21"},
                    files={"recording": ("a.m4a", b"..", "audio/mp4")}, follow_redirects=False)
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    page = client.get(f"/sessions/{sid}").text
    assert 'name="transcript" class="tall" readonly' in page
    assert f"/sessions/{sid}/status" in page
    st = client.get(f"/sessions/{sid}/status").json()
    assert st["pending_audio"] == 1 and st["version"]


def _session_with_parts(client, monkeypatch, names, transcriber):
    cid = make_client(client)
    orig = jobs.run_transcription
    monkeypatch.setattr(jobs, "run_transcription", lambda aid: orig(aid, transcriber=transcriber))
    files = [("recording", (n, b"....", "audio/mpeg")) for n in names]
    r = client.post("/upload", data={"client_id": str(cid), "session_date": "2026-09-21"},
                    files=files, follow_redirects=False)
    assert r.status_code == 303, r.text
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_several_parts_go_in_order_by_file_number(client, monkeypatch):
    # Файлы приходят не по порядку, «10» не должно встать раньше «2».
    names = ["Запись 10.mp3", "Запись 2.mp3", "Запись 1.mp3"]
    sid = _session_with_parts(client, monkeypatch, names, lambda p: f"текст {p.name}")
    from app.db import SessionLocal
    from app.models import AudioFile, Session
    with SessionLocal() as db:
        parts = db.query(AudioFile).order_by(AudioFile.part).all()
        assert [a.filename for a in parts] == ["Запись 1.mp3", "Запись 2.mp3", "Запись 10.mp3"]
        transcript = db.get(Session, sid).transcript
    i1, i2, i3 = (transcript.index(f"=== Часть {n}:") for n in (1, 2, 3))
    assert i1 < i2 < i3
    page = client.get(f"/sessions/{sid}").text
    assert "Часть 3: Запись 10.mp3" in page and "Добавить части" in page


def test_part_added_later_after_transcript_exists(client, monkeypatch):
    sid = _session_with_parts(client, monkeypatch, ["a.mp3"], lambda p: "первая часть")
    page = client.get(f"/sessions/{sid}").text
    assert "первая часть" in page and 'action="/sessions/%d/audio"' % sid in page
    client.post(f"/sessions/{sid}/audio", files=[("audio", ("b.m4a", b"..", "audio/mp4"))])
    from app.db import SessionLocal
    from app.models import Session
    with SessionLocal() as db:
        t = db.get(Session, sid).transcript
    assert t.index("первая часть") < t.index("=== Часть 2: b.m4a ===")


def test_waiting_part_holds_back_later_parts(client, monkeypatch):
    from app.transcription import TranscriberUnavailable

    # stored_name — uuid, поэтому исходное имя смотрим через базу
    from app.db import SessionLocal
    from app.models import AudioFile, Session
    state = {"offline": True}

    def transcriber(path):
        with SessionLocal() as db:
            name = db.query(AudioFile).filter(AudioFile.stored_name == path.name).one().filename
        if name.startswith("1") and state["offline"]:
            raise TranscriberUnavailable("ПК выключен")
        return f"текст {name}"
    sid = _session_with_parts(client, monkeypatch, ["1.mp3", "2.mp3"], transcriber)
    with SessionLocal() as db:
        assert db.get(Session, sid).transcript == ""  # часть 2 ждёт часть 1
    state["offline"] = False
    jobs.retry_queued_transcriptions()
    with SessionLocal() as db:
        t = db.get(Session, sid).transcript
    assert t.index("текст 1.mp3") < t.index("текст 2.mp3")


def test_video_accepted_and_deleted_after_transcription(client, monkeypatch):
    from app.config import settings
    sid = _session_with_parts(client, monkeypatch, ["встреча.mov"], lambda p: "звук из видео")
    from app.db import SessionLocal
    from app.models import AudioFile
    with SessionLocal() as db:
        af = db.query(AudioFile).one()
        assert af.media_deleted and not (settings.audio_dir / af.stored_name).exists()
    page = client.get(f"/sessions/{sid}").text
    assert "звук из видео" in page and "видео удалено" in page


def test_group_and_other_types(client):
    r = client.post("/clients", data={"code": "Гр-1", "client_type": "group"}, follow_redirects=False)
    gid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Группа" in client.get(f"/clients/{gid}").text
    r = client.post("/clients", data={"code": "С-2", "client_type": "other", "type_note": "две сестры"},
                    follow_redirects=False)
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Иное: две сестры" in client.get(f"/clients/{oid}").text
    # неизвестный тип не сохраняется
    r = client.post("/clients", data={"code": "Х-3", "client_type": "dog"}, follow_redirects=False)
    xid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Взрослый" in client.get(f"/clients/{xid}").text


def test_client_type_reaches_the_model(client, monkeypatch):
    r = client.post("/clients", data={"code": "П-1", "client_type": "couple"}, follow_redirects=False)
    cid = int(r.headers["location"].rsplit("/", 1)[1])
    sid = make_session(client, cid)
    fake = FakeBackend([json.dumps(SESSION_ANSWER, ensure_ascii=False), PRO_ANSWER])
    monkeypatch.setattr(jobs, "get_backend", lambda name: fake)
    client.post(f"/sessions/{sid}/analyze/ollama")
    user_prompt = fake.calls[0][1]
    assert "Формат работы: Пара" in user_prompt and "каждого партнёра" in user_prompt


def test_new_client_form_marks_context_optional(client):
    page = client.get("/clients/new").text
    assert "необязательно" in page and "Иное" in page and "Группа" in page
    # без контекста и запроса клиент создаётся
    assert client.post("/clients", data={"code": "К-100"}, follow_redirects=False).status_code == 303


def _analyzed_session(client, monkeypatch):
    cid = make_client(client)
    sid = make_session(client, cid)
    fake = FakeBackend([json.dumps(SESSION_ANSWER, ensure_ascii=False), PRO_ANSWER])
    monkeypatch.setattr(jobs, "get_backend", lambda name: fake)
    client.post(f"/sessions/{sid}/analyze/ollama")
    from app.db import SessionLocal
    from app.models import Analysis
    with SessionLocal() as db:
        aid = db.query(Analysis).one().id
    return cid, sid, aid


def test_specialist_block_is_applied_and_shown(client, monkeypatch):
    cid, sid, aid = _analyzed_session(client, monkeypatch)
    page = client.get(f"/analyses/{aid}").text
    assert "Про меня как специалиста" in page and "Выдержала паузу" in page
    client.post(f"/analyses/{aid}/apply", data={"take": ["pro_strengths", "pro_alliance"]})
    from app.db import SessionLocal
    from app.models import Session
    with SessionLocal() as db:
        s = db.get(Session, sid)
        assert s.pro_strengths == "Выдержала паузу" and "контрперенос" in s.pro_alliance
    page = client.get(f"/sessions/{sid}").text
    assert "Мои сильные стороны в этой сессии" in page and "Выдержала паузу" in page
    # поля сохраняются формой сессии
    client.post(f"/sessions/{sid}", data={"session_date": "2026-09-21", "pro_growth": "Больше пауз"})
    with SessionLocal() as db:
        assert db.get(Session, sid).pro_growth == "Больше пауз"


def test_client_card_filled_from_recording(client, monkeypatch):
    cid, sid, aid = _analyzed_session(client, monkeypatch)
    page = client.get(f"/analyses/{aid}").text
    assert "Перенести в карточку клиента" in page and "Кризис после расставания" in page
    client.post(f"/analyses/{aid}/apply_client", data={"take": ["context", "request"]})
    page = client.get(f"/clients/{cid}").text
    assert "Кризис после расставания" in page and "Перестать плакать по вечерам" in page
    assert "Снизить интенсивность горевания" in page


def test_claude_export_asks_for_whole_analysis(client):
    cid = make_client(client)
    sid = make_session(client, cid)
    r = client.post(f"/sessions/{sid}/analyze/claude", follow_redirects=False)
    page = client.get(r.headers["location"]).text
    assert "pro_fields" in page and "client_card" in page and "Формат работы" in page


def test_session_print(client, monkeypatch):
    cid, sid, aid = _analyzed_session(client, monkeypatch)
    client.post(f"/analyses/{aid}/apply", data={"take": ["focus", "pro_strengths"]})
    page = client.get(f"/sessions/{sid}/print").text
    assert "Печать / PDF" in page and "Привязанность" in page and "Выдержала паузу" in page
    assert "торопилась" in page  # рефлексия из блока «Для меня»


def test_supervision_sheet_and_done(client):
    cid = make_client(client)
    sid = make_session(client, cid)
    client.post(f"/sessions/{sid}", data={"session_date": "2026-09-21",
                                          "supervision_question": "Как не спасать клиентку?"})
    page = client.get("/supervision").text
    assert "Как не спасать клиентку?" in page and "К-014" in page and "не отмечена" in page
    client.post("/supervision/done", data={"date": "2026-09-25"})
    page = client.get("/supervision").text
    assert "25.09.2026" in page and "Как не спасать клиентку?" not in page
    # сессия после супервизии попадает в новый список
    sid2 = make_session(client, cid, number="2", session_date="2026-09-28",
                        transcript="текст")
    client.post(f"/sessions/{sid2}", data={"session_date": "2026-09-28", "do_differently": "Медленнее"})
    assert "Медленнее" in client.get("/supervision").text


def test_voice_note_is_transcribed_into_field(client, monkeypatch):
    from app.config import settings
    from app.db import SessionLocal
    from app.models import Session, VoiceNote
    cid = make_client(client)
    sid = make_session(client, cid)
    page = client.get(f"/sessions/{sid}").text
    assert "voice.js" in page and 'data-field="reflection"' in page and 'data-field="pro_growth"' in page
    orig = jobs.run_voice_note
    monkeypatch.setattr(jobs, "run_voice_note", lambda nid: orig(nid, transcriber=lambda p: "Надиктованная мысль"))
    r = client.post(f"/sessions/{sid}/voice", data={"field": "reflection"},
                    files={"audio": ("blob", b"webmdata", "audio/webm;codecs=opus")},
                    headers={"Accept": "application/json"})
    assert r.status_code == 200, r.text
    note = r.json()
    assert client.get(f"/voice/{note['id']}").json()["status"] == "done"
    with SessionLocal() as db:
        s = db.get(Session, sid)
        assert s.reflection == "торопилась\nНадиктованная мысль"  # дописано, а не заменено
        stored = db.get(VoiceNote, note["id"]).stored_name
    assert stored.endswith(".webm") and not (settings.audio_dir / stored).exists()


def test_voice_note_waits_for_pc_and_rejects_bad_input(client, monkeypatch):
    from app.transcription import TranscriberUnavailable
    from app.db import SessionLocal
    from app.models import Session
    cid = make_client(client)
    sid = make_session(client, cid)
    state = {"off": True}

    def transcriber(path):
        if state["off"]:
            raise TranscriberUnavailable("Компьютер с транскрибатором недоступен")
        return "Вопрос: как держать границы?"
    orig = jobs.run_voice_note
    monkeypatch.setattr(jobs, "run_voice_note", lambda nid: orig(nid, transcriber=transcriber))
    r = client.post(f"/sessions/{sid}/voice", data={"field": "supervision_question"},
                    files={"audio": ("note.m4a", b"....", "audio/mp4")}, follow_redirects=False)
    assert r.status_code == 303
    assert 'PENDING_VOICE = [{' in client.get(f"/sessions/{sid}").text
    state["off"] = False
    monkeypatch.setattr(jobs, "run_voice_note", lambda nid, transcriber=transcriber: orig(nid, transcriber=transcriber))
    jobs.retry_queued_transcriptions()
    with SessionLocal() as db:
        assert db.get(Session, sid).supervision_question == "Вопрос: как держать границы?"
    assert "PENDING_VOICE = []" in client.get(f"/sessions/{sid}").text
    bad = client.post(f"/sessions/{sid}/voice", data={"field": "transcript"},
                      files={"audio": ("a.mp3", b"..", "audio/mpeg")})
    assert bad.status_code == 400
    empty = client.post(f"/sessions/{sid}/voice", data={"field": "reflection"},
                        files={"audio": ("a.mp3", b"", "audio/mpeg")})
    assert empty.status_code == 400
    doc = client.post(f"/sessions/{sid}/voice", data={"field": "reflection"},
                      files={"audio": ("a.docx", b"PK", "application/octet-stream")})
    assert doc.status_code == 400


def test_session_page_loads_voice_script_once(client):
    cid = make_client(client)
    sid = make_session(client, cid)
    page = client.get(f"/sessions/{sid}").text
    assert page.count("/static/voice.js") == 1
    title = page.split("<title>", 1)[1].split("</title>", 1)[0]
    assert "<script" not in title and "К-014" in title
