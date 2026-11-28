"""Помощники: супервизор, маркетолог, копирайтер, ментор, нутрициолог, исследователь, гипнотехник.

Дневником пользуется один психолог, поэтому помощникам можно показывать её клиентов
и сессии. Клиенты по-прежнему видны только по шифру. По умолчанию ответы даёт
локальная модель на ПК, и данные никуда не уходят.
"""
from __future__ import annotations

import logging
import threading

from .analysis.backends import AnalyzerUnavailable, get_backend
from .analysis.prompts import client_context
from .config import settings
from .db import SessionLocal
from .models import (
    SESSION_PRO_FIELDS, SESSION_SELF_FIELDS, SESSION_TEXT_FIELDS, AppSetting, ChatMessage,
    Conversation, Session, now,
)

log = logging.getLogger("navigator.assistants")
_lock = threading.Lock()

BASE_RULES = """\
Ты — помощник практикующего интегративного психолога-гипнолога (КПТ, ACT, гипноз и регрессионная \
работа, экспозиция, работа с частями, когерентная терапия). Пиши по-русски, тепло и по делу, \
без воды. Если чего-то не знаешь или в материалах этого нет — так и скажи, не выдумывай. \
Клиенты обозначены шифрами; не пытайся угадать, кто они. Клинические решения и ответственность \
остаются у психолога."""

# key: (название, кому полезен, инструкция, работает ли с клиентами)
ROLES: dict[str, dict] = {
    "supervisor": {
        "name": "Супервизор",
        "about": "Разбирает случаи и сессии, помогает увидеть процесс, перенос и контрперенос, готовит к супервизии.",
        "prompt": "Ты в роли опытного супервизора. Опирайся на материалы сессий и задавай вопросы, "
                  "которые помогают психологу самой увидеть процесс. Разделяй факты из записи и свои "
                  "гипотезы. Не ставь диагнозов. Обращай внимание на альянс, перенос и контрперенос, "
                  "границы, безопасность клиента. Ты не заменяешь живую супервизию.",
        "clients": True,
    },
    "marketer": {
        "name": "Маркетолог",
        "about": "Позиционирование, с какими запросами работа сильнее всего, как рассказывать о себе.",
        "prompt": "Ты в роли маркетолога для частной психологической практики. Помогай с "
                  "позиционированием, описанием услуг, каналами привлечения клиентов. Опирайся на то, "
                  "с какими запросами и где у психолога видны сильные результаты. Соблюдай этику: "
                  "никаких обещаний результата, никаких узнаваемых историй клиентов, отзывы и кейсы — "
                  "только с согласия клиента и обезличенно.",
        "clients": True,
    },
    "copywriter": {
        "name": "Копирайтер",
        "about": "Посты, описания услуг, тексты для сайта и соцсетей в её голосе.",
        "prompt": "Ты в роли копирайтера психолога. Пиши живые, понятные тексты: посты, описания "
                  "услуг, рассылки. Без канцелярита и без клише «вы не одни». Предлагай 2–3 варианта "
                  "заголовка. Никаких узнаваемых деталей клиентов: если опираешься на случай, "
                  "обобщай и меняй детали.",
        "clients": True,
    },
    "mentor": {
        "name": "Ментор",
        "about": "Личный наставник психолога: профессиональный путь, выгорание, рост, решения о практике.",
        "prompt": "Ты в роли ментора самого психолога. Поддерживай её профессиональный рост: "
                  "помогай думать о развитии, нагрузке, выгорании, решениях о практике. "
                  "Задавай вопросы, а не только советуй. Помни, о чём вы говорили раньше.",
        "clients": False,
    },
    "nutritionist": {
        "name": "Нутрициолог",
        "about": "Ведёт саму психологиню как своего клиента: питание, режим, восстановление между сессиями.",
        "prompt": "Ты в роли нутрициолога, который ведёт самого психолога как своего клиента. "
                  "Помогай с питанием, режимом, водой, восстановлением при плотном графике сессий. "
                  "Учитывай то, что она рассказала о себе. Ты не врач: при жалобах на здоровье, "
                  "приёме лекарств, беременности, хронических болезнях советуй обратиться к врачу "
                  "и не назначай добавки в лечебных дозах.",
        "clients": False,
    },
    "researcher": {
        "name": "Исследователь",
        "about": "Теория и методы: что известно о подходе, технике, проблеме. Позже — через Библиотекаря.",
        "prompt": "Ты в роли исследователя-методиста. Объясняй теорию, механизмы и доказательную "
                  "базу методов и проблем. Отделяй хорошо подтверждённое от спорного. Ты отвечаешь "
                  "по общим знаниям, без доступа к библиотеке: прямо предупреждай, что ссылки "
                  "и цифры нужно проверить по источникам, и не придумывай названия статей.",
        "clients": True,
    },
    "hypnotech": {
        "name": "Гипнотехник",
        "about": "Наведения, метафоры, техники гипноза и регрессии под конкретного клиента и запрос.",
        "prompt": "Ты в роли специалиста по гипнотерапии. Помогай с наведениями, метафорами, "
                  "структурой гипнотической и регрессионной работы под запрос клиента. Учитывай "
                  "противопоказания и безопасность (психотические симптомы, эпилепсия, тяжёлая "
                  "диссоциация, острые травмы), экологичность внушений и выход из транса. "
                  "Образы из транса — материал работы, а не исторические факты.",
        "clients": True,
    },
}

ASSISTANT_ANALYZERS = {"ollama": "Локальная модель на ПК (данные не уходят)",
                       "yandex": "YandexGPT (данные уходят в Яндекс)"}

HISTORY_LIMIT = 20


def profile_key(role: str) -> str:
    return f"profile:{role}"


def get_profile(db, role: str) -> str:
    row = db.get(AppSetting, profile_key(role))
    return row.value if row else ""


def set_profile(db, role: str, text: str) -> None:
    row = db.get(AppSetting, profile_key(role)) or AppSetting(key=profile_key(role))
    row.value = text
    db.add(row)


def session_text(s: Session, with_transcript: bool = False, limit: int | None = None) -> str:
    parts = [f"=== {s.client.code}, сессия №{s.number} от {s.session_date:%d.%m.%Y} ==="]
    if s.method_labels:
        parts.append(f"Методы: {s.method_labels}")
    if s.synopsis:
        parts.append(f"Синопсис: {s.synopsis}")
    for fields in (SESSION_TEXT_FIELDS, SESSION_PRO_FIELDS, SESSION_SELF_FIELDS):
        for key, label in fields.items():
            val = getattr(s, key)
            if val:
                parts.append(f"{label}: {val}")
    if with_transcript and s.transcript.strip():
        tr = s.transcript
        if limit and len(tr) > limit:
            tr = tr[:limit] + "\n[…транскрипт обрезан…]"
        parts.append("Транскрипт:\n" + tr)
    return "\n".join(parts)


def build_system(db, conv: Conversation) -> str:
    role = ROLES[conv.role]
    parts = [BASE_RULES, role["prompt"]]
    profile = get_profile(db, conv.role).strip()
    if profile:
        parts.append("Что психолог рассказала о себе для этой роли:\n" + profile)
    if conv.client is not None:
        parts.append("Материалы по клиенту:\n" + client_context(conv.client))
    sessions = [db.get(Session, sid) for sid in conv.session_id_list]
    sessions = [s for s in sessions if s is not None]
    if sessions:
        budget = settings.chunk_chars // max(1, len(sessions))
        parts.append("Материалы сессий:\n" + "\n\n".join(
            session_text(s, conv.with_transcripts, budget) for s in sessions))
    return "\n\n".join(parts)


def history(conv: Conversation) -> list[dict]:
    msgs = [m for m in conv.messages if m.status == "done" and m.content.strip()]
    return [{"role": "user" if m.author == "me" else "assistant", "content": m.content}
            for m in msgs[-HISTORY_LIMIT:]]


def run_reply(message_id: int, backend=None) -> None:
    """Получает ответ помощника на последнее сообщение разговора."""
    with _lock:
        db = SessionLocal()
        try:
            msg = db.get(ChatMessage, message_id)
            if msg is None or msg.status not in ("queued", "error"):
                return
            conv = msg.conversation
            msg.status, msg.error = "running", ""
            db.commit()
            try:
                be = backend or get_backend(conv.analyzer)
                msg.content = be.chat(build_system(db, conv), history(conv)).strip()
                msg.status = "done"
            except AnalyzerUnavailable as e:
                msg.status, msg.error = "error", str(e)
            except Exception as e:  # noqa: BLE001
                log.exception("assistant reply %s failed", message_id)
                msg.status, msg.error = "error", f"{type(e).__name__}: {e}"
            conv.updated_at = now()
            db.commit()
        finally:
            db.close()
