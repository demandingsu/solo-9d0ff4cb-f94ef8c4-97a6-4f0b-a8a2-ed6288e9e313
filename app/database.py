# -*- coding: utf-8 -*-
"""SQLite 存储：只保存当前生效的一套课表与指引，整组事务化替换。

并发约定（两处关键修复都落在这里）：

1. 查询用**一个读事务快照**：版本号、课表、指引在同一次快照里读完，发布提交
   不会插在三次读取中间，前台不会看到“旧课表 + 新指引”的撕裂数据。
2. 发布用 ``BEGIN IMMEDIATE`` **先拿写锁再读版本号**：并发的两笔发布在数据库
   写入串行化，各自都提交成功且版本号各加一，最后提交的一套生效。版本号在
   事务内计算，写入失败回滚时既不占版本号也不动原生效数据。
3. 库文件用 WAL 模式：读事务持有快照期间，发布者仍可正常写入，新课表发布
   不必等一整笔前台查单结束。
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from typing import List, Optional, Tuple

from .models import GuidanceEntry, GuidanceView, ScheduleEntry
from .services import match_guidance

DB_PATH = os.environ.get("APP_DB_PATH", "/data/app.db")

# 并发写时等待对方事务提交的上限（毫秒）；库可正常写入时保证第二笔也能成功
BUSY_TIMEOUT_MS = 30000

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

# lookup_guidance 的三种结果
LOOKUP_OK = "ok"
LOOKUP_NO_ACTIVE_DATA = "no_active_data"
LOOKUP_NO_CLASS = "no_class"


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    """打开一个自动提交模式的连接；事务由 ``_transaction`` 显式控制。

    ``isolation_level=None`` 很关键：Python sqlite3 的旧式事务模式只为写语句
    隐式开事务，SELECT 之间没有快照隔离，正是撕裂读的根因。
    """
    path = db_path or DB_PATH
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(
        path,
        timeout=BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


@contextmanager
def _transaction(conn: sqlite3.Connection, immediate: bool = False):
    """显式事务。读事务给出稳定快照；写事务用 IMMEDIATE 提前拿写锁。"""
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


@contextmanager
def get_conn(db_path: Optional[str] = None, *, immediate: bool = False):
    conn = _connect(db_path)
    try:
        with _transaction(conn, immediate=immediate):
            yield conn
    finally:
        conn.close()


def init_db(db_path: Optional[str] = None) -> None:
    conn = _connect(db_path)
    try:
        # WAL：读写不互相阻塞；模式持久化在库文件上（旧库打开后即切换）
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise sqlite3.OperationalError(
                f"无法将数据库切换到 WAL 模式（当前 {mode}），"
                "发布将阻塞查单"
            )
        conn.executescript(_SCHEMA)
    finally:
        conn.close()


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

    先 ``BEGIN IMMEDIATE`` 拿写锁，再在**同一事务内**读旧版本号并计算新版本号：
    并发发布被串行化，每成功提交一笔版本号恰好 +1，最后提交的一套生效。
    任一步写入失败则整个事务回滚，版本号不前进、原生效数据原样保留。
    返回新版本号。
    """
    with get_conn(db_path, immediate=True) as conn:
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


def _load_schedules(
    conn: sqlite3.Connection, version: int
) -> List[ScheduleEntry]:
    rows = conn.execute(
        "SELECT * FROM schedules WHERE version = ? ORDER BY id", (version,)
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


def _load_guidance(
    conn: sqlite3.Connection, version: int
) -> List[GuidanceEntry]:
    rows = conn.execute(
        "SELECT * FROM guidance WHERE version = ? ORDER BY id", (version,)
    ).fetchall()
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
) -> Tuple[List[ScheduleEntry], List[GuidanceEntry], int]:
    with get_conn(db_path) as conn:
        version = _current_version(conn)
        return _load_schedules(conn, version), _load_guidance(conn, version), version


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
) -> Tuple[str, Optional[GuidanceView]]:
    """前台按校区、课程、日期取指引，返回 ``(状态, 结果)``。

    版本号、课表、指引在**同一个读事务快照**里读取，判定是否开课和选取指引
    都基于同一套已提交数据，不会读到发布中的半套数据。

    - 没有生效数据：``LOOKUP_NO_ACTIVE_DATA``
    - 该日期未实际开课：``LOOKUP_NO_CLASS``
    - 已核对生效的数据保证恰好命中一条，返回 ``LOOKUP_OK`` 与该指引
    """
    with get_conn(db_path) as conn:
        version = _current_version(conn)
        if version == 0:
            return LOOKUP_NO_ACTIVE_DATA, None
        schedules = _load_schedules(conn, version)
        guidance = _load_guidance(conn, version)

    if not _is_class_day(schedules, campus, course, day):
        return LOOKUP_NO_CLASS, None

    hits = match_guidance(campus, course, day, guidance)
    # 生效数据经过整表核对，理论上恰好一条；防御性处理时按未开课处理
    if len(hits) != 1:
        return LOOKUP_NO_CLASS, None
    g = hits[0]
    return LOOKUP_OK, GuidanceView(
        campus=campus,
        course=course,
        date=day,
        guidance_no=g.no,
        instruction=g.instruction,
    )
