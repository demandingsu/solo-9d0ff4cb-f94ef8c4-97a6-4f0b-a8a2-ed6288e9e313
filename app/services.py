# -*- coding: utf-8 -*-
"""核心领域逻辑：展开实际开课场次、匹配指引、整表核对。"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

from .models import (
    GuidanceEntry,
    Problem,
    ScheduleEntry,
    WEEKDAY_MAX,
    WEEKDAY_MIN,
)


class ValidationError422(Exception):
    """请求本身结构 / 取值不合法（422 语义，由路由层转 HTTPException）。"""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


# ---------------------------------------------------------------------------
# 基础校验
# ---------------------------------------------------------------------------
def validate_shapes(
    schedules: List[ScheduleEntry], guidance: List[GuidanceEntry]
) -> List[GuidanceEntry]:
    """做结构性校验，并给缺省编号的指引补上 G1、G2 ... 编号。"""
    for s in schedules:
        if s.end_date < s.start_date:
            raise ValidationError422(
                "invalid_date_range",
                f"课表条目（{s.campus}/{s.course}）结束日期早于起始日期",
            )
        bad = [w for w in s.weekdays if not (WEEKDAY_MIN <= w <= WEEKDAY_MAX)]
        if bad:
            raise ValidationError422(
                "invalid_weekday",
                f"课表条目（{s.campus}/{s.course}）每周上课日须为 1-7，收到 {bad}",
            )
        if len(set(s.weekdays)) != len(s.weekdays):
            raise ValidationError422(
                "duplicate_weekday",
                f"课表条目（{s.campus}/{s.course}）每周上课日存在重复：{s.weekdays}",
            )

    if not schedules:
        raise ValidationError422("empty_schedules", "课表不能为空")
    if not guidance:
        raise ValidationError422("empty_guidance", "指引表不能为空")

    numbered: List[GuidanceEntry] = []
    seen_no: Dict[str, int] = {}
    auto = 0
    for g in guidance:
        if g.end_date < g.start_date:
            raise ValidationError422(
                "invalid_date_range",
                f"指引条目（{g.campus}/{g.course}）结束日期早于起始日期",
            )
        no = g.no
        if no is None or not str(no).strip():
            auto += 1
            no = f"G{auto}"
        if no in seen_no:
            raise ValidationError422(
                "duplicate_guidance_no", f"指引编号重复：{no}"
            )
        seen_no[no] = 1
        numbered.append(
            GuidanceEntry(
                no=no,
                campus=g.campus,
                course=g.course,
                start_date=g.start_date,
                end_date=g.end_date,
                instruction=g.instruction,
            )
        )
    return numbered


# ---------------------------------------------------------------------------
# 展开实际开课场次
# ---------------------------------------------------------------------------
def expand_sessions(
    schedules: List[ScheduleEntry],
) -> Tuple[List[dict], Optional[Problem]]:
    """把课表展开为去重后的实际开课场次（按校区/课程/日期升序）。

    同一天被多条课表条目覆盖属于课表自相矛盾，返回 duplicate_session 问题，
    调用方按“核对不通过、不生效”处理。
    """
    # key=(campus, course, iso_date) -> 场次
    sessions: Dict[Tuple[str, str, str], dict] = {}
    duplicate: Optional[Tuple[str, str, date]] = None

    for s in schedules:
        weekdays = set(s.weekdays)
        suspended = set(s.suspended_dates)
        cur = s.start_date
        while cur <= s.end_date:
            if cur.isoweekday() in weekdays and cur not in suspended:
                key = (s.campus, s.course, cur.isoformat())
                if key in sessions and duplicate is None:
                    duplicate = (s.campus, s.course, cur)
                sessions[key] = {
                    "campus": s.campus,
                    "course": s.course,
                    "date": cur.isoformat(),
                }
            cur += timedelta(days=1)

    ordered = sorted(
        sessions.values(), key=lambda x: (x["campus"], x["course"], x["date"])
    )

    problem: Optional[Problem] = None
    if duplicate is not None:
        campus, course, d = duplicate
        problem = Problem(
            campus=campus,
            course=course,
            date=d,
            conflict="duplicate_session",
            matched_guidance_no=[],
            message=(
                f"{campus} 校区 {course} 在 {d.isoformat()} "
                f"被多条课表条目同时安排开课，课表自相矛盾"
            ),
        )
    return ordered, problem


# ---------------------------------------------------------------------------
# 指引匹配
# ---------------------------------------------------------------------------
def _guidance_index(
    guidance: List[GuidanceEntry],
) -> Dict[Tuple[str, str], List[GuidanceEntry]]:
    idx: Dict[Tuple[str, str], List[GuidanceEntry]] = defaultdict(list)
    for g in guidance:
        idx[(g.campus, g.course)].append(g)
    # 同组内按起始日期、编号排序，保证命中顺序稳定可复现
    for key in idx:
        idx[key].sort(key=lambda g: (g.start_date, g.no or ""))
    return idx


def match_guidance(
    campus: str, course: str, day: date, guidance: List[GuidanceEntry]
) -> List[GuidanceEntry]:
    """返回一场课命中的全部指引（同校区、同课程、日期段含首尾）。"""
    hits = []
    for g in _guidance_index(guidance).get((campus, course), []):
        if g.start_date <= day <= g.end_date:
            hits.append(g)
    return hits


def check_all(
    schedules: List[ScheduleEntry], guidance: List[GuidanceEntry]
) -> Tuple[bool, int, Optional[Problem], List[dict]]:
    """整表核对：每场实际开课必须恰好命中一条指引。

    返回 (ok, 场次总数, 首场问题, 场次列表)。发现的第一场问题即返回，
    未命中报 guidance_missed，命中多条报 guidance_ambiguous。
    """
    numbered = validate_shapes(schedules, guidance)
    return check_all_numbered(schedules, numbered)


def check_all_numbered(
    schedules: List[ScheduleEntry], numbered: List[GuidanceEntry]
) -> Tuple[bool, int, Optional[Problem], List[dict]]:
    """同 check_all，但使用已完成结构校验与编号补全的指引列表。"""
    sessions, dup_problem = expand_sessions(schedules)
    if dup_problem is not None:
        return False, len(sessions), dup_problem, sessions

    for sess in sessions:
        day = date.fromisoformat(sess["date"])
        hits = match_guidance(sess["campus"], sess["course"], day, numbered)
        if len(hits) == 0:
            problem = Problem(
                campus=sess["campus"],
                course=sess["course"],
                date=day,
                conflict="guidance_missed",
                matched_guidance_no=[],
                message=(
                    f"{sess['campus']} 校区 {sess['course']} "
                    f"{sess['date']} 的课没有命中任何指引"
                ),
            )
            return False, len(sessions), problem, sessions
        if len(hits) > 1:
            nos = [g.no for g in hits]
            problem = Problem(
                campus=sess["campus"],
                course=sess["course"],
                date=day,
                conflict="guidance_ambiguous",
                matched_guidance_no=nos,
                message=(
                    f"{sess['campus']} 校区 {sess['course']} "
                    f"{sess['date']} 的课同时命中 {len(nos)} 条指引：{', '.join(nos)}"
                ),
            )
            return False, len(sessions), problem, sessions

    return True, len(sessions), None, sessions
