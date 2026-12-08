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

print("ALL E2E CHECKS PASSED")
