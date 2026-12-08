# -*- coding: utf-8 -*-
"""对运行中的 uvicorn 做端到端 HTTP 验证（只依赖标准库）。"""
import json
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8000"


def call(method, path, body=None):
    if "?" in path:
        base, query = path.split("?", 1)
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
        path = base + "?" + urllib.parse.urlencode(pairs)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def show(title, status, body):
    print(f"== {title} -> HTTP {status}")
    print(json.dumps(body, ensure_ascii=False, indent=2))
    print()


GOOD = {
    "schedules": [
        {
            "campus": "朝阳校区", "course": "成人英语",
            "start_date": "2026-12-07", "end_date": "2026-12-13",
            "weekdays": [1, 3, 6],
            "suspended_dates": ["2026-12-09"],
        }
    ],
    "guidance": [
        {
            "campus": "朝阳校区", "course": "成人英语",
            "start_date": "2026-12-07", "end_date": "2026-12-13",
            "instruction": "调课后到 3 号教学楼 302，提前 10 分钟签到。",
        }
    ],
}

# 0. 发布前查询
show("发布前查指引（应 404 no_active_data）",
     *call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-07"))

# 1. 成功发布
s, b = call("POST", "/api/publish", GOOD)
show("首次发布（应 200，2 场：12-07、12-12）", s, b)
assert s == 200 and b["total_sessions"] == 2

# 2. 上课日取单 / 停课日与非上课日不给单
show("上课日 12-07 取单",
     *call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-07"))
show("停课日 12-09（应 404 no_class）",
     *call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-09"))
show("非上课日 12-08（应 404 no_class）",
     *call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-08"))

# 3. 未命中：新指引只覆盖 12-07
missed = json.loads(json.dumps(GOOD))
missed["guidance"][0]["start_date"] = "2026-12-07"
missed["guidance"][0]["end_date"] = "2026-12-07"
missed["guidance"][0]["no"] = "Z1"
s, b = call("POST", "/api/publish", missed)
show("未命中核对（应 422 guidance_missed，指出 12-12）", s, b)
assert s == 422 and b["detail"]["code"] == "guidance_missed"
assert b["detail"]["problem"]["date"] == "2026-12-12"

# 4. 原版保留
s, b = call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-12")
show("核对失败后原版仍可查 12-12（编号 G1）", s, b)
assert s == 200 and b["guidance_no"] == "G1"

# 5. 命中多条
amb = json.loads(json.dumps(GOOD))
amb["guidance"] = [
    {"no": "A1", "campus": "朝阳校区", "course": "成人英语",
     "start_date": "2026-12-07", "end_date": "2026-12-13", "instruction": "A"},
    {"no": "A2", "campus": "朝阳校区", "course": "成人英语",
     "start_date": "2026-12-07", "end_date": "2026-12-12", "instruction": "B"},
]
s, b = call("POST", "/api/publish", amb)
show("命中多条核对（应 422 guidance_ambiguous，列出 A1/A2）", s, b)
assert s == 422 and set(b["detail"]["problem"]["matched_guidance_no"]) == {"A1", "A2"}

# 6. 修正为两场各一条指引（首尾边界），发布成功并整体替换
fixed = json.loads(json.dumps(GOOD))
fixed["guidance"] = [
    {"no": "E1", "campus": "朝阳校区", "course": "成人英语",
     "start_date": "2026-12-07", "end_date": "2026-12-07", "instruction": "周一 302"},
    {"no": "E2", "campus": "朝阳校区", "course": "成人英语",
     "start_date": "2026-12-12", "end_date": "2026-12-12", "instruction": "周六 305"},
]
s, b = call("POST", "/api/publish", fixed)
show("修正后发布（应 200，版本升到 2）", s, b)
assert s == 200
s, b = call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-12")
show("新版本 12-12 命中 E2", s, b)
assert b["guidance_no"] == "E2"

# 7. 预演接口不写库
s, b = call("POST", "/api/validate", GOOD)
show("预演核对（ok=true，不改版本）", s, b)
assert s == 200 and b["ok"] is True
s, b = call("GET", "/health")
show("健康检查（版本仍为 2）", s, b)
assert b["active_version"] == 2

# 8. 并发发布：两笔核对通过的发布同时提交，都应成功、版本各加一，最后一笔生效
OLD_SET = json.loads(json.dumps(GOOD))
OLD_SET["schedules"] = [
    {"campus": "朝阳校区", "course": "成人英语",
     "start_date": "2026-12-07", "end_date": "2026-12-13",
     "weekdays": [1], "suspended_dates": []}
]
OLD_SET["guidance"] = [
    {"no": "OLD1", "campus": "朝阳校区", "course": "成人英语",
     "start_date": "2026-12-07", "end_date": "2026-12-13", "instruction": "周一 302"}
]
NEW_SET = json.loads(json.dumps(GOOD))
NEW_SET["schedules"] = [
    {"campus": "朝阳校区", "course": "成人英语",
     "start_date": "2026-12-07", "end_date": "2026-12-13",
     "weekdays": [6], "suspended_dates": []}
]
NEW_SET["guidance"] = [
    {"no": "NEW2", "campus": "朝阳校区", "course": "成人英语",
     "start_date": "2026-12-07", "end_date": "2026-12-13", "instruction": "周六补课 305"}
]


def publish_concurrently(*bodies):
    """用线程同时发起多笔发布，返回各自 (status, body)。"""
    import threading

    results = [None] * len(bodies)
    barrier = threading.Barrier(len(bodies))

    def worker(i, body):
        barrier.wait(timeout=10)
        results[i] = call("POST", "/api/publish", body)

    threads = [threading.Thread(target=worker, args=(i, b))
               for i, b in enumerate(bodies)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return results


# 先把库清成一套只有周一的旧课表
s, b = call("POST", "/api/publish", OLD_SET)
assert s == 200, b
base = b["applied_version"]

results = publish_concurrently(OLD_SET, NEW_SET)
for i, (st, body) in enumerate(results):
    show(f"并发发布 #{i}（应 200，版本各加一）", st, body)
assert all(st == 200 for st, _ in results), results
got = sorted(body["applied_version"] for _, body in results)
assert got == [base + 1, base + 2], got

winner_idx = max(range(len(results)),
                 key=lambda i: results[i][1]["applied_version"])
s, b = call("GET", "/health")
show(f"健康检查（应等于最后提交 #{winner_idx} 的版本）", s, b)
assert b["active_version"] == results[winner_idx][1]["applied_version"]

# 最后提交的一套生效：新课表下周一没课、拿不到周一单；旧课表下周一是 OLD1
s, b = call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-07")
if winner_idx == 1:
    show("最后一套是新课表：周一应 404 no_class", s, b)
    assert s == 404 and b["detail"]["code"] == "no_class"
    s, b = call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-12")
    show("最后一套是新课表：周六取 NEW2", s, b)
    assert b["guidance_no"] == "NEW2"
else:
    show("最后一套是旧课表：周一取 OLD1", s, b)
    assert b["guidance_no"] == "OLD1"
    s, b = call("GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-12")
    show("最后一套是旧课表：周六应 404 no_class", s, b)
    assert s == 404 and b["detail"]["code"] == "no_class"

# 9. 调课与查单交错：并发查周一，同时在新旧课表之间反复发布，
#    结果只能是旧指引（周一 302）或 404，绝不能拿到周六指引
import threading
import time

stop = threading.Event()
bad = []


def query_loop():
    while not stop.is_set():
        st, body = call(
            "GET", "/api/guidance?campus=朝阳校区&course=成人英语&date=2026-12-07")
        if st == 200:
            if "周六" in body["instruction"] or "305" in body["instruction"]:
                bad.append(body)
        elif st != 404 or body["detail"]["code"] != "no_class":
            bad.append(body)


threads = [threading.Thread(target=query_loop) for _ in range(3)]
for t in threads:
    t.start()
try:
    for i in range(20):
        assert call("POST", "/api/publish", NEW_SET if i % 2 else OLD_SET)[0] == 200
        time.sleep(0.02)
finally:
    stop.set()
    for t in threads:
        t.join(timeout=10)
show("调课发布交错查询周一（不得出现周六指引）", 200, {"bad_results": bad})
assert bad == []

s, b = call("GET", "/health")
show("健康检查（最终版本）", s, b)
assert b["active_version"] == base + 22

print("ALL E2E CHECKS PASSED")
