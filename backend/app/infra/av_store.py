"""M3 / V3.5 AV 独立域入账、跨服统一标识、三层指纹去重、版本驱动分类与虚拟库查询仓储（infra/av_store.py）。

硬约束：
1. 仅允许 sync_domain == av 的来源进入，强制走 assert_sync_domain_allows_space；
2. 115 索引（role == ledger_index）只建账不标可播（is_playable=False）；
   自有基本盘（owned_media）与外部 AV 供源服（provider_stream / provider）标可播（is_playable=True）；
3. 跨服同片多别名（SSIS001 / SSIS-00001 / 259LUXU-1234 / LUXU-1234 / JavDB ID / DMM CID）
   通过 av_work_identifiers 归并到唯一永久 work_id，总账不分裂；
4. 同号多版本（-C / -U / -UC / 流出）下沉至 ResourceVersion，按版本投影视图；
5. 严格过滤 Emby 合集/目录空壳与演员脏词，区分女优/导演/男优/创作者。
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, replace as _dc_replace
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.auth.sync_domain import assert_sync_domain_allows_space, resolve_library_sync_domain
from app.domain.av.classifier import (
    AvVersionInput,
    av_path_category_hint,
    classify_av_work,
    compute_av_kpi,
    decide_av_boxset_category,
    rank_av_versions_for_category,
)
from app.domain.av.identity import (
    AvIdentityResult,
    clean_and_rank_av_people,
    extract_av_identifiers,
    is_emby_empty_shell,
    parse_av_identity,
)
from app.domain.types import CensorEdition, SourceRole, Space, SyncDomain, ZhSubType
from app.models.schema import (
    AvWorkIdentifier,
    AvWorkMeta,
    ClassificationDecision,
    FileFingerprint,
    ResourceVersion,
    Source,
    Work,
)

_PLAYABLE_AV_ROLES = frozenset({SourceRole.OWNED_MEDIA.value, SourceRole.PROVIDER_STREAM.value, "provider"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _extract_year(release_date: str) -> int | None:
    m = re.match(r"^(19\d{2}|20\d{2})", str(release_date or "").strip())
    if not m:
        return None
    yr = int(m.group(1))
    return yr if 1960 <= yr <= 2035 else None


@dataclass(frozen=True, slots=True)
class AvIngestPayload:
    source_id: uuid.UUID
    emby_item_id: str
    raw_name: str
    title: str = ""
    original_title: str = ""
    media_source_id: str = ""
    folder_name: str = ""
    library_name: str = ""
    library_sync_domain: str | None = None
    gcid: str = ""
    size_bytes: int = 0
    duration_seconds: int = 0
    actresses: tuple[str, ...] = ()
    raw_people: tuple[dict[str, Any], ...] = ()
    studio: str = ""
    release_date: str = ""
    tags: tuple[str, ...] = ()
    emby_subtitle_langs: tuple[str, ...] = ()
    provider_ids: dict[str, Any] | None = None
    image_tags: dict[str, Any] | None = None


def _resolve_active_work(session: Session, wid: uuid.UUID | None) -> Work | None:
    """沿 merged_into_work_id 追踪至当前有效主档 work_id（防旧 ID 失效）。"""
    seen: set[uuid.UUID] = set()
    cur = wid
    while cur is not None and cur not in seen:
        seen.add(cur)
        w = session.get(Work, cur)
        if w is None:
            return None
        nxt = getattr(w, "merged_into_work_id", None)
        if nxt is None:
            return w
        cur = nxt
    return None


def _find_existing_av_work(
    session: Session,
    identity: AvIdentityResult,
    payload: AvIngestPayload,
    ident_keys: list[tuple[str, str, float, str]],
) -> Work | None:
    """按跨服统一标识表 -> canonical_code -> 三层指纹优先级定位已有 AV Work。"""
    # 0. V3.5 跨服统一标识表精确命中（javdb_id / dmm_cid / fc2_id / norm_code / raw_code / western_scene / episodic_key）
    for id_type, id_val, _conf, _src in ident_keys:
        row = session.scalar(
            select(AvWorkIdentifier).where(
                AvWorkIdentifier.id_type == id_type,
                AvWorkIdentifier.id_value == id_val,
            )
        )
        if row is not None:
            w = _resolve_active_work(session, row.work_id)
            if w is not None:
                return w

    # 1. 兼容存量：AvWorkMeta.canonical_code 直接命中
    if identity.canonical_code:
        meta = session.scalar(
            select(AvWorkMeta).where(AvWorkMeta.canonical_code == identity.canonical_code)
        )
        if meta is not None:
            w = _resolve_active_work(session, meta.work_id)
            if w is not None:
                return w

    # 2. 无番号指纹轨 1：115 gcid 100% 精确命中
    gcid = str(payload.gcid or "").strip()
    if gcid:
        fp = session.scalar(select(FileFingerprint).where(FileFingerprint.gcid == gcid))
        if fp is not None:
            w = _resolve_active_work(session, fp.work_id)
            if w is not None:
                return w

    # 3. 无番号指纹轨 2：去噪标题哈希 + 时长(±5s) 跨服软指纹（同字节精确匹配优先，跨服压制容差时长匹配）
    if payload.duration_seconds > 0 and identity.norm_title_hash:
        cands = session.scalars(
            select(FileFingerprint).where(
                FileFingerprint.norm_title_hash == identity.norm_title_hash,
            )
        ).all()
        for c in cands:
            dur_ok = abs(int(c.duration_seconds or 0) - int(payload.duration_seconds or 0)) <= 5
            if not dur_ok:
                continue
            if payload.size_bytes > 0 and int(c.size_bytes or 0) == int(payload.size_bytes):
                w = _resolve_active_work(session, c.work_id)
                if w is not None:
                    return w
        for c in cands:
            if abs(int(c.duration_seconds or 0) - int(payload.duration_seconds or 0)) <= 2:
                w = _resolve_active_work(session, c.work_id)
                if w is not None:
                    return w

    # 4. 兜底：同来源同 item_id
    src_item_key = f"{payload.source_id}:{payload.emby_item_id}"
    fp_fallback = session.scalar(
        select(FileFingerprint).where(FileFingerprint.source_item_key == src_item_key)
    )
    if fp_fallback is not None:
        return _resolve_active_work(session, fp_fallback.work_id)
    return None


def _register_av_identifiers(
    session: Session,
    work_id: uuid.UUID,
    ident_keys: list[tuple[str, str, float, str]],
    now: datetime,
) -> None:
    """幂等登记 AV 作品的多别名统一标识，不抛唯一键冲突异常。"""
    for id_type, id_val, conf, src_kind in ident_keys:
        exist = session.scalar(
            select(AvWorkIdentifier).where(
                AvWorkIdentifier.id_type == id_type,
                AvWorkIdentifier.id_value == id_val,
            )
        )
        if exist is None:
            session.add(
                AvWorkIdentifier(
                    work_id=work_id,
                    id_type=id_type,
                    id_value=id_val,
                    confidence=float(conf),
                    source_kind=src_kind,
                    created_at=now,
                )
            )
            session.flush()


def ingest_av_item(
    session: Session,
    payload: AvIngestPayload,
    *,
    hide_censored_after_cracked: bool = False,
) -> tuple[Work, AvWorkMeta]:
    """幂等入账单条 AV 资源，更新统一标识表、版本层与版本驱动多分类投影。"""
    source = session.get(Source, payload.source_id)
    if source is None:
        raise ValueError(f"来源不存在: {payload.source_id}")

    eff_domain = resolve_library_sync_domain(source.default_sync_domain, payload.library_sync_domain)
    assert_sync_domain_allows_space(eff_domain, Space.AV)

    # 先清洗与分级排序人物（剔除导演与脏词，确保一番女优排首位）
    structured_people, ranked_actresses = clean_and_rank_av_people(
        payload.raw_people,
        actresses=payload.actresses,
        title=payload.title or payload.raw_name,
    )

    identity = parse_av_identity(
        payload.raw_name,
        title=payload.title,
        original_title=payload.original_title,
        folder_name=payload.folder_name,
        library_name=payload.library_name,
        studio=payload.studio,
        tags=payload.tags,
        actresses=tuple(ranked_actresses),
        emby_subtitle_langs=payload.emby_subtitle_langs,
        duration_seconds=payload.duration_seconds,
    )
    if identity.creator_group and not structured_people:
        structured_people, ranked_actresses = clean_and_rank_av_people(
            payload.raw_people,
            actresses=payload.actresses,
            title=payload.title or payload.raw_name,
            creator_group=identity.creator_group,
        )

    ident_keys = extract_av_identifiers(identity, provider_ids=payload.provider_ids)
    role_str = str(source.role or "")
    is_playable_source = role_str in _PLAYABLE_AV_ROLES
    is_owned_base = role_str == SourceRole.OWNED_MEDIA.value
    work = _find_existing_av_work(session, identity, payload, ident_keys)
    now = _utcnow()
    parsed_year = _extract_year(payload.release_date)

    if work is None:
        work = Work(
            media_type="tv" if identity.is_episodic else "movie",
            canonical_title=(payload.title or identity.canonical_code or payload.raw_name)[:512],
            original_title=(payload.original_title or "")[:512],
            year=parsed_year,
            primary_category="AV",
            classification_state="av",
            review_status="confirmed",
            emby_primary_item_id=str(payload.emby_item_id or "") if is_playable_source else "",
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add(work)
        session.flush()
    else:
        work.last_seen_at = now
        # v3.5.29：已有作品被 AV 域入账命中必须翻回 AV 两轴。此前只新建
        # 分支设 av，存量先被影视同步按 TMDB 误配成常规（如纪录片）的
        # 作品 AV 入账后仍留在常规服（初中出し解禁混纪录片根因）。
        # 单部手动改空间绝对优先，不翻。
        if not bool((work.meta_json or {}).get("manual_category_override")):
            if work.classification_state != "av" or work.primary_category != "AV":
                work.classification_state = "av"
                work.primary_category = "AV"
                work.genres = []  # TMDB 误配体裁不进 AV 分类口径
        if parsed_year and not work.year:
            work.year = parsed_year
        if payload.original_title and not (work.original_title or "").strip():
            work.original_title = payload.original_title[:512]
        if is_playable_source and payload.emby_item_id and (is_owned_base or not work.emby_primary_item_id):
            work.emby_primary_item_id = str(payload.emby_item_id)

    # 写入结构化 AV 元信息到 work.meta_json（角色人物、主来源 ID、外部 ProviderIds、ImageTags）
    mj = dict(work.meta_json or {})
    if structured_people:
        mj["av_people"] = structured_people
    if is_playable_source and payload.emby_item_id and (is_owned_base or not mj.get("av_primary_source_id")):
        mj["av_primary_source_id"] = str(payload.source_id)
        mj["av_primary_item_id"] = str(payload.emby_item_id)
    if payload.provider_ids:
        old_pids = dict(mj.get("provider_ids") or {})
        old_pids.update({k: v for k, v in payload.provider_ids.items() if v})
        mj["provider_ids"] = old_pids
    if payload.image_tags:
        mj["av_image_tags"] = dict(payload.image_tags)
    work.meta_json = mj

    # 1.5 注册跨服统一标识
    _register_av_identifiers(session, work.work_id, ident_keys, now)

    # 2. 写入或更新 ResourceVersion
    msid = payload.media_source_id or f"{payload.emby_item_id}_{identity.censor_edition.value}"
    rv = session.scalar(
        select(ResourceVersion).where(
            ResourceVersion.source_id == payload.source_id,
            ResourceVersion.emby_item_id == payload.emby_item_id,
            ResourceVersion.media_source_id == msid,
        )
    )
    availability = "current" if is_playable_source else "ledger_only"
    prov = "av_emby" if is_owned_base else ("av_provider_emby" if is_playable_source else "av_115_index")
    if rv is None:
        rv = ResourceVersion(
            source_id=payload.source_id,
            emby_item_id=payload.emby_item_id,
            media_source_id=msid,
            work_id=work.work_id,
            file_name=payload.raw_name[:1024],
            size_bytes=int(payload.size_bytes or 0),
            censor_edition=identity.censor_edition.value,
            zh_sub_type=identity.zh_sub_type.value,
            availability=availability,
            provenance=prov,
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add(rv)
        session.flush()
    else:
        rv.work_id = work.work_id
        rv.censor_edition = identity.censor_edition.value
        rv.zh_sub_type = identity.zh_sub_type.value
        rv.availability = availability
        rv.provenance = prov
        rv.last_seen_at = now

    # 3. 写入指纹记录（幂等防重）
    src_item_key = f"{payload.source_id}:{payload.emby_item_id}"
    fp_exist = session.scalar(
        select(FileFingerprint).where(FileFingerprint.source_item_key == src_item_key)
    )
    if fp_exist is None:
        session.add(
            FileFingerprint(
                work_id=work.work_id,
                resource_id=rv.resource_id,
                gcid=str(payload.gcid or "").strip(),
                size_bytes=int(payload.size_bytes or 0),
                duration_seconds=int(payload.duration_seconds or 0),
                norm_title_hash=identity.norm_title_hash,
                source_item_key=src_item_key,
                created_at=now,
            )
        )
        session.flush()

    # 4. 聚合该 work_id 下全部 ResourceVersion 重算版本驱动分类与可播性
    all_rvs = session.scalars(select(ResourceVersion).where(ResourceVersion.work_id == work.work_id)).all()
    ver_inputs = [
        AvVersionInput(
            resource_id=str(r.resource_id),
            censor_edition=CensorEdition(r.censor_edition) if r.censor_edition in {e.value for e in CensorEdition} else CensorEdition.UNKNOWN,
            zh_sub_type=ZhSubType(r.zh_sub_type) if r.zh_sub_type in {z.value for z in ZhSubType} else ZhSubType.UNKNOWN,
            is_playable=(r.availability == "current"),
            label=r.file_name,
        )
        for r in all_rvs
    ]
    cls_res = classify_av_work(
        identity,
        ver_inputs,
        hide_censored_after_cracked=hide_censored_after_cracked,
        library_hint=payload.library_name,
    )
    # v3.5.46 合集已由子条目证据定类：无番号漏斗判待审核时不打回
    if cls_res.needs_review and identity.identity_track == "uncoded_fingerprint":
        _bs_cat = _boxset_auto_category(work)
        if _bs_cat:
            cls_res = _dc_replace(
                cls_res, primary_category=_bs_cat,
                version_categories=tuple(dict.fromkeys(
                    [_bs_cat, *[c for c in cls_res.version_categories
                                if c in ("VR专区", "中文字幕")]])),
                needs_review=False,
            )
    any_playable = any(v.is_playable for v in ver_inputs)
    work.asset_status = "owned" if any_playable else "intent"
    # V3.5.64 持久化源 Emby 库名与原始标签（含 VL分类: / 主题:），供 reclassify 重算回传永不打回 pending
    if payload.library_name or payload.tags:
        _mj_av = dict(work.meta_json or {})
        if payload.library_name:
            _mj_av["av_source_library_name"] = str(payload.library_name).strip()
        if payload.tags:
            _mj_av["av_source_tags"] = list(dict.fromkeys(str(t).strip() for t in payload.tags if str(t or "").strip()))[:60]
        work.meta_json = _mj_av
    if not getattr(work, "category_locked", False):
        work.review_status = "pending" if cls_res.needs_review else "confirmed"

    meta = session.get(AvWorkMeta, work.work_id)
    if meta is None:
        meta = AvWorkMeta(
            work_id=work.work_id,
            identity_track=identity.identity_track,
            canonical_code=identity.canonical_code,
            actresses=list(ranked_actresses),
            studio=payload.studio or identity.studio_hint,
            release_date=payload.release_date,
            is_episodic=identity.is_episodic,
            creator_group=identity.creator_group,
            duration_seconds=int(payload.duration_seconds or 0),
            primary_av_category=cls_res.primary_category,
            version_categories=list(cls_res.version_categories),
            av_tags=list(cls_res.av_tags),
            has_zh_sub=cls_res.has_zh_sub,
            is_playable=any_playable,
            updated_at=now,
        )
        session.add(meta)
    else:
        if ranked_actresses:
            # 用清洗且按一番位排好序的新名单覆盖（保留已有干净演员，剔除历史脏词）
            _, merged_acts = clean_and_rank_av_people(
                structured_people,
                actresses=[*ranked_actresses, *(meta.actresses or [])],
                title=work.canonical_title or payload.title,
                creator_group=identity.creator_group or meta.creator_group,
            )
            meta.actresses = list(merged_acts)
        if identity.canonical_code and not meta.canonical_code:
            meta.canonical_code = identity.canonical_code
            meta.identity_track = identity.identity_track
        if payload.studio:
            meta.studio = payload.studio
        if payload.release_date and not meta.release_date:
            meta.release_date = payload.release_date
        if payload.duration_seconds > 0 and not meta.duration_seconds:
            meta.duration_seconds = int(payload.duration_seconds)
        if not getattr(work, "category_locked", False):
            meta.primary_av_category = cls_res.primary_category
        meta.version_categories = list(cls_res.version_categories)
        meta.av_tags = list(cls_res.av_tags)
        meta.has_zh_sub = cls_res.has_zh_sub
        meta.is_playable = any_playable
        meta.updated_at = now

    if cls_res.needs_review and not getattr(work, "category_locked", False):
        existing_pending = session.scalar(
            select(ClassificationDecision).where(
                ClassificationDecision.work_id == work.work_id,
                ClassificationDecision.space == Space.AV.value,
                ClassificationDecision.decision_status == "pending",
            )
        )
        if existing_pending is None:
            session.add(
                ClassificationDecision(
                    work_id=work.work_id,
                    space=Space.AV.value,
                    source_kind="auto_rule",
                    category=cls_res.primary_category,
                    confidence=float(cls_res.confidence),
                    evidence_json={
                        "identity_track": identity.identity_track,
                        "canonical_code": identity.canonical_code,
                        "raw_name": payload.raw_name[:256],
                        "library_name": payload.library_name,
                        "av_tags": list(cls_res.av_tags),
                    },
                    locked=False,
                    decision_status="pending",
                    previous_space=Space.AV.value,
                    previous_category=meta.primary_av_category,
                    created_at=now,
                )
            )

    session.flush()
    return work, meta


def _boxset_auto_category(work: Work) -> str:
    """v3.5.46 合集按子条目自动分类的已定分类（meta_json 证据留存）。

    合集本身无番号，每轮同步 ingest/reclassify 都会判待审核；已由
    子条目证据定类的合集靠此留存不被打回，子条目变化时由同步侧
    重新投票覆盖（不设 category_locked，人工锁仍绝对优先）。
    """
    mj = work.meta_json or {}
    cat = str(mj.get("av_boxset_child_category") or "").strip()
    return cat if cat and cat != "AV未分类（待复核）" else ""


def apply_av_boxset_child_classification(
    session: Session,
    work: Work,
    child_categories: list[str],
    child_paths: list[str],
    child_total: int = 0,
) -> dict[str, Any]:
    """v3.5.46 AV 合集按子条目自动分类：证据一致才确认，混合保留待审核。

    child_categories 为子条目在 VL 的既有分类（或子条目身份分类），
    child_paths 为子条目整理路径。人工锁/手动改空间绝不覆盖。
    """
    if getattr(work, "category_locked", False):
        return {"applied": False, "reason": "locked"}
    if bool((work.meta_json or {}).get("manual_category_override")):
        return {"applied": False, "reason": "manual_override"}
    hints = [av_path_category_hint(p) for p in child_paths]
    decision = decide_av_boxset_category(child_categories, hints)
    if decision is None:
        return {"applied": False, "reason": "mixed_or_no_evidence",
                "child_categories": sorted({c for c in child_categories if c})}
    now = _utcnow()
    meta = session.get(AvWorkMeta, work.work_id)
    if meta is None:
        return {"applied": False, "reason": "no_av_meta"}
    meta.primary_av_category = decision.category
    keep = [c for c in (meta.version_categories or []) if c in ("VR专区", "中文字幕")]
    meta.version_categories = list(dict.fromkeys([decision.category, *keep]))
    meta.updated_at = now
    work.review_status = "confirmed"
    mj = dict(work.meta_json or {})
    mj["av_boxset_child_category"] = decision.category
    mj["av_boxset_child_evidence"] = {
        "child_count": decision.child_count,
        "child_total": int(child_total or 0),
        "evidence_categories": list(decision.evidence_categories),
        "path_hints": list(decision.path_hints),
        "confidence": decision.confidence,
        "decided_at": now.isoformat(),
    }
    work.meta_json = mj
    session.add(
        ClassificationDecision(
            work_id=work.work_id,
            space=Space.AV.value,
            source_kind="auto_boxset_children",
            category=decision.category,
            confidence=float(decision.confidence),
            evidence_json=mj["av_boxset_child_evidence"],
            locked=False,
            decision_status="confirmed",
            previous_space=Space.AV.value,
            previous_category="AV未分类（待复核）",
            created_at=now,
        )
    )
    session.flush()
    return {"applied": True, "category": decision.category,
            "child_count": decision.child_count}


def merge_av_works(session: Session, keep_work_id: uuid.UUID, drop_work_id: uuid.UUID) -> dict[str, Any]:
    """V3.5 无损合并两部重复 AV 作品（迁移 ResourceVersion / 指纹 / 统一标识 / 个人状态，并保留 merged_into_work_id 重定向）。"""
    if keep_work_id == drop_work_id:
        return {"merged": False, "reason": "same_work_id"}
    keep_w = session.get(Work, keep_work_id)
    drop_w = session.get(Work, drop_work_id)
    if keep_w is None or drop_w is None:
        raise ValueError("待合并作品不存在")

    moved_rvs = 0
    for rv in session.scalars(select(ResourceVersion).where(ResourceVersion.work_id == drop_work_id)).all():
        rv.work_id = keep_work_id
        moved_rvs += 1
    for fp in session.scalars(select(FileFingerprint).where(FileFingerprint.work_id == drop_work_id)).all():
        fp.work_id = keep_work_id
    for ident in session.scalars(select(AvWorkIdentifier).where(AvWorkIdentifier.work_id == drop_work_id)).all():
        ident.work_id = keep_work_id

    # 合并个人状态（收藏、评分、已看、重刷次数、简介、年份）
    if drop_w.is_favorite and not keep_w.is_favorite:
        keep_w.is_favorite = True
    if drop_w.is_played and not keep_w.is_played:
        keep_w.is_played = True
    if drop_w.personal_rating and not keep_w.personal_rating:
        keep_w.personal_rating = drop_w.personal_rating
    keep_w.rewatch_count = max(int(keep_w.rewatch_count or 0), int(drop_w.rewatch_count or 0))
    if drop_w.rewatch_worthy:
        keep_w.rewatch_worthy = True
    if drop_w.year and not keep_w.year:
        keep_w.year = drop_w.year
    if (drop_w.overview or "").strip() and not (keep_w.overview or "").strip():
        keep_w.overview = drop_w.overview

    keep_m = session.get(AvWorkMeta, keep_work_id)
    drop_m = session.get(AvWorkMeta, drop_work_id)
    if keep_m and drop_m:
        keep_m.actresses = list(dict.fromkeys([*(keep_m.actresses or []), *(drop_m.actresses or [])]))
        keep_m.version_categories = list(dict.fromkeys([*(keep_m.version_categories or []), *(drop_m.version_categories or [])]))
        keep_m.av_tags = list(dict.fromkeys([*(keep_m.av_tags or []), *(drop_m.av_tags or [])]))
        keep_m.has_zh_sub = bool(keep_m.has_zh_sub or drop_m.has_zh_sub)
        keep_m.is_playable = bool(keep_m.is_playable or drop_m.is_playable)
        if drop_m.release_date and not keep_m.release_date:
            keep_m.release_date = drop_m.release_date

    drop_w.merged_into_work_id = keep_work_id
    session.flush()
    return {"merged": True, "keep_work_id": str(keep_work_id), "drop_work_id": str(drop_work_id), "moved_resources": moved_rvs}


def reclassify_av_library(session: Session, *, clean_empty_shells: bool = True) -> dict[str, int]:
    """V3.5 存量 AV 账本安全重算（幂等、严守人工锁）：
    1. 清理历史误入库的 Emby 合集/目录空壳（标记墓碑或 merged，不误删真实视频）；
    2. 按新八步漏斗重算所有未锁定 AV 作品分类、清洗脏演员、回写 Work.year、补建 av_work_identifiers。
    """
    from app.models.schema import Tombstone

    hide_cens = bool(get_av_display_settings(session).get("hide_censored_after_cracked"))
    rows = session.execute(
        select(Work, AvWorkMeta)
        .join(AvWorkMeta, AvWorkMeta.work_id == Work.work_id)
        .where(Work.classification_state == "av", Work.merged_into_work_id.is_(None))
    ).all()

    now = _utcnow()
    stats = {"scanned": len(rows), "reclassified": 0, "years_filled": 0, "actresses_cleaned": 0, "shells_hidden": 0, "tmdb_cleared": 0, "identifiers_added": 0}
    from app.services.tombstone_service import build_tombstone_fingerprint

    for w, m in rows:
        # C2/C16：AV 独立域作品绝不允许保留误刮的 tmdb_id / imdb_id
        if (w.tmdb_id or "").strip() or (w.imdb_id or "").strip():
            w.tmdb_id = ""
            w.imdb_id = ""
            stats["tmdb_cleared"] += 1

        rvs = session.scalars(select(ResourceVersion).where(ResourceVersion.work_id == w.work_id)).all()
        fn0 = rvs[0].file_name if rvs else (w.canonical_title or "")
        # 检查是否为 Emby 合集/目录空壳（0 字节、无视频扩展名、无时长，且来源非 115 离线索引）
        is_emby_only = (not rvs) or all(
            str(r.provenance or "") == "av_emby" or str(r.media_source_id or "").endswith("_unknown")
            for r in rvs
        )
        # C16：区分人工显式分类锁（manual_category_override / category_source=="manual"）与历史自动锁；
        # 历史早年自动分类写入的 category_locked=True 不应阻挡 0 字节空壳清理。
        mj_pre = w.meta_json if isinstance(w.meta_json, dict) else {}
        is_explicit_manual_lock = bool(
            mj_pre.get("manual_category_override")
            or str(getattr(w, "category_source", "") or "") == "manual"
        )
        if clean_empty_shells and is_emby_only and not is_explicit_manual_lock and str(w.asset_status or "") != "intent":
            has_real_media = any(int(r.size_bytes or 0) > 0 for r in rvs)
            if is_emby_empty_shell(
                fn0,
                media_sources_count=len(rvs) if has_real_media else 0,
                duration_seconds=int(m.duration_seconds or 0),
                has_code=bool(m.canonical_code),
                has_actresses=bool(m.actresses),
                has_studio=bool(m.studio),
                has_overview=bool((w.overview or "").strip()),
            ):
                # 非人工收藏/评分/已看时归入墓碑（可随时无损恢复或彻底清除）
                if not w.is_favorite and not w.personal_rating and not w.is_played:
                    exist_tb = session.scalar(select(Tombstone).where(Tombstone.work_id == w.work_id, Tombstone.active.is_(True)))
                    if exist_tb is None:
                        session.add(Tombstone(
                            scope="work",
                            work_id=w.work_id,
                            reason="自动隐藏 Emby 空目录/合集壳（0 字节无视频文件，未删源盘）",
                            media_type="av",
                            title_snapshot=(w.canonical_title or "")[:512],
                            year_snapshot=w.year,
                            identity_fingerprint=build_tombstone_fingerprint(w, m),
                        ))
                        stats["shells_hidden"] += 1
                    continue

        # 清洗脏演员与角色排序
        mj = dict(w.meta_json or {})
        # V3.5.2：历史从 AV 基本盘同步来的红心收藏若误标为 want，自动回正为 loved 进「作品收藏」
        if w.is_favorite and mj.get("favorite_intent") == "want":
            mj["favorite_intent"] = "loved"
        structured, clean_acts = clean_and_rank_av_people(
            mj.get("av_people") or [],
            actresses=m.actresses or [],
            title=w.canonical_title or "",
            creator_group=m.creator_group or "",
        )
        if clean_acts != list(m.actresses or []):
            m.actresses = clean_acts
            stats["actresses_cleaned"] += 1
        if structured:
            mj["av_people"] = structured

        # 回写 Work.year
        yr = _extract_year(m.release_date or "")
        if yr and not w.year:
            w.year = yr
            stats["years_filled"] += 1

        # 补写主 AV 来源 ID 以支持直接取图
        if rvs and not mj.get("av_primary_source_id"):
            r0 = next((r for r in rvs if r.availability == "current"), rvs[0])
            mj["av_primary_source_id"] = str(r0.source_id)
            mj["av_primary_item_id"] = str(r0.emby_item_id)
            if not w.emby_primary_item_id:
                w.emby_primary_item_id = str(r0.emby_item_id)
        w.meta_json = mj

        # 重新识别与分类（V3.5.64 回传持久化的源 Emby 库名与原始标签，根治重算打回 pending）
        saved_lib_name = str(mj.get("av_source_library_name") or "").strip()
        saved_tags = tuple(
            dict.fromkeys(
                str(t).strip()
                for t in [*(mj.get("av_source_tags") or ()), *(m.av_tags or ())]
                if str(t or "").strip()
            )
        )
        ident = parse_av_identity(
            fn0 or w.canonical_title or "",
            title=w.canonical_title or "",
            original_title=w.original_title or "",
            library_name=saved_lib_name,
            studio=m.studio or "",
            tags=saved_tags,
            actresses=tuple(clean_acts),
            duration_seconds=int(m.duration_seconds or 0),
        )
        ikeys = extract_av_identifiers(ident, provider_ids=mj.get("provider_ids"))
        before_cnt = len(ikeys)
        _register_av_identifiers(session, w.work_id, ikeys, now)
        stats["identifiers_added"] += before_cnt

        ver_inputs = [
            AvVersionInput(
                resource_id=str(r.resource_id),
                censor_edition=CensorEdition(r.censor_edition) if r.censor_edition in {e.value for e in CensorEdition} else CensorEdition.UNKNOWN,
                zh_sub_type=ZhSubType(r.zh_sub_type) if r.zh_sub_type in {z.value for z in ZhSubType} else ZhSubType.UNKNOWN,
                is_playable=(r.availability == "current"),
                label=r.file_name,
            )
            for r in rvs
        ]
        cls_res = classify_av_work(
            ident,
            ver_inputs,
            hide_censored_after_cracked=hide_cens,
            library_hint=saved_lib_name,
        )
        # v3.5.46 合集子条目定类不被存量重算打回待审核
        if cls_res.needs_review and ident.identity_track == "uncoded_fingerprint":
            _bs_cat = _boxset_auto_category(w)
            if _bs_cat:
                cls_res = _dc_replace(
                    cls_res, primary_category=_bs_cat,
                    version_categories=tuple(dict.fromkeys(
                        [_bs_cat, *[c for c in cls_res.version_categories
                                    if c in ("VR专区", "中文字幕")]])),
                    needs_review=False,
                )
        if ident.canonical_code and not m.canonical_code:
            m.canonical_code = ident.canonical_code
            m.identity_track = ident.identity_track
        if not getattr(w, "category_locked", False):
            if m.primary_av_category != cls_res.primary_category or list(m.version_categories or []) != list(cls_res.version_categories):
                stats["reclassified"] += 1
            m.primary_av_category = cls_res.primary_category
            w.review_status = "pending" if cls_res.needs_review else "confirmed"
        m.version_categories = list(cls_res.version_categories)
        m.av_tags = list(cls_res.av_tags)
        m.has_zh_sub = cls_res.has_zh_sub
        m.updated_at = now

    session.flush()
    return stats


def swap_av_base_source(
    session: Session,
    *,
    new_source_id: uuid.UUID,
    old_source_id: uuid.UUID | None = None,
) -> dict[str, int | str]:
    """V3.1 (P1-10) 可更换 AV 基本盘核心契约：零丢账、零重置个人状态。"""
    new_src = session.get(Source, new_source_id)
    if new_src is None:
        raise ValueError(f"新 AV 基本盘来源不存在: {new_source_id}")

    old_sources: list[Source] = []
    if old_source_id is not None:
        old_src = session.get(Source, old_source_id)
        if old_src is not None and old_src.source_id != new_source_id:
            old_sources.append(old_src)
    else:
        for s_row in session.scalars(
            select(Source).where(
                Source.default_sync_domain == SyncDomain.AV.value,
                Source.role == SourceRole.OWNED_MEDIA.value,
                Source.is_default_base.is_(True),
            )
        ).all():
            if s_row.source_id != new_source_id:
                old_sources.append(s_row)

    affected_work_ids: set[uuid.UUID] = set()
    marked_unavailable = 0
    for old_src in old_sources:
        old_src.is_default_base = False
        old_src.enabled = False
        old_src.scan_enabled = False
        old_src.playback_enabled = False
        rvs = session.scalars(
            select(ResourceVersion).where(
                ResourceVersion.source_id == old_src.source_id,
                ResourceVersion.availability == "current",
            )
        ).all()
        for rv in rvs:
            rv.availability = "unavailable"
            marked_unavailable += 1
            if rv.work_id:
                affected_work_ids.add(rv.work_id)

    now = _utcnow()
    still_playable = 0
    became_unavailable = 0
    for wid in affected_work_ids:
        any_cur = session.scalar(
            select(ResourceVersion.resource_id).where(
                ResourceVersion.work_id == wid,
                ResourceVersion.availability == "current",
            )
        ) is not None
        meta = session.get(AvWorkMeta, wid)
        w = session.get(Work, wid)
        if meta is not None:
            meta.is_playable = any_cur
            meta.updated_at = now
        if w is not None:
            w.asset_status = "owned" if any_cur else "intent"
        if any_cur:
            still_playable += 1
        else:
            became_unavailable += 1

    new_src.role = SourceRole.OWNED_MEDIA.value
    new_src.default_sync_domain = SyncDomain.AV.value
    new_src.enabled = True
    new_src.scan_enabled = True
    new_src.playback_enabled = True
    new_src.is_default_base = True
    session.flush()

    return {
        "new_source_id": str(new_src.source_id),
        "new_source_name": str(new_src.name or ""),
        "retired_sources": len(old_sources),
        "resources_marked_unavailable": marked_unavailable,
        "works_preserved": len(affected_work_ids),
        "works_still_playable": still_playable,
        "works_temporarily_unavailable": became_unavailable,
    }


# C26 / v3.5.73 客观内容形态默认横版子类（原生 16:9 横版场景/大厂横版封面）；
# 网红博主(98.4%)/中文主播(95.7%)/私拍自拍(84.8%)/国产剧情(71.4%)/探花约拍(57.4%)/成人短剧
# 实盘绝大多数为竖屏海报，移出横版集合默认采用 2:3 竖版，保留单分类手动覆盖。
DEFAULT_LANDSCAPE_AV_CATEGORIES: frozenset[str] = frozenset({
    "原生无码",
    "FC2",
    "国产传媒",
    "国产",
    "韩国 BJ",
    "欧美主播",
    "欧美成人",
    "欧美",
    "欧美厂牌",
    "欧美素人",
    "R18综艺",
    "其他精选",
})

VALID_AV_POSTER_MODES = ("smart", "landscape", "portrait")
VALID_AV_LANDSCAPE_RATIOS = ("16:9", "3:2")


def _normalize_av_display_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    d = raw if isinstance(raw, dict) else {}
    mode = str(d.get("poster_layout_mode") or "smart").strip().lower()
    if mode not in VALID_AV_POSTER_MODES:
        mode = "smart"
    ratio = str(d.get("landscape_ratio") or "16:9").strip()
    if ratio not in VALID_AV_LANDSCAPE_RATIOS:
        ratio = "16:9"
    raw_ov = d.get("category_overrides")
    overrides: dict[str, str] = {}
    if isinstance(raw_ov, dict):
        for k, v in raw_ov.items():
            kk = str(k or "").strip()
            vv = str(v or "").strip().lower()
            if kk and vv in ("landscape", "portrait"):
                overrides[kk] = vv
    return {
        "hide_censored_after_cracked": bool(d.get("hide_censored_after_cracked", False)),
        "poster_layout_mode": mode,
        "landscape_ratio": ratio,
        "category_overrides": overrides,
    }


def resolve_av_container_aspect(
    settings: dict[str, Any] | None,
    category: str = "",
) -> tuple[str, float, str]:
    """C26 容器定画幅铁律：由当前子菜单/聚合容器决定统一画幅，同一视图内 100% 一致绝不混排。

    默认（smart）按行业原生封面形态客观区分：
    - 默认横版：原生无码、FC2、国产传媒/网红/探花/私拍、主播直播、欧美成人；
    - 默认竖版（2:3）：日系封套类（有码/中字/无码流出/无码破解/日系素人）、VR专区、里番动漫、AV院线三级、成人短剧、以及聚合视图（空分类）。

    返回 (aspect_kind, aspect_ratio_float, tag_suffix):
    - ("landscape", 1.7777778, "avl169")
    - ("landscape", 1.5, "avl32")
    - ("portrait", 0.6666667, "avp23")
    """
    cfg = _normalize_av_display_settings(settings)
    mode = cfg["poster_layout_mode"]
    lratio = cfg["landscape_ratio"]
    cat = str(category or "").strip()

    if mode == "portrait":
        aspect = "portrait"
    elif mode == "landscape":
        aspect = "landscape"
    else:
        ov = cfg["category_overrides"].get(cat)
        if ov in ("landscape", "portrait"):
            aspect = ov
        elif cat in DEFAULT_LANDSCAPE_AV_CATEGORIES:
            aspect = "landscape"
        else:
            aspect = "portrait"

    if aspect == "portrait":
        return "portrait", 0.6666667, "avp23"
    if lratio == "3:2":
        return "landscape", 1.5, "avl32"
    return "landscape", 1.7777778, "avl169"


def get_av_display_settings(session: Session) -> dict[str, Any]:
    """读取 AV 展示配置（同号洗版去重 + C26 容器画幅策略）。"""
    from app.services.app_state import read_state
    data, _ = read_state(session, "av_display_settings")
    return _normalize_av_display_settings(data if isinstance(data, dict) else None)


def save_av_display_settings(
    session: Session,
    *,
    hide_censored_after_cracked: bool | None = None,
    poster_layout_mode: str | None = None,
    landscape_ratio: str | None = None,
    category_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    from app.services.app_state import merge_state
    cur = get_av_display_settings(session)
    if hide_censored_after_cracked is not None:
        cur["hide_censored_after_cracked"] = bool(hide_censored_after_cracked)
    if poster_layout_mode is not None:
        cur["poster_layout_mode"] = poster_layout_mode
    if landscape_ratio is not None:
        cur["landscape_ratio"] = landscape_ratio
    if category_overrides is not None:
        cur["category_overrides"] = category_overrides
    cfg = _normalize_av_display_settings(cur)
    merge_state(session, "av_display_settings", cfg)
    session.flush()
    return cfg


def _av_meta_ctx(m: AvWorkMeta):
    """v3.5.7 提速：每部 AV 元数据只预计算一次匹配上下文（此前每分类每部
    重建 cats/tags 集合并重复读 ORM 属性，看板 54 次分类计数约 2-4s）。"""
    cats = set(m.version_categories or [])
    if m.primary_av_category:
        cats.add(m.primary_av_category)
    return (
        cats,
        set(m.av_tags or []),
        str(m.canonical_code or "").upper(),
        str(m.studio or "").lower(),
        str(m.creator_group or "").lower(),
        m.primary_av_category,
        bool(m.has_zh_sub),
    )


def _av_ctx_matches_leaf(ctx, leaf: str, *, hide_censored_after_cracked: bool = False) -> bool:
    from app.domain.av.classifier import AV_CATEGORY_ALIASES, JP_AMATEUR_PREFIXES

    cats, tags, code_up, studio_low, group_low, primary_cat, has_zh_sub = ctx

    if leaf == "中文字幕":
        return has_zh_sub
    _NON_JP_COMMERCIAL_PRIMARY = (
        "国产传媒", "国产", "成人短剧", "网红博主", "探花约拍", "探花素人", "国产剧情", "私拍自拍", "私拍合集",
        "中文主播", "韩国 BJ", "欧美主播",
        "欧美厂牌", "欧美素人", "欧美成人", "欧美",
        "2D 里番", "3D 动漫", "里番",
        "R18综艺", "院线三级", "AV院线三级", "其他精选",
        "日系素人", "FC2", "原生无码",
    )
    if leaf == "有码":
        if hide_censored_after_cracked and bool({"无码破解", "无码流出"} & (cats | tags)):
            return False
        # 严格地区门禁：非日系主类绝不出现在「有码」
        if primary_cat in _NON_JP_COMMERCIAL_PRIMARY:
            return False
        return "有码" in cats or "有码" in tags
    if leaf in ("无码流出", "无码破解"):
        # V3.5.68 严格日系商业片地区门禁：国产私拍/网红/主播/欧美/里番/特色绝不因标题含“流出/破解”串入日系无码流出/破解
        if primary_cat in _NON_JP_COMMERCIAL_PRIMARY:
            return False
        aliases_u = set(AV_CATEGORY_ALIASES.get(leaf, (leaf,)))
        return bool(aliases_u & (cats | tags))
    if leaf == "日系素人":
        if "日系素人" in cats or "日系素人" in tags:
            return True
        return any(code_up.startswith(p + "-") for p in JP_AMATEUR_PREFIXES)
    if leaf == "韩国 BJ":
        return "韩国 BJ" in (cats | tags) or any(k in studio_low or k in group_low for k in ("bj", "afreeca", "pandatv", "韩国主播"))
    if leaf == "欧美主播":
        return "欧美主播" in (cats | tags) or any(k in studio_low or k in group_low for k in ("chaturbate", "stripchat", "cam4", "myfreecams", "欧美主播"))
    if leaf == "中文主播":
        return "中文主播" in (cats | tags) or any(k in studio_low or k in group_low for k in ("主播", "大秀", "直播"))
    aliases = set(AV_CATEGORY_ALIASES.get(leaf, (leaf,)))
    return bool(aliases & (cats | tags))


def query_av_by_category(
    session: Session,
    category: str,
    *,
    only_zh_sub: bool = False,
    only_playable: bool = False,
    hide_censored_after_cracked: bool | None = None,
) -> list[tuple[Work, AvWorkMeta]]:
    """按版本驱动分类（支持 6 一级大类及全部二级细分）查询 AV 作品。"""
    from app.domain.av.classifier import AV_CATEGORY_TREE

    if hide_censored_after_cracked is None:
        hide_censored_after_cracked = bool(get_av_display_settings(session).get("hide_censored_after_cracked"))

    group_children = {g: kids for g, kids in AV_CATEGORY_TREE}
    # C16 契约：AV 分类查询必须严格排除活跃墓碑与待审核（pending）作品
    rows = session.info.get("av_category_rows")
    if rows is None:
        from app.models.schema import Tombstone

        dead_sq = select(Tombstone.work_id).where(
            Tombstone.active.is_(True),
            Tombstone.work_id.is_not(None),
        )
        rows = session.execute(
            select(Work, AvWorkMeta)
            .join(AvWorkMeta, AvWorkMeta.work_id == Work.work_id)
            .where(
                Work.classification_state == "av",
                Work.merged_into_work_id.is_(None),
                Work.review_status != "pending",
                Work.work_id.not_in(dead_sq),
            )
        ).all()
        session.info["av_category_rows"] = rows
    out: list[tuple[Work, AvWorkMeta]] = []
    for w, m in rows:
        if only_playable and not m.is_playable:
            continue
        if only_zh_sub and not m.has_zh_sub:
            continue
        if category in group_children and group_children[category]:
            if any(
                _av_meta_matches_leaf(m, sub, hide_censored_after_cracked=hide_censored_after_cracked)
                for sub in group_children[category]
                if sub != "中文字幕"
            ):
                out.append((w, m))
        else:
            if _av_meta_matches_leaf(m, category, hide_censored_after_cracked=hide_censored_after_cracked):
                out.append((w, m))
    return out


def _av_meta_matches_leaf(m: AvWorkMeta, leaf: str, *, hide_censored_after_cracked: bool = False) -> bool:
    return _av_ctx_matches_leaf(_av_meta_ctx(m), leaf, hide_censored_after_cracked=hide_censored_after_cracked)


_AV_SERIES_FOLD_CATS = frozenset({
    "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍",
    "中文主播", "韩国 BJ", "欧美主播", "其他精选",
})
_AV_SERIES_IGNORE_STORE = frozenset({
    "", "散片", "未归组", "未知", "默认", "合集", "待归档", "00-散片", "00-待归档",
    "03-国内成人", "04-三级写真", "05-主播精选", "06-探花精选", "07-韩国主播",
    "成人短剧", "网红博主", "国产剧情", "私拍自拍", "其他精选",
})


def _extract_series_name_from_tags(av_tags, primary_cat: str = "") -> str:
    """从 AvWorkMeta.av_tags 提取有效系列名（仅限 9 个非番号分类，零读取大字段 Work.meta_json）。"""
    if str(primary_cat or "").strip() not in _AV_SERIES_FOLD_CATS:
        return ""
    for t in (av_tags or ()):
        s = str(t or "").strip()
        if s.startswith("系列:"):
            nm = s.split("系列:", 1)[1].strip()
            if nm and nm not in _AV_SERIES_IGNORE_STORE and len(nm) <= 24:
                return nm
    return ""


def count_av_categories(
    session: Session,
    categories,
    *,
    hide_censored_after_cracked: bool | None = None,
    zh_sub_group: str = "",
    fold_series: bool = True,
) -> dict[str, int]:
    """v3.5.7 / v3.5.70：一次轻量扫描算出全部 AV 一级/二级分类计数。
    v3.5.70 口径升级：fold_series=True（默认）时，同一 <tag>系列:{名称}</tag>
    在每个分类与大类内合并计为 1 部（与系列剧集折叠视觉一致），单部作品照常计 1 部。
    zh_sub_group 非空时额外返回 f"{zh_sub_group}|zh" = 该组中字数。"""
    from app.domain.av.classifier import AV_CATEGORY_TREE, AV_VIRTUAL_LIBRARIES

    if hide_censored_after_cracked is None:
        hide_censored_after_cracked = bool(get_av_display_settings(session).get("hide_censored_after_cracked"))
    wanted = list(dict.fromkeys(categories))
    cache_key = ("av_counts_all", bool(hide_censored_after_cracked), bool(fold_series))
    cached = session.info.get(cache_key)
    if cached is not None and all(c in cached for c in wanted) and (
            not zh_sub_group or f"{zh_sub_group}|zh" in cached):
        return {c: int(cached.get(c) or 0) for c in wanted} | (
            {f"{zh_sub_group}|zh": int(cached.get(f"{zh_sub_group}|zh") or 0)} if zh_sub_group else {})
    group_children = {g: kids for g, kids in AV_CATEGORY_TREE}
    all_names = list(dict.fromkeys(
        wanted + [g for g, _ in AV_CATEGORY_TREE]
        + [k for _, kids in AV_CATEGORY_TREE for k in kids]
        + list(AV_VIRTUAL_LIBRARIES)))
    leaves: set[str] = set()
    for c in all_names:
        if c in group_children and group_children[c]:
            leaves.update(k for k in group_children[c] if k != "中文字幕")
        else:
            leaves.add(c)
    from app.models.schema import Tombstone

    dead_sq = select(Tombstone.work_id).where(
        Tombstone.active.is_(True),
        Tombstone.work_id.is_not(None),
    )
    rows = session.execute(
        select(
            AvWorkMeta.version_categories, AvWorkMeta.primary_av_category,
            AvWorkMeta.av_tags, AvWorkMeta.canonical_code, AvWorkMeta.studio,
            AvWorkMeta.creator_group, AvWorkMeta.has_zh_sub,
        )
        .join(Work, Work.work_id == AvWorkMeta.work_id)
        .where(
            Work.classification_state == "av",
            Work.merged_into_work_id.is_(None),
            Work.review_status != "pending",
            Work.work_id.not_in(dead_sq),
        )
    ).all()
    counts: dict[str, int] = {c: 0 for c in all_names}
    zh_groups = {zh_sub_group} if zh_sub_group else set()
    zh_groups.add("日系 AV")
    for zg in zh_groups:
        counts[f"{zg}|zh"] = 0
    seen_series: dict[str, set[str]] = {}

    def _bump(bucket: str, series_name: str) -> None:
        if fold_series and series_name:
            sb = seen_series.setdefault(bucket, set())
            if series_name in sb:
                return
            sb.add(series_name)
        counts[bucket] += 1

    for vcats, primary_cat, atags, code, studio, group, has_zh in rows:
        cats = set(vcats or [])
        if primary_cat:
            cats.add(primary_cat)
        ctx = (cats, set(atags or []), str(code or "").upper(),
               str(studio or "").lower(), str(group or "").lower(),
               primary_cat, bool(has_zh))
        matched = {leaf for leaf in leaves
                   if _av_ctx_matches_leaf(ctx, leaf, hide_censored_after_cracked=hide_censored_after_cracked)}
        sname = _extract_series_name_from_tags(atags, primary_cat=primary_cat) if fold_series else ""
        for c in all_names:
            kids = group_children.get(c)
            if kids:
                if any(k in matched for k in kids if k != "中文字幕"):
                    _bump(c, sname)
            elif c in matched:
                _bump(c, sname)
        if has_zh:
            for zg in zh_groups:
                if any(_av_ctx_matches_leaf(ctx, k, hide_censored_after_cracked=hide_censored_after_cracked)
                       for k in group_children.get(zg, []) if k != "中文字幕"):
                    _bump(f"{zg}|zh", sname)
    session.info[cache_key] = counts
    return {c: int(counts.get(c) or 0) for c in wanted} | (
        {f"{zh_sub_group}|zh": int(counts.get(f"{zh_sub_group}|zh") or 0)} if zh_sub_group else {})


def query_av_creator_collections(session: Session) -> dict[str, list[uuid.UUID]]:
    """把碎片短视频/私拍/主播作品按 creator_group 聚合为合集卡映射。"""
    rows = session.scalars(
        select(AvWorkMeta).where(AvWorkMeta.creator_group != "")
    ).all()
    groups: dict[str, list[uuid.UUID]] = {}
    for m in rows:
        groups.setdefault(m.creator_group, []).append(m.work_id)
    return groups


def get_av_kpi_summary(session: Session) -> dict[str, int]:
    rows = session.scalars(select(AvWorkMeta)).all()
    return compute_av_kpi([(str(m.work_id), bool(m.is_playable)) for m in rows])


def get_ranked_versions_for_av_work(
    session: Session,
    work_id: uuid.UUID,
    current_category: str,
) -> list[AvVersionInput]:
    rvs = session.scalars(select(ResourceVersion).where(ResourceVersion.work_id == work_id)).all()
    vers = [
        AvVersionInput(
            resource_id=str(r.resource_id),
            censor_edition=CensorEdition(r.censor_edition) if r.censor_edition in {e.value for e in CensorEdition} else CensorEdition.UNKNOWN,
            zh_sub_type=ZhSubType(r.zh_sub_type) if r.zh_sub_type in {z.value for z in ZhSubType} else ZhSubType.UNKNOWN,
            is_playable=(r.availability == "current"),
            label=r.file_name,
        )
        for r in rvs
    ]
    return rank_av_versions_for_category(vers, current_category)
