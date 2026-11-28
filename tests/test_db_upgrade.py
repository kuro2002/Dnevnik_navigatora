import sqlite3

from sqlalchemy import create_engine, inspect

from app.db import upgrade_schema


def test_old_database_gets_new_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE clients (id INTEGER PRIMARY KEY, code VARCHAR(32));
        CREATE TABLE audio_files (id INTEGER PRIMARY KEY, session_id INTEGER, status VARCHAR(20));
        INSERT INTO audio_files (id, session_id, status) VALUES (1, 1, 'done'), (2, 1, 'queued');
    """)
    con.close()
    engine = create_engine(f"sqlite:///{path}")
    upgrade_schema(engine)
    upgrade_schema(engine)  # повторный запуск ничего не ломает
    cols = {c["name"] for c in inspect(engine).get_columns("audio_files")}
    assert {"part", "text", "appended", "media_deleted"} <= cols
    assert "type_note" in {c["name"] for c in inspect(engine).get_columns("clients")}
    with engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT id, part, appended FROM audio_files ORDER BY id").all()
    # старая готовая расшифровка уже в транскрипте и второй раз не дописывается
    assert rows == [(1, 1, 1), (2, 1, 0)]
