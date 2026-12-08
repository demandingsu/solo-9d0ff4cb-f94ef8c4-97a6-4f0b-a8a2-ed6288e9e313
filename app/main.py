# -*- coding: utf-8 -*-
"""夜校调课到课指引服务 —— FastAPI 入口。"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import date
from typing import Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from . import database
from .models import (
    GuidanceView,
    PublishRequest,
    PublishResponse,
    ValidationResult,
)
from .services import (
    ValidationError422,
    check_all_numbered,
    validate_shapes,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    yield


app = FastAPI(
    title="夜校调课到课指引服务",
    description=(
        "夜校换教室或改上课日时，前台按新课表给学员发到课指引。\n\n"
        "- `POST /api/publish`：提交一整套新课表 + 指引表，核对通过才一起生效；"
        "不通过则指出一场有问题的课及命中的指引编号，生效库保持原版。\n"
        "- `POST /api/validate`：只预演核对，不写库。\n"
        "- `GET /api/guidance`：前台按校区、课程、日期取指引；没开课的日期不给单。\n\n"
        "日期段均含首尾；每周上课日用 1=周一 … 7=周日表示。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def _error(status_code: int, code: str, message: str, extra: Optional[dict] = None):
    detail = {"code": code, "message": message}
    if extra:
        detail.update(extra)
    raise HTTPException(status_code=status_code, detail=detail)


@app.post(
    "/api/validate",
    response_model=ValidationResult,
    summary="预演核对（不写库）",
)
def validate_payload(payload: PublishRequest) -> ValidationResult:
    try:
        numbered = validate_shapes(payload.schedules, payload.guidance)
    except ValidationError422 as exc:
        _error(422, exc.code, exc.message)
    ok, total, problem, sessions = check_all_numbered(
        payload.schedules, numbered
    )
    return ValidationResult(
        ok=ok, total_sessions=total, problem=problem, sessions=sessions
    )


@app.post(
    "/api/publish",
    response_model=PublishResponse,
    summary="核对并生效（校验不过保持原版）",
    responses={
        422: {
            "description": "核对未通过：返回一场有问题的课及命中的指引编号，库内原版不变",
        }
    },
)
def publish(payload: PublishRequest):
    # 1. 结构 / 取值校验（编号补全、日期段、星期值、空表等）
    try:
        numbered = validate_shapes(payload.schedules, payload.guidance)
    except ValidationError422 as exc:
        _error(422, exc.code, exc.message)

    # 2. 整表核对：每场实际开课必须恰好命中一条指引
    ok, total, problem, sessions = check_all_numbered(
        payload.schedules, numbered
    )
    if not ok:
        # 课表和指引都沿用原版：此处不触碰数据库
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "code": problem.conflict,
                    "message": problem.message,
                    "problem": problem.model_dump(mode="json"),
                }
            },
        )

    # 3. 核对通过，事务化整组替换生效数据；返回本次提交后的生效版本号
    try:
        applied_version = database.replace_active_set(payload.schedules, numbered)
    except sqlite3.Error as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "storage_unavailable",
                "message": f"生效库写入失败，本次发布未生效：{exc}",
            },
        )
    return PublishResponse(
        status="published",
        ok=True,
        total_sessions=total,
        applied=True,
        applied_version=applied_version,
        problem=None,
        sessions=sessions,
    )


@app.get(
    "/api/guidance",
    response_model=GuidanceView,
    summary="前台按校区/课程/日期取指引（没开课不给单）",
    responses={
        404: {"description": "尚无生效数据，或该日期未实际开课"},
    },
)
def get_guidance(
    campus: str = Query(..., min_length=1, description="校区"),
    course: str = Query(..., min_length=1, description="课程"),
    date: date = Query(..., alias="date", description="查询日期，含首尾语义"),
) -> GuidanceView:
    status, view = database.lookup_guidance(campus, course, date)
    if status == database.LOOKUP_NO_ACTIVE_DATA:
        _error(
            404,
            "no_active_data",
            "尚无生效的课表与指引，请先通过 /api/publish 发布",
        )
    if view is None:
        _error(
            404,
            "no_class",
            f"{campus} 校区 {course} 在 {date.isoformat()} 没有实际开课，不给指引单",
        )
    return view


@app.get("/health", summary="健康检查")
def health():
    return {"status": "ok", "active_version": database.get_active_version()}
