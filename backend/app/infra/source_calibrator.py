"""V3.1 内容源角色校准器（覆盖 10 源校准、MoviePilot 集成源分离与外服 Pornemby 一期强关）。

满足 Muse/Hana P1 #2 与 ChatGPT P0-1 / P0-2 / P1-8：
1. kind == "mp" -> role="integration", scan_enabled=False, playback_enabled=False（保留历史订阅零丢失）；
2. 外部 Porn 供源（Porn服/🔞Porn/Pornemby 等）-> role="provider_stream", default_sync_domain="av",
   enabled=False, scan_enabled=False, playback_enabled=False，并写禁启标记防重启/同步/恢复复活；
3. 其余 emby_provider -> role="provider_stream", default_sync_domain="film", scan_enabled=False, playback_enabled=True；
4. 自有 emby 基本盘 -> role="owned_media", scan_enabled=True, playback_enabled=True；
5. 支持 dry_run 预览前后对比表与幂等执行。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session as OrmSession

from app.domain.types import SourceRole, SyncDomain
from app.models.schema import Source

_PORN_NAME_RE = re.compile(r"(?:porn|🔞|jav|成人供源|外服av)", re.IGNORECASE)
_PORN_URL_RE = re.compile(r"(?:://p\.pornemby\.|/porn\b)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SourceCalibrationItem:
    source_id: str
    name: str
    kind: str
    before: dict[str, Any]
    after: dict[str, Any]
    changed: bool
    reason: str


def is_external_porn_provider(source: Source) -> bool:
    """识别外部 Porn 供源（精准排除 g.pornemby.org 等常规影视服，也不含自有飞牛 AV 基本盘）。"""
    kind = str(source.kind or "").strip().lower()
    if kind != "emby_provider":
        return False
    name = str(source.name or "")
    url = str(source.base_url or "")
    # 若域名明确为常规影视子域（如 g.pornemby.org）且名称不含 porn/🔞，视为常规影视供源
    if "g.pornemby." in url.lower() and not _PORN_NAME_RE.search(name):
        return False
    if _PORN_NAME_RE.search(name) or _PORN_URL_RE.search(url):
        return True
    cfg = source.config_json if isinstance(source.config_json, dict) else {}
    return bool(cfg.get("is_porn_provider") or cfg.get("v31_disabled_reason") == "pornemby_phase1_default_off")


def compute_source_target_state(source: Source, *, is_first_film_base: bool = False) -> tuple[dict[str, Any], str]:
    """根据 V3.1 规则计算单条 Source 的目标角色与能力开关。"""
    kind = str(source.kind or "").strip().lower()
    cfg = source.config_json if isinstance(source.config_json, dict) else {}
    cur_domain = str(source.default_sync_domain or "film").strip().lower()

    # 0. 用户手工锁定的角色与归属域（V3.4.6：人工改过之后，校准绝不按名字强行改回去）
    if cfg.get("manual_role_locked"):
        return (
            {
                "role": str(source.role or SourceRole.PROVIDER_STREAM.value),
                "default_sync_domain": cur_domain if cur_domain in ("film", "av", "ignore") else SyncDomain.FILM.value,
                "enabled": bool(source.enabled),
                "scan_enabled": bool(source.scan_enabled),
                "playback_enabled": bool(source.playback_enabled),
                "is_default_base": bool(source.is_default_base),
            },
            "manual_role_locked_preserved",
        )

    # 1. MoviePilot 等外部业务集成源（P1-8：绝不是媒体来源，禁止扫描与播放选线）
    if kind in ("mp", "moviepilot", "avdb", "trakt", "douban", "imdb"):
        return (
            {
                "role": SourceRole.INTEGRATION.value,
                "default_sync_domain": SyncDomain.FILM.value if cur_domain not in ("film", "av", "ignore") else cur_domain,
                "enabled": bool(source.enabled),
                "scan_enabled": False,
                "playback_enabled": False,
                "is_default_base": False,
            },
            "external_integration_non_media",
        )

    # 2. 115 / 本地清单记账索引源（只记账不可播）
    if kind in ("ledger_115", "ledger_index", "local_index") or str(source.role or "") == SourceRole.LEDGER_INDEX.value:
        return (
            {
                "role": SourceRole.LEDGER_INDEX.value,
                "default_sync_domain": SyncDomain.AV.value if cur_domain == "av" else SyncDomain.FILM.value,
                "enabled": bool(source.enabled),
                "scan_enabled": True,
                "playback_enabled": False,
                "is_default_base": False,
            },
            "ledger_index_non_playable",
        )

    # 3. 外部 Porn 供源（一期默认强关，防误扫/防选线/防重启恢复复活）
    if is_external_porn_provider(source):
        # 仅当用户后续在 config_json 显式写入 pornemby_phase2_explicit_enable=True 时才允许解锁
        explicit_phase2 = bool(cfg.get("pornemby_phase2_explicit_enable"))
        return (
            {
                "role": SourceRole.PROVIDER_STREAM.value,
                "default_sync_domain": SyncDomain.AV.value,
                "enabled": bool(source.enabled) if explicit_phase2 else False,
                "scan_enabled": False,
                "playback_enabled": bool(source.enabled) if explicit_phase2 else False,
                "is_default_base": False,
            },
            "pornemby_phase1_default_off" if not explicit_phase2 else "pornemby_phase2_enabled",
        )

    # 4. 常规外部供源池（仅按需挂线播放，不扫全库建账）
    if kind == "emby_provider":
        return (
            {
                "role": SourceRole.PROVIDER_STREAM.value,
                "default_sync_domain": SyncDomain.FILM.value,
                "enabled": bool(source.enabled),
                "scan_enabled": False,
                "playback_enabled": bool(source.enabled),
                "is_default_base": False,
            },
            "provider_stream_on_demand_only",
        )

    # 5. 自有基本盘 Emby（film 或 av）
    dom = SyncDomain.AV.value if cur_domain == "av" else SyncDomain.FILM.value
    return (
        {
            "role": SourceRole.OWNED_MEDIA.value,
            "default_sync_domain": dom,
            "enabled": bool(source.enabled),
            "scan_enabled": bool(source.enabled),
            "playback_enabled": bool(source.enabled),
            "is_default_base": bool(source.is_default_base or (dom == SyncDomain.FILM.value and is_first_film_base)),
        },
        "owned_media_av_base" if dom == SyncDomain.AV.value else "owned_media_film_base",
    )


def _purge_disabled_source_caches(session: OrmSession, source_ids: list[Any]) -> int:
    """清理已禁用外部 Porn 源的历史播放线路状态与有效资源版本，防止旧缓存穿透播放。"""
    if not source_ids:
        return 0
    purged = 0
    try:
        from app.models.schema import ProviderLineStatus, ResourceVersion

        res_line = session.execute(
            delete(ProviderLineStatus).where(ProviderLineStatus.source_id.in_(source_ids))
        )
        purged += int(res_line.rowcount or 0)
        rvs = session.scalars(
            select(ResourceVersion).where(
                ResourceVersion.source_id.in_(source_ids),
                ResourceVersion.availability == "current",
            )
        ).all()
        for rv in rvs:
            rv.availability = "unavailable"
            purged += 1
    except Exception:
        pass
    return purged


def calibrate_sources(session: OrmSession, *, dry_run: bool = True) -> dict[str, Any]:
    """校准全库 Source 角色与能力字段（支持 dry_run 预览与幂等实写）。"""
    rows = list(session.scalars(select(Source).order_by(Source.created_at)).all())
    first_film_id = next(
        (
            r.source_id
            for r in rows
            if str(r.kind or "").strip().lower() == "emby" and str(r.default_sync_domain or "film").strip().lower() != "av"
        ),
        None,
    )

    items: list[SourceCalibrationItem] = []
    disabled_porn_ids: list[Any] = []
    for src in rows:
        before = {
            "role": str(src.role or ""),
            "default_sync_domain": str(src.default_sync_domain or ""),
            "enabled": bool(src.enabled),
            "scan_enabled": bool(getattr(src, "scan_enabled", True)),
            "playback_enabled": bool(getattr(src, "playback_enabled", True)),
            "is_default_base": bool(getattr(src, "is_default_base", False)),
        }
        after, reason = compute_source_target_state(src, is_first_film_base=(src.source_id == first_film_id))
        changed = before != after
        items.append(
            SourceCalibrationItem(
                source_id=str(src.source_id),
                name=str(src.name or ""),
                kind=str(src.kind or ""),
                before=before,
                after=after,
                changed=changed,
                reason=reason,
            )
        )
        if not dry_run:
            src.role = after["role"]
            src.default_sync_domain = after["default_sync_domain"]
            src.enabled = after["enabled"]
            src.scan_enabled = after["scan_enabled"]
            src.playback_enabled = after["playback_enabled"]
            src.is_default_base = after["is_default_base"]
            if reason == "pornemby_phase1_default_off":
                cfg = dict(src.config_json or {}) if isinstance(src.config_json, dict) else {}
                cfg["is_porn_provider"] = True
                cfg["v31_disabled_reason"] = "pornemby_phase1_default_off"
                cfg["v31_disabled_at"] = datetime.now(timezone.utc).isoformat()
                src.config_json = cfg
                disabled_porn_ids.append(src.source_id)

    purged_caches = 0
    if not dry_run:
        purged_caches = _purge_disabled_source_caches(session, disabled_porn_ids)
        session.flush()

    return {
        "dry_run": dry_run,
        "total_sources": len(items),
        "changed_count": sum(1 for x in items if x.changed),
        "disabled_porn_count": sum(1 for x in items if x.reason == "pornemby_phase1_default_off"),
        "purged_stream_caches": purged_caches,
        "items": [asdict(x) for x in items],
    }


def enforce_phase1_porn_disabled(session: OrmSession) -> int:
    """守护函数：在服务启动、同步前与备份恢复后调用，确保一期关闭的外部 Porn 源永不复活。"""
    rows = list(session.scalars(select(Source)).all())
    enforced = 0
    disabled_ids: list[Any] = []
    for src in rows:
        if not is_external_porn_provider(src):
            continue
        cfg = dict(src.config_json or {}) if isinstance(src.config_json, dict) else {}
        if cfg.get("pornemby_phase2_explicit_enable"):
            continue
        if src.enabled or src.scan_enabled or src.playback_enabled or src.role != SourceRole.PROVIDER_STREAM.value:
            src.role = SourceRole.PROVIDER_STREAM.value
            src.default_sync_domain = SyncDomain.AV.value
            src.enabled = False
            src.scan_enabled = False
            src.playback_enabled = False
            src.is_default_base = False
            cfg["is_porn_provider"] = True
            cfg["v31_disabled_reason"] = "pornemby_phase1_default_off"
            src.config_json = cfg
            enforced += 1
            disabled_ids.append(src.source_id)
    if disabled_ids:
        _purge_disabled_source_caches(session, disabled_ids)
        session.flush()
    return enforced
