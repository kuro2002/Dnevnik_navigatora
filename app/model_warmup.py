"""Загрузка локальной модели в видеокарту и индикатор для страниц.

Ollama выгружает модель через 5 минут простоя (это оставляем как есть), и после
перерыва загрузка занимает несколько минут. Поэтому перед запросом модель сначала
загружается отдельным коротким вызовом с длинным таймаутом, а страница в это время
показывает «Модель загружается». Сам запрос после этого не упирается в таймаут.
"""
from __future__ import annotations

import logging
import threading
import time

import httpx

from .config import settings

log = logging.getLogger("navigator.warmup")
_lock = threading.Lock()
_loading: dict[tuple[str, str], float] = {}  # (адрес, модель) -> время начала загрузки


def _name(model: str) -> str:
    return model if ":" in model else f"{model}:latest"


def loaded(url: str, model: str, client: httpx.Client | None = None) -> bool | None:
    """True/False — загружена ли модель; None — Ollama не ответила понятно."""
    try:
        c = client or httpx.Client(timeout=5.0)
        r = c.get(f"{url.rstrip('/')}/api/ps", timeout=5.0)
        data = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return None
    names = {_name(str(m.get("name") or m.get("model") or "")) for m in data["models"] if isinstance(m, dict)}
    return _name(model) in names


def ensure_loaded(url: str, model: str, client: httpx.Client | None = None) -> None:
    """Если модель выгружена — загрузить и дождаться. Ошибки не мешают самому запросу."""
    url = url.rstrip("/")
    if not url or not model or loaded(url, model, client) is not False:
        return
    key = (url, model)
    with _lock:
        _loading.setdefault(key, time.time())
    try:
        c = client or httpx.Client()
        # Пустой запрос без prompt только загружает модель; keep_alive не задаём — остаётся 5 минут.
        c.post(f"{url}/api/generate", json={"model": model},
               timeout=httpx.Timeout(settings.model_load_timeout, connect=10.0))
    except httpx.HTTPError as e:
        log.info("warmup %s failed: %s", model, e)
    finally:
        with _lock:
            _loading.pop(key, None)


def warm_async(url: str, model: str) -> None:
    """Начать загрузку в фоне, например когда психолог открыл страницу и пишет вопрос."""
    if not url or not model:
        return
    with _lock:
        if (url.rstrip("/"), model) in _loading:
            return
    threading.Thread(target=ensure_loaded, args=(url, model), daemon=True).start()


def status(url: str, model: str) -> dict:
    """Для страницы: loading (с минутами), ready, cold или unknown."""
    key = (url.rstrip("/"), model)
    with _lock:
        started = _loading.get(key)
    if started is not None:
        return {"state": "loading", "minutes": int((time.time() - started) // 60)}
    state = loaded(url, model) if url and model else None
    return {"state": {True: "ready", False: "cold", None: "unknown"}[state], "minutes": 0}


def ollama_status() -> dict:
    return status(settings.ollama_url, settings.ollama_model)


def librarian_status() -> dict:
    return status(settings.ollama_url, settings.librarian_model)
