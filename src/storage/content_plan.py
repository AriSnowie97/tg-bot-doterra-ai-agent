"""
doTERRA Bot — Черга контент-плану для Telegram-каналу.

Дозволяє Наталії та адміну задавати чіткий контент-план (список тем,
затверджені чернетки текстів і прикріплені відео/фото) та керувати режимом
автопостингу:
    - 'plan_then_auto' — спочатку бере теми з контент-плану; якщо черга порожня, генерує з бази знань
    - 'plan_only'      — публікує ЛИШЕ теми з контент-плану (без випадкових постів)
"""

from __future__ import annotations

from typing import Any
from src.storage.storage import _conn_create

_CREATE_PLAN_TABLE = """
CREATE TABLE IF NOT EXISTS channel_content_plan (
    id            SERIAL PRIMARY KEY,
    topic         TEXT        NOT NULL,
    post_text     TEXT,
    media_type    VARCHAR(20),
    media_file_id TEXT,
    status        VARCHAR(20) NOT NULL DEFAULT 'pending',
    created_by    BIGINT,
    created_at    TIMESTAMP   DEFAULT NOW(),
    published_at  TIMESTAMP
);
"""

_CREATE_PLAN_INDEX = """
CREATE INDEX IF NOT EXISTS idx_content_plan_status_id
    ON channel_content_plan (status, id);
"""

_CREATE_SETTINGS_TABLE = """
CREATE TABLE IF NOT EXISTS channel_settings (
    key        VARCHAR(64) PRIMARY KEY,
    value      TEXT        NOT NULL,
    updated_at TIMESTAMP   DEFAULT NOW()
);
"""

VALID_AUTOPOST_MODES = ("plan_then_auto", "plan_only")


def ensure_content_plan_table() -> None:
    """Створює таблиці контент-плану та налаштувань каналу, якщо їх ще немає."""
    conn = _conn_create()
    try:
        with conn.cursor() as cur:
            cur.execute(_CREATE_PLAN_TABLE)
            cur.execute(_CREATE_PLAN_INDEX)
            cur.execute(_CREATE_SETTINGS_TABLE)
        conn.commit()
    finally:
        conn.close()


def add_plan_item(
    topic: str,
    created_by: int | None = None,
    post_text: str | None = None,
    media_type: str | None = None,
    media_file_id: str | None = None,
) -> int:
    """Додає нову позицію в кінець черги контент-плану та повертає її ID."""
    clean_topic = (topic or "").strip()
    if not clean_topic:
        raise ValueError("Topic cannot be empty")
    ensure_content_plan_table()
    conn = _conn_create()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO channel_content_plan
                    (topic, post_text, media_type, media_file_id, status, created_by)
                VALUES (%s, %s, %s, %s, 'pending', %s)
                RETURNING id
                """,
                (clean_topic, post_text, media_type, media_file_id, created_by),
            )
            item_id = int(cur.fetchone()[0])
        conn.commit()
        return item_id
    finally:
        conn.close()


def list_plan_items(limit: int = 20) -> list[dict[str, Any]]:
    """Повертає впорядкований список запланованих (pending) тем у контент-плані."""
    try:
        ensure_content_plan_table()
        conn = _conn_create()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, topic, post_text, media_type, media_file_id, created_at
                    FROM channel_content_plan
                    WHERE status = 'pending'
                    ORDER BY id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cur.fetchall()
            return [
                {
                    "id": int(r[0]),
                    "topic": r[1],
                    "post_text": r[2],
                    "media_type": r[3],
                    "media_file_id": r[4],
                    "created_at": r[5],
                }
                for r in rows
            ]
        finally:
            conn.close()
    except Exception:
        return []


def pop_next_plan_item() -> dict[str, Any] | None:
    """Атомарно забирає найближчу заплановану тему з черги та позначає її як published."""
    try:
        ensure_content_plan_table()
        conn = _conn_create()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE channel_content_plan
                    SET status = 'published', published_at = NOW()
                    WHERE id = (
                        SELECT id FROM channel_content_plan
                        WHERE status = 'pending'
                        ORDER BY id ASC
                        LIMIT 1
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING id, topic, post_text, media_type, media_file_id
                    """
                )
                row = cur.fetchone()
            conn.commit()
            if not row:
                return None
            return {
                "id": int(row[0]),
                "topic": row[1],
                "post_text": row[2],
                "media_type": row[3],
                "media_file_id": row[4],
            }
        finally:
            conn.close()
    except Exception:
        return None


def delete_plan_item(item_id: int) -> bool:
    """Видаляє конкретний пункт із черги контент-плану."""
    try:
        ensure_content_plan_table()
        conn = _conn_create()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM channel_content_plan WHERE id = %s AND status = 'pending'",
                    (item_id,),
                )
                deleted = cur.rowcount > 0
            conn.commit()
            return deleted
        finally:
            conn.close()
    except Exception:
        return False


def clear_plan() -> int:
    """Очищує всі невиконані пункти контент-плану. Повертає кількість видалених."""
    try:
        ensure_content_plan_table()
        conn = _conn_create()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM channel_content_plan WHERE status = 'pending'")
                count = cur.rowcount
            conn.commit()
            return count
        finally:
            conn.close()
    except Exception:
        return 0


def get_autopost_mode() -> str:
    """Повертає режим автопостингу: 'plan_then_auto' (дефолт) або 'plan_only'."""
    try:
        ensure_content_plan_table()
        conn = _conn_create()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM channel_settings WHERE key = 'autopost_mode'")
                row = cur.fetchone()
            if row and row[0] in VALID_AUTOPOST_MODES:
                return str(row[0])
        finally:
            conn.close()
    except Exception:
        pass
    return "plan_then_auto"


def set_autopost_mode(mode: str) -> str:
    """Зберігає режим автопостингу ('plan_then_auto' або 'plan_only')."""
    if mode not in VALID_AUTOPOST_MODES:
        raise ValueError(f"Invalid mode: {mode}")
    ensure_content_plan_table()
    conn = _conn_create()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO channel_settings (key, value, updated_at)
                VALUES ('autopost_mode', %s, NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                """,
                (mode,),
            )
        conn.commit()
        return mode
    finally:
        conn.close()
