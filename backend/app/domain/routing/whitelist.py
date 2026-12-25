"""V3.1 播放选线白名单与 30 天无密钥缓存契约（纯领域逻辑，零外部依赖）。

落实规则 5 & ChatGPT P1-5 / P1-9：
1. 任何选线与故障回退必须严格受限于：当前已授权空间 + enabled=True + playback_enabled=True
   + 合法媒体角色（owned_media / provider_stream）；
   严禁回退至跨空间源、禁用 Porn 源、ledger_index（115 仅记账）或 integration（MoviePilot）。
2. 手动选线默认采用「软强制优先」：所选源不可用时允许在白名单内回退，但必须标记 fallback=True
   并写入路由审计日志、显式提示实际命中源名，绝不静默伪装；支持 hard_force=True 直接报错。
3. 30 天流元数据缓存采用严格字段白名单，严禁缓存任何明文 api_key / token / 签名 query。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from app.domain.types import SourceRole, Space

ALLOWED_PLAYBACK_ROLES: frozenset[SourceRole] = frozenset(
    {SourceRole.OWNED_MEDIA, SourceRole.PROVIDER_STREAM}
)

# 30 天无密钥流元数据缓存严格白名单（绝不含 api_key / token / url_sig / direct_url）
KEYLESS_CACHE_FIELD_WHITELIST: frozenset[str] = frozenset(
    {
        "container",
        "codec",
        "video_codec",
        "width",
        "height",
        "bitrate",
        "runtime_ticks",
        "audio_tracks",
        "subtitle_tracks",
        "source_id",
        "item_id",
        "media_source_id",
        "quality_label",
    }
)

_FORBIDDEN_SECRET_KEYS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "token",
    "x-emby-token",
    "authorization",
    "password",
    "secret",
    "sig",
    "signature",
    "cookie",
)


@dataclass(frozen=True, slots=True)
class SourceCandidate:
    source_id: str
    source_name: str
    role: SourceRole
    space: Space
    enabled: bool = True
    playback_enabled: bool = True
    is_healthy: bool = True
    latency_ms: int = 9999
    is_preferred: bool = False


@dataclass(frozen=True, slots=True)
class PlaybackRouteDecision:
    allowed: bool
    selected: SourceCandidate | None
    requested_source_id: str
    fallback_triggered: bool
    fallback_reason: str
    rejected_reason: str = ""
    candidates_considered: int = 0


def _is_eligible_for_space(c: SourceCandidate, authorized_space: Space) -> tuple[bool, str]:
    if c.space != authorized_space:
        return False, "cross_space_denied"
    if not c.enabled:
        return False, "source_disabled"
    if not c.playback_enabled:
        return False, "playback_disabled"
    if c.role not in ALLOWED_PLAYBACK_ROLES:
        return False, f"disallowed_role:{c.role.value}"
    return True, ""


def select_playback_route(
    candidates: Sequence[SourceCandidate],
    *,
    authorized_space: Space,
    requested_source_id: str = "",
    hard_force_manual: bool = False,
) -> PlaybackRouteDecision:
    """在当前授权空间的合法媒体源白名单内执行选线与受控回退。"""
    req_id = str(requested_source_id or "").strip()

    # 1. 若用户显式指定了源，先校验其是否合法（防跨空间/禁用源/MP/115 强行提交）
    req_candidate = next((c for c in candidates if c.source_id == req_id), None) if req_id else None
    if req_id:
        if req_candidate is None:
            return PlaybackRouteDecision(
                allowed=False,
                selected=None,
                requested_source_id=req_id,
                fallback_triggered=False,
                fallback_reason="",
                rejected_reason="requested_source_not_found",
                candidates_considered=0,
            )
        ok, reason = _is_eligible_for_space(req_candidate, authorized_space)
        if not ok:
            # 非法目标源（跨空间/禁用 Porn/115/MP）绝不自动回退掩盖越权或误配
            return PlaybackRouteDecision(
                allowed=False,
                selected=None,
                requested_source_id=req_id,
                fallback_triggered=False,
                fallback_reason="",
                rejected_reason=reason,
                candidates_considered=0,
            )
        if req_candidate.is_healthy:
            return PlaybackRouteDecision(
                allowed=True,
                selected=req_candidate,
                requested_source_id=req_id,
                fallback_triggered=False,
                fallback_reason="",
                candidates_considered=1,
            )
        if hard_force_manual:
            return PlaybackRouteDecision(
                allowed=False,
                selected=None,
                requested_source_id=req_id,
                fallback_triggered=False,
                fallback_reason="",
                rejected_reason="manual_source_unhealthy_hard_force",
                candidates_considered=1,
            )

    # 2. 白名单过滤：仅限当前授权空间 + 已启用 + 可播 + 合法媒体角色 + 健康
    eligible: list[SourceCandidate] = []
    for c in candidates:
        ok, _ = _is_eligible_for_space(c, authorized_space)
        if ok and c.is_healthy:
            eligible.append(c)

    if not eligible:
        return PlaybackRouteDecision(
            allowed=False,
            selected=None,
            requested_source_id=req_id,
            fallback_triggered=False,
            fallback_reason="",
            rejected_reason="no_eligible_healthy_source_in_space",
            candidates_considered=0,
        )

    # 3. 排序：作品首选源 > 基本盘 (owned_media) > 供源池 (provider_stream) > 低延迟
    def _rank(c: SourceCandidate):
        return (
            1 if c.is_preferred else 0,
            1 if c.role == SourceRole.OWNED_MEDIA else 0,
            -int(c.latency_ms if c.latency_ms is not None else 9999),
        )

    eligible.sort(key=_rank, reverse=True)
    chosen = eligible[0]
    fallback = bool(req_id and chosen.source_id != req_id)
    return PlaybackRouteDecision(
        allowed=True,
        selected=chosen,
        requested_source_id=req_id,
        fallback_triggered=fallback,
        fallback_reason="manual_source_unhealthy_fallback" if fallback else "",
        candidates_considered=len(eligible),
    )


def build_keyless_cache_key(
    *,
    space: Space,
    work_id: str,
    episode_id: str,
    source_id: str,
    media_source_id: str,
) -> str:
    raw = f"{space.value}:{work_id}:{episode_id}:{source_id}:{media_source_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sanitize_keyless_cache_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """按白名单过滤 30 天流元数据缓存，剔除任何疑似凭据/签名字段。"""
    clean: dict[str, Any] = {}
    for k, v in payload.items():
        kl = str(k).lower()
        if any(bad in kl for bad in _FORBIDDEN_SECRET_KEYS):
            continue
        if k not in KEYLESS_CACHE_FIELD_WHITELIST:
            continue
        clean[k] = v
    return clean
