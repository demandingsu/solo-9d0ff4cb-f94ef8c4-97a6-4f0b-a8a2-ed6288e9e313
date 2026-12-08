# -*- coding: utf-8 -*-
"""SQLite 存储：只保存当前生效的一套课表与指引，整组事务化替换。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import List, Optional

from .models import GuidanceEntry, GuidanceView, ScheduleEntry
from .services import match_guidance

DB_PATH = os.environ.get("APP_DB_PATH", "/data/app.db")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    active_version INTEGER NOT NULL,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version INTEGER NOT NULL,
    campus TEXT NOT NULL,
    course TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    weekdays TEXT NOT NULL,
    suspended_dates TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS guidance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version INTEGER NOT NULL,
    no TEXT NOT NULL,
    campus TEXT NOT NULL,
    course TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    instruction TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sched_lookup
    ON schedules (campus, course, start_date, end_date);
CREATE INDEX IF NOT EXISTS idx_guide_lookup
    ON guidance (campus, course, start_date, end_date);
"""


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_conn(db_path: Optional[str] = None):
    conn = _connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Optional[str] = None) -> None:
    with get_conn(db_path) as conn:
        conn.executescript(_SCHEMA)


def _current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT active_version FROM meta WHERE id = 1").fetchone()
    return int(row["active_version"]) if row else 0


def get_active_version(db_path: Optional[str] = None) -> int:
    with get_conn(db_path) as conn:
        return _current_version(conn)


def replace_active_set(
    schedules: List[ScheduleEntry],
    guidance: List[GuidanceEntry],
    db_path: Optional[str] = None,
) -> int:
    """事务化整组替换生效数据。

    所有写入在同一个事务里完成：任一步失败则回滚，原生效数据原样保留。
    返回新版本号。
    """
    with get_conn(db_path) as conn:
        old_version = _current_version(conn)
        new_version = old_version + 1
        now = datetime.now(timezone.utc).isoformat()

        conn.execute("DELETE FROM schedules")
        conn.execute("DELETE FROM guidance")

        conn.executemany(
            """
            INSERT INTO schedules
                (version, campus, course, start_date, end_date,
                 weekdays, suspended_dates)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    new_version,
                    s.campus,
                    s.course,
                    s.start_date.isoformat(),
                    s.end_date.isoformat(),
                    _dumps(sorted(set(s.weekdays))),
                    _dumps(sorted({d.isoformat() for d in s.suspended_dates})),
                )
                for s in schedules
            ],
        )
        conn.executemany(
            """
            INSERT INTO guidance
                (version, no, campus, course, start_date, end_date, instruction)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    new_version,
                    g.no,
                    g.campus,
                    g.course,
                    g.start_date.isoformat(),
                    g.end_date.isoformat(),
                    g.instruction,
                )
                for g in guidance
            ],
        )
        conn.execute(
            """
            INSERT INTO meta (id, active_version, applied_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                active_version = excluded.active_version,
                applied_at = excluded.applied_at
            """,
            (new_version, now),
        )
        return new_version


def _load_schedules(conn: sqlite3.Connection) -> List[ScheduleEntry]:
    rows = conn.execute(
        "SELECT * FROM schedules ORDER BY id"
    ).fetchall()
    out: List[ScheduleEntry] = []
    for r in rows:
        out.append(
            ScheduleEntry(
                campus=r["campus"],
                course=r["course"],
                start_date=date.fromisoformat(r["start_date"]),
                end_date=date.fromisoformat(r["end_date"]),
                weekdays=json.loads(r["weekdays"]),
                suspended_dates=[
                    date.fromisoformat(x)
                    for x in json.loads(r["suspended_dates"] or "[]")
                ],
            )
        )
    return out


def _load_guidance(conn: sqlite3.Connection) -> List[GuidanceEntry]:
    rows = conn.execute("SELECT * FROM guidance ORDER BY id").fetchall()
    return [
        GuidanceEntry(
            no=r["no"],
            campus=r["campus"],
            course=r["course"],
            start_date=date.fromisoformat(r["start_date"]),
            end_date=date.fromisoformat(r["end_date"]),
            instruction=r["instruction"],
        )
        for r in rows
    ]


def load_active_set(
    db_path: Optional[str] = None,
) -> tuple[List[ScheduleEntry], List[GuidanceEntry], int]:
    with get_conn(db_path) as conn:
        return _load_schedules(conn), _load_guidance(conn), _current_version(conn)


def _is_class_day(
    schedules: List[ScheduleEntry], campus: str, course: str, day: date
) -> bool:
    """该日期在生效课表上是否实际开课（命中上课日且不在停课日、在起止段内）。"""
    iso = day.isoformat()
    for s in schedules:
        if s.campus != campus or s.course != course:
            continue
        if not (s.start_date <= day <= s.end_date):
            continue
        if day.isoweekday() not in set(s.weekdays):
            continue
        if iso in {d.isoformat() for d in s.suspended_dates}:
            continue
        return True
    return False


def lookup_guidance(
    campus: str, course: str, day: date, db_path: Optional[str] = None
) -> Optional[GuidanceView]:
    """前台按校区、课程、日期取指引。

    - 没有生效数据：返回 None，由路由层报 no_active_data
    - 该日期未实际开课：返回 None，由路由层报 no_class
    - 已核对生效的数据保证恰好命中一条，返回该指引
    """
    with get_conn(db_path) as conn:
        version = _current_version(conn)
        if version == 0:
            return None
        schedules = _load_schedules(conn)
        guidance = _load_guidance(conn)

    if not _is_class_day(schedules, campus, course, day):
        return None

    hits = match_guidance(campus, course, day, guidance)
    # 生效数据经过整表核对，理论上恰好一条；做防御性处理
    if len(hits) != 1:
        return None
    g = hits[0]
    return GuidanceView(
        campus=campus,
        course=course,
        date=day,
        guidance_no=g.no,
        instruction=g.instruction,
    )
