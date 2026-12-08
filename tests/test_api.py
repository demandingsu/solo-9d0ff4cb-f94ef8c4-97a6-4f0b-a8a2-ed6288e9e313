# -*- coding: utf-8 -*-
"""关键流程自测。

场景日期说明（2026-12）：
12-07 周一、12-08 周二、12-09 周三、12-12 周六、12-13 周日。
"""
from datetime import date

from app.services import check_all
from app.models import GuidanceEntry, PublishRequest, ScheduleEntry


def base_schedules():
    """朝阳校区 成人英语：12/07-12/13，周一/三/六上课，12/09 停课。"""
    return [
        ScheduleEntry(
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 13),
            weekdays=[1, 3, 6],
            suspended_dates=[date(2026, 12, 9)],
        )
    ]


def base_guidance():
    """覆盖全部实际开课日（12/07 周一、12/12 周六）的单条指引。"""
    return [
        GuidanceEntry(
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 13),
            instruction="调课后请到 3 号教学楼 302 教室，提前 10 分钟签到。",
        )
    ]


def payload(schedules=None, guidance=None):
    return PublishRequest(
        schedules=base_schedules() if schedules is None else schedules,
        guidance=base_guidance() if guidance is None else guidance,
    ).model_dump(mode="json")


# ---------------------------------------------------------------------------
# 发布与前台查询
# ---------------------------------------------------------------------------
def test_publish_happy_path_and_query(client):
    # 初始无生效数据
    r = client.get("/health")
    assert r.json()["active_version"] == 0

    r = client.post("/api/publish", json=payload())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "published" and body["applied"] is True
    # 12/07 周一、12/12 周六两场；12/09 周三停课被排除
    assert body["total_sessions"] == 2
    assert {s["date"] for s in body["sessions"]} == {"2026-12-07", "2026-12-12"}

    # 上课日能取到指引
    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-07"},
    )
    assert r.status_code == 200, r.text
    g = r.json()
    assert g["guidance_no"] == "G1"  # 未给编号时自动生成
    assert "302" in g["instruction"]

    # 另一个上课日同样命中
    r2 = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-12"},
    )
    assert r2.status_code == 200 and r2.json()["guidance_no"] == "G1"


def test_no_class_dates_return_404(client):
    client.post("/api/publish", json=payload())

    # 周二：不在每周上课日
    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-08"},
    )
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "no_class"

    # 周三：本来上课但被停课日排除
    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-09"},
    )
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "no_class"

    # 日期段之外
    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-14"},
    )
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_class"

    # 不存在的校区/课程组合
    r = client.get(
        "/api/guidance",
        params={"campus": "海淀校区", "course": "成人英语", "date": "2026-12-07"},
    )
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_class"


def test_query_before_publish(client):
    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-07"},
    )
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "no_active_data"


# ---------------------------------------------------------------------------
# 核对失败：未命中 / 命中多条，且原版保留
# ---------------------------------------------------------------------------
def test_missed_guidance_rejected_and_original_kept(client):
    # 先发布一套有效的
    r = client.post("/api/publish", json=payload())
    assert r.status_code == 200

    # 新指引只覆盖 12/07，12/12 没有指引
    bad_guidance = [
        GuidanceEntry(
            no="Z1",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 7),
            instruction="只覆盖周一",
        )
    ]
    r = client.post(
        "/api/publish",
        json=payload(guidance=bad_guidance),
    )
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["code"] == "guidance_missed"
    p = detail["problem"]
    assert p["campus"] == "朝阳校区"
    assert p["course"] == "成人英语"
    assert p["date"] == "2026-12-12"
    assert p["matched_guidance_no"] == []

    # 原版仍然生效：查询不受影响
    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-12"},
    )
    assert r.status_code == 200
    assert r.json()["guidance_no"] == "G1"
    assert client.get("/health").json()["active_version"] == 1


def test_ambiguous_guidance_rejected_with_matched_nos(client):
    client.post("/api/publish", json=payload())

    dup = [
        GuidanceEntry(
            no="A1",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 13),
            instruction="指引 A",
        ),
        GuidanceEntry(
            no="A2",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 12),
            instruction="指引 B",
        ),
    ]
    r = client.post("/api/publish", json=payload(guidance=dup))
    assert r.status_code == 422
    detail = r.json()["detail"]
    # 第一场课 12/07 同时落在两条指引日期段内
    assert detail["code"] == "guidance_ambiguous"
    p = detail["problem"]
    assert p["date"] == "2026-12-07"
    assert set(p["matched_guidance_no"]) == {"A1", "A2"}

    # 原版保留
    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-07"},
    )
    assert r.status_code == 200 and r.json()["guidance_no"] == "G1"


def test_inclusive_date_bounds(client):
    """日期段含首尾：指引恰好只覆盖首尾两场也应通过。"""
    g = [
        GuidanceEntry(
            no="EDGE",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 7),
            instruction="周一单条",
        ),
        GuidanceEntry(
            no="EDGE2",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 12),
            end_date=date(2026, 12, 12),
            instruction="周六单条",
        ),
    ]
    r = client.post("/api/publish", json=payload(guidance=g))
    assert r.status_code == 200, r.text

    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-12"},
    )
    assert r.json()["guidance_no"] == "EDGE2"


# ---------------------------------------------------------------------------
# 结构校验与重复场次
# ---------------------------------------------------------------------------
def test_structural_errors(client):
    # 空课表
    r = client.post("/api/publish", json={"schedules": [], "guidance": []})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "empty_schedules"

    # 星期越界
    bad = PublishRequest(
        schedules=[
            ScheduleEntry(
                campus="C",
                course="K",
                start_date=date(2026, 12, 7),
                end_date=date(2026, 12, 13),
                weekdays=[8],
            )
        ],
        guidance=base_guidance(),
    ).model_dump(mode="json")
    r = client.post("/api/publish", json=bad)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_weekday"

    # 结束早于起始
    bad = PublishRequest(
        schedules=[
            ScheduleEntry(
                campus="C",
                course="K",
                start_date=date(2026, 12, 13),
                end_date=date(2026, 12, 7),
                weekdays=[1],
            )
        ],
        guidance=base_guidance(),
    ).model_dump(mode="json")
    r = client.post("/api/publish", json=bad)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_date_range"

    # 指引编号重复
    dup_no = [
        GuidanceEntry(
            no="X",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 13),
            instruction="一",
        ),
        GuidanceEntry(
            no="X",
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 13),
            instruction="二",
        ),
    ]
    r = client.post("/api/publish", json=payload(guidance=dup_no))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "duplicate_guidance_no"


def test_duplicate_session_from_overlapping_schedules(client):
    two_entries = [
        ScheduleEntry(
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 9),
            weekdays=[1, 3],
        ),
        ScheduleEntry(
            campus="朝阳校区",
            course="成人英语",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 7),
            weekdays=[1],
        ),
    ]
    r = client.post("/api/publish", json=payload(schedules=two_entries))
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "duplicate_session"
    assert r.json()["detail"]["problem"]["date"] == "2026-12-07"
    assert client.get("/health").json()["active_version"] == 0


# ---------------------------------------------------------------------------
# 多校区 / 多课程隔离 + 版本替换
# ---------------------------------------------------------------------------
def test_multi_campus_course_isolation_and_republish(client):
    schedules = base_schedules() + [
        ScheduleEntry(
            campus="海淀校区",
            course="书法",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 13),
            weekdays=[2],  # 周二 12/08
        )
    ]
    guidance = base_guidance() + [
        GuidanceEntry(
            no="H1",
            campus="海淀校区",
            course="书法",
            start_date=date(2026, 12, 8),
            end_date=date(2026, 12, 8),
            instruction="书法课改到艺术中心 2 层。",
        )
    ]
    r = client.post(
        "/api/publish",
        json=PublishRequest(schedules=schedules, guidance=guidance).model_dump(
            mode="json"
        ),
    )
    assert r.status_code == 200
    assert r.json()["total_sessions"] == 3

    # 跨校区课程互不串单
    r = client.get(
        "/api/guidance",
        params={"campus": "海淀校区", "course": "书法", "date": "2026-12-08"},
    )
    assert r.status_code == 200 and r.json()["guidance_no"] == "H1"

    r = client.get(
        "/api/guidance",
        params={"campus": "海淀校区", "course": "书法", "date": "2026-12-07"},
    )
    assert r.status_code == 404

    # 再发布一套全新的（只留海淀），旧的朝阳数据应被整体替换掉
    new_req = PublishRequest(
        schedules=[schedules[1]], guidance=[guidance[1]]
    ).model_dump(mode="json")
    r = client.post("/api/publish", json=new_req)
    assert r.status_code == 200
    assert client.get("/health").json()["active_version"] == 2

    r = client.get(
        "/api/guidance",
        params={"campus": "朝阳校区", "course": "成人英语", "date": "2026-12-07"},
    )
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_class"

    r = client.get(
        "/api/guidance",
        params={"campus": "海淀校区", "course": "书法", "date": "2026-12-08"},
    )
    assert r.status_code == 200 and r.json()["guidance_no"] == "H1"


def test_validate_endpoint_does_not_write(client):
    r = client.post("/api/validate", json=payload())
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["total_sessions"] == 2
    # 预演不写库
    assert client.get("/health").json()["active_version"] == 0

    bad = payload(
        guidance=[
            GuidanceEntry(
                campus="朝阳校区",
                course="成人英语",
                start_date=date(2026, 12, 7),
                end_date=date(2026, 12, 7),
                instruction="只覆盖周一",
            )
        ]
    )
    r = client.post("/api/validate", json=bad)
    body = r.json()
    assert body["ok"] is False
    assert body["problem"]["conflict"] == "guidance_missed"
    assert client.get("/health").json()["active_version"] == 0


# ---------------------------------------------------------------------------
# 纯领域逻辑：停课日不在上课日上时不影响场次
# ---------------------------------------------------------------------------
def test_suspended_date_off_weekday_ignored():
    s = ScheduleEntry(
        campus="C",
        course="K",
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 13),
        weekdays=[1],
        suspended_dates=[date(2026, 12, 8)],  # 周二，本来就不上课
    )
    g = [
        GuidanceEntry(
            campus="C",
            course="K",
            start_date=date(2026, 12, 7),
            end_date=date(2026, 12, 7),
            instruction="x",
        )
    ]
    ok, total, problem, sessions = check_all([s], g)
    assert ok is True and total == 1 and sessions[0]["date"] == "2026-12-07"
