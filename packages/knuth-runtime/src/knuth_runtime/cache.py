from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import sqlite3

import anyio
from pydantic import ValidationError

from knuth.core.tools import ToolResult


class SQLiteToolResultCache:
    """Bounded persistent cache; malformed rows are deleted and treated as misses."""

    def __init__(self, db_path: Path | str, *, max_entries: int = 2048) -> None:
        if max_entries < 1:
            raise ValueError("tool result cache max_entries must be positive")
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._max_entries = max_entries
        self._init_db()

    async def get(self, cache_key: str) -> ToolResult | None:
        return await anyio.to_thread.run_sync(self._get_sync, cache_key)

    async def put(self, cache_key: str, result: ToolResult) -> None:
        await anyio.to_thread.run_sync(self._put_sync, cache_key, result)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("pragma busy_timeout = 5000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                create table if not exists tool_result_cache (
                  cache_key text primary key,
                  result_json text not null,
                  created_at text not null,
                  last_accessed_at text not null
                )
                """
            )

    def _get_sync(self, cache_key: str) -> ToolResult | None:
        with self._connect() as conn:
            row = conn.execute(
                "select result_json from tool_result_cache where cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            try:
                result = ToolResult.model_validate_json(row[0])
            except (ValidationError, ValueError, TypeError):
                conn.execute(
                    "delete from tool_result_cache where cache_key = ?",
                    (cache_key,),
                )
                return None
            conn.execute(
                "update tool_result_cache set last_accessed_at = ? where cache_key = ?",
                (_now(), cache_key),
            )
            return result

    def _put_sync(self, cache_key: str, result: ToolResult) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                insert into tool_result_cache (
                  cache_key, result_json, created_at, last_accessed_at
                ) values (?, ?, ?, ?)
                on conflict(cache_key) do update set
                  result_json = excluded.result_json,
                  last_accessed_at = excluded.last_accessed_at
                """,
                (cache_key, result.model_dump_json(), now, now),
            )
            count = conn.execute(
                "select count(*) from tool_result_cache"
            ).fetchone()[0]
            excess = count - self._max_entries
            if excess > 0:
                conn.execute(
                    """
                    delete from tool_result_cache
                    where cache_key in (
                      select cache_key
                      from tool_result_cache
                      order by last_accessed_at asc, created_at asc
                      limit ?
                    )
                    """,
                    (excess,),
                )


def _now() -> str:
    return datetime.now(UTC).isoformat()


__all__ = ["SQLiteToolResultCache"]
