"""M3 管理台 API Pydantic V2 强响应契约（杜绝“接口正常但前端缺字段报错”）。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SpaceLockConfigOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    space: Literal["regular", "midnight", "av"]
    has_grant: bool
    has_space_password: bool
    login_alias: str | None = None
    custom_path_slug: str | None = None
    hide_default_slug: bool = False
    space_permission_version: int = Field(ge=1)


class AvKpiOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ledger_total: int = Field(ge=0)
    playable_total: int = Field(ge=0)
    ledger_only_total: int = Field(ge=0)


class RoutingAuditOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    log_id: str
    space: Literal["regular", "midnight", "av"]
    work_id: str
    requested_line: str
    actual_line: str
    is_fallback: bool
    fallback_reason: str
    result: Literal["ok", "failed"]
    played_at: datetime


class ShadowDiffReportOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: bool
    cross_space_leaks: int = Field(ge=0)
    manual_lock_lost: int = Field(ge=0)
    resume_duplicate_series_v3: int = Field(ge=0)
    av_false_playable_count: int = Field(ge=0)
    regular_delta: int
    midnight_delta: int
    favorite_diff_count: int = Field(ge=0)
    played_diff_count: int = Field(ge=0)
    issues: list[str]
