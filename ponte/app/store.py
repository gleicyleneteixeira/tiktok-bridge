"""Banco local da ponte (SQLite, só stdlib).

Guarda três coisas:
- o que já foi entregue no Chatwoot (anti-duplicata);
- o mapa conversa do TikTok -> conversa do Chatwoot (para achar a conversa
  certa sem listar tudo toda vez);
- estado interno (ex.: primeira varredura de comentários já feita).

Uma mensagem só é marcada como entregue DEPOIS que o Chatwoot confirma.
Se a entrega falhar, na próxima sincronização ela tenta de novo.
"""

import sqlite3
import threading
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS delivered (
    kind TEXT NOT NULL,
    tiktok_id TEXT NOT NULL,
    chatwoot_message_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, tiktok_id)
);
CREATE TABLE IF NOT EXISTS conversations (
    tiktok_chat_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    display_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comment_conversations (
    tiktok_comment_id TEXT PRIMARY KEY,
    display_id INTEGER NOT NULL,
    post_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS display_map (
    display_id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def was_delivered(self, kind, tiktok_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM delivered WHERE kind = ? AND tiktok_id = ?",
                (kind, str(tiktok_id)),
            ).fetchone()
            return row is not None

    def mark_delivered(self, kind, tiktok_id, chatwoot_message_id=None):
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO delivered (kind, tiktok_id, chatwoot_message_id, created_at)"
                " VALUES (?, ?, ?, ?)",
                (kind, str(tiktok_id), chatwoot_message_id, _now()),
            )
            self._conn.commit()

    def get_conversation(self, tiktok_chat_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT display_id FROM conversations WHERE tiktok_chat_id = ?",
                (str(tiktok_chat_id),),
            ).fetchone()
            return row[0] if row else None

    def save_conversation(self, tiktok_chat_id, source_id, display_id):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO conversations (tiktok_chat_id, source_id, display_id, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (str(tiktok_chat_id), source_id, display_id, _now()),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO display_map (display_id, source_id) VALUES (?, ?)",
                (display_id, source_id),
            )
            self._conn.commit()

    def get_comment_conversation(self, tiktok_comment_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT display_id FROM comment_conversations WHERE tiktok_comment_id = ?",
                (str(tiktok_comment_id),),
            ).fetchone()
            return row[0] if row else None

    def save_comment_conversation(self, tiktok_comment_id, display_id, post_id):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO comment_conversations"
                " (tiktok_comment_id, display_id, post_id, created_at) VALUES (?, ?, ?, ?)",
                (str(tiktok_comment_id), display_id, str(post_id), _now()),
            )
            self._conn.commit()

    def get_source_by_display(self, display_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT source_id FROM display_map WHERE display_id = ?",
                (display_id,),
            ).fetchone()
            return row[0] if row else None

    def save_display_map(self, display_id, source_id):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO display_map (display_id, source_id) VALUES (?, ?)",
                (display_id, source_id),
            )
            self._conn.commit()

    def get_state(self, key):
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM state WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None

    def set_state(self, key, value):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                (key, str(value)),
            )
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")
