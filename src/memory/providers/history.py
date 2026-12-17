"""Архив текстовых реплик. В agent.memory_providers:
"history": {"__class__": "src.memory.providers.history.HistoryProvider"}

Только user/assistant, включая текст вложений. Без вызовов и результатов инструментов.
Одна база на агента. Очистка контекста и удаление треда не удаляют архив.
"""
import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

import regex

from agent import tool
from src.memory.providers.base import BaseProvider

class HistoryProvider(BaseProvider):
    def __init__(self):
        super().__init__(consolidate_tokens=0)

    def _connect(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        return closing(db)

    async def start(self):
        self.path = Path(self.provider_dir) / "history.db"
        self.path.parent.mkdir(exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS by_time ON turns(timestamp);
                CREATE INDEX IF NOT EXISTS by_thread ON turns(thread_id, id);
            """)

    async def add_turn(self, turn):
        if turn.get("_anonymous"):
            return
        if turn.get("role") not in ("user", "assistant"):
            return
        text = turn.get("content")
        if isinstance(text, list):
            text = "".join(b["text"] for b in text
                           if isinstance(b, dict) and b.get("type") == "text" and "_tool_call_id" not in b)
        if not isinstance(text, str) or not text:
            return

        def insert():
            with self._connect() as db:
                db.execute("INSERT INTO turns(thread_id, timestamp, role, content) VALUES (?, ?, ?, ?)",
                           (turn["_thread_id"], turn["_timestamp"], turn["role"], text))

        try:
            await asyncio.to_thread(insert)
        except sqlite3.Error as e:
            logging.exception("[history] Ошибка записи")
            await self.agent.transport.send_memory_info(f"Не записал реплику в архив: {e}")

    @tool("До 10 полных реплик от новых к старым. Для продолжения передай before_id из ответа. Даты ISO, местное время, [start, end).")
    async def search(
        self,
        pattern: Annotated[str, "Регулярка без учёта регистра"] = "",
        thread_id: Annotated[str, "* — все, пустая строка — основной"] = "*",
        role: Annotated[str, "user или assistant"] = "",
        start: str = "",
        end: str = "",
        before_id: int = 0,
    ) -> dict:
        sql = "SELECT * FROM turns WHERE 1"
        params = []
        if thread_id != "*":
            sql += " AND thread_id = ?"
            params.append(thread_id)
        if role:
            sql += " AND role = ?"
            params.append(role)
        if before_id:
            sql += " AND id < ?"
            params.append(before_id)
        if start:
            sql += " AND timestamp >= ?"
            params.append(datetime.fromisoformat(start).astimezone(timezone.utc).isoformat())
        if end:
            sql += " AND timestamp < ?"
            params.append(datetime.fromisoformat(end).astimezone(timezone.utc).isoformat())

        def find():
            rx = regex.compile(pattern, regex.IGNORECASE)
            hits = []
            with self._connect() as db:
                for row in db.execute(sql + " ORDER BY id DESC", params):
                    if not rx.search(row["content"], timeout=0.1):
                        continue
                    hits.append(dict(row))
                    if len(hits) == 10:
                        return {"hits": hits, "before_id": row["id"]}
            return {"hits": hits}

        try:
            return await asyncio.to_thread(find)
        except (regex.error, TimeoutError) as e:
            return {"error": str(e)}
