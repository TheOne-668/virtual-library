"""墓碑回收站分类筛选、安全级联彻底清除与防复活指纹服务（C4 契约）。

核心规则：
1. 自动同步只增不减，绝不调用本模块的彻底删除；仅管理员手动触发；
2. 默认彻底清除（allow_reimport=False）：按 24 张关联子表外键安全级联删除 Work 与本地海报缓存，
   并在 tombstones 保留极轻量防复活指纹（scope="fingerprint", work_id=None），不占回收站主列表，
   下轮影视/AV 同步均拦截不复活；
3. 可选解除防复活（allow_reimport=True）：连同墓碑指纹一并删除，允许下轮同步重新入库；
4. 列表查询严格先按空间过滤再限条数，并提供原因与作品分类双维度计数。
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import delete, desc, or_, select, update
from sqlalchemy.orm import Session

from ..core import config
from ..models.schema import (
    AvWorkIdentifier,
    AvWorkMeta,
    ClassificationDecision,
    CollectionItem,
    Episode,
    ExternalId,
    Favorite,
    FavoriteSuppression,
    FileFingerprint,
    IntakeRecord,
    LegacyImportMap,
    PlaybackEvent,
    PlaybackRoutingLog,
    PosterCache,
    ResourceEpisodeLink,
    ResourceVersion,
    SubscriptionIntent,
    SyncOutbox,
    Tombstone,
    UserEpisodeState,
    UserWorkProjection,
    UserWorkState,
    WatchEvent,
    WatchState,
    Work,
    WorkSourceMembership,
    utcnow,
)
from .classifier import identity_fingerprint


def norm_title_key(title: str) -> str:
    return re.sub(r"[\s\-_:：·・'\"“”‘’()（）\[\]【】]+", "", str(title or "").strip().lower())


def tombstone_work_space(w: Work | None, tb: Tombstone | None = None) -> str:
    """墓碑条目所属空间（regular / midnight / av），列表与看板计数共用同一口径。"""
    if w is not None:
        is_av_w = (getattr(w, "classification_state", "") or "") == "av" or w.primary_category == "AV"
        is_mid_w = (not is_av_w) and (
            w.primary_category == "午夜剧场" or (getattr(w, "classification_state", "") or "") == "midnight"
        )
        return "av" if is_av_w else ("midnight" if is_mid_w else "regular")
    if tb is not None:
        fp = str(getattr(tb, "identity_fingerprint", "") or "").strip().lower()
        mt = str(getattr(tb, "media_type", "") or "").strip().lower()
        reason = str(getattr(tb, "reason", "") or "")
        if fp.startswith(("av:", "av_title:")) or mt == "av" or "av" in reason.lower():
            return "av"
        if mt == "midnight" or "午夜" in reason:
            return "midnight"
    return "regular"


def classify_tombstone_reason(reason: str) -> tuple[str, str]:
    """将墓碑原因归类为标准筛选桶，便于快捷批量清理。"""
    s = str(reason or "").strip()
    if any(k in s for k in ("空壳", "空目录", "合集壳", "目录空壳")):
        return "empty_shell", "Emby 空目录/合集壳"
    if "批量" in s:
        return "batch", "批量清理"
    if any(k in s for k in ("合并", "去重")):
        return "merged", "合并去重"
    if not s or any(k in s for k in ("手动", "删除", "回收站")):
        return "manual", "手动删除"
    return "other", "其他原因"


def build_tombstone_fingerprint(w: Work | None, av_meta: AvWorkMeta | None = None, *, fallback_title: str = "") -> str:
    """生成作品对应的防复活指纹（AV 按番号/标题，影视按 TMDB/IMDb/标题年份）。"""
    if w is None:
        nk = norm_title_key(fallback_title)
        return f"title:movie:{nk}:0" if nk else ""
    space = tombstone_work_space(w)
    if space == "av":
        code = str(getattr(av_meta, "canonical_code", "") or "").strip().upper()
        if code and not code.startswith("EPISODIC:"):
            return f"av:{code}"
        nk = norm_title_key(w.canonical_title or fallback_title)
        return f"av_title:{nk}" if nk else ""
    return identity_fingerprint(
        w.media_type,
        w.canonical_title or fallback_title,
        w.year,
        w.tmdb_id,
        w.imdb_id,
    )


def is_av_tombstoned(
    session: Session,
    *,
    canonical_code: str = "",
    title: str = "",
    work_id: uuid.UUID | None = None,
    dead_work_ids: set[uuid.UUID] | None = None,
) -> bool:
    """检查 AV 作品是否命中活跃墓碑或已彻底清除的防复活指纹。"""
    if work_id is not None:
        if dead_work_ids is not None and work_id in dead_work_ids:
            return True
        hit_w = session.scalar(
            select(Tombstone.tombstone_id).where(
                Tombstone.active.is_(True),
                Tombstone.work_id == work_id,
            )
        )
        if hit_w is not None:
            return True

    fps: list[str] = []
    code_u = str(canonical_code or "").strip().upper()
    if code_u and not code_u.startswith("EPISODIC:"):
        fps.append(f"av:{code_u}")
        norm_c = code_u.replace("-", "").replace("_", "")
        if norm_c and norm_c != code_u:
            fps.append(f"av:{norm_c}")
    nk = norm_title_key(title)
    if nk:
        fps.append(f"av_title:{nk}")
    if not fps:
        return False

    hit_fp = session.scalars(
        select(Tombstone.tombstone_id).where(
            Tombstone.active.is_(True),
            Tombstone.scope.in_(("work", "fingerprint")),
            Tombstone.identity_fingerprint.in_(fps),
        )
    ).first()
    if hit_fp is not None:
        return True

    # 兼容存量活跃 AV 墓碑尚未写 av:<code> 指纹的场景：按 AvWorkMeta 反向检查
    if code_u and not code_u.startswith("EPISODIC:"):
        hit_legacy = session.scalars(
            select(Tombstone.tombstone_id)
            .join(AvWorkMeta, AvWorkMeta.work_id == Tombstone.work_id)
            .where(
                Tombstone.active.is_(True),
                Tombstone.work_id.is_not(None),
                AvWorkMeta.canonical_code == code_u,
            )
        ).first()
        if hit_legacy is not None:
            return True
    return False


def count_active_tombstones_by_space(session: Session, amode: str) -> int:
    """看板回收站计数（仅计可恢复主列表项，排除已彻底清除的防复活指纹行）。"""
    target_space = {"exclude": "regular", "only": "midnight", "av": "av"}.get(amode)
    rows = session.execute(
        select(Tombstone, Work)
        .outerjoin(Work, Tombstone.work_id == Work.work_id)
        .where(
            Tombstone.active.is_(True),
            Tombstone.scope != "fingerprint",
        )
    ).all()
    if target_space is None:
        return len(rows)
    return sum(1 for tb, w in rows if tombstone_work_space(w, tb) == target_space)


def list_tombstones_enriched(
    session: Session,
    *,
    adult_mode: str = "all",
    limit: int = 2000,
    reason_kind: str = "",
    category: str = "",
    q: str = "",
    include_purged: bool = False,
) -> dict[str, Any]:
    """按空间精准过滤（先空间后 limit）并附带原因与分类统计。"""
    amode = str(adult_mode or "all").strip().lower()
    if amode not in ("all", "exclude", "only", "av"):
        amode = "all"
    target_space = {"exclude": "regular", "only": "midnight", "av": "av"}.get(amode)

    rows = session.execute(
        select(Tombstone, Work, AvWorkMeta)
        .outerjoin(Work, Tombstone.work_id == Work.work_id)
        .outerjoin(AvWorkMeta, AvWorkMeta.work_id == Work.work_id)
        .where(Tombstone.active.is_(True))
        .order_by(desc(Tombstone.created_at))
    ).all()

    purged_fingerprints = 0
    space_items: list[dict[str, Any]] = []
    by_reason: dict[str, int] = {}
    by_category: dict[str, int] = {}

    for tb, w, avm in rows:
        w_space = tombstone_work_space(w, tb)
        if target_space is not None and w_space != target_space:
            continue
        is_purged = (tb.scope == "fingerprint")
        if is_purged:
            purged_fingerprints += 1
            if not include_purged:
                continue

        rk, rlabel = classify_tombstone_reason(tb.reason)
        if is_purged:
            rk, rlabel = "purged_fingerprint", "已彻底清除（防复活屏蔽中）"

        code = str(getattr(avm, "canonical_code", "") or "").strip().upper()
        if not code and str(tb.identity_fingerprint or "").startswith("av:"):
            code = str(tb.identity_fingerprint or "")[3:].strip().upper()

        if w_space == "av":
            if rk == "empty_shell" and not code:
                cat_label = "空壳/未分类"
            else:
                cat_label = str(getattr(avm, "primary_av_category", "") or "未分类 AV").strip() or "未分类 AV"
        else:
            cat_label = str(getattr(w, "primary_category", "") or "").strip() or (
                "午夜剧场" if w_space == "midnight" else "未分类"
            )

        prefix = "/AV" if w_space == "av" else ("/midnight" if w_space == "midnight" else "/regular")
        poster_url = f"{prefix}/emby/Items/{w.work_id.hex}/Images/Primary?raw=1" if w is not None else ""
        title = (w.canonical_title if w else "") or getattr(tb, "title_snapshot", "") or code or ""

        item = {
            "tombstone_id": str(tb.tombstone_id),
            "scope": tb.scope,
            "is_purged_fingerprint": is_purged,
            "space": w_space,
            "work_id": str(tb.work_id) if tb.work_id else None,
            "title": title,
            "year": w.year if w else tb.year_snapshot,
            "media_type": (w.media_type if w else tb.media_type) or "",
            "primary_category": w.primary_category if w else "",
            "primary_av_category": getattr(avm, "primary_av_category", "") if avm else "",
            "canonical_code": code,
            "category_label": cat_label,
            "reason_kind": rk,
            "reason_label": rlabel,
            "poster_url": poster_url,
            "reason": tb.reason or "",
            "identity_fingerprint": tb.identity_fingerprint or "",
            "created_at": tb.created_at.isoformat() if tb.created_at else "",
        }
        space_items.append(item)
        by_reason[rk] = by_reason.get(rk, 0) + 1
        by_category[cat_label] = by_category.get(cat_label, 0) + 1

    rk_filter = str(reason_kind or "").strip()
    cat_filter = str(category or "").strip()
    kw = str(q or "").strip().lower()

    filtered: list[dict[str, Any]] = []
    for it in space_items:
        if rk_filter and rk_filter != "all" and it["reason_kind"] != rk_filter:
            continue
        if cat_filter and cat_filter != "all" and it["category_label"] != cat_filter:
            continue
        if kw:
            hay = f"{it['title']} {it['canonical_code']} {it['reason']} {it['category_label']} {it['work_id'] or ''}".lower()
            if kw not in hay:
                continue
        filtered.append(it)

    return {
        "items": filtered[: max(1, int(limit or 2000))],
        "total": len(filtered),
        "total_in_space": len(space_items),
        "purged_fingerprints": purged_fingerprints,
        "facets": {
            "by_reason": by_reason,
            "by_category": by_category,
        },
    }


def _cleanup_work_poster_files(wid: uuid.UUID, poster_cache_path: str = "") -> int:
    removed = 0
    candidates: list[Path] = []
    if poster_cache_path:
        try:
            candidates.append(Path(poster_cache_path))
        except Exception:
            pass
    hex_id = wid.hex
    for sub in ("", "regular", "midnight", "av", "backdrops", "extra_images"):
        base = config.POSTER_DIR / sub if sub else config.POSTER_DIR
        try:
            if base.is_dir():
                for fp in base.glob(f"{hex_id}*"):
                    if fp.is_file():
                        candidates.append(fp)
        except OSError:
            continue
    seen: set[str] = set()
    for fp in candidates:
        key = str(fp)
        if key in seen:
            continue
        seen.add(key)
        try:
            if fp.is_file():
                fp.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def _cascade_delete_work(
    session: Session,
    work_id: uuid.UUID,
    *,
    keep_tombstone_id: uuid.UUID | None = None,
) -> bool:
    """按全部 24 张外键子表依赖顺序安全物理删除 Work（含海报磁盘缓存）。"""
    w = session.get(Work, work_id)
    if w is None:
        return False

    pc = session.get(PosterCache, work_id)
    pc_path = str(pc.path or "") if pc is not None else ""

    ep_ids = list(session.scalars(select(Episode.episode_id).where(Episode.work_id == work_id)).all())
    rv_ids = list(session.scalars(select(ResourceVersion.resource_id).where(ResourceVersion.work_id == work_id)).all())

    # 解除其他作品指向本 work_id 的自引用合并外键
    session.execute(
        update(Work).where(Work.merged_into_work_id == work_id).values(merged_into_work_id=None)
    )

    # 1. 孙表 / 依赖 episodes 与 resource_versions 的表
    if rv_ids or ep_ids:
        conds = []
        if rv_ids:
            conds.append(ResourceEpisodeLink.resource_id.in_(rv_ids))
        if ep_ids:
            conds.append(ResourceEpisodeLink.episode_id.in_(ep_ids))
        session.execute(delete(ResourceEpisodeLink).where(or_(*conds)))
    if ep_ids:
        session.execute(delete(UserEpisodeState).where(UserEpisodeState.episode_id.in_(ep_ids)))

    for model in (SyncOutbox, PlaybackEvent, PlaybackRoutingLog, WatchEvent, LegacyImportMap):
        conds = [model.work_id == work_id]
        if ep_ids and hasattr(model, "episode_id"):
            conds.append(model.episode_id.in_(ep_ids))
        session.execute(delete(model).where(or_(*conds)))

    ff_conds = [FileFingerprint.work_id == work_id]
    if rv_ids:
        ff_conds.append(FileFingerprint.resource_id.in_(rv_ids))
    session.execute(delete(FileFingerprint).where(or_(*ff_conds)))

    # 2. Tombstone 引用清理（若需保留防复活指纹行，则先解绑外键再删其余重复墓碑）
    tb_conds = [Tombstone.work_id == work_id]
    if ep_ids:
        tb_conds.append(Tombstone.episode_id.in_(ep_ids))
    if rv_ids:
        tb_conds.append(Tombstone.resource_id.in_(rv_ids))
    tb_del = delete(Tombstone).where(or_(*tb_conds))
    if keep_tombstone_id is not None:
        tb_del = tb_del.where(Tombstone.tombstone_id != keep_tombstone_id)
    session.execute(tb_del)

    # 3. 依赖 works.work_id 的所有直接子表
    for model in (
        Episode,
        ResourceVersion,
        ExternalId,
        IntakeRecord,
        SubscriptionIntent,
        Favorite,
        CollectionItem,
        WatchState,
        PosterCache,
        WorkSourceMembership,
        UserWorkState,
        FavoriteSuppression,
        UserWorkProjection,
        AvWorkMeta,
        AvWorkIdentifier,
        ClassificationDecision,
    ):
        session.execute(delete(model).where(model.work_id == work_id))

    # 4. 删除主档 Work
    session.execute(delete(Work).where(Work.work_id == work_id))
    session.flush()
    _cleanup_work_poster_files(work_id, pc_path)
    return True


def purge_tombstones(
    session: Session,
    *,
    tombstone_ids: Iterable[str] | None = None,
    purge_filter: dict[str, Any] | None = None,
    allow_reimport: bool = False,
) -> dict[str, Any]:
    """手动单条/批量彻底清除墓碑作品。

    - allow_reimport=False（默认推荐）：级联物理删除 Work 与 24 张子表，
      仅留一条轻量防复活指纹（scope="fingerprint", work_id=None），同步不再扫回；
    - allow_reimport=True：同时删除防复活指纹，允许下次同步重新入库。
    """
    target_ids: list[uuid.UUID] = []
    if tombstone_ids:
        for raw in tombstone_ids:
            try:
                target_ids.append(uuid.UUID(str(raw)))
            except ValueError:
                continue
    elif isinstance(purge_filter, dict):
        res = list_tombstones_enriched(
            session,
            adult_mode=str(purge_filter.get("adult_mode") or "all"),
            limit=5000,
            reason_kind=str(purge_filter.get("reason_kind") or ""),
            category=str(purge_filter.get("category") or ""),
            q=str(purge_filter.get("q") or ""),
            include_purged=bool(purge_filter.get("include_purged")),
        )
        for it in res["items"]:
            try:
                target_ids.append(uuid.UUID(str(it["tombstone_id"])))
            except ValueError:
                continue

    if not target_ids:
        return {
            "ok": True,
            "purged_tombstones": 0,
            "deleted_works": 0,
            "fingerprints_kept": 0,
            "fingerprints_removed": 0,
            "allow_reimport": bool(allow_reimport),
        }

    purged_tombstones = 0
    deleted_works = 0
    fingerprints_kept = 0
    fingerprints_removed = 0

    for tid in dict.fromkeys(target_ids):
        tb = session.get(Tombstone, tid)
        if tb is None or not tb.active:
            continue
        wid = tb.work_id
        w = session.get(Work, wid) if wid is not None else None
        avm = session.get(AvWorkMeta, wid) if wid is not None else None

        if allow_reimport:
            if wid is not None:
                if _cascade_delete_work(session, wid, keep_tombstone_id=None):
                    deleted_works += 1
            else:
                session.delete(tb)
            # 若 work 已不存在（孤儿墓碑），显式删掉本条墓碑
            if session.get(Tombstone, tid) is not None:
                session.delete(tb)
            fingerprints_removed += 1
            purged_tombstones += 1
        else:
            # 保留轻量防复活指纹行，先补全快照字段并解绑外键，再级联删除 Work
            w_space = tombstone_work_space(w, tb)
            fp = tb.identity_fingerprint or build_tombstone_fingerprint(w, avm, fallback_title=tb.title_snapshot)
            if w is not None:
                tb.title_snapshot = (tb.title_snapshot or w.canonical_title or "")[:512]
                tb.year_snapshot = tb.year_snapshot if tb.year_snapshot is not None else w.year
                tb.tmdb_snapshot = tb.tmdb_snapshot or (w.tmdb_id or "")
                tb.imdb_snapshot = tb.imdb_snapshot or (w.imdb_id or "")
            tb.media_type = "av" if w_space == "av" else ("midnight" if w_space == "midnight" else (tb.media_type or (w.media_type if w else "movie")))
            tb.identity_fingerprint = fp[:256]
            tb.scope = "fingerprint"
            tb.work_id = None
            tb.episode_id = None
            tb.resource_id = None
            tb.active = True
            session.flush()

            if wid is not None:
                if _cascade_delete_work(session, wid, keep_tombstone_id=tb.tombstone_id):
                    deleted_works += 1
            fingerprints_kept += 1
            purged_tombstones += 1

    session.flush()
    return {
        "ok": True,
        "purged_tombstones": purged_tombstones,
        "deleted_works": deleted_works,
        "fingerprints_kept": fingerprints_kept,
        "fingerprints_removed": fingerprints_removed,
        "allow_reimport": bool(allow_reimport),
    }


def restore_tombstones_batch(session: Session, tombstone_ids: Iterable[str]) -> dict[str, Any]:
    """批量无损恢复未彻底清除的墓碑条目（防复活指纹行无 Work 主档不可恢复）。"""
    restored = 0
    skipped_purged = 0
    now = utcnow()
    for raw in tombstone_ids:
        try:
            tid = uuid.UUID(str(raw))
        except ValueError:
            continue
        tb = session.get(Tombstone, tid)
        if tb is None or not tb.active:
            continue
        if tb.scope == "fingerprint" or tb.work_id is None:
            skipped_purged += 1
            continue
        tb.active = False
        tb.restored_at = now
        tb.restored_by = "owner"
        restored += 1
    session.flush()
    return {"ok": True, "restored": restored, "skipped_purged": skipped_purged}
