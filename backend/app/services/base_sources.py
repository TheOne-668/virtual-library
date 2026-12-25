"""初始源叠加基本盘（v2.3.106，老板定；v2.4.34 初始源打通）。

真正基本盘 = 初始源（冻结快照，可隐藏/删除）∪ 基本盘源
（Trakt Collection 或一台已设置 Emby 服，持续同步）。
成员资格管「算不算基本盘」，resource_versions 继续管播放线路，两者分开。
个人数据绑内部 work_id，源叠加/隐藏/删除都不动个人数据。
可见性：作品若只属于隐藏/已删源且不属于任何可见源，则全站隐藏
（Web/播放器/搜索/计数/播放）；无成员资格的新作品默认可见，不误伤新入库。

v2.4.34 打通三件事：
1. 分发新装空库首启自动导入内置初始源快照（只作品元信息），没配基本盘
   也能看到影视资源；存量库首次启用仍以当前库为初始源，不覆盖。
2. 向导/设置页填的基本盘 Emby 自动登记为基本盘源并补成员资格；
   存量实例（基本盘未设置但已有向导 Emby 源/同步线路）启动与总览时自动补登记。
   用户在基本盘构成里明确选「不设置」的（explicit_none 标记）不强行加回。
3. 基本盘 Emby 显示真实 Emby 服名称（探测 System/Info 存档），未配置显示「未配置」。
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..core import config
from .classifier import identity_fingerprint
from ..models.schema import (
    AppState,
    BaseSource,
    Favorite,
    IntakeRecord,
    ResourceVersion,
    Source,
    Tombstone,
    WatchEvent,
    Work,
    WorkSourceMembership,
)

from .base_filter import hidden_work_ids_subquery, set_has_hidden_source

INITIAL_KEY = "initial-snapshot"
BASE_KEY = "base-source"
_GENERIC_EMBY_NAMES = {"", "基本盘 Emby", "基本盘源（未设置）", "未配置"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _get(session: Session, key: str) -> BaseSource | None:
    return session.scalar(select(BaseSource).where(BaseSource.source_key == key))


def probe_emby_status(host: str, api_key: str) -> tuple[str, str]:
    """探测真实 Emby 服名称；返回 (名称, 错误说明)，成功错误为空。"""
    host = str(host or "").strip().rstrip("/")
    api_key = str(api_key or "").strip()
    if not host or not api_key:
        return "", "基本盘 Emby 地址或 API Key 未填写"
    try:
        import httpx

        with httpx.Client(timeout=6, follow_redirects=True, trust_env=False) as c:
            r = c.get(f"{host}/System/Info", headers={"X-Emby-Token": api_key})
            if r.status_code != 200:
                # Key 无效也先拿到真实服名（免认证公开接口），名称自动变、错误照报
                pub_name = ""
                try:
                    pub = c.get(f"{host}/System/Info/Public")
                    if pub.status_code == 200:
                        pub_name = str((pub.json() or {}).get("ServerName") or "").strip()
                except Exception:
                    pass
                return pub_name, f"Emby 返回 HTTP {r.status_code}，API Key 无效或不属于这台 Emby，请填该服自己的 Key"
            name = str((r.json() or {}).get("ServerName") or "").strip()
            return name, ("" if name else "Emby 未返回服名称")
    except Exception as exc:
        return "", f"连不上基本盘 Emby（{host}）：{type(exc).__name__}"


def probe_emby_server_name(host: str, api_key: str) -> str:
    """探测真实 Emby 服名称（System/Info）；连不上返回空，不阻断保存。"""
    return probe_emby_status(host, api_key)[0]


def _emby_candidate(session: Session) -> tuple[Source | None, bool, str]:
    """向导/设置里配的基本盘 Emby：返回 (源行, 是否已配置, 地址)。

    已配置口径：地址+API Key 都填了，或该源已有同步线路（向导同步真跑过）。
    分发新装 init_db 预建的空源行（无 Key、无线路）不算已配置，不误登记。
    """
    host = str(config.EMBY_NEW_HOST or "").strip().rstrip("/")
    key = str(config.EMBY_NEW_APIKEY or "").strip()
    sources = session.scalars(
        select(Source).where(Source.kind == "emby", Source.enabled.is_(True))
        .order_by(Source.created_at)
    ).all()
    candidate = None
    for s in sources:
        if s.name == config.SOURCE_NAME:
            candidate = s
            break
    if candidate is None and host:
        for s in sources:
            if str(s.base_url or "").rstrip("/") == host:
                candidate = s
                break
    if candidate is None and sources:
        candidate = sources[0]
    has_lines = False
    if candidate is not None:
        has_lines = session.scalar(
            select(func.count(ResourceVersion.resource_id))
            .where(ResourceVersion.source_id == candidate.source_id)
        ) or 0
    configured = bool(host and key) or bool(has_lines)
    return candidate, configured, host


def _source_server_name(source: Source | None) -> str:
    if source is None:
        return ""
    cfg = source.config_json or {}
    name = str(cfg.get("server_name") or cfg.get("remote_server_name") or "").strip()
    if name and name not in _GENERIC_EMBY_NAMES:
        return name
    if source.name and source.name not in _GENERIC_EMBY_NAMES:
        return source.name
    return ""


def source_custom_name(source: Source | None) -> str:
    """用户给这台 Emby 服起的自定义名（v2.4.40 统一入口，留空为未自定义）。"""
    if source is None:
        return ""
    cfg = source.config_json if isinstance(source.config_json, dict) else {}
    return str(cfg.get("display_name") or "").strip()[:80]


def display_source_name(source: Source | None) -> str:
    """Emby 服显示名（v2.4.39 线路名自定义、v2.4.40 服名自定义统一口径）。

    优先级：自定义名 > 通用名「基本盘 Emby」带真实服名 > 源名。
    Web 外部 Emby 列表、基本盘卡、供源池与播放器 MediaSources 共用，
    Vidora/SenPlayer/Infuse 看到的服名随之同步。"""
    if source is None:
        return ""
    custom = source_custom_name(source)
    if custom:
        return custom
    cfg = source.config_json if isinstance(source.config_json, dict) else {}
    name = str(source.name or "").strip()
    if name == "基本盘 Emby":
        server = str(cfg.get("server_name") or cfg.get("remote_server_name") or "").strip()
        if server and server not in _GENERIC_EMBY_NAMES:
            return f"基本盘 Emby（{server}）"
    return name


def plain_line_source_name(name: str) -> str:
    """聚合线路服名清洗（v2.4.49 老板定）：只显示服名本身，
    去掉「基本盘 Emby（…）」描述与外层方括号；旧缓存已存的旧名也清洗。"""
    text = str(name or "").strip()
    if len(text) > 2 and text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    for prefix, close_ch in (("基本盘 Emby（", "）"), ("基本盘 Emby (", ")"), ("基本盘 Emby(", ")")):
        if text.startswith(prefix) and text.endswith(close_ch):
            inner = text[len(prefix):-1].strip()
            return inner or text
    return text


def line_source_name(source: Source | None) -> str:
    """聚合线路里显示的服名（v2.4.49 老板定）：直接显示服名称，
    不带「基本盘 Emby」描述。自定义名优先，其次真实服名，再次源名；
    设置页/基本盘卡仍用 display_source_name 的完整口径，不受影响。"""
    if source is None:
        return ""
    custom = source_custom_name(source)
    if custom:
        return custom
    cfg = source.config_json if isinstance(source.config_json, dict) else {}
    name = str(source.name or "").strip()
    if name == "基本盘 Emby":
        server = str(cfg.get("server_name") or cfg.get("remote_server_name") or "").strip()
        if server and server not in _GENERIC_EMBY_NAMES:
            return server
    return plain_line_source_name(name)


def provider_sort_key(source: Source | None) -> tuple[int, int, str]:
    """供源排序键（与供源池列表/线路排序同口径）：provider_priority 小的在前，
    同优先级基本盘 kind=emby 在前，再按源名。历史来源写具体服名时按此排序取首位。"""
    if source is None:
        return (9999, 9, "")
    cfg = source.config_json if isinstance(source.config_json, dict) else {}
    prio = cfg.get("provider_priority")
    if prio is None:
        prio = 1 if source.kind == "emby" else (20 if source.kind == "emby_provider" else 50)
    try:
        prio_i = int(prio)
    except Exception:
        prio_i = 50
    return (prio_i, 0 if source.kind == "emby" else 1, str(source.name or ""))


def emby_base_status(session: Session) -> tuple[bool, str]:
    """基本盘 Emby 是否已配置 + 真实服名称（未配置名称为空，显示层写「未配置」）。"""
    base = _get(session, BASE_KEY)
    if base is not None and base.kind == "emby" and base.ref_source_id:
        src = session.get(Source, base.ref_source_id)
        name = source_custom_name(src) or _source_server_name(src)
        if not name and base.name and base.name not in _GENERIC_EMBY_NAMES:
            name = base.name
        return True, name
    candidate, configured, _host = _emby_candidate(session)
    if not configured:
        return False, ""
    return True, source_custom_name(candidate) or _source_server_name(candidate)


def register_configured_emby_base(
    session: Session, server_name: str = "", force: bool = False
) -> bool:
    """把已配置的基本盘 Emby 登记为基本盘源并补成员资格（只 flush，调用方提交）。

    force=True 用于向导/设置页刚填完 Emby 的明确动作（覆盖 Trakt/未设置选择）；
    force=False 为存量自动补登记：仅基本盘未设置且非用户明确关闭时登记，
    不抢用户已选的 Trakt Collection。返回是否发生了登记/更新。
    """
    candidate, configured, host = _emby_candidate(session)
    if not configured and not force:
        return False
    if force and not (host and str(config.EMBY_NEW_APIKEY or "").strip()):
        return False
    base = _get(session, BASE_KEY)
    if base is not None and not force:
        if base.kind == "trakt_collection":
            return False
        if base.kind == "none" and (base.config_json or {}).get("explicit_none"):
            return False
    if candidate is None:
        candidate = Source(
            kind="emby", name=config.SOURCE_NAME, base_url=host,
            secret_ref="env:EMBY_NEW_APIKEY", enabled=True, config_json={},
        )
        session.add(candidate)
        session.flush()
    changed = False
    if host and str(candidate.base_url or "").rstrip("/") != host:
        candidate.base_url = host
        changed = True
    server_name = str(server_name or "").strip()
    if server_name and server_name not in _GENERIC_EMBY_NAMES:
        cfg = dict(candidate.config_json or {})
        if cfg.get("server_name") != server_name:
            cfg["server_name"] = server_name
            candidate.config_json = cfg
            changed = True
    display_name = source_custom_name(candidate) or _source_server_name(candidate) or candidate.name
    if base is None:
        base = BaseSource(source_key=BASE_KEY, name=display_name, kind="emby", role="base")
        session.add(base)
        session.flush()
        changed = True
    if base.kind != "emby" or base.ref_source_id != candidate.source_id:
        # 换基本盘服：旧成员清掉重登（与 set_base_source 同口径）
        session.execute(
            delete(WorkSourceMembership).where(WorkSourceMembership.base_source_id == base.id)
        )
        base.kind = "emby"
        base.ref_source_id = candidate.source_id
        changed = True
    if base.name != display_name:
        base.name = display_name
        changed = True
    if not base.enabled or base.deleted_at is not None:
        base.enabled = True
        base.deleted_at = None
        changed = True
    cfg = dict(base.config_json or {})
    if cfg.pop("explicit_none", None) is not None:
        base.config_json = cfg
        changed = True
    session.flush()
    added = refresh_emby_membership(session, base)
    return changed or added > 0


_name_probe_at = 0.0


def _repair(session: Session, initial: BaseSource, base: BaseSource | None) -> bool:
    """存量补登记：初始源默认部数回填 + 基本盘未设置但向导 Emby 已配时自动登记。"""
    changed = False
    # v2.4.82 哥哥定：初始源改名「初始源（内置）」（保留快照日期后缀）
    if initial.name.startswith("初始源 ·"):
        initial.name = "初始源（内置）" + initial.name[len("初始源"):]
        changed = True
    elif initial.name == "初始源":
        initial.name = "初始源（内置）"
        changed = True
    if initial.name.startswith("初始源（内置） ·"):
        initial.name = "初始源（内置）·" + initial.name[len("初始源（内置） ·"):]
        changed = True
    cfg = dict(initial.config_json or {})
    if not cfg.get("default_count"):
        cfg["default_count"] = _member_count(session, initial)
        initial.config_json = cfg
        changed = True
    if base is not None and base.kind == "none" and base.name != "未配置":
        base.name = "未配置"
        changed = True
    if register_configured_emby_base(session):
        changed = True
    elif base is not None and base.kind == "emby" and base.ref_source_id:
        # 已登记但成员为空（同步后未刷）：有线路就补成员资格
        if _member_count(session, base) == 0 and refresh_emby_membership(session, base):
            changed = True
        src = session.get(Source, base.ref_source_id)
        real = _source_server_name(src)
        if not real:
            # 名称还是通用名（保存时探测失败）：节流重试探测，成功自动变真实服名
            global _name_probe_at
            if time.monotonic() - _name_probe_at >= 60:
                _name_probe_at = time.monotonic()
                real, _err = probe_emby_status(
                    config.EMBY_NEW_HOST, config.EMBY_NEW_APIKEY)
                if real and src is not None:
                    cfg = dict(src.config_json or {})
                    cfg["server_name"] = real
                    src.config_json = cfg
                    changed = True
        shown = source_custom_name(src) or real
        if shown and base.name != shown:
            base.name = shown
            changed = True
    return changed


def ensure_base_sources(session: Session) -> None:
    """首次启用登记初始源+基本盘源；之后每次做存量补登记（幂等）。

    空库（分发新装）：导入内置初始源快照，基本盘未配也能看到影视资源。
    存量库：当前全部作品登记为初始源（纯登记不改显示）。
    """
    initial = _get(session, INITIAL_KEY)
    if initial is not None:
        if _repair(session, initial, _get(session, BASE_KEY)):
            session.commit()
        _refresh_hidden_flag(session)
        return
    now = _now()
    work_count = session.scalar(select(func.count(Work.work_id))) or 0
    bundled = None
    if work_count == 0:
        from .initial_snapshot import load_bundled_snapshot

        bundled = load_bundled_snapshot()
    if bundled:
        from .initial_snapshot import import_snapshot

        work_ids = import_snapshot(session, bundled)
        snap_date = str(bundled.get("snapshot_at") or "")[:10] or f"{now:%Y-%m-%d}"
        initial = BaseSource(
            source_key=INITIAL_KEY,
            name=f"初始源（内置）· {snap_date} 快照",
            kind="initial_snapshot",
            role="initial",
            visible=True,
            enabled=True,
            last_sync_at=now,
            config_json={
                "snapshot_at": bundled.get("snapshot_at") or now.isoformat(),
                "bundled": True,
                "default_count": len(work_ids),
                "imported_count": len(work_ids),
            },
        )
        session.add(initial)
        session.flush()
        session.merge(AppState(key="initial_snapshot_imported", value={
            "count": len(work_ids), "at": now.isoformat(),
            "snapshot_at": bundled.get("snapshot_at") or "",
        }))
    else:
        work_ids = session.scalars(select(Work.work_id)).all()
        initial = BaseSource(
            source_key=INITIAL_KEY,
            name=f"初始源（内置）· {now:%Y-%m-%d} 快照",
            kind="initial_snapshot",
            role="initial",
            visible=True,
            enabled=True,
            last_sync_at=now,
            config_json={
                "snapshot_at": now.isoformat(),
                "bundled": False,
                "default_count": len(work_ids),
            },
        )
        session.add(initial)
        session.flush()
    session.add_all(
        WorkSourceMembership(work_id=wid, base_source_id=initial.id, external_ref="")
        for wid in work_ids
    )
    session.flush()
    # 基本盘源：已配置向导/主 Emby 才登记，未配置显示「未配置」（不拿空源行凑数）
    if not register_configured_emby_base(session):
        session.add(BaseSource(
            source_key=BASE_KEY, name="未配置", kind="none", role="base",
            visible=True, enabled=False, ref_source_id=None, config_json={},
        ))
    session.commit()
    _refresh_hidden_flag(session)


def refresh_emby_membership(session: Session, base: BaseSource) -> int:
    """Emby 基本盘成员 = 该服 resource_versions 的作品集合（只增不减）。"""
    if not base.ref_source_id:
        return 0
    wids = set(
        session.scalars(
            select(ResourceVersion.work_id)
            .where(
                ResourceVersion.source_id == base.ref_source_id,
                ResourceVersion.work_id.is_not(None),
            )
            .distinct()
        ).all()
    )
    existing = set(
        session.scalars(
            select(WorkSourceMembership.work_id).where(
                WorkSourceMembership.base_source_id == base.id
            )
        ).all()
    )
    new = wids - existing
    session.add_all(
        WorkSourceMembership(work_id=wid, base_source_id=base.id, external_ref="")
        for wid in new
    )
    if existing & wids:
        # last_seen 只在超过 1 小时未更新时批量刷新，避免每次读都写上千行
        session.execute(
            WorkSourceMembership.__table__.update()
            .where(
                WorkSourceMembership.base_source_id == base.id,
                WorkSourceMembership.work_id.in_(existing & wids),
                WorkSourceMembership.last_seen_at < _now() - timedelta(hours=1),
            )
            .values(last_seen_at=_now())
        )
    base.last_sync_at = _now()
    session.flush()
    return len(new)


def add_membership(session: Session, base: BaseSource, work_ids, external_refs=None) -> int:
    """给基本盘源追加成员（Trakt Collection 等，只增不减）。"""
    existing = set(
        session.scalars(
            select(WorkSourceMembership.work_id).where(
                WorkSourceMembership.base_source_id == base.id
            )
        ).all()
    )
    refs = external_refs or {}
    added = 0
    for wid in work_ids:
        if wid in existing:
            continue
        session.add(
            WorkSourceMembership(
                work_id=wid, base_source_id=base.id, external_ref=str(refs.get(wid, ""))
            )
        )
        added += 1
    base.last_sync_at = _now()
    session.flush()
    return added


def _refresh_hidden_flag(session: Session) -> None:
    set_has_hidden_source(has_hidden_source(session))


def has_hidden_source(session: Session) -> bool:
    return (
        session.scalar(
            select(func.count(BaseSource.id)).where(
                (BaseSource.visible.is_(False)) | (BaseSource.deleted_at.is_not(None))
            )
        )
        or 0
    ) > 0


def _member_count(session: Session, base: BaseSource | None) -> int:
    if base is None:
        return 0
    return (
        session.scalar(
            select(func.count(WorkSourceMembership.id)).where(
                WorkSourceMembership.base_source_id == base.id
            )
        )
        or 0
    )


_overview_refresh_at: dict = {}
_OVERVIEW_REFRESH_TTL = 60.0


def overview(session: Session, force_refresh: bool = False) -> dict:
    ensure_base_sources(session)
    initial = _get(session, INITIAL_KEY)
    base = _get(session, BASE_KEY)
    if base is not None and base.enabled and base.kind in ("emby", "trakt_collection"):
        # GET 读路径节流：60s 内不重复刷新成员/提交；显式同步 force_refresh
        refresh_key = (str(base.id), base.kind, str(base.ref_source_id or ""))
        now = time.monotonic()
        if force_refresh or now - _overview_refresh_at.get(refresh_key, 0.0) >= _OVERVIEW_REFRESH_TTL:
            if base.kind == "emby":
                refresh_emby_membership(session, base)
            else:
                refresh_trakt_membership(session, base)
            session.commit()
            _overview_refresh_at[refresh_key] = now
    _refresh_hidden_flag(session)
    initial_count = _member_count(session, initial)
    base_count = _member_count(session, base)
    overlap = 0
    union = 0
    if initial is not None and base is not None:
        overlap = (
            session.scalar(
                select(func.count()).select_from(
                    select(WorkSourceMembership.work_id)
                    .where(WorkSourceMembership.base_source_id == initial.id)
                    .intersect(
                        select(WorkSourceMembership.work_id).where(
                            WorkSourceMembership.base_source_id == base.id
                        )
                    )
                    .subquery()
                )
            )
            or 0
        )
    visible_ids = (
        select(WorkSourceMembership.work_id)
        .join(BaseSource, BaseSource.id == WorkSourceMembership.base_source_id)
        .where(BaseSource.visible.is_(True), BaseSource.deleted_at.is_(None))
        .distinct()
    )
    union = session.scalar(select(func.count()).select_from(visible_ids.subquery())) or 0
    total_works = session.scalar(select(func.count(Work.work_id))) or 0
    hidden_count = (
        session.scalar(
            select(func.count()).select_from(hidden_work_ids_subquery().distinct().subquery())
        )
        or 0
    )

    def dump(b: BaseSource | None, count: int) -> dict | None:
        if b is None:
            return None
        cfg = b.config_json or {}
        default_count = int(cfg.get("default_count") or count)
        shown = count if (b.visible and b.deleted_at is None) else 0
        return {
            "id": str(b.id),
            "key": b.source_key,
            "name": b.name,
            "kind": b.kind,
            "role": b.role,
            "visible": bool(b.visible),
            "enabled": bool(b.enabled),
            "deleted": b.deleted_at is not None,
            "exists": b.deleted_at is None,
            "works_count": count,
            "count": count,
            # 初始源卡：默认多少部 / 开启后成功显示多少部（当前实际显示）
            "default_count": default_count,
            "shown_count": shown,
            "bundled": bool(cfg.get("bundled")),
            "ref_source_id": str(b.ref_source_id) if b.ref_source_id else "",
            "last_sync_at": b.last_sync_at.isoformat() if b.last_sync_at else "",
            "config": cfg,
            "health": "",
            "last_error": "",
        }

    # 下拉只列真配置/真同步过的 Emby 服，新装预建的空源行不凑数（基本盘显示未配置）
    _cand, _configured, _host = _emby_candidate(session)
    emby_sources = []
    for s in session.scalars(
        select(Source).where(Source.kind == "emby").order_by(Source.created_at)
    ).all():
        has_lines = session.scalar(
            select(func.count(ResourceVersion.resource_id))
            .where(ResourceVersion.source_id == s.source_id)) or 0
        is_base_ref = base is not None and base.ref_source_id == s.source_id
        if has_lines or is_base_ref or (_configured and _cand is not None
                                        and s.source_id == _cand.source_id):
            emby_sources.append({"id": str(s.source_id),
                                 "name": display_source_name(s),
                                 "custom_name": source_custom_name(s),
                                 "enabled": bool(s.enabled)})
    base_dump = dump(base, base_count)
    if base_dump is not None and base is not None and base.kind == "emby" and base.ref_source_id:
        ref = session.get(Source, base.ref_source_id)
        if ref is not None:
            base_dump["health"] = ref.health_status or ""
            base_dump["last_error"] = ref.last_error or ""
            base_dump["name"] = source_custom_name(ref) or _source_server_name(ref) or base_dump["name"]
            base_dump["custom_name"] = source_custom_name(ref)
    return {
        "initial": dump(initial, initial_count),
        "base": base_dump,
        "overlap": overlap,
        "union_visible": union,
        "total_works": total_works,
        "hidden_works": hidden_count,
        "emby_sources": emby_sources,
    }


def set_initial_visible(session: Session, visible: bool) -> dict:
    ensure_base_sources(session)
    initial = _get(session, INITIAL_KEY)
    if initial is None or initial.deleted_at is not None:
        raise ValueError("初始源已删除，不能再显示/隐藏")
    initial.visible = bool(visible)
    initial.updated_at = _now()
    session.commit()
    _refresh_hidden_flag(session)
    return overview(session)


def delete_initial(session: Session) -> dict:
    """删除初始源：源留墓碑、成员名单保留作审计，只属它且无个人数据的作品软删除；
    有收藏/评分/历史的保留为隐藏孤儿，列数汇报，不真删个人数据。"""
    ensure_base_sources(session)
    initial = _get(session, INITIAL_KEY)
    if initial is None or initial.deleted_at is not None:
        raise ValueError("初始源不存在或已删除")
    base = _get(session, BASE_KEY)
    initial_ids = set(
        session.scalars(
            select(WorkSourceMembership.work_id).where(
                WorkSourceMembership.base_source_id == initial.id
            )
        ).all()
    )
    base_ids = set()
    if base is not None:
        base_ids = set(
            session.scalars(
                select(WorkSourceMembership.work_id).where(
                    WorkSourceMembership.base_source_id == base.id
                )
            ).all()
        )
    only_initial = initial_ids - base_ids
    personal = set(session.scalars(select(Favorite.work_id)).all())
    personal |= set(
        session.scalars(
            select(Work.work_id).where(
                (Work.personal_rating.is_not(None)) | (Work.rewatch_worthy.is_(True))
            )
        ).all()
    )
    personal |= set(session.scalars(select(WatchEvent.work_id).distinct()).all())
    orphans = only_initial & personal
    soft_deleted = only_initial - personal
    existing_tomb = set(
        session.scalars(
            select(Tombstone.work_id).where(
                Tombstone.scope == "work", Tombstone.active.is_(True)
            )
        ).all()
    )
    for wid in soft_deleted - existing_tomb:
        _w = session.get(Work, wid)
        session.add(
            Tombstone(scope="work", work_id=wid, reason="初始源删除：只属初始源且无个人数据", actor="owner",
                      media_type=_w.media_type if _w else "",
                      title_snapshot=_w.canonical_title if _w else "",
                      year_snapshot=_w.year if _w else None,
                      tmdb_snapshot=(_w.tmdb_id or "") if _w else "",
                      imdb_snapshot=(_w.imdb_id or "") if _w else "",
                      identity_fingerprint=identity_fingerprint(
                          _w.media_type, _w.canonical_title, _w.year,
                          _w.tmdb_id, _w.imdb_id) if _w else "")
        )
    initial.visible = False
    initial.enabled = False
    initial.deleted_at = _now()
    initial.updated_at = _now()
    session.commit()
    _refresh_hidden_flag(session)
    result = overview(session)
    result["delete_report"] = {
        "only_initial": len(only_initial),
        "soft_deleted": len(soft_deleted),
        "orphans_kept_hidden": len(orphans),
    }
    return result


def refresh_trakt_membership(session: Session, base: BaseSource) -> int:
    """Trakt Collection 成员 = Trakt 同步登记的「Trakt 收藏」轨迹（只增不减）。"""
    wids = session.scalars(
        select(IntakeRecord.work_id)
        .where(IntakeRecord.intake_kind == "trakt", IntakeRecord.label == "Trakt 收藏")
        .distinct()
    ).all()
    return add_membership(session, base, wids)


def set_base_source(session: Session, kind: str, ref_source_id: str = "") -> dict:
    """换基本盘源：先登记新源成员再切换角色指向，避免基本盘瞬间变空。"""
    ensure_base_sources(session)
    base = _get(session, BASE_KEY)
    if base is None:
        base = BaseSource(source_key=BASE_KEY, name="", kind="none", role="base")
        session.add(base)
        session.flush()
    if kind == "emby":
        try:
            sid = uuid.UUID(str(ref_source_id))
        except Exception:
            raise ValueError("Emby 源 ID 无效")
        src = session.get(Source, sid)
        if src is None or src.kind != "emby":
            raise ValueError("找不到这台 Emby 服")
        # 换服：旧成员清掉重登（成员资格是当前基本盘构成，不是历史账）
        session.execute(
            delete(WorkSourceMembership).where(WorkSourceMembership.base_source_id == base.id)
        )
        base.kind = "emby"
        base.name = source_custom_name(src) or _source_server_name(src) or src.name
        base.config_json = {k: v for k, v in (base.config_json or {}).items() if k != "explicit_none"}
        base.ref_source_id = src.source_id
        base.enabled = True
        base.visible = True
        base.deleted_at = None
        session.flush()
        refresh_emby_membership(session, base)
    elif kind == "trakt_collection":
        if base.kind != "trakt_collection":
            session.execute(
                delete(WorkSourceMembership).where(
                    WorkSourceMembership.base_source_id == base.id
                )
            )
        base.kind = "trakt_collection"
        base.name = "Trakt Collection"
        base.config_json = {k: v for k, v in (base.config_json or {}).items() if k != "explicit_none"}
        base.ref_source_id = None
        base.enabled = True
        base.visible = True
        base.deleted_at = None
        session.flush()
        refresh_trakt_membership(session, base)
    elif kind == "none":
        session.execute(
            delete(WorkSourceMembership).where(WorkSourceMembership.base_source_id == base.id)
        )
        base.kind = "none"
        base.name = "未配置"
        base.ref_source_id = None
        base.enabled = False
        # 用户明确选不设置：存量自动补登记不再强行加回（向导/设置再填 Emby 仍会登记）
        base.config_json = {**(base.config_json or {}), "explicit_none": True}
        session.flush()
    else:
        raise ValueError("基本盘源类型只支持 emby / trakt_collection / none")
    base.updated_at = _now()
    session.commit()
    _refresh_hidden_flag(session)
    return overview(session)
