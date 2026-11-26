"""SQLite 存储层：保存交接资料、开班事实和完成凭证。

资料本身来自 ``data/`` 中的 JSON；写入后以规范化表保存。所有时间保持带
区时偏移的 ISO-8601 文本，便于原样追溯。标准库实现，无外部依赖。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator
from contextlib import contextmanager

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS windows (
    id TEXT PRIMARY KEY,
    start TEXT NOT NULL,
    end TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS teachers (
    id TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS teacher_schools (
    teacher_id TEXT NOT NULL REFERENCES teachers(id),
    school TEXT NOT NULL,
    PRIMARY KEY (teacher_id, school)
);

CREATE TABLE IF NOT EXISTS curriculum (
    id TEXT PRIMARY KEY,
    edition TEXT NOT NULL,
    unit TEXT NOT NULL,
    modality TEXT NOT NULL,
    prior_accepted TEXT NOT NULL,
    UNIQUE (edition, unit)
);

CREATE TABLE IF NOT EXISTS tutors (
    id TEXT PRIMARY KEY,
    edition TEXT NOT NULL,
    units TEXT NOT NULL,
    available TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS venues (
    id TEXT PRIMARY KEY,
    capacity INTEGER NOT NULL,
    modality TEXT NOT NULL,
    windows TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS venue_closures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venue_id TEXT NOT NULL REFERENCES venues(id),
    window_id TEXT REFERENCES windows(id),
    at TEXT NOT NULL,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS needs (
    id TEXT PRIMARY KEY,
    school TEXT NOT NULL,
    teacher TEXT NOT NULL REFERENCES teachers(id),
    edition TEXT NOT NULL,
    units TEXT NOT NULL,
    possible_windows TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY,
    teacher TEXT NOT NULL REFERENCES teachers(id),
    unit TEXT NOT NULL,
    edition TEXT NOT NULL,
    completed TEXT NOT NULL,
    origin TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS record_revisions (
    record_id TEXT NOT NULL REFERENCES records(id),
    revision INTEGER NOT NULL,
    snapshot TEXT NOT NULL,
    reason TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (record_id, revision)
);

CREATE TABLE IF NOT EXISTS teacher_confirmations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    teacher_id TEXT NOT NULL REFERENCES teachers(id),
    need_id TEXT NOT NULL REFERENCES needs(id),
    window_id TEXT NOT NULL REFERENCES windows(id),
    confirmed_at TEXT NOT NULL,
    UNIQUE (teacher_id, need_id, window_id)
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    edition TEXT NOT NULL,
    window_id TEXT NOT NULL REFERENCES windows(id),
    venue_id TEXT NOT NULL REFERENCES venues(id),
    modality TEXT NOT NULL,
    capacity INTEGER NOT NULL,
    units TEXT NOT NULL,
    lead_tutor_id TEXT REFERENCES tutors(id),
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    opened_at TEXT,
    closed_at TEXT,
    cancelled_at TEXT,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS segments (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    seq INTEGER NOT NULL,
    tutor_id TEXT REFERENCES tutors(id),
    units TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    original_tutor_id TEXT,
    venue_id TEXT REFERENCES venues(id),
    update_note TEXT NOT NULL DEFAULT '',
    UNIQUE (session_id, seq)
);

CREATE TABLE IF NOT EXISTS seats (
    id TEXT PRIMARY KEY,
    teacher_id TEXT NOT NULL REFERENCES teachers(id),
    session_id TEXT NOT NULL REFERENCES sessions(id),
    status TEXT NOT NULL,
    modality TEXT NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    released_at TEXT,
    release_reason TEXT NOT NULL DEFAULT '',
    secured_units TEXT NOT NULL DEFAULT '[]',
    at_risk_units TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS seat_needs (
    seat_id TEXT NOT NULL REFERENCES seats(id),
    need_id TEXT NOT NULL REFERENCES needs(id),
    units TEXT NOT NULL,
    PRIMARY KEY (seat_id, need_id)
);

CREATE TABLE IF NOT EXISTS waitlist (
    id TEXT PRIMARY KEY,
    need_id TEXT NOT NULL REFERENCES needs(id),
    teacher_id TEXT NOT NULL REFERENCES teachers(id),
    session_id TEXT NOT NULL REFERENCES sessions(id),
    units TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS teaching_reports (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    segment_id TEXT NOT NULL REFERENCES segments(id),
    tutor_id TEXT NOT NULL REFERENCES tutors(id),
    actual_start TEXT NOT NULL,
    actual_end TEXT NOT NULL,
    reported_by TEXT NOT NULL,
    source TEXT NOT NULL,
    received_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attendance_reports (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    segment_id TEXT NOT NULL REFERENCES segments(id),
    teacher_id TEXT NOT NULL REFERENCES teachers(id),
    actual_time TEXT NOT NULL,
    kind TEXT NOT NULL,
    source TEXT NOT NULL,
    received_at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS completion_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    at TEXT NOT NULL,
    result TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proofs (
    id TEXT PRIMARY KEY,
    teacher_id TEXT NOT NULL REFERENCES teachers(id),
    edition TEXT NOT NULL,
    unit TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    segment_id TEXT NOT NULL REFERENCES segments(id),
    completed_on TEXT NOT NULL,
    basis TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS proof_revisions (
    proof_id TEXT NOT NULL REFERENCES proofs(id),
    revision INTEGER NOT NULL,
    snapshot TEXT NOT NULL,
    reason TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (proof_id, revision)
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    entity TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


class Store:
    """一层薄薄的 SQLite 封装，所有业务规则放在 service 层。"""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        # HTTP 处理器可能在不同线程调用；用锁把连接访问串行化。
        self.lock = threading.RLock()
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(SCHEMA)

    # -- 基础访问 ---------------------------------------------------------

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.connection.execute(sql, tuple(params))

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.connection.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        with self.lock:
            row = self.connection.execute(sql, tuple(params)).fetchone()
        return dict(row) if row is not None else None

    def commit(self) -> None:
        with self.lock:
            self.connection.commit()

    def rollback(self) -> None:
        with self.lock:
            self.connection.rollback()

    def close(self) -> None:
        with self.lock:
            self.connection.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        try:
            yield
        except Exception:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    # -- 审计 -------------------------------------------------------------

    def event(self, at: str, kind: str, entity: str, detail: dict[str, Any]) -> None:
        self.execute(
            "INSERT INTO events (at, kind, entity, detail) VALUES (?, ?, ?, ?)",
            (at, kind, entity, json.dumps(detail, ensure_ascii=False, sort_keys=True)),
        )

    def events_for(self, entity: str) -> list[dict[str, Any]]:
        rows = self.query("SELECT * FROM events WHERE entity = ? ORDER BY id", (entity,))
        for row in rows:
            row["detail"] = json.loads(row["detail"])
        return rows

    # -- 导入样例资料 -----------------------------------------------------

    def seed_from_data(self, data_dir: str | Path) -> int:
        """把 ``data/`` 中的 JSON 导入空库；已存在的对象跳过。"""
        data_dir = Path(data_dir)
        fmt = _read_json(data_dir / "format.json")
        if not fmt:
            return 0
        inserted = 0
        for name in fmt.get("documents", {}):
            path = data_dir / f"{name}.json"
            if not path.exists():
                continue
            inserted += self._seed_source(name, _read_json(path) or [])
        self.connection.commit()
        return inserted

    def _seed_source(self, name: str, rows: list[dict[str, Any]]) -> int:
        handlers = {
            "teachers": self._seed_teachers,
            "windows": self._seed_windows,
            "curriculum": self._seed_curriculum,
            "tutors": self._seed_tutors,
            "venues": self._seed_venues,
            "needs": self._seed_needs,
            "records": self._seed_records,
        }
        handler = handlers.get(name)
        return handler(rows) if handler else 0

    def _seed_teachers(self, rows: list[dict[str, Any]]) -> int:
        added = 0
        for row in rows:
            cur = self.execute("INSERT OR IGNORE INTO teachers (id) VALUES (?)", (row["id"],))
            added += cur.rowcount
            for school in row.get("schools") or []:
                self.execute(
                    "INSERT OR IGNORE INTO teacher_schools (teacher_id, school) VALUES (?, ?)",
                    (row["id"], school),
                )
        return added

    def _seed_windows(self, rows: list[dict[str, Any]]) -> int:
        added = 0
        for row in rows:
            cur = self.execute(
                "INSERT OR IGNORE INTO windows (id, start, end) VALUES (?, ?, ?)",
                (row["id"], row["start"], row["end"]),
            )
            added += cur.rowcount
        return added

    def _seed_curriculum(self, rows: list[dict[str, Any]]) -> int:
        added = 0
        for row in rows:
            cur = self.execute(
                "INSERT OR IGNORE INTO curriculum (id, edition, unit, modality, prior_accepted) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["edition"],
                    row["unit"],
                    json.dumps(row["modality"], ensure_ascii=False),
                    json.dumps(row.get("prior_accepted") or [], ensure_ascii=False),
                ),
            )
            added += cur.rowcount
        return added

    def _seed_tutors(self, rows: list[dict[str, Any]]) -> int:
        added = 0
        for row in rows:
            cur = self.execute(
                "INSERT OR IGNORE INTO tutors (id, edition, units, available, active) "
                "VALUES (?, ?, ?, ?, 1)",
                (
                    row["id"],
                    row["edition"],
                    json.dumps(row["units"], ensure_ascii=False),
                    json.dumps(row["available"], ensure_ascii=False),
                ),
            )
            added += cur.rowcount
        return added

    def _seed_venues(self, rows: list[dict[str, Any]]) -> int:
        added = 0
        for row in rows:
            cur = self.execute(
                "INSERT OR IGNORE INTO venues (id, capacity, modality, windows, active) "
                "VALUES (?, ?, ?, ?, 1)",
                (
                    row["id"],
                    row["capacity"],
                    row["modality"],
                    json.dumps(row["windows"], ensure_ascii=False),
                ),
            )
            added += cur.rowcount
        return added

    def _seed_needs(self, rows: list[dict[str, Any]]) -> int:
        added = 0
        for row in rows:
            cur = self.execute(
                "INSERT OR IGNORE INTO needs "
                "(id, school, teacher, edition, units, possible_windows, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["school"],
                    row["teacher"],
                    row["edition"],
                    json.dumps(row["units"], ensure_ascii=False),
                    json.dumps(row["possible_windows"], ensure_ascii=False),
                    now_iso(),
                ),
            )
            added += cur.rowcount
        return added

    def _seed_records(self, rows: list[dict[str, Any]]) -> int:
        added = 0
        for row in rows:
            cur = self.execute(
                "INSERT OR IGNORE INTO records "
                "(id, teacher, unit, edition, completed, origin, revision, active) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, 1)",
                (
                    row["id"],
                    row["teacher"],
                    row["unit"],
                    row["edition"],
                    row["completed"],
                    row["origin"],
                ),
            )
            added += cur.rowcount
        return added


def _read_json(path: Path) -> Any:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def loads_list(value: str | None) -> list[str]:
    return list(json.loads(value)) if value else []


def dumps_list(value: Iterable[str]) -> str:
    return json.dumps(sorted(set(value)), ensure_ascii=False)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
