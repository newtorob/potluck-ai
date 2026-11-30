"""Local SQLite store for chat history (`conversations`, `messages`) and usage
telemetry (`usage_events`).

All services import `get_memory_db_path()` and call `init_memory_db()` on
startup; they never create the schema themselves. Kept under the existing
`memory.db` filename so existing installs preserve chat history and usage
metrics seamlessly across upgrades.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path

import aiosqlite

from potluck_local.utils.time import now_iso as _now_iso

logger = logging.getLogger(__name__)

DB_PATH_ENV = "POTLUCK_MEMORY_DB_PATH"

_CREATE_CONVERSATIONS = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    project TEXT,
    network_mode INTEGER NOT NULL DEFAULT 0,
    network_model_slug TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_CREATE_MESSAGES = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'complete',
    served_by TEXT,
    output_tokens INTEGER,
    duration_ms INTEGER,
    finish_reason TEXT,
    created_at TEXT NOT NULL
)
"""

_CREATE_USAGE_EVENTS = """
CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    direction TEXT NOT NULL,
    scope TEXT NOT NULL,
    model_slug TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    ttft_ms INTEGER,
    duration_ms INTEGER,
    ok INTEGER NOT NULL DEFAULT 1,
    error_class TEXT
)
"""

_INDICES = [
    "CREATE INDEX IF NOT EXISTS idx_messages_convo ON messages(conversation_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations(project, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events(ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_direction ON usage_events(direction)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_scope ON usage_events(scope)",
    "CREATE INDEX IF NOT EXISTS idx_usage_events_model ON usage_events(model_slug)",
]


def get_memory_db_path() -> Path:
    """Return the local DB path, honouring POTLUCK_MEMORY_DB_PATH if set."""
    env_override = os.environ.get(DB_PATH_ENV)
    if env_override:
        return Path(env_override)
    from potluck_local.utils.paths import memory_db_path
    return memory_db_path()


def _secure_memory_db_files(path: Path) -> None:
    """Chmod the DB, its parent dirs, and any WAL/SHM siblings to owner-only."""
    dirs = {path.parent, path.parent.parent}
    for d in dirs:
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    candidates = [path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")]
    for f in candidates:
        if f.exists():
            try:
                os.chmod(f, 0o600)
            except OSError:
                pass


async def init_memory_db(db_path: Path | None = None) -> None:
    """Create the DB file and all tables/indices if missing. Idempotent."""
    path = db_path or get_memory_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass

    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA synchronous=NORMAL")
        await db.execute("PRAGMA busy_timeout=5000")

        cursor = await db.execute("PRAGMA journal_mode")
        row = await cursor.fetchone()
        actual_mode = row[0] if row else "unknown"
        if actual_mode != "wal":
            logger.warning("memory_db_wal_not_enabled actual_mode=%s path=%s", actual_mode, path)
        else:
            logger.info("memory_db_wal_enabled path=%s", path)

        await db.execute("PRAGMA foreign_keys=ON")
        await db.execute(_CREATE_CONVERSATIONS)
        await db.execute(_CREATE_MESSAGES)
        await db.execute(_CREATE_USAGE_EVENTS)

        for stmt in _INDICES:
            await db.execute(stmt)

        await db.commit()

    _secure_memory_db_files(path)
    logger.info("memory_db_ready path=%s journal_mode=wal", path)


async def reset_memory_db(db_path: Path | None = None) -> None:
    """Delete the DB file and re-initialise. Destructive - for tests only."""
    path = db_path or get_memory_db_path()
    if path.exists():
        path.unlink()
        logger.info("memory_db_deleted path=%s", path)
    await init_memory_db(path)


# ---------------------------------------------------------------------------
# Chat history - conversations + messages
# ---------------------------------------------------------------------------


class ChatHistoryDisabledError(RuntimeError):
    """Raised when a chat-content write is attempted with the switch off."""


def _chat_history_enabled() -> bool:
    """Return True only when privacy.chat_history_enabled is on (fail closed)."""
    try:
        from potluck_local.services.settings_manager import get_settings
        settings = get_settings()
        return bool(getattr(settings.privacy, "chat_history_enabled", False))
    except Exception:
        return False


async def list_conversations(
    project: str | None = None,
    include_all: bool = False,
    limit: int = 200,
    db_path: Path | None = None,
) -> list[dict]:
    """Return conversations ordered by most-recently-updated."""
    path = db_path or get_memory_db_path()
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        if include_all:
            where = ""
            params: tuple = (limit,)
        elif project is None:
            where = "WHERE project IS NULL"
            params = (limit,)
        else:
            where = "WHERE project = ? OR project IS NULL"
            params = (project, limit)

        cursor = await db.execute(
            f"""
            SELECT c.id, c.title, c.project, c.network_mode, c.network_model_slug,
                   c.created_at, c.updated_at,
                   (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
            FROM conversations c
            {where}
            ORDER BY c.updated_at DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def get_conversation(
    conversation_id: str,
    db_path: Path | None = None,
) -> dict | None:
    """Return a conversation with its messages, ordered by created_at."""
    path = db_path or get_memory_db_path()
    async with aiosqlite.connect(path) as db:
        db.row_factory = aiosqlite.Row
        c_cursor = await db.execute(
            """
            SELECT id, title, project, network_mode, network_model_slug,
                   created_at, updated_at
            FROM conversations
            WHERE id = ?
            """,
            (conversation_id,),
        )
        c_row = await c_cursor.fetchone()
        if c_row is None:
            return None

        m_cursor = await db.execute(
            """
            SELECT id, conversation_id, role, content, status,
                   served_by, output_tokens, duration_ms, finish_reason, created_at
            FROM messages
            WHERE conversation_id = ?
            ORDER BY created_at ASC
            """,
            (conversation_id,),
        )
        m_rows = await m_cursor.fetchall()

    convo = dict(c_row)
    convo["messages"] = [dict(r) for r in m_rows]
    return convo


async def create_conversation(
    conversation_id: str,
    title: str,
    project: str | None,
    network_mode: bool,
    network_model_slug: str | None,
    db_path: Path | None = None,
) -> dict:
    """Insert a new conversation row (idempotent on duplicate id)."""
    if not _chat_history_enabled():
        raise ChatHistoryDisabledError(
            "chat_history_disabled: refusing to write conversation content"
        )
    now = _now_iso()
    path = db_path or get_memory_db_path()
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys=ON")
        try:
            await db.execute(
                """
                INSERT INTO conversations
                    (id, title, project, network_mode, network_model_slug, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (conversation_id, title, project, 1 if network_mode else 0,
                 network_model_slug, now, now),
            )
            await db.commit()
        except sqlite3.IntegrityError:
            await db.rollback()
            existing = await get_conversation(conversation_id, db_path=path)
            if existing is not None:
                return {
                    "id": existing["id"],
                    "title": existing["title"],
                    "project": existing["project"],
                    "network_mode": existing["network_mode"],
                    "network_model_slug": existing["network_model_slug"],
                    "created_at": existing["created_at"],
                    "updated_at": existing["updated_at"],
                    "message_count": len(existing["messages"]),
                }
            raise
    return {
        "id": conversation_id,
        "title": title,
        "project": project,
        "network_mode": 1 if network_mode else 0,
        "network_model_slug": network_model_slug,
        "created_at": now,
        "updated_at": now,
        "message_count": 0,
    }


async def update_conversation(
    conversation_id: str,
    title: str | None = None,
    network_mode: bool | None = None,
    network_model_slug: str | None = None,
    project: str | None = None,
    project_set: bool = False,
    db_path: Path | None = None,
) -> bool:
    """Patch a conversation. Returns True if the row was found."""
    if title is not None and not _chat_history_enabled():
        raise ChatHistoryDisabledError(
            "chat_history_disabled: refusing to write conversation content"
        )
    sets: list[str] = []
    params: list = []
    if title is not None:
        sets.append("title = ?")
        params.append(title)
    if network_mode is not None:
        sets.append("network_mode = ?")
        params.append(1 if network_mode else 0)
    if network_model_slug is not None:
        sets.append("network_model_slug = ?")
        params.append(network_model_slug)
    if project_set:
        sets.append("project = ?")
        params.append(project)

    if not sets:
        return True

    sets.append("updated_at = ?")
    params.append(_now_iso())
    params.append(conversation_id)

    path = db_path or get_memory_db_path()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            f"UPDATE conversations SET {', '.join(sets)} WHERE id = ?",
            params,
        )
        found = cursor.rowcount > 0
        await db.commit()
    return found


def _purge_prompt_cache(db_path: Path | None) -> None:
    """Deleting or clearing chat history also removes saved prompts."""
    try:
        from potluck_local.config import get_local_settings
        from potluck_local.services import prompt_cache

        data_dir = db_path.parent.parent if db_path else get_local_settings().data_dir
        prompt_cache.purge_all(prompt_cache.cache_root(data_dir), "chat_history_cleared")
    except Exception:  # noqa: BLE001 - never fail a delete over the cache
        logger.warning("prompt_cache_purge_failed", exc_info=True)


async def delete_conversation(
    conversation_id: str,
    db_path: Path | None = None,
) -> bool:
    """Delete a conversation + cascade its messages."""
    path = db_path or get_memory_db_path()
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys=ON")
        cursor = await db.execute(
            "DELETE FROM conversations WHERE id = ?", (conversation_id,)
        )
        deleted = cursor.rowcount > 0
        await db.commit()
    if deleted:
        _purge_prompt_cache(db_path)
    return deleted


async def append_message(
    message_id: str,
    conversation_id: str,
    role: str,
    content: str,
    status: str = "complete",
    served_by: str | None = None,
    output_tokens: int | None = None,
    duration_ms: int | None = None,
    finish_reason: str | None = None,
    db_path: Path | None = None,
) -> dict:
    """Append a message + bump the conversation's updated_at."""
    if not _chat_history_enabled():
        raise ChatHistoryDisabledError(
            "chat_history_disabled: refusing to write message content"
        )
    now = _now_iso()
    path = db_path or get_memory_db_path()
    async with aiosqlite.connect(path) as db:
        await db.execute("PRAGMA foreign_keys=ON")
        await db.execute(
            """
            INSERT INTO messages
                (id, conversation_id, role, content, status, served_by,
                 output_tokens, duration_ms, finish_reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (message_id, conversation_id, role, content, status,
             served_by, output_tokens, duration_ms, finish_reason, now),
        )
        await db.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now, conversation_id),
        )
        await db.commit()
    return {
        "id": message_id,
        "conversation_id": conversation_id,
        "role": role,
        "content": content,
        "status": status,
        "served_by": served_by,
        "output_tokens": output_tokens,
        "duration_ms": duration_ms,
        "finish_reason": finish_reason,
        "created_at": now,
    }


async def update_message(
    message_id: str,
    content: str | None = None,
    status: str | None = None,
    served_by: str | None = None,
    output_tokens: int | None = None,
    duration_ms: int | None = None,
    finish_reason: str | None = None,
    db_path: Path | None = None,
) -> bool:
    """Patch an existing message."""
    if content is not None and not _chat_history_enabled():
        raise ChatHistoryDisabledError(
            "chat_history_disabled: refusing to write message content"
        )
    sets: list[str] = []
    params: list = []
    if content is not None:
        sets.append("content = ?")
        params.append(content)
    if status is not None:
        sets.append("status = ?")
        params.append(status)
    if served_by is not None:
        sets.append("served_by = ?")
        params.append(served_by)
    if output_tokens is not None:
        sets.append("output_tokens = ?")
        params.append(output_tokens)
    if duration_ms is not None:
        sets.append("duration_ms = ?")
        params.append(duration_ms)
    if finish_reason is not None:
        sets.append("finish_reason = ?")
        params.append(finish_reason)

    if not sets:
        return True

    params.append(message_id)
    path = db_path or get_memory_db_path()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            f"UPDATE messages SET {', '.join(sets)} WHERE id = ?",
            params,
        )
        found = cursor.rowcount > 0
        await db.commit()
    return found


async def clear_conversation_messages(
    conversation_id: str,
    db_path: Path | None = None,
) -> int:
    """Drop all messages in a conversation. Returns count deleted."""
    path = db_path or get_memory_db_path()
    async with aiosqlite.connect(path) as db:
        cursor = await db.execute(
            "DELETE FROM messages WHERE conversation_id = ?",
            (conversation_id,),
        )
        removed = cursor.rowcount
        await db.commit()
    if removed:
        _purge_prompt_cache(db_path)
    return removed
