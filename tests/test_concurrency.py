# -*- coding: utf-8 -*-
"""并发与一致性回归测试。

覆盖两处线上问题：
1. 发布提交与前台查单交错时，查单只能看到**同一套已提交**的课表+指引，
   不会出现“查周一的课、返回周六补课指引”的撕裂结果。
2. 两笔并发发布在库可正常写入时都应成功，各占一个版本号，最后提交的一套生效；
   写失败不占版本号、不替换生效数据；发布不被正在进行的查单阻塞。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import importlib

import pytest
from fastapi.testclient import TestClient


def db():
    """取夹具重新加载后的 database 模块（避免收集期旧模块引用）。"""
    return importlib.import_module("app.database")


def models():
    return importlib.import_module("app.models")


def GuidanceEntry(**kw):
    return models().GuidanceEntry(**kw)


def ScheduleEntry(**kw):
    return models().ScheduleEntry(**kw)


def set_old():
    """旧课表：周一 12-07 上课，指引 A1 说周一在 302。"""
    return [
        ScheduleEntry(
            campus="朝阳校区", course="成人英语",
            start_date=date(2026, 12, 7), end_date=date(2026, 12, 13),
            weekdays=[1], suspended_dates=[],
        )
    ], [
        GuidanceEntry(
            no="A1", campus="朝阳校区", course="成人英语",
            start_date=date(2026, 12, 7), end_date=date(2026, 12, 13),
            instruction="周一在 302 教室上课",
        )
    ]


def set_new():
    """新课表：周一课挪到周六 12-12，指引 B2 说周六补课在 305。"""
    return [
        ScheduleEntry(
            campus="朝阳校区", course="成人英语",
            start_date=date(2026, 12, 7), end_date=date(2026, 12, 13),
            weekdays=[6], suspended_dates=[],
        )
    ], [
        GuidanceEntry(
            no="B2", campus="朝阳校区", course="成人英语",
            start_date=date(2026, 12, 7), end_date=date(2026, 12, 13),
            instruction="周六补课在 305 教室",
        )
    ]


def _as_payload(schedules, guidance):
    return {
        "schedules": [s.model_dump(mode="json") for s in schedules],
        "guidance": [g.model_dump(mode="json") for g in guidance],
    }


def _query(c, day):
    return c.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": day},
    )


# ---------------------------------------------------------------------------
# 1. 查单读快照：发布插在查单中间也不能撕裂
# ---------------------------------------------------------------------------
def test_lookup_reads_one_committed_snapshot(client, monkeypatch):
    """在查单读到课表之后、读指引之前插入一次发布，查单仍须返回旧的一套。"""
    db().replace_active_set(*set_old())

    original_load_schedules = db()._load_schedules
    published = threading.Event()

    def load_schedules_then_publish(conn, version):
        rows = original_load_schedules(conn, version)
        if not published.is_set():
            published.set()
            # 独立连接提交新课表：WAL 下不会阻塞读快照
            db().replace_active_set(*set_new())
        return rows

    monkeypatch.setattr(db(), "_load_schedules", load_schedules_then_publish)

    r = _query(client, "2026-12-07")
    # 旧快照：周一仍是旧课表，只能拿旧指引 A1；绝不能拿周六的 B2
    assert r.status_code == 200, r.text
    assert r.json()["guidance_no"] == "A1"
    assert "305" not in r.json()["instruction"]

    # 发布已提交，之后的查询按新课表：周一没课，不给单
    r = _query(client, "2026-12-07")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_class"

    # 周六按新课表拿 B2
    r = _query(client, "2026-12-12")
    assert r.status_code == 200 and r.json()["guidance_no"] == "B2"


def test_lookup_not_torn_under_concurrent_publish(client):
    """并发发布与查单：查周一的结果只能是旧指引或 404，不能是周六指引。"""
    db().replace_active_set(*set_old())
    stop = threading.Event()
    bad = []

    def query_loop():
        # 每个线程独立 client / 连接，模拟前台并发查单
        from app.main import app

        with TestClient(app) as c:
            while not stop.is_set():
                r = _query(c, "2026-12-07")
                if r.status_code == 200:
                    g = r.json()
                    if g["guidance_no"] != "A1" or "305" in g["instruction"]:
                        bad.append(g)
                elif r.status_code != 404:
                    bad.append({"status": r.status_code, "body": r.text})
                elif r.json()["detail"]["code"] != "no_class":
                    bad.append(r.json())

    threads = [threading.Thread(target=query_loop) for _ in range(3)]
    for t in threads:
        t.start()
    try:
        from app.main import app

        with TestClient(app) as pub:
            for i in range(30):
                payload = set_new() if i % 2 else set_old()
                assert pub.post("/api/publish", json=_as_payload(*payload)).status_code == 200
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=10)
    assert bad == []


# ---------------------------------------------------------------------------
# 2. 并发发布：都成功、版本逐笔 +1、最后提交的一套生效
# ---------------------------------------------------------------------------
def test_concurrent_publishes_all_succeed_with_distinct_versions(client):
    from app.main import app

    n = 8
    payloads = []
    for i in range(n):
        weekday = 1 if i % 2 == 0 else 6
        payloads.append(
            _as_payload(
                [
                    ScheduleEntry(
                        campus="朝阳校区", course=f"课程{i}",
                        start_date=date(2026, 12, 7), end_date=date(2026, 12, 13),
                        weekdays=[weekday],
                    )
                ],
                [
                    GuidanceEntry(
                        no=f"V{i}", campus="朝阳校区", course=f"课程{i}",
                        start_date=date(2026, 12, 7), end_date=date(2026, 12, 13),
                        instruction=f"第 {i} 套",
                    )
                ],
            )
        )

    barrier = threading.Barrier(n)

    def publish(item):
        idx, payload = item
        barrier.wait(timeout=10)
        with TestClient(app) as c:
            return idx, c.post("/api/publish", json=payload)

    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(publish, enumerate(payloads)))

    assert all(r.status_code == 200 for _, r in results), [r.text for _, r in results]
    versions = sorted(r.json()["applied_version"] for _, r in results)
    assert versions == list(range(1, n + 1))
    assert client.get("/health").json()["active_version"] == n

    # 最后提交的一套（版本号最大的那笔）生效
    idx, _ = max(results, key=lambda item: item[1].json()["applied_version"])
    schedules, guidance, version = db().load_active_set(client.db_path)
    assert version == n
    assert [s.course for s in schedules] == [f"课程{idx}"]
    assert [g.no for g in guidance] == [f"V{idx}"]


# ---------------------------------------------------------------------------
# 3. 写失败回滚：不占版本号，不替换生效数据；之后仍可正常发布
# ---------------------------------------------------------------------------
def test_failed_write_rolls_back_and_keeps_version(client, monkeypatch):
    db().replace_active_set(*set_old())
    assert client.get("/health").json()["active_version"] == 1
    v1_guidance = _query(client, "2026-12-07").json()
    assert v1_guidance["guidance_no"] == "A1"

    original_dumps = db()._dumps
    calls = {"n": 0}

    def failing_dumps(value):
        calls["n"] += 1
        if calls["n"] > 1:  # 让事务在中途（插入课表时）失败
            raise RuntimeError("模拟写库失败")
        return original_dumps(value)

    monkeypatch.setattr(db(), "_dumps", failing_dumps)
    with pytest.raises(RuntimeError):
        db().replace_active_set(*set_new())
    monkeypatch.setattr(db(), "_dumps", original_dumps)

    # 整笔回滚：版本没前进、原数据没被删改
    assert client.get("/health").json()["active_version"] == 1
    r = _query(client, "2026-12-07")
    assert r.status_code == 200 and r.json()["guidance_no"] == "A1"
    # 新课表没留下来：周六仍没课
    assert _query(client, "2026-12-12").status_code == 404

    # 库恢复可写后，下一笔发布正常生效且版本=2（失败那笔不占号）
    r = client.post("/api/publish", json=_as_payload(*set_new()))
    assert r.status_code == 200 and r.json()["applied_version"] == 2
    assert client.get("/health").json()["active_version"] == 2


def test_failed_write_surfaces_503(client, monkeypatch):
    import sqlite3

    db().replace_active_set(*set_old())

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db(), "replace_active_set", boom)
    r = client.post("/api/publish", json=_as_payload(*set_new()))
    assert r.status_code == 503
    assert r.json()["detail"]["code"] == "storage_unavailable"
    assert client.get("/health").json()["active_version"] == 1
    assert _query(client, "2026-12-07").json()["guidance_no"] == "A1"


# ---------------------------------------------------------------------------
# 4. 读写互不阻塞：发布不必等查单结束，查单也不必等发布结束
# ---------------------------------------------------------------------------
def test_publish_does_not_wait_for_open_lookup(client):
    db().replace_active_set(*set_old())

    import sqlite3

    reader = sqlite3.connect(client.db_path, isolation_level=None)
    reader.row_factory = sqlite3.Row
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT active_version FROM meta WHERE id = 1").fetchone()

        started = time.monotonic()
        db().replace_active_set(*set_new())
        assert time.monotonic() - started < 5.0

        # 读者在其快照内仍看到旧版本
        v = reader.execute("SELECT active_version FROM meta WHERE id = 1").fetchone()
        assert v["active_version"] == 1
        reader.execute("COMMIT")
    finally:
        reader.close()

    assert client.get("/health").json()["active_version"] == 2


def test_lookup_during_uncommitted_publish_sees_old_data(client):
    db().replace_active_set(*set_old())

    import sqlite3

    writer = sqlite3.connect(client.db_path, isolation_level=None)
    writer.row_factory = sqlite3.Row
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("DELETE FROM schedules")
        writer.execute("DELETE FROM guidance")
        writer.execute(
            "INSERT INTO guidance (version, no, campus, course, start_date,"
            " end_date, instruction) VALUES (2, 'B2', '朝阳校区', '成人英语',"
            " '2026-12-07', '2026-12-13', '周六补课在 305 教室')"
        )

        started = time.monotonic()
        status, view = db().lookup_guidance(
            "朝阳校区", "成人英语", date(2026, 12, 7), client.db_path
        )
        # 发布事务未提交时，查单照常读到旧的已提交一套，不等待、不撕裂
        assert time.monotonic() - started < 5.0
        assert status == db().LOOKUP_OK and view.guidance_no == "A1"
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_health_and_lookup_consistent_during_publish_transaction(client):
    """发布进行中 /health 版本单调递增，查单始终基于已提交的一套数据。"""
    db().replace_active_set(*set_old())
    stop = threading.Event()
    versions = []
    bad_lookups = []

    def health_and_query_loop():
        from app.main import app

        with TestClient(app) as c:
            while not stop.is_set():
                versions.append(c.get("/health").json()["active_version"])
                r = _query(c, "2026-12-07")
                if r.status_code == 200:
                    g = r.json()
                    if g["guidance_no"] != "A1" or "305" in g["instruction"]:
                        bad_lookups.append(g)
                elif r.status_code != 404:
                    bad_lookups.append({"status": r.status_code, "body": r.text})

    t = threading.Thread(target=health_and_query_loop)
    t.start()
    try:
        from app.main import app

        with TestClient(app) as pub:
            for _ in range(20):
                assert pub.post("/api/publish", json=_as_payload(*set_old())).status_code == 200
                assert pub.post("/api/publish", json=_as_payload(*set_new())).status_code == 200
    finally:
        stop.set()
        t.join(timeout=10)

    assert bad_lookups == []
    assert versions == sorted(versions), "health 版本号不能回退"
    assert client.get("/health").json()["active_version"] == 41
