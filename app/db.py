from __future__ import annotations

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings


class Base(DeclarativeBase):
    pass


engine = None
SessionLocal = sessionmaker(expire_on_commit=False)


def init_engine(url: str | None = None):
    global engine
    url = url or settings.db_url
    kwargs = {}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
    SessionLocal.configure(bind=engine)
    from . import models  # noqa: F401  регистрация моделей
    Base.metadata.create_all(engine)
    upgrade_schema(engine)
    return engine


# Колонки, добавленные после первой версии: (таблица, колонка, SQL-тип с умолчанием).
# create_all не меняет существующие таблицы, поэтому старую базу дополняем сами.
ADDED_COLUMNS = [
    ("clients", "type_note", "VARCHAR(200) NOT NULL DEFAULT ''"),
    ("audio_files", "part", "INTEGER NOT NULL DEFAULT 1"),
    ("audio_files", "text", "TEXT NOT NULL DEFAULT ''"),
    ("audio_files", "appended", "BOOLEAN NOT NULL DEFAULT 0"),
    ("audio_files", "media_deleted", "BOOLEAN NOT NULL DEFAULT 0"),
]


def upgrade_schema(engine) -> None:
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, column, ddl in ADDED_COLUMNS:
            existing = {c["name"] for c in insp.get_columns(table)}
            if column in existing:
                continue
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
            if (table, column) == ("audio_files", "appended"):
                # Готовые расшифровки старой версии уже лежат в транскрипте.
                conn.execute(text("UPDATE audio_files SET appended = 1 WHERE status = 'done'"))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
