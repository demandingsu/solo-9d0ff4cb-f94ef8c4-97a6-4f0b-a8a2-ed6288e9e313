# -*- coding: utf-8 -*-
"""请求 / 响应数据模型。"""
from __future__ import annotations

from datetime import date
from typing import List, Optional

from pydantic import BaseModel, Field

# 周一=1 ... 周日=7，与 date.isoweekday() 保持一致
WEEKDAY_MIN = 1
WEEKDAY_MAX = 7


class ScheduleEntry(BaseModel):
    """课表条目：某校区某课程在一个日期段内的每周上课日与停课日。"""

    campus: str = Field(..., min_length=1, description="校区")
    course: str = Field(..., min_length=1, description="课程")
    start_date: date = Field(..., description="起始日期（含）")
    end_date: date = Field(..., description="结束日期（含）")
    weekdays: List[int] = Field(
        ..., min_length=1, description="每周上课日，1=周一 ... 7=周日"
    )
    suspended_dates: List[date] = Field(
        default_factory=list, description="停课日（落在上课日上也不开课）"
    )


class GuidanceEntry(BaseModel):
    """到课指引条目：适用校区、课程、日期段（含首尾）和说明。"""

    no: Optional[str] = Field(
        default=None, description="指引编号；为空时按提交顺序自动生成 G1、G2 ..."
    )
    campus: str = Field(..., min_length=1, description="适用校区")
    course: str = Field(..., min_length=1, description="适用课程")
    start_date: date = Field(..., description="适用起始日期（含）")
    end_date: date = Field(..., description="适用结束日期（含）")
    instruction: str = Field(..., min_length=1, description="到课说明")


class PublishRequest(BaseModel):
    """前台提交的一整套新课表与指引表。"""

    schedules: List[ScheduleEntry] = Field(default_factory=list)
    guidance: List[GuidanceEntry] = Field(default_factory=list)


class GuidanceView(BaseModel):
    """生效指引的查询结果。"""

    campus: str
    course: str
    date: date
    guidance_no: str
    instruction: str


class Problem(BaseModel):
    """校验失败时指出的一场有问题的课。"""

    campus: str
    course: str
    date: date
    conflict: str = Field(
        ..., description="冲突类型：guidance_missed 未命中 / guidance_ambiguous 命中多条"
    )
    matched_guidance_no: List[str] = Field(
        default_factory=list, description="命中的指引编号；未命中时为空列表"
    )
    message: str


class ValidationResult(BaseModel):
    """整表核对结果。"""

    ok: bool
    total_sessions: int
    problem: Optional[Problem] = None
    sessions: List[dict] = Field(
        default_factory=list, description="核对展开的全部实际开课场次"
    )


class PublishResponse(BaseModel):
    """发布 / 预演的响应。"""

    status: str = Field(..., description="published（已生效）或 preview（仅预演）")
    ok: bool
    total_sessions: int
    applied: bool = Field(..., description="是否已写入生效库（校验未通过时为 false）")
    applied_version: Optional[int] = Field(
        default=None, description="本次提交后的生效版本号；未写库时为 null"
    )
    problem: Optional[Problem] = None
    sessions: List[dict] = Field(default_factory=list)
