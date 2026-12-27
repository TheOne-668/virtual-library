"""只增不减同步引擎 & 多源统一收录服务。

铁律：
1. 任何 Emby 服删片、下线、断连，绝不自动删除 Work / Episode / Favorite / Collection。
2. 仅在某媒体库完整扫描（complete=True）时，才对未见资源累加 missing_streak 并按状态机降级为 stale。
3. 活跃墓碑（Tombstone.active=True）严格拦截，防止被下轮同步或重复导入加回。
4. 剧集身份严格使用 Series 的 ProviderIds（绝不用单集 ProviderIds 当剧集 ID）。
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func, select, text

from ..connectors.emby import EmbyConnector
from ..core import config
from ..db.session import Session
from ..models.schema import (
    AuditEvent,
    Collection,
    CollectionItem,
    Episode,
    ExternalId,
    Favorite,
    IntakeRecord,
    ResourceEpisodeLink,
    ResourceVersion,
    Source,
    SourceLibrary,
    SyncLibraryRun,
    SyncRun,
    SyncRunStatus,
    Tombstone,
    WatchState,
    Work,
    utcnow,
)

_SYNC_LOCK = threading.Lock()
_log = logging.getLogger(__name__)
_ADVISORY_LOCK_KEY = 880971


def _release_advisory_lock(lock_conn) -> None:
    """释放会话级 advisory lock 并关连接（P1-3）：unlock 失败只记日志
    不抛——否则 finally 里抛错会掩盖同步主体结果/原始异常；连接关闭
    本身也会让 PG 释放会话锁，兜底不靠 unlock 成功。"""
    if lock_conn is None:
        return
    try:
        lock_conn.execute(text(f"SELECT pg_advisory_unlock({_ADVISORY_LOCK_KEY})"))
        lock_conn.commit()
    except Exception:
        _log.warning("pg_advisory_unlock 失败，靠关连接释放会话锁", exc_info=True)
    finally:
        try:
            lock_conn.close()
        except Exception:
            _log.warning("advisory lock 连接关闭失败", exc_info=True)
from .base_filter import without_base_filter
from .time_provenance import record_last_played
from .classifier import (
    apply_assessment,
    assess_midnight,
    identity_fingerprints,
    classify_work,
    dynamic_range_label,
    format_quality_summary,
    infer_source_type,
    stale_transition,
)


_AV_TOP_SERIES_FLAT_ROOTS = ("05-主播精选", "06-探花精选", "07-韩国主播")
_AV_TOP_SERIES_CN_ROOT = "03-国内成人"
_AV_TOP_SERIES_IGNORE_DIRS = frozenset({"", "00-散片", "00-待归档", "散片", "待归档", "未归组", "国产传媒"})


def _extract_top_series_from_av_path(raw_path: str) -> str:
    """v3.5.77 顶层系列文件夹最高归属铁律：
    无论某主播/系列目录下套了多少层不同艺名或不同命名的子文件夹，只要归纳到同一个顶层系列文件夹下，
    一律以该顶层文件夹名作为唯一权威系列归属（00-散片 / 00-待归档 / 国产传媒除外）。
    """
    p = str(raw_path or "").replace("\\", "/").strip()
    if not p:
        return ""
    parts = [seg.strip() for seg in p.split("/") if seg.strip()]
    if len(parts) < 3:
        return ""
    dir_parts = parts[:-1]
    for i, seg in enumerate(dir_parts):
        if seg in _AV_TOP_SERIES_FLAT_ROOTS:
            if i + 1 < len(dir_parts):
                cand = dir_parts[i + 1]
                if cand and not cand.startswith("00-") and cand not in _AV_TOP_SERIES_IGNORE_DIRS:
                    return cand
            return ""
        if seg == _AV_TOP_SERIES_CN_ROOT:
            if i + 2 < len(dir_parts):
                sub_cat = dir_parts[i + 1]
                cand = dir_parts[i + 2]
                if (
                    sub_cat
                    and not sub_cat.startswith("00-")
                    and sub_cat != "国产传媒"
                    and cand
                    and not cand.startswith("00-")
                    and cand not in _AV_TOP_SERIES_IGNORE_DIRS
                ):
                    return cand
            return ""
    return ""


def _norm_provider_id(pids: Dict[str, Any], key: str) -> str:
    if not isinstance(pids, dict):
        return ""
    for k, v in pids.items():
        if str(k).lower() == key.lower() and v:
            return str(v).strip()
    return ""


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _extract_media_metrics(item: Dict[str, Any]) -> Dict[str, Any]:
    sources = item.get("MediaSources") or []
    ms = sources[0] if isinstance(sources, list) and sources else {}
    streams = ms.get("MediaStreams") or []
    video = next((st for st in streams if isinstance(st, dict) and st.get("Type") == "Video"), {})
    path = str(ms.get("Path") or item.get("Path") or "")
    width = int(video.get("Width") or ms.get("Width") or item.get("Width") or 0)
    height = int(video.get("Height") or ms.get("Height") or item.get("Height") or 0)
    if not (width and height):
        # 源服未探出宽高时从文件名推断（2160p 文件绝不记成未知/1080p）
        import re as _re
        import urllib.parse as _up
        _t = _up.unquote(f"{path} {ms.get('Name') or ''}").lower()
        for _pat, _w, _h in ((r"2160p|\b4k\b|\buhd\b", 3840, 2160), (r"1440p", 2560, 1440),
                             (r"1080p|\bfhd\b", 1920, 1080), (r"720p", 1280, 720),
                             (r"576p", 1024, 576), (r"480p", 854, 480)):
            if _re.search(_pat, _t):
                width, height = width or _w, height or _h
                break
    dyn = dynamic_range_label(video.get("VideoRange") or video.get("VideoRangeType") or "")
    src_type = infer_source_type(path or str(ms.get("Name") or ""))
    return {
        "media_source_id": str(ms.get("Id") or item.get("Id") or ""),
        "path_hash": hashlib.sha256(path.encode("utf-8")).hexdigest()[:32] if path else "",
        "file_name": path.rsplit("/", 1)[-1][:1024] if path else str(ms.get("Name") or "")[:1024],
        "container": str(ms.get("Container") or "")[:32],
        "size_bytes": int(ms.get("Size") or 0),
        "bitrate": int(ms.get("Bitrate") or video.get("BitRate") or 0),
        "width": width,
        "height": height,
        "video_codec": str(video.get("Codec") or (
            "hevc" if __import__("re").search(r"hevc|h\.?265|x265", path.lower())
            else "h264" if __import__("re").search(r"h\.?264|avc|x264", path.lower())
            else "av1" if "av1" in path.lower() else ""))[:32],
        "dynamic_range": dyn,
        "source_type": src_type,
        "quality_summary": format_quality_summary(width, height, src_type, dyn),
    }


def _extract_rich_meta(item: Dict[str, Any]) -> Dict[str, Any]:
    """提取完整展示元信息：评分、分级、上映/完结日期、连载状态、片长、出品方、演职员表。"""
    people_out = []
    for p in (item.get("People") or [])[:16]:
        if isinstance(p, dict) and p.get("Name"):
            entry = {
                "Name": str(p.get("Name")),
                "Role": str(p.get("Role") or ""),
                "Type": str(p.get("Type") or "Actor"),
            }
            if p.get("Id"):
                entry["SourcePersonId"] = str(p["Id"])
            if p.get("PrimaryImageTag"):
                entry["SourceImageTag"] = str(p["PrimaryImageTag"])
            people_out.append(entry)
    studios_out = []
    for st in (item.get("Studios") or [])[:8]:
        if isinstance(st, dict) and st.get("Name"):
            studios_out.append({"Name": str(st.get("Name"))})
    meta: Dict[str, Any] = {}
    if item.get("CriticRating") is not None:
        meta["critic_rating"] = item.get("CriticRating")
    if item.get("OfficialRating"):
        meta["official_rating"] = str(item.get("OfficialRating"))
    if item.get("PremiereDate"):
        meta["premiere_date"] = str(item.get("PremiereDate"))
    if item.get("DateCreated"):
        meta["date_created"] = str(item.get("DateCreated"))
    if item.get("AirDays"):
        meta["air_days"] = [str(x) for x in item.get("AirDays") if x]
    if item.get("AirTime"):
        meta["air_time"] = str(item.get("AirTime"))
    if item.get("EndDate"):
        meta["end_date"] = str(item.get("EndDate"))
    if item.get("Status"):
        meta["status"] = str(item.get("Status"))
    if item.get("RunTimeTicks"):
        meta["runtime_ticks"] = int(item.get("RunTimeTicks"))
    if item.get("Tags"):
        meta["tags"] = [str(x) for x in item.get("Tags") or [] if x][:20]
    if item.get("Taglines"):
        meta["taglines"] = [str(x) for x in item.get("Taglines") if x][:3]
    if studios_out:
        meta["studios"] = studios_out
    if people_out:
        meta["people"] = people_out
    return meta


def _find_or_create_work(
    session,
    *,
    media_type: str,
    title: str,
    original_title: str = "",
    year: Optional[int] = None,
    overview: str = "",
    rating: Optional[float] = None,
    genres: Optional[List[str]] = None,
    origin_country: Optional[List[str]] = None,
    meta_json: Optional[Dict[str, Any]] = None,
    tmdb_id: str = "",
    imdb_id: str = "",
    douban_id: str = "",
    library_name: str = "",
    emby_item_id: str = "",
    source_key: str = "",
    intake_kind: str = "emby_library",
    intake_label: str = "",
    asset_status: str = "owned",
    dead_work_ids: Optional[set] = None,
    erotic_source_new_only: bool = False,
    source_name: str = "",
) -> Tuple[Optional[Work], bool]:
    """按 TMDB > IMDb > EmbyItemId > (标题+年份+类型) 查找或新建永久 Work。

    若命中的作品已在活跃墓碑中，返回 (None, False) 严格拦截不加回！
    """
    # 年份派生：Emby 未回 ProductionYear 时用首映日期年份兜底（v2.4.51 年份不显示修复）
    try:
        year = int(year) if year else None
    except (TypeError, ValueError):
        year = None
    if year is None:
        _prem = str((meta_json or {}).get("premiere_date") or "")
        if len(_prem) >= 4 and _prem[:4].isdigit():
            year = int(_prem[:4])
    work: Optional[Work] = None

    def _id_conflict(cand: Work) -> bool:
        """远程带 TMDB/IMDb 时与候选已有 ID 冲突（两边都有且不同）。"""
        if tmdb_id and cand.tmdb_id and str(cand.tmdb_id).strip() != str(tmdb_id).strip():
            return True
        if imdb_id and cand.imdb_id and str(cand.imdb_id).strip().lower() != str(imdb_id).strip().lower():
            return True
        return False

    # scalars().first()：存量同 TMDB/IMDb 多部不抛 MultipleResultsFound（P0-3）
    if tmdb_id:
        work = session.scalars(
            select(Work).where(Work.tmdb_id == tmdb_id, Work.media_type == media_type, Work.merged_into_work_id.is_(None))
        ).first()
    if work is None and tmdb_id:
        # v3.5.48 TMDB 重复条目别名：人工确认同一作品合并后，源 TMDB ID
        # 以 is_primary=False 别名行挂在主档 external_ids。后续同步带别名
        # ID 进来必须命中主档，否则会按新 ID 再拆出一部重复作品。
        _alias = session.scalars(
            select(ExternalId).where(
                ExternalId.provider == "tmdb",
                ExternalId.external_id == str(tmdb_id),
                ExternalId.is_primary.is_(False),
            )
        ).all()
        for _ex in _alias:
            _cand = session.get(Work, _ex.work_id)
            if _cand is not None and _cand.merged_into_work_id is None \
                    and _cand.media_type == media_type:
                work = _cand
                break
    if work is None and imdb_id:
        cand = session.scalars(
            select(Work).where(Work.imdb_id == imdb_id, Work.media_type == media_type, Work.merged_into_work_id.is_(None))
        ).first()
        # IMDb 命中但 TMDB 冲突：不是同一部，不合并（继续走标题/新建）
        if cand is not None and not _id_conflict(cand):
            work = cand
    if work is None and emby_item_id:
        ext = session.scalars(
            select(ExternalId).where(
                ExternalId.provider == "emby",
                ExternalId.external_id == emby_item_id,
                ExternalId.source_key == source_key,
            )
        ).first()
        if ext:
            cand = session.get(Work, ext.work_id)
            # v2.5.48 合并口径：EmbyItemId 命中也须校验官方 ID，
            # 同条目 ID 被复用/错绑且 TMDB/IMDb 不同绝不合并。
            if cand is not None and cand.merged_into_work_id is None \
                    and not _id_conflict(cand):
                work = cand
    if work is None and title and year is not None:
        stmt = select(Work).where(
            Work.canonical_title == title,
            Work.media_type == media_type,
            Work.merged_into_work_id.is_(None),
        )
        if year is not None:
            stmt = stmt.where(Work.year == year)
        # P0-3 标题回退须校验 ID 不冲突：同名同年但 TMDB/IMDb 不同是
        # 不同作品，跳过冲突候选（全冲突则新建），绝不误合并。
        for cand in session.scalars(stmt).all():
            if not _id_conflict(cand):
                work = cand
                break

    # 墓碑拦截：手动删除过的作品绝不自动加回
    if work is not None and dead_work_ids and work.work_id in dead_work_ids:
        return None, False
    # v2.5.77 / C4 墓碑身份指纹：换服/无 TMDB 新身份/已彻底清除防复活指纹均拦截
    _fps = identity_fingerprints(media_type, title, year, tmdb_id, imdb_id)
    if _fps:
        _hit = session.scalars(select(Tombstone.tombstone_id).where(
            Tombstone.active.is_(True),
            Tombstone.scope.in_(("work", "fingerprint")),
            Tombstone.identity_fingerprint.in_(_fps))).first()
        if _hit:
            return None, False

    created = False
    now = utcnow()
    cat, cat_src = classify_work(
        media_type=media_type,
        title=title or "",
        library_name=library_name or "",
        genres=genres or [],
        origin_country=origin_country or [],
        original_title=original_title or title or "",
        official_rating=str((meta_json or {}).get("official_rating") or ""),
        tags=list((meta_json or {}).get("tags") or []),
    )
    _assess = assess_midnight(
        genres=genres or [], tags=list((meta_json or {}).get("tags") or []),
        official_rating=str((meta_json or {}).get("official_rating") or ""),
        library_name=library_name or "", source_name=source_name or "",
        curated_midnight=bool((meta_json or {}).get("nude_curated") or (meta_json or {}).get("midnight_intake")),
        source_midnight=bool((meta_json or {}).get("source_midnight")))
    # v2.5.93 只持久化策展级强信号：策展午夜库/露点标签/人工策展标记才写
    # source_midnight。分级单独命中（裸 III）、情色体裁单独命中、通用成人
    # 库名只是弱信号待审核，绝不写成持久强信号（《灵笼》混午夜根因）。
    if any(s.get("kind") in ("curated_library", "nude_tag", "curated_midnight")
           and s.get("level") == "strong" for s in (_assess.get("signals") or [])):
        meta_json = dict(meta_json or {})
        meta_json["source_midnight"] = True
    # 弱信号 pending 时展示分类仍按普通分类算（不进午夜正式库），
    # 但模式过滤凭 review_status=pending 不进常规。
    if _assess["classification_state"] != "midnight" and cat == "午夜剧场":
        cat, cat_src = classify_work(
            media_type=media_type, title=title or "", genres=genres or [],
            origin_country=origin_country or [],
            original_title=original_title or title or "",
            official_rating=str((meta_json or {}).get("official_rating") or ""))
        if cat == "午夜剧场":
            cat = "其他电影" if media_type == "movie" else "其他剧集"

    if work is None:
        work = Work(
            media_type=media_type,
            canonical_title=title or "未命名",
            original_title=original_title or title or "",
            sort_title=(title or "").lower()[:512],
            year=year,
            overview=overview or "",
            rating=rating,
            genres=list(genres or []),
            origin_country=list(origin_country or []),
            meta_json=dict(meta_json or {}),
            tmdb_id=tmdb_id,
            imdb_id=imdb_id,
            douban_id=douban_id,
            identity_status="confirmed" if tmdb_id else "provisional",
            primary_category=("午夜剧场" if _assess["classification_state"] == "midnight" else cat),
            category_source=cat_src,
            classification_state=_assess["classification_state"],
            review_status=_assess["review_status"],
            classification_evidence=_assess,
            asset_status=asset_status,
            emby_primary_item_id=emby_item_id,
            intake_tags=[intake_label] if intake_label else [],
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add(work)
        session.flush()
        created = True
    else:
        work.last_seen_at = now
        if year and not work.year:
            work.year = year
        if overview and not work.overview:
            work.overview = overview
        if rating is not None and work.rating is None:
            work.rating = rating
        _is_av_axis = (getattr(work, "classification_state", "") == "av"
                       or work.primary_category == "AV")
        _meta_filled = False
        if genres and not work.genres and not _is_av_axis:
            work.genres = list(genres); _meta_filled = True
        if origin_country and not work.origin_country:
            work.origin_country = list(origin_country); _meta_filled = True
        if _meta_filled and not work.category_locked:
            # 出品地/体裁后补齐时重算一级分类，避免入库时无出品地按中文原名误归华语后永久 stale
            _cat, _src = classify_work(
                media_type=work.media_type,
                title=work.canonical_title or "",
                genres=work.genres or [],
                origin_country=work.origin_country or [],
                original_title=work.original_title or work.canonical_title or "",
                official_rating=str((work.meta_json or {}).get("official_rating") or ""),
                is_erotic=(work.primary_category == "午夜剧场"
                           or bool((work.meta_json or {}).get("source_midnight"))),
            )
            work.primary_category = _cat
            work.category_source = _src
        if meta_json:
            merged_meta = dict(work.meta_json or {})
            for mk, mv in meta_json.items():
                if mv not in (None, "", []):
                    if mk == "people" and isinstance(mv, list):
                        # 同步覆盖演职表时保留已回填的 TMDB 人物 ID / 头像路径
                        old_by_name = {
                            str(op.get("Name")): op
                            for op in (merged_meta.get("people") or [])
                            if isinstance(op, dict) and op.get("Name")
                        }
                        for np_ in mv:
                            if isinstance(np_, dict):
                                op = old_by_name.get(str(np_.get("Name"))) or {}
                                for keep in ("TmdbPersonId", "ProfilePath"):
                                    if op.get(keep) and not np_.get(keep):
                                        np_[keep] = op[keep]
                    merged_meta[mk] = mv
            work.meta_json = merged_meta
        if tmdb_id and not work.tmdb_id:
            work.tmdb_id = tmdb_id
            work.identity_status = "confirmed"
        if imdb_id and not work.imdb_id:
            work.imdb_id = imdb_id
        if douban_id and not work.douban_id:
            work.douban_id = douban_id
        if emby_item_id and not work.emby_primary_item_id:
            work.emby_primary_item_id = emby_item_id
        _manual_override = bool((work.meta_json or {}).get("manual_category_override"))
        _bulk_lock = bool(work.category_locked and work.category_source == "manual"
                          and not _manual_override)
        # v2.5.77 两轴：单部手动锁定绝对优先；批量未核实锁定遇强/中信号可纠正；
        # 弱信号 pending 不进常规、不自动午夜；服名只是弱信号。
        if _manual_override:
            apply_assessment(work, _assess, manual_single=True)
        elif _is_av_axis:
            pass  # v3.5.29：AV 两轴不被影视同步评估翻回常规/午夜
        elif _assess["classification_state"] == "midnight" or _assess["review_status"] == "pending":
            apply_assessment(work, _assess, bulk_lock=_bulk_lock)
        elif not work.category_locked and work.primary_category in ("未分类", "其他电影", "其他剧集") and cat not in ("未分类", "其他电影", "其他剧集"):
            work.primary_category = cat
            work.category_source = cat_src
            work.classification_state = "normal"
            work.review_status = "confirmed"
            work.classification_evidence = _assess
        if asset_status == "owned":
            work.asset_status = "owned"
        if intake_label:
            tags = list(work.intake_tags or [])
            if intake_label not in tags:
                tags.append(intake_label)
                work.intake_tags = tags

    # 登记外部 ID（幂等）
    for prov, scope, ext_val, skey in (
        ("tmdb", media_type, tmdb_id, ""),
        ("imdb", media_type, imdb_id, ""),
        ("douban", media_type, douban_id, ""),
        ("emby", media_type, emby_item_id, source_key),
    ):
        if not ext_val:
            continue
        exists = session.scalars(
            select(ExternalId.id).where(
                ExternalId.provider == prov,
                ExternalId.provider_scope == scope,
                ExternalId.external_id == ext_val,
                ExternalId.source_key == skey,
            )
        ).first()
        if not exists:
            session.add(
                ExternalId(
                    work_id=work.work_id,
                    provider=prov,
                    provider_scope=scope,
                    external_id=ext_val,
                    source_key=skey,
                )
            )

    # 登记来源轨迹
    ikey = f"{intake_kind}:{source_key or intake_label or 'default'}"
    ir = session.scalars(
        select(IntakeRecord).where(
            IntakeRecord.work_id == work.work_id,
            IntakeRecord.intake_kind == intake_kind,
            IntakeRecord.intake_key == ikey,
        )
    ).first()
    if ir:
        ir.last_seen_at = now
    else:
        session.add(
            IntakeRecord(
                work_id=work.work_id,
                intake_kind=intake_kind,
                intake_key=ikey,
                label=intake_label or intake_kind,
            )
        )
    return work, created


def _fav_optout(work: Work) -> bool:
    """用户在 VL 手动取消过收藏（rating_fav_optout）：同步不强行加回（P1-4）。"""
    meta = work.meta_json if isinstance(work.meta_json, dict) else {}
    return bool(meta.get("rating_fav_optout"))


def _played_clear_allowed(remote_last, vl_last) -> bool:
    """Played ticks=0 清断点门控（P0-2）：仅远程 LastPlayedDate >=
    VL last_played_at 才清；远程无时间不清，VL 无时间视为最旧。"""
    if remote_last is None:
        return False
    if vl_last is None:
        return True
    vl = vl_last if vl_last.tzinfo else vl_last.replace(tzinfo=timezone.utc)
    return remote_last >= vl



def _is_blocked_fake_last(work, dt) -> bool:
    """v2.5.74：已扫修的同步冒充假观看时间防回流（源服被污染后拉回）。"""
    if dt is None or work is None:
        return False
    meta = getattr(work, "meta_json", None)
    if not isinstance(meta, dict):
        return False
    for raw in meta.get("blocked_fake_last_played") or []:
        try:
            from datetime import datetime as _dt
            b = _dt.fromisoformat(str(raw).replace("Z", "+00:00"))
            if abs(((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)) - (b if b.tzinfo else b.replace(tzinfo=timezone.utc))).total_seconds()) < 2:
                return True
        except Exception:
            continue
    return False

def _apply_emby_userdata(session, work: Work, ud: Dict[str, Any]) -> None:
    """只增不减合并源 Emby 的历史收藏与观看状态（绝不覆盖掉本地已有的收藏/已看）。"""
    if not isinstance(ud, dict) or not ud:
        return
    is_av_work = getattr(work, "classification_state", "") == "av" or work.primary_category == "AV"
    if ud.get("IsFavorite") and not (_fav_optout(work) and not work.is_favorite):
        work.is_favorite = True
        if is_av_work:
            # V3.5.2：AV 基本盘红心收藏直接进入「作品收藏（loved）」，不再标成 want 隐藏
            mj = dict(work.meta_json or {}) if isinstance(work.meta_json, dict) else {}
            mj["favorite_intent"] = "loved"
            work.meta_json = mj
        else:
            from .watch_queue import ensure_want_intent
            ensure_want_intent(work)  # v2.5.90 外服播放器收藏=want 想看，不降级 loved
        if not session.get(Favorite, work.work_id):
            session.add(Favorite(work_id=work.work_id, note="同步自源 Emby 收藏"))
    if ud.get("Played"):
        work.is_played = True
        lp = _parse_iso_dt(ud.get("LastPlayedDate"))
        if _is_blocked_fake_last(work, lp):
            lp = None
        vl_last_before = work.last_played_at
        ticks = int(ud.get("PlaybackPositionTicks") or 0)
        if ticks <= 0:
            # P0-2：远程已看不新于 VL 断点时不清断点/观看状态
            if _played_clear_allowed(lp, vl_last_before):
                work.playback_position_ticks = 0
                session.merge(WatchState(work_id=work.work_id, status="watched", progress_seconds=0))
        elif _played_clear_allowed(lp, vl_last_before):
            # 已看完又重看中：远程更新才承接其断点，不清零
            work.playback_position_ticks = ticks
        _vl_aware = vl_last_before
        if _vl_aware is not None and _vl_aware.tzinfo is None:
            _vl_aware = _vl_aware.replace(tzinfo=timezone.utc)
        if lp:
            record_last_played(work, lp, "emby")
    else:
        ticks = int(ud.get("PlaybackPositionTicks") or 0)
        if ticks > 0:
            # v3.5.28 远程在看中（Played=False+断点）清存量已看标记，
            # 此前只增不减致虚拟服 Resume 过滤掉真在看的作品
            work.is_played = False
            # V3.5.60 即使断点相同，只要上游带有真实 LastPlayedDate 也交由
            # record_last_played 按出处权重升级（可覆盖 sync 伪时间、绝不编造）
            lp = _parse_iso_dt(ud.get("LastPlayedDate"))
            if _is_blocked_fake_last(work, lp):
                lp = None
            if lp:
                record_last_played(work, lp, "emby")
        if ticks > 0 and ticks > int(work.playback_position_ticks or 0):
            work.playback_position_ticks = ticks
            session.merge(WatchState(work_id=work.work_id, status="watching", progress_seconds=ticks // 10_000_000))


@without_base_filter
def sync_emby_source(source_name: str = config.SOURCE_NAME, trigger: str = "manual",
                     source_id: Optional[str] = None) -> Dict[str, Any]:
    """完整同步指定 Emby 源（只增不减、Series 级 TMDB 身份、合并历史收藏/已看、互斥防死锁）。"""
    if not _SYNC_LOCK.acquire(blocking=False):
        return {"status": "skipped", "reason": "sync already running"}
    try:
        return _sync_emby_source_inner(source_name=source_name, trigger=trigger,
                                       source_id=source_id)
    except Exception as exc:  # v2.4.47：锁前/落库异常也转 error 结果，不穿透 worker/前端
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}", "source": source_name}
    finally:
        _SYNC_LOCK.release()


def _connector_for_source(source_name: str, source_id: Optional[str] = None):
    """SYNC-02（v2.5.21）：按目标源建连接，外部 full 源绝不回落基本盘。

    基本盘（SOURCE_NAME）用配置地址/Key；外部源用其 base_url 与
    config_json.access_token，缺凭据直接报错 fail-closed。"""
    if source_name == config.SOURCE_NAME and not source_id:
        return EmbyConnector()
    with Session() as s:
        src = None
        if source_id:
            try:
                src = s.get(Source, uuid.UUID(str(source_id)))
            except Exception:
                src = None
        if src is None:
            src = s.scalars(select(Source).where(Source.name == source_name)).first()
        if src is None:
            if source_name == config.SOURCE_NAME:
                return EmbyConnector()
            raise ValueError(f"同步源不存在：{source_name}")
        if src.name == config.SOURCE_NAME:
            return EmbyConnector()
        cfg = dict(src.config_json or {})
        host = (src.base_url or "").strip()
        from .provider_credentials import resolve_access_token
        tok = resolve_access_token(cfg)
        if not host or not tok:
            raise ValueError(f"外部源「{src.name}」缺少地址或登录凭据，已拒绝同步（不回落基本盘）")
        from .stream_resolver import line_mode_for_base, line_route_key
        return EmbyConnector(host=host, apikey=tok,
                             route_mode=line_mode_for_base(src, host),
                             route_key=line_route_key(str(src.source_id), host))


def _classify_av_boxsets_by_children(s, conn, source_id, lib_id: str,
                                     emby_uid: str, stats: Dict[str, Any]) -> None:
    """v3.5.46 AV 合集按子条目自动分类（今后同类自动生效）。

    合集本身无番号、八步漏斗判不了恒进待审核。同步合集库时只处理
    已入账、未人工锁定的合集（不新建空壳）：拉子条目，子条目分类
    （VL 既有分类优先，子条目身份分类兜底）+ 整理路径目录一致才
    确认归类，混合合集保留待审核。已自动定类的每轮复投，子条目
    变化可更新；人工锁/手动改空间绝不覆盖。
    """
    from pathlib import PurePosixPath

    from ..domain.av.classifier import classify_av_work
    from ..domain.av.identity import parse_av_identity
    from ..infra.av_store import apply_av_boxset_child_classification
    from ..models.schema import AvWorkMeta

    try:
        boxsets, _, _ok = conn.iter_library_items(
            lib_id, "BoxSet", fields="ChildCount", user_id=emby_uid)
    except Exception:
        _log.warning("AV 合集库拉取失败，跳过子条目自动分类", exc_info=True)
        return
    applied = 0
    for bs in boxsets:
        bs_id = str(bs.get("Id") or "")
        if not bs_id:
            continue
        rv = s.scalars(
            select(ResourceVersion).where(
                ResourceVersion.source_id == source_id,
                ResourceVersion.emby_item_id == bs_id,
            )
        ).first()
        if rv is None or rv.work_id is None:
            continue  # 未入账合集不新建空壳
        work = s.get(Work, rv.work_id)
        if work is None or getattr(work, "category_locked", False):
            continue
        if bool((work.meta_json or {}).get("manual_category_override")):
            continue
        # 墓碑隐藏的合集空壳不分类、不复活
        if s.scalars(
            select(Tombstone).where(
                Tombstone.work_id == work.work_id, Tombstone.active.is_(True))
        ).first() is not None:
            continue
        already_auto = bool((work.meta_json or {}).get("av_boxset_child_category"))
        if work.review_status != "pending" and not already_auto:
            continue
        # 已自动定类且子条目数未变：不重复拉子条目复投
        _ev = (work.meta_json or {}).get("av_boxset_child_evidence") or {}
        if already_auto and int(_ev.get("child_total") or 0) > 0 \
                and int(_ev.get("child_total") or 0) == int(bs.get("ChildCount") or 0):
            continue
        try:
            data = conn.get("/Items", ParentId=bs_id, Fields="Path", Limit=200)
        except Exception:
            _log.warning("AV 合集子条目拉取失败 bs=%s", bs_id, exc_info=True)
            continue
        child_cats: list[str] = []
        child_paths: list[str] = []
        for child in data.get("Items") or []:
            cpath = str(child.get("Path") or "")
            if cpath:
                child_paths.append(cpath)
            cat = ""
            crv = s.scalars(
                select(ResourceVersion).where(
                    ResourceVersion.source_id == source_id,
                    ResourceVersion.emby_item_id == str(child.get("Id") or ""),
                )
            ).first()
            if crv is not None and crv.work_id is not None and crv.work_id != work.work_id:
                cmeta = s.get(AvWorkMeta, crv.work_id)
                cwork = s.get(Work, crv.work_id)
                if cmeta is not None and cwork is not None and cwork.review_status == "confirmed":
                    cat = str(cmeta.primary_av_category or "")
            if not cat and cpath:
                fname = PurePosixPath(cpath.replace("\\", "/")).name
                ident = parse_av_identity(fname, title=str(child.get("Name") or ""))
                cat = classify_av_work(ident, []).primary_category
            if cat:
                child_cats.append(cat)
        if not child_cats and not child_paths:
            continue
        res = apply_av_boxset_child_classification(
            s, work, child_cats, child_paths,
            child_total=len(data.get("Items") or []))
        if res.get("applied"):
            applied += 1
    if applied:
        stats["av_boxset_auto_classified"] = int(stats.get("av_boxset_auto_classified") or 0) + applied
        _log.info("AV 合集按子条目自动分类 %d 部", applied)


def _sync_emby_source_inner(source_name: str = config.SOURCE_NAME, trigger: str = "manual",
                            source_id: Optional[str] = None) -> Dict[str, Any]:
    started = time.time()
    conn = _connector_for_source(source_name, source_id)
    lock_conn = None
    try:
        with Session() as s:
            # 跨进程互斥（使用独立连接持有 PG 咨询锁，finally 必然释放）
            if s.bind and s.bind.dialect.name == "postgresql":
                lock_conn = s.bind.connect()
                got = lock_conn.execute(
                    text(f"SELECT pg_try_advisory_lock({_ADVISORY_LOCK_KEY})")).scalar()
                # P1-3：拿到（或没拿到）即 commit 脱离事务——会话级锁
                # 不随事务结束释放，但连接不能整场同步挂 idle-in-transaction
                # （占事务快照/挡 vacuum、连接池回收时还可能误杀）。
                lock_conn.commit()
                if not got:
                    lock_conn.close()
                    lock_conn = None
                    conn.close()
                    return {"status": "skipped", "reason": "sync running in another process"}
            source = None
            if source_id:
                try:
                    source = s.get(Source, uuid.UUID(str(source_id)))
                except Exception:
                    source = None
            if source is None:
                source = s.scalars(select(Source).where(Source.name == source_name)).first()
            if not source:
                source = Source(kind="emby", name=source_name, base_url=config.EMBY_NEW_HOST, enabled=True)
                s.add(source)
                s.commit()
            from ..infra.source_calibrator import enforce_phase1_porn_disabled

            enforce_phase1_porn_disabled(s)
            if not source.enabled:
                _release_advisory_lock(lock_conn)
                lock_conn = None
                conn.close()
                return {"status": "skipped", "reason": "source disabled"}
            if not getattr(source, "scan_enabled", True) or str(source.role or "") in ("provider_stream", "integration"):
                _release_advisory_lock(lock_conn)
                lock_conn = None
                conn.close()
                return {"status": "skipped", "reason": f"source role/scan disallowed ({source.role})"}
            source_default_domain = str(getattr(source, "default_sync_domain", "film") or "film")
            source_role = str(getattr(source, "role", "") or "")
            run = SyncRun(source_id=source.source_id, trigger=trigger, dry_run=False, status=SyncRunStatus.RUNNING.value)
            s.add(run)
            s.commit()
            run_id = run.run_id
            source_id = source.source_id
    except Exception:
        # v2.4.47：锁获取后、主体 try 前异常也必须 unlock+close，
        # 否则会话级咨询锁被连接池扣住，后续同步全 skipped 直到 pool_recycle
        _release_advisory_lock(lock_conn)
        try:
            conn.close()
        except Exception:
            pass
        raise

    stats: Dict[str, Any] = {
        "source": source_name,
        "works_created": 0,
        "works_seen": 0,
        "episodes_created": 0,
        "resources_upserted": 0,
        "tombstone_skipped": 0,
        "stale_marked": 0,
        "favorites_synced": 0,
        "played_synced": 0,
        "libraries": [],
    }
    error = ""
    all_complete = True
    seen_resource_ids: set = set()
    seen_av_emby_item_ids: set = set()
    complete_library_ids: set = set()  # SYNC-03：仅完整扫描的启用库可推进 stale
    touched_tv_works: set = set()

    try:
        emby_uid = conn.primary_user_id()
        libs = conn.libraries()
        with Session() as s:
            dead_works = set(
                s.scalars(
                    select(Tombstone.work_id).where(
                        Tombstone.active.is_(True), Tombstone.scope == "work", Tombstone.work_id.is_not(None)
                    )
                ).all()
            )
            now = utcnow()
            for lib in libs:
                lib_id = str(lib.get("ItemId") or "")
                lib_name = str(lib.get("Name") or "")
                ctype = str(lib.get("CollectionType") or "")
                if not lib_id:
                    continue
                slib = s.scalars(
                    select(SourceLibrary).where(
                        SourceLibrary.source_id == source_id, SourceLibrary.emby_library_id == lib_id
                    )
                ).first()
                if not slib:
                    slib = SourceLibrary(
                        source_id=source_id, emby_library_id=lib_id, name=lib_name, collection_type=ctype
                    )
                    s.add(slib)
                    s.flush()
                if not slib.enabled:
                    continue

                # V3.1 库级大域分流（film / av / ignore）：飞牛 AV 基本盘直进 av_store 四轨管道
                from ..domain.auth.sync_domain import resolve_library_sync_domain
                from ..domain.types import SyncDomain

                eff_domain = resolve_library_sync_domain(
                    source_default_domain, getattr(slib, "sync_domain", None)
                )
                if eff_domain == SyncDomain.IGNORE:
                    continue
                if eff_domain == SyncDomain.AV:
                    from pathlib import PurePosixPath
                    from ..domain.av.identity import is_emby_empty_shell
                    from ..infra.av_store import AvIngestPayload, get_av_display_settings, ingest_av_item

                    # 合集/播放列表虚拟库不作影片入库（防 BoxSet 空壳误入）；
                    # v3.5.46 合集库改走子条目自动分类：已入账待审核合集
                    # 按子条目证据定类，混合保留待审核，不新建空壳。
                    if str(ctype or "").strip().lower() in ("boxsets", "collections"):
                        _classify_av_boxsets_by_children(
                            s, conn, source_id, lib_id, emby_uid, stats)
                        continue
                    if str(ctype or "").strip().lower() == "playlists":
                        continue

                    _av_hide_cens = bool(get_av_display_settings(s).get("hide_censored_after_cracked"))
                    av_items, _, ok_av = conn.iter_library_items(
                        lib_id,
                        "Movie,Video",
                        fields="ProviderIds,MediaSources,Path,Tags,TagItems,Genres,GenreItems,Studios,People,PremiereDate,RunTimeTicks,OriginalTitle,Overview,DateCreated,CommunityRating,ImageTags",
                        user_id=emby_uid,
                    )
                    lib_ok = bool(ok_av)
                    for item in av_items:
                        raw_path = str(item.get("Path") or "")
                        norm_p = raw_path.replace("\\", "/")
                        pp = PurePosixPath(norm_p) if norm_p else None
                        fname = (pp.name if pp and pp.name else str(item.get("Name") or "")).strip()
                        folder = (pp.parent.name if pp and str(pp.parent) not in ("", ".") else "").strip()
                        ms_list = item.get("MediaSources") or []
                        ms0 = ms_list[0] if ms_list and isinstance(ms_list[0], dict) else {}
                        ticks = int(item.get("RunTimeTicks") or ms0.get("RunTimeTicks") or 0)
                        dur_sec = int(ticks // 10_000_000) if ticks > 0 else 0
                        raw_people = tuple(
                            p for p in (item.get("People") or [])
                            if isinstance(p, dict) and str(p.get("Name") or "").strip()
                        )
                        studios = item.get("Studios") or []
                        studio_name = str(studios[0].get("Name") or "") if studios and isinstance(studios[0], dict) else ""

                        # V3.5 空壳拦截：过滤 Emby 合集/目录/无视频流伪条目
                        # 过滤 Emby 虚拟合集/无实体空壳：仅有真实视频文件（Size>0 或带视频后缀）的 MediaSource 才视为有效媒体源
                        valid_ms_cnt = sum(
                            1 for m in ms_list
                            if isinstance(m, dict) and (
                                int(m.get("Size") or 0) > 0
                                or "." in str(m.get("Path") or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
                            )
                        )
                        if is_emby_empty_shell(
                            fname or str(item.get("Name") or ""),
                            path=raw_path,
                            media_sources_count=valid_ms_cnt,
                            duration_seconds=dur_sec,
                            is_folder=bool(item.get("IsFolder")),
                            item_type=str(item.get("Type") or ""),
                            has_code=False,
                            has_actresses=bool(raw_people),
                            has_studio=bool(studio_name),
                            has_overview=bool(str(item.get("Overview") or "").strip()),
                        ):
                            continue

                        sub_langs = tuple(
                            str(st.get("Language") or "")
                            for st in (ms0.get("MediaStreams") or [])
                            if isinstance(st, dict) and str(st.get("Type") or "").lower() == "subtitle" and st.get("Language")
                        )
                        # 仅传 Actor 作为 actresses 兜底，同时把完整 raw_people（带 Type）交给 av_store 区分女优/导演
                        actresses = tuple(
                            str(p.get("Name") or "").strip()
                            for p in raw_people
                            if str(p.get("Type") or "Actor").strip().lower() in ("actor", "actress", "")
                        )
                        # C4 防复活守卫：已进墓碑或彻底清除留指纹的 AV 条目绝不再建档
                        try:
                            from .tombstone_service import is_av_tombstoned as _is_av_tb
                            from .stream_resolver import _extract_av_codes_from_text as _ext_av_codes
                            _tb_codes = (
                                _ext_av_codes(fname or "")
                                or _ext_av_codes(str(item.get("Name") or ""))
                                or _ext_av_codes(str(item.get("OriginalTitle") or ""))
                            )
                            _tb_code = str(next(iter(_tb_codes))).strip().upper() if _tb_codes else ""
                            if _is_av_tb(s, canonical_code=_tb_code, title=str(item.get("Name") or ""), dead_work_ids=dead_work_ids):
                                stats["tombstone_skipped"] += 1
                                continue
                        except Exception:
                            pass

                        _raw_item_tags = list(
                            dict.fromkeys(
                                str(t).strip()
                                for t in [
                                    *(item.get("Tags") or []),
                                    *(x.get("Name") for x in (item.get("TagItems") or []) if isinstance(x, dict) and x.get("Name")),
                                    *(item.get("Genres") or []),
                                    *(x.get("Name") for x in (item.get("GenreItems") or []) if isinstance(x, dict) and x.get("Name")),
                                ]
                                if str(t or "").strip()
                            )
                        )
                        _top_path_series = _extract_top_series_from_av_path(raw_path)
                        if _top_path_series:
                            # v3.5.77：顶层系列文件夹最高归属铁律，剔除任何残留旧艺名系列标签，强制归为顶层目录名
                            _raw_item_tags = [
                                t for t in _raw_item_tags if not t.startswith("系列:")
                            ]
                            _raw_item_tags.append(f"系列:{_top_path_series}")

                        w_av, _ = ingest_av_item(
                            s,
                            AvIngestPayload(
                                source_id=source_id,
                                emby_item_id=str(item.get("Id") or ""),
                                raw_name=fname or str(item.get("Name") or ""),
                                title=str(item.get("Name") or ""),
                                original_title=str(item.get("OriginalTitle") or ""),
                                media_source_id=str(ms0.get("Id") or ""),
                                folder_name=folder,
                                library_name=lib_name,
                                library_sync_domain=SyncDomain.AV.value,
                                size_bytes=int(ms0.get("Size") or 0),
                                duration_seconds=dur_sec,
                                actresses=actresses,
                                raw_people=raw_people,
                                studio=studio_name,
                                release_date=str(item.get("PremiereDate") or "")[:10],
                                tags=tuple(_raw_item_tags),
                                emby_subtitle_langs=sub_langs,
                                provider_ids=item.get("ProviderIds") if isinstance(item.get("ProviderIds"), dict) else None,
                                image_tags=item.get("ImageTags") if isinstance(item.get("ImageTags"), dict) else None,
                            ),
                            hide_censored_after_cracked=_av_hide_cens,
                        )
                        _av_emby_iid = str(item.get("Id") or "").strip()
                        if _av_emby_iid:
                            seen_av_emby_item_ids.add(_av_emby_iid)
                            _av_rvs_seen = s.scalars(
                                select(ResourceVersion).where(
                                    ResourceVersion.source_id == source_id,
                                    ResourceVersion.emby_item_id == _av_emby_iid,
                                )
                            ).all()
                            for _arv in _av_rvs_seen:
                                _arv.source_library_id = slib.id
                                seen_resource_ids.add(_arv.resource_id)
                        # v3.4.8 / v3.5.68 补回 AV 基本盘简介、评分、年份、TMDB/IMDb ID 与 UserData
                        _ov = str(item.get("Overview") or "").strip()
                        if _ov and not (w_av.overview or "").strip():
                            w_av.overview = _ov
                        if item.get("CommunityRating") and w_av.rating is None:
                            try:
                                w_av.rating = float(item["CommunityRating"])
                            except Exception:
                                pass
                        _py = item.get("ProductionYear")
                        if not _py and item.get("PremiereDate"):
                            _pd = str(item.get("PremiereDate") or "")[:4]
                            if _pd.isdigit():
                                _py = int(_pd)
                        if _py and not w_av.year:
                            try:
                                w_av.year = int(_py)
                            except Exception:
                                pass
                        _pids = item.get("ProviderIds") if isinstance(item.get("ProviderIds"), dict) else {}
                        _tmdbid = str(_pids.get("Tmdb") or _pids.get("tmdb") or "").strip()
                        if _tmdbid and not (w_av.tmdb_id or "").strip():
                            # v3.5.69：避免 AV 院线三级与常规/午夜库重复片触发 uq_works_tmdb_type 唯一约束中断同步
                            _tmdb_owner = s.execute(
                                select(Work.work_id).where(
                                    Work.tmdb_id == _tmdbid,
                                    Work.media_type == w_av.media_type,
                                    Work.work_id != w_av.work_id,
                                ).limit(1)
                            ).scalar_one_or_none()
                            if _tmdb_owner is None:
                                w_av.tmdb_id = _tmdbid
                            else:
                                _mj_av = dict(w_av.meta_json or {})
                                if _mj_av.get("av_tmdb_id") != _tmdbid:
                                    _mj_av["av_tmdb_id"] = _tmdbid
                                    w_av.meta_json = _mj_av
                        _imdbid = str(_pids.get("Imdb") or _pids.get("imdb") or "").strip()
                        if _imdbid and not (w_av.imdb_id or "").strip():
                            w_av.imdb_id = _imdbid
                        ud_av = item.get("UserData") or {}
                        if ud_av.get("IsFavorite"):
                            stats["favorites_synced"] += 1
                        if ud_av.get("Played"):
                            stats["played_synced"] += 1
                        _apply_emby_userdata(s, w_av, ud_av)
                        stats["works_seen"] += 1
                        stats["resources_upserted"] += 1
                        if stats["works_seen"] % 50 == 0:
                            s.commit()  # C22 短事务：分批提交防长事务与连接超时
                    s.commit()  # C22 短事务：AV 列表落库提交后再走下方 Emby HTTP 查询
                    stats["libraries"].append({"name": lib_name, "domain": "av", "items": len(av_items), "complete": lib_ok})
                    # V3.5.2 兜底专项拉取 AV 基本盘 Emby 红心收藏（防止主列表未返回 UserData 或遗漏）
                    if emby_uid:
                        try:
                            fav_av_resp = conn._get(
                                f"/Users/{emby_uid}/Items",
                                params={
                                    "ParentId": lib_id,
                                    "IncludeItemTypes": "Movie,Video",
                                    "Filters": "IsFavorite",
                                    "Recursive": "true",
                                    "Fields": "UserData",
                                    "Limit": "1000",
                                },
                            ) or {}
                            fav_iids = [
                                str(x.get("Id") or "").strip()
                                for x in (fav_av_resp.get("Items") or [])
                                if isinstance(x, dict) and str(x.get("Id") or "").strip()
                            ]
                            if fav_iids:
                                from ..models.schema import ResourceVersion as _RV
                                matched_wids = set(
                                    s.scalars(
                                        select(_RV.work_id).where(
                                            _RV.source_id == source_id,
                                            _RV.emby_item_id.in_(fav_iids),
                                        )
                                    ).all()
                                )
                                for mw_id in matched_wids:
                                    mw = s.get(Work, mw_id)
                                    if mw and not mw.merged_into_work_id:
                                        _apply_emby_userdata(s, mw, {"IsFavorite": True})
                                        stats["favorites_synced"] += 1
                                s.commit()
                        except Exception:
                            s.rollback()
                    # 同步 AV 基本盘 Emby 中已收藏的女优/人物至 AV 域人物收藏
                    if emby_uid:
                        try:
                            from ..db.session import get_favorite_persons, save_favorite_persons
                            fav_p_resp = conn._get(
                                f"/Users/{emby_uid}/Items",
                                params={"IncludeItemTypes": "Person", "Filters": "IsFavorite", "Recursive": "true", "Limit": "500"},
                            ) or {}
                            emby_fav_people = [
                                str(p.get("Name") or "").strip()
                                for p in (fav_p_resp.get("Items") or [])
                                if isinstance(p, dict) and str(p.get("Name") or "").strip()
                            ]
                            if emby_fav_people:
                                cur_all = get_favorite_persons(s, "all")
                                existing_av = {
                                    str(fp.get("name") or "").strip().lower()
                                    for fp in cur_all
                                    if str(fp.get("scope") or "regular") == "av"
                                }
                                added_fp = False
                                for pname in emby_fav_people:
                                    if pname.lower() not in existing_av:
                                        cur_all.append({
                                            "name": pname,
                                            "role": "演员",
                                            "note": f"同步自 {source_name}",
                                            "known_for": [],
                                            "scope": "av",
                                        })
                                        existing_av.add(pname.lower())
                                        added_fp = True
                                if added_fp:
                                    save_favorite_persons(s, cur_all)
                        except Exception:
                            pass
                    if lib_ok:
                        complete_library_ids.add(slib.id)
                    else:
                        all_complete = False
                    continue

                lib_ok = True
                lib_counts = {"Movie": 0, "Series": 0, "Episode": 0}

                # 1) Movies（带 UserId 拉取历史收藏与已看状态）
                movies, exp_m, ok_m = conn.iter_library_items(
                    lib_id,
                    "Movie",
                    fields="ProviderIds,MediaSources,Path,DateCreated,Overview,CommunityRating,CriticRating,OfficialRating,Taglines,Studios,People,PremiereDate,ProductionYear,RunTimeTicks,Genres,ProductionLocations,OriginalTitle,Width,Height",
                    user_id=emby_uid,
                )
                lib_ok = lib_ok and ok_m
                lib_counts["Movie"] = len(movies)
                for m in movies:
                    pids = m.get("ProviderIds") or {}
                    w, created = _find_or_create_work(
                        s,
                        media_type="movie",
                        title=str(m.get("Name") or ""),
                        original_title=str(m.get("OriginalTitle") or ""),
                        year=m.get("ProductionYear"),
                        overview=str(m.get("Overview") or ""),
                        rating=m.get("CommunityRating"),
                        genres=m.get("Genres") or [],
                        origin_country=m.get("ProductionLocations") or [],
                        meta_json=_extract_rich_meta(m),
                        tmdb_id=_norm_provider_id(pids, "Tmdb"),
                        imdb_id=_norm_provider_id(pids, "Imdb"),
                        library_name=lib_name,
                        emby_item_id=str(m.get("Id") or ""),
                        source_key=source_name,
                        intake_kind="emby_library",
                        intake_label=source_name,
                        asset_status="owned",
                        dead_work_ids=dead_works,
                    )
                    if w is None:
                        stats["tombstone_skipped"] += 1
                        continue
                    ud = m.get("UserData") or {}
                    if ud.get("IsFavorite"):
                        stats["favorites_synced"] += 1
                    if ud.get("Played"):
                        stats["played_synced"] += 1
                    _apply_emby_userdata(s, w, ud)
                    stats["works_seen"] += 1
                    if created:
                        stats["works_created"] += 1
                    met = _extract_media_metrics(m)
                    if met["quality_summary"]:
                        w.best_quality = met["quality_summary"]
                    rv = _upsert_resource(s, source_id, slib.id, w.work_id, str(m.get("Id") or ""), "", met, m, now)
                    seen_resource_ids.add(rv.resource_id)
                    stats["resources_upserted"] += 1

                # 2) Series（严格用 Series 的 ProviderIds 作为剧集身份 + 合并历史收藏与已看）
                series_list, exp_s, ok_s = conn.iter_library_items(
                    lib_id,
                    "Series",
                    fields="ProviderIds,DateCreated,Overview,CommunityRating,CriticRating,OfficialRating,Taglines,Studios,People,PremiereDate,ProductionYear,EndDate,Status,RunTimeTicks,Genres,ProductionLocations,OriginalTitle,AirDays,AirTime",
                    user_id=emby_uid,
                )
                lib_ok = lib_ok and ok_s
                lib_counts["Series"] = len(series_list)
                series_map: Dict[str, Work] = {}
                for sh in series_list:
                    pids = sh.get("ProviderIds") or {}
                    sh_id = str(sh.get("Id") or "")
                    w, created = _find_or_create_work(
                        s,
                        media_type="tv",
                        title=str(sh.get("Name") or ""),
                        original_title=str(sh.get("OriginalTitle") or ""),
                        year=sh.get("ProductionYear"),
                        overview=str(sh.get("Overview") or ""),
                        rating=sh.get("CommunityRating"),
                        genres=sh.get("Genres") or [],
                        origin_country=sh.get("ProductionLocations") or [],
                        meta_json=_extract_rich_meta(sh),
                        tmdb_id=_norm_provider_id(pids, "Tmdb"),
                        imdb_id=_norm_provider_id(pids, "Imdb"),
                        library_name=lib_name,
                        emby_item_id=sh_id,
                        source_key=source_name,
                        intake_kind="emby_library",
                        intake_label=source_name,
                        asset_status="owned",
                        dead_work_ids=dead_works,
                    )
                    if w is None:
                        stats["tombstone_skipped"] += 1
                        continue
                    ud = sh.get("UserData") or {}
                    if ud.get("IsFavorite"):
                        stats["favorites_synced"] += 1
                    if ud.get("Played"):
                        stats["played_synced"] += 1
                    _apply_emby_userdata(s, w, ud)
                    series_map[sh_id] = w
                    touched_tv_works.add(w.work_id)
                    stats["works_seen"] += 1
                    if created:
                        stats["works_created"] += 1

                # 3) Episodes（挂到 Series 对应的 Work + 合并单集已看/播放进度）
                episodes, exp_e, ok_e = conn.iter_library_items(
                    lib_id,
                    "Episode",
                    fields="MediaSources,Path,DateCreated,Overview,CommunityRating,PremiereDate,ProductionYear,RunTimeTicks,SeriesId,ParentIndexNumber,IndexNumber,Width,Height,ProviderIds",
                    user_id=emby_uid,
                )
                lib_ok = lib_ok and ok_e
                lib_counts["Episode"] = len(episodes)
                for ep_raw in episodes:
                    sh_id = str(ep_raw.get("SeriesId") or "")
                    w = series_map.get(sh_id)
                    if w is None:
                        continue
                    snum = int(ep_raw.get("ParentIndexNumber") if ep_raw.get("ParentIndexNumber") is not None else 1)
                    enum = int(ep_raw.get("IndexNumber") if ep_raw.get("IndexNumber") is not None else 0)
                    if enum <= 0:
                        continue
                    ep = s.scalars(
                        select(Episode).where(
                            Episode.work_id == w.work_id,
                            Episode.season_number == snum,
                            Episode.episode_number == enum,
                        )
                    ).first()
                    met = _extract_media_metrics(ep_raw)
                    ep_ud = ep_raw.get("UserData") or {}
                    ep_played = bool(ep_ud.get("Played"))
                    ep_ticks = int(ep_ud.get("PlaybackPositionTicks") or 0)
                    ep_lp = _parse_iso_dt(ep_ud.get("LastPlayedDate"))
                    ep_meta = {
                        k: v
                        for k, v in {
                            "premiere_date": ep_raw.get("PremiereDate"),
                            "date_created": ep_raw.get("DateCreated"),
                            "community_rating": ep_raw.get("CommunityRating"),
                            "runtime_ticks": int(ep_raw["RunTimeTicks"]) if ep_raw.get("RunTimeTicks") else None,
                            "emby_item_id": str(ep_raw.get("Id") or ""),
                        }.items()
                        if v is not None
                    }
                    if ep is None:
                        ep = Episode(
                            work_id=w.work_id,
                            season_number=snum,
                            episode_number=enum,
                            title=str(ep_raw.get("Name") or "")[:512],
                            overview=str(ep_raw.get("Overview") or ""),
                            meta_json=ep_meta,
                            best_quality=met["quality_summary"],
                            is_played=ep_played,
                            playback_position_ticks=0 if ep_played else ep_ticks,
                            last_played_at=ep_lp,
                            identity_status=w.identity_status,
                            first_seen_at=now,
                            last_seen_at=now,
                        )
                        s.add(ep)
                        s.flush()
                        stats["episodes_created"] += 1
                    else:
                        ep.last_seen_at = now
                        if ep_meta:
                            ep.meta_json = {**(ep.meta_json or {}), **ep_meta}
                        # 集标题/简介持续补全：源服后来刮到的简介要能补进存量集；
                        # 通用标题（第N集）不覆盖 TMDB 真标题，真标题可覆盖通用标题
                        _raw_title = str(ep_raw.get("Name") or "").strip()
                        _raw_ov = str(ep_raw.get("Overview") or "").strip()
                        if _raw_ov and _raw_ov != (ep.overview or ""):
                            ep.overview = _raw_ov
                        import re as _re2
                        _generic = lambda t: bool(_re2.fullmatch(r"(第\s*\d+\s*集|Episode\s*\d+|E\d+)", str(t or "").strip(), _re2.I))
                        if _raw_title and not _generic(_raw_title) and _generic(ep.title):
                            ep.title = _raw_title[:512]
                        if met["quality_summary"]:
                            ep.best_quality = met["quality_summary"]
                        if ep_played:
                            ep.is_played = True
                            if ep_ticks <= 0:
                                # P0-2：远程已看不新于 VL 单集断点不清
                                if _played_clear_allowed(ep_lp, ep.last_played_at):
                                    ep.playback_position_ticks = 0
                            elif _played_clear_allowed(ep_lp, ep.last_played_at):
                                ep.playback_position_ticks = ep_ticks
                        elif ep_ticks > 0:
                            ep.is_played = False  # v3.5.28 远程在看中清存量已看
                            if ep_ticks > int(ep.playback_position_ticks or 0):
                                ep.playback_position_ticks = ep_ticks
                        _ep_vl = ep.last_played_at
                        if _ep_vl is not None and _ep_vl.tzinfo is None:
                            _ep_vl = _ep_vl.replace(tzinfo=timezone.utc)
                        if ep_lp:  # 出处规则内判新旧/可信度
                            record_last_played(ep, ep_lp, "emby")
                    if met["quality_summary"] and not w.best_quality:
                        w.best_quality = met["quality_summary"]
                    rv = _upsert_resource(
                        s, source_id, slib.id, w.work_id, str(ep_raw.get("Id") or ""), sh_id, met, ep_raw, now
                    )
                    seen_resource_ids.add(rv.resource_id)
                    stats["resources_upserted"] += 1
                    link_exists = s.scalars(
                        select(ResourceEpisodeLink.id).where(
                            ResourceEpisodeLink.resource_id == rv.resource_id,
                            ResourceEpisodeLink.episode_id == ep.episode_id,
                        )
                    ).first()
                    if not link_exists:
                        s.add(ResourceEpisodeLink(resource_id=rv.resource_id, episode_id=ep.episode_id))

                if lib_ok:
                    slib.last_complete_scan_at = now
                    complete_library_ids.add(slib.id)
                else:
                    all_complete = False
                s.add(
                    SyncLibraryRun(
                        run_id=run_id,
                        library_name=lib_name,
                        expected=exp_m + exp_s + exp_e,
                        received=len(movies) + len(series_list) + len(episodes),
                        complete=lib_ok,
                        counts=lib_counts,
                    )
                )
                stats["libraries"].append({"name": lib_name, "counts": lib_counts, "complete": lib_ok})
                s.commit()

            # 刷新所有触达剧集的季数/集数派生汇总
            for wid in touched_tv_works:
                w = s.get(Work, wid)
                if not w:
                    continue
                ep_cnt = s.scalar(select(func.count(Episode.episode_id)).where(Episode.work_id == wid)) or 0
                s_cnt = s.scalar(
                    select(func.count(func.distinct(Episode.season_number))).where(Episode.work_id == wid)
                ) or 0
                w.episode_count = int(ep_cnt)
                w.season_count = int(s_cnt)
            s.commit()

            # 仅当全部媒体库完整扫描时，才对未见资源推进 stale 状态机
            # v3.5.77：自有 AV 库（owned_media）挪目录/合并后，若旧 emby_item_id 已在 Emby 消失且
            # 同文件名已被新路径接管，当场标 long_missing 并退休旧孤儿幽灵卡（迁移收藏/进度至新卡），
            # 根治「大二学妹 27 集」与旧「我不是学妹 7 集」并存重复的问题。
            if all_complete and complete_library_ids:  # SYNC-03 空库完整扫描也推进
                existing_rvs = s.scalars(select(ResourceVersion).where(ResourceVersion.source_id == source_id)).all()
                seen_av_by_fname: Dict[str, uuid.UUID] = {}
                if source_role == "owned_media":
                    for _srv in existing_rvs:
                        if _srv.resource_id in seen_resource_ids and _srv.availability == "current" and (_srv.file_name or "").strip():
                            seen_av_by_fname[_srv.file_name.strip().lower()] = _srv.work_id
                moved_av_pairs: List[tuple] = []
                for rv in existing_rvs:
                    if rv.resource_id in seen_resource_ids:
                        continue
                    if seen_av_emby_item_ids and (rv.emby_item_id or "") in seen_av_emby_item_ids:
                        continue
                    # SYNC-03（v2.5.21）：禁用库/未出现库/未完整库的资源不推进 stale；
                    # 例外：v3.5.77 自有 AV 全量完整扫描时，历史遗留 source_library_id=None 的旧路径幽灵条目
                    # 若已被新路径同文件名接管，允许直接退役清理。
                    _is_legacy_av_orphan = (
                        source_role == "owned_media"
                        and bool(seen_av_emby_item_ids)
                        and rv.source_library_id is None
                    )
                    if rv.source_library_id not in complete_library_ids and not _is_legacy_av_orphan:
                        continue
                    _fn_low = (rv.file_name or "").strip().lower()
                    _target_wid = seen_av_by_fname.get(_fn_low) if (_fn_low and source_role == "owned_media") else None
                    if _target_wid is not None and _target_wid != rv.work_id:
                        _old_w_chk = s.get(Work, rv.work_id)
                        if _old_w_chk is not None and (
                            getattr(_old_w_chk, "classification_state", "") == "av"
                            or (_old_w_chk.primary_category or "") == "AV"
                        ):
                            rv.availability = "long_missing"
                            rv.missing_streak = max(int(rv.missing_streak or 0), 3)
                            stats["stale_marked"] += 1
                            moved_av_pairs.append((rv.work_id, _target_wid))
                            continue
                    new_avail, new_streak = stale_transition(
                        rv.availability, rv.missing_streak, rv.last_seen_at, now, seen=False, complete_scan=True
                    )
                    if new_avail != rv.availability or new_streak != rv.missing_streak:
                        rv.availability = new_avail
                        rv.missing_streak = new_streak
                        if new_avail in ("suspected_missing", "long_missing"):
                            stats["stale_marked"] += 1
                s.flush()
                if moved_av_pairs:
                    from ..models.schema import (
                        AvWorkIdentifier,
                        AvWorkMeta,
                        ClassificationDecision,
                        CollectionItem,
                        ExternalId,
                        FileFingerprint,
                        PosterCache,
                        UserWorkProjection,
                        UserWorkState,
                        WatchState,
                        WorkSourceMembership,
                    )
                    retired_cnt = 0
                    handled_old: set = set()
                    for _old_wid, _new_wid in moved_av_pairs:
                        if _old_wid in handled_old or _old_wid == _new_wid:
                            continue
                        handled_old.add(_old_wid)
                        _rem_cur = s.scalar(
                            select(func.count(ResourceVersion.resource_id)).where(
                                ResourceVersion.work_id == _old_wid,
                                ResourceVersion.availability == "current",
                            )
                        ) or 0
                        if _rem_cur > 0:
                            continue
                        _ow = s.get(Work, _old_wid)
                        _nw = s.get(Work, _new_wid)
                        if _ow is None or _nw is None:
                            continue
                        if _ow.is_favorite and not _nw.is_favorite:
                            _nw.is_favorite = True
                        if _ow.is_played and not _nw.is_played:
                            _nw.is_played = True
                        if _ow.rewatch_worthy and not _nw.rewatch_worthy:
                            _nw.rewatch_worthy = True
                        if _ow.personal_rating is not None and _nw.personal_rating is None:
                            _nw.personal_rating = _ow.personal_rating
                        if (_ow.personal_note or "").strip() and not (_nw.personal_note or "").strip():
                            _nw.personal_note = _ow.personal_note
                        if int(_ow.playback_position_ticks or 0) > int(_nw.playback_position_ticks or 0):
                            _nw.playback_position_ticks = _ow.playback_position_ticks
                        for _ci in s.scalars(select(CollectionItem).where(CollectionItem.work_id == _old_wid)).all():
                            _dup_ci = s.scalar(
                                select(CollectionItem).where(
                                    CollectionItem.collection_id == _ci.collection_id,
                                    CollectionItem.work_id == _new_wid,
                                )
                            )
                            if _dup_ci is None:
                                _ci.work_id = _new_wid
                            else:
                                s.delete(_ci)
                        for _tbl in (
                            AvWorkIdentifier,
                            FileFingerprint,
                            ClassificationDecision,
                            WorkSourceMembership,
                            ExternalId,
                            UserWorkProjection,
                            UserWorkState,
                            WatchState,
                            PosterCache,
                            AvWorkMeta,
                            ResourceVersion,
                        ):
                            for _rec in s.scalars(select(_tbl).where(_tbl.work_id == _old_wid)).all():
                                s.delete(_rec)
                        s.delete(_ow)
                        retired_cnt += 1
                    stats["ghosts_retired"] = retired_cnt
                s.commit()
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        all_complete = False
    finally:
        conn.close()
        _release_advisory_lock(lock_conn)

    stats["seconds"] = round(time.time() - started, 2)
    stats["complete"] = all_complete
    stats["error"] = error
    with Session() as s:
        run = s.get(SyncRun, run_id)
        if run:
            run.status = (SyncRunStatus.FAILED if error else SyncRunStatus.SUCCEEDED).value
            run.complete = all_complete and not error
            run.finished_at = utcnow()
            run.counts = stats
            run.error = error
        source = s.get(Source, source_id)
        if source:
            source.health_status = "error" if error else "ok"
            source.last_error = error
            if not error:
                source.last_success_at = utcnow()
        s.add(AuditEvent(kind="sync_emby", actor=trigger, detail={"source": source_name, "error": error, "works_created": stats["works_created"]}))
        s.commit()
    if not error and source_name == config.SOURCE_NAME:
        # 基本盘打通（v2.4.34）：同步后自动登记基本盘源、补成员资格、补真实服名称
        try:
            from .base_sources import probe_emby_server_name, register_configured_emby_base
            _sname = probe_emby_server_name(config.EMBY_NEW_HOST, config.EMBY_NEW_APIKEY)
            with Session() as s:
                register_configured_emby_base(s, server_name=_sname)
                s.commit()
        except Exception:
            pass
    try:
        from .perf_cache import invalidate_all_read_caches, warm_startup_caches
        invalidate_all_read_caches()
        warm_startup_caches()  # 结构性同步后后台预热，首访不吃冷重算
    except Exception:
        pass
    stats["run_id"] = str(run_id)
    return stats


def _upsert_resource(
    session,
    source_id: uuid.UUID,
    source_library_id: uuid.UUID,
    work_id: uuid.UUID,
    emby_item_id: str,
    emby_series_id: str,
    met: Dict[str, Any],
    raw_item: Dict[str, Any],
    now: datetime,
) -> ResourceVersion:
    rv = session.scalars(
        select(ResourceVersion).where(
            ResourceVersion.source_id == source_id,
            ResourceVersion.emby_item_id == emby_item_id,
            ResourceVersion.media_source_id == met["media_source_id"],
        )
    ).first()
    if rv is None:
        rv = ResourceVersion(
            source_id=source_id,
            source_library_id=source_library_id,
            emby_item_id=emby_item_id,
            emby_series_id=emby_series_id,
            media_source_id=met["media_source_id"],
            work_id=work_id,
            path_hash=met["path_hash"],
            file_name=met["file_name"],
            container=met["container"],
            size_bytes=met["size_bytes"],
            bitrate=met["bitrate"],
            width=met["width"],
            height=met["height"],
            video_codec=met["video_codec"],
            dynamic_range=met["dynamic_range"],
            source_type=met["source_type"],
            emby_date_created=_parse_iso_dt(raw_item.get("DateCreated")),
            first_seen_at=now,
            last_seen_at=now,
            missing_streak=0,
            availability="current",
            provenance="emby_observed",
        )
        session.add(rv)
        session.flush()
    else:
        rv.work_id = work_id
        rv.source_library_id = source_library_id
        rv.file_name = met["file_name"] or rv.file_name
        rv.container = met["container"] or rv.container
        rv.size_bytes = met["size_bytes"] or rv.size_bytes
        rv.bitrate = met["bitrate"] or rv.bitrate
        rv.width = met["width"] or rv.width
        rv.height = met["height"] or rv.height
        rv.video_codec = met["video_codec"] or rv.video_codec
        rv.dynamic_range = met["dynamic_range"] or rv.dynamic_range
        rv.source_type = met["source_type"] or rv.source_type
        rv.last_seen_at = now
        rv.availability = "current"
        rv.missing_streak = 0
    return rv


@without_base_filter
def batch_intake_items(
    items: List[Dict[str, Any]],
    intake_kind: str = "manual",
    intake_label: str = "手动/AI 收录",
    collection_name: Optional[str] = None,
    add_to_watchlist: bool = False,
    collection_id: Optional[str] = None,
) -> Dict[str, Any]:
    """统一多源批量收录入口（供 Vidora 收藏 / MP 订阅 / Trakt / 豆瓣 / IMDb / Gemini / Muse 共用）。

    - 自动归并到永久 work_id、自动二级分类、自动拦截墓碑
    - 若指定 collection_name，自动创建/复用自定义片单并加入全部收录作品
    """
    created = 0
    updated = 0
    skipped_tombstone = 0
    col_id_out = ""
    col_name_out = collection_name or ""
    work_ids: List[str] = []

    with Session() as s:
        dead_works = set(
            s.scalars(
                select(Tombstone.work_id).where(
                    Tombstone.active.is_(True), Tombstone.scope == "work", Tombstone.work_id.is_not(None)
                )
            ).all()
        )
        col: Optional[Collection] = None
        if collection_id or (collection_name and collection_name.strip()):
            # 稳定 ID 优先；按名时现名/原名都认同一片单，改名不重建
            from .collection_identity import resolve_collection
            col = resolve_collection(s, collection_id=collection_id, name=collection_name)
            if not col and collection_id:
                raise ValueError(f"collection_id 不存在：{collection_id}")
            if not col:
                cname = collection_name.strip()
                col = Collection(name=cname, description=f"来源：{intake_label}")
                s.add(col)
                s.flush()
            col_id_out = str(col.collection_id)
            col_name_out = col.name

        for raw in items:
            mt = "movie" if str(raw.get("media_type") or "").lower() in ("movie", "电影") else "tv"
            w, is_new = _find_or_create_work(
                s,
                media_type=mt,
                title=str(raw.get("title") or "").strip(),
                original_title=str(raw.get("original_title") or "").strip(),
                year=int(raw["year"]) if raw.get("year") else None,
                overview=str(raw.get("overview") or ""),
                rating=float(raw["rating"]) if raw.get("rating") is not None else None,
                genres=list(raw.get("genres") or []),
                origin_country=list(raw.get("origin_country") or []),
                tmdb_id=str(raw.get("tmdb_id") or "").strip(),
                imdb_id=str(raw.get("imdb_id") or "").strip(),
                douban_id=str(raw.get("douban_id") or "").strip(),
                library_name=str(raw.get("category") or ""),
                intake_kind=intake_kind,
                intake_label=intake_label,
                asset_status=str(raw.get("asset_status") or "intent"),
                dead_work_ids=dead_works,
            )
            if w is None:
                skipped_tombstone += 1
                continue
            if raw.get("poster_path") and not w.poster_path:
                w.poster_path = str(raw["poster_path"])
            # P1-4：同步/导入加收藏查 optout（快照恢复是显式恢复，不拦）
            if (add_to_watchlist or raw.get("mark_favorite")) and not (
                    intake_kind != "backup_restore"
                    and _fav_optout(w) and not w.is_favorite):
                if not w.is_favorite:
                    w.is_favorite = True
                from .watch_queue import ensure_loved_intent
                ensure_loved_intent(w)  # 导入/恢复收藏=真收藏（v2.5.29），空与旧 want 都升级
                if not s.get(Favorite, w.work_id):
                    s.add(Favorite(work_id=w.work_id, note=f"{intake_label} 收藏"))
            if raw.get("mark_played") and not w.is_played:
                w.is_played = True
                # P0-2 同类：无远程时间证明更新时，有 VL 断点不清观看状态
                if int(w.playback_position_ticks or 0) <= 0:
                    # 导入/同步标记已看无真实观看日期：不编造时间，last_played_at 保持原值/未知
                    s.merge(WatchState(work_id=w.work_id, status="watched", progress_seconds=0))
            if is_new:
                created += 1
            else:
                updated += 1
            work_ids.append(str(w.work_id))

            if col is not None:
                ci = s.scalars(
                    select(CollectionItem).where(
                        CollectionItem.collection_id == col.collection_id,
                        CollectionItem.work_id == w.work_id,
                    )
                ).first()
                if not ci:
                    s.add(CollectionItem(collection_id=col.collection_id, work_id=w.work_id))

        s.add(
            AuditEvent(
                kind="batch_intake",
                actor=intake_kind,
                detail={"created": created, "updated": updated, "skipped_tombstone": skipped_tombstone, "collection": collection_name or ""},
            )
        )
        s.commit()

    # 若已配置 TMDB API Key，自动为新导入条目补全 TMDB ID、海报、评分与精准分类（最多前 20 条防超时）
    enriched = 0
    if work_ids:
        with Session() as s:
            from .tmdb_enricher import enrich_work_with_tmdb, get_tmdb_api_key
            tkey = get_tmdb_api_key(s)
            if tkey:
                for wid_s in work_ids[:20]:
                    w_obj = s.get(Work, uuid.UUID(wid_s))
                    if w_obj and (not w_obj.tmdb_id or w_obj.rating is None):
                        if enrich_work_with_tmdb(s, w_obj, tkey):
                            enriched += 1
                s.commit()
    try:
        from .perf_cache import invalidate_all_read_caches, warm_startup_caches
        invalidate_all_read_caches()
        warm_startup_caches()  # 结构性同步后后台预热，首访不吃冷重算
    except Exception:
        pass

    return {
        "created": created,
        "updated": updated,
        "enriched": enriched,
        "skipped_tombstone": skipped_tombstone,
        "total": len(work_ids),
        "work_ids": work_ids,
        "collection": col_name_out or None,
        "collection_id": col_id_out or None,
    }


# ---------------- 后台异步同步状态管理 ----------------

_ASYNC_SYNC_STATE: Dict[str, Any] = {
    "running": False,
    "source": "",
    "started_at": None,
    "finished_at": None,
    "last_result": None,
}


def recover_stale_sync_runs(max_age_hours: float = 0.75) -> int:  # v2.5.81 部署重启残留 45 分钟回收（原 6 小时太久）
    """回收僵尸同步任务：running 超时未结束标 failed（进程重启打断的残留，v2.4.47）。"""
    cutoff = utcnow() - timedelta(hours=max_age_hours)
    recovered = 0
    try:
        with Session() as s:
            rows = s.scalars(select(SyncRun).where(
                SyncRun.status == SyncRunStatus.RUNNING.value,
                SyncRun.started_at < cutoff)).all()
            for run in rows:
                run.status = SyncRunStatus.FAILED.value
                run.finished_at = utcnow()
                run.error = run.error or "同步被进程重启打断（僵尸任务回收）"
                recovered += 1
            if recovered:
                s.commit()
    except Exception:
        pass
    return recovered


def get_async_sync_state() -> Dict[str, Any]:
    state = dict(_ASYNC_SYNC_STATE)
    if not state.get("running") and not state.get("last_result"):
        # v2.4.47：进程重启后内存状态为空，回落 sync_runs 最新一条，
        # 前端据此区分真完成/失败/被打断，不再报「同步完成（0s）」假成功
        try:
            recover_stale_sync_runs()
            with Session() as s:
                run = s.scalars(select(SyncRun).where(~SyncRun.trigger.like("mp_%")).order_by(SyncRun.started_at.desc())).first()
                if run is not None:
                    counts = dict(run.counts or {})
                    if run.status == SyncRunStatus.FAILED.value:
                        counts.setdefault("error", run.error or "同步失败")
                    counts.setdefault("status", run.status)
                    state["last_result"] = counts
                    state["finished_at"] = run.finished_at.isoformat() if run.finished_at else None
                    state["recovered_from_db"] = True
        except Exception:
            pass
    return state


def start_async_sync(source_name: str = config.SOURCE_NAME, source_id: Optional[str] = None, kind: str = "emby") -> Dict[str, Any]:
    """在后台线程立即启动同步，避免 HTTP 长阻塞。"""
    if _ASYNC_SYNC_STATE.get("running"):
        return {"started": False, "running": True, "message": f"正在同步 {_ASYNC_SYNC_STATE.get('source')}，请稍候"}

    _ASYNC_SYNC_STATE.update(
        {
            "running": True,
            "source": source_name,
            "started_at": utcnow().isoformat(),
            "finished_at": None,
            "last_result": None,
        }
    )

    def _runner():
        try:
            res = sync_emby_source(source_name=source_name, trigger="manual",
                                   source_id=source_id)
            _ASYNC_SYNC_STATE["last_result"] = res
        except Exception as exc:
            _ASYNC_SYNC_STATE["last_result"] = {"ok": False, "error": str(exc)}
        finally:
            _ASYNC_SYNC_STATE["running"] = False
            _ASYNC_SYNC_STATE["finished_at"] = utcnow().isoformat()

    t = threading.Thread(target=_runner, daemon=True, name="vl-async-sync")
    t.start()
    return {"started": True, "running": True, "source": source_name}


# ---------------------------------------------------------------------------
# Emby 事件通知即时增量（v2.4.55，哥哥定：基本盘 24h 全量兜底 + webhook 即时增量）
# Emby Webhooks 插件 library.new / library.deleted → POST /api/v1/emby-webhook
# 防抖合并（默认 20 秒窗口）→ 只拉事件条目本身 upsert，绝不全量扫库；
# 失败自动重试 3 次（10s/30s 退避），最终失败留审计，24h 全量兜底补齐。
# 铁律不变：deleted 只标记资源疑似缺失，绝不删除 Work/Episode。
# ---------------------------------------------------------------------------

_WEBHOOK_LOCK = threading.Lock()
_WEBHOOK_PENDING: Dict[str, str] = {}  # item_id -> event
_WEBHOOK_TIMER: Optional[threading.Timer] = None
_WEBHOOK_LAST: Dict[str, Any] = {}


def _webhook_debounce_seconds() -> float:
    try:
        return max(1.0, float(getattr(config, "EMBY_WEBHOOK_DEBOUNCE_SECONDS", 20) or 20))
    except Exception:
        return 20.0


def schedule_emby_webhook_sync(item_ids: List[str], event: str) -> Dict[str, Any]:
    """防抖合并入口：窗口内多事件合并成一批，只跑一次增量。"""
    global _WEBHOOK_TIMER
    ids = [str(i).strip() for i in (item_ids or []) if str(i).strip()]
    with _WEBHOOK_LOCK:
        for i in ids:
            _WEBHOOK_PENDING[i] = event or "library.new"
        pending = len(_WEBHOOK_PENDING)
        if _WEBHOOK_TIMER is None:
            _WEBHOOK_TIMER = threading.Timer(_webhook_debounce_seconds(), _run_webhook_batch)
            _WEBHOOK_TIMER.daemon = True
            _WEBHOOK_TIMER.start()
    return {"ok": True, "accepted": True, "queued": len(ids), "pending": pending,
            "debounce_seconds": _webhook_debounce_seconds()}


def _run_webhook_batch() -> None:
    global _WEBHOOK_TIMER
    with _WEBHOOK_LOCK:
        batch = dict(_WEBHOOK_PENDING)
        _WEBHOOK_PENDING.clear()
        _WEBHOOK_TIMER = None
    if not batch:
        return
    last_err = ""
    for attempt, delay in enumerate((0, 10, 30)):
        if delay:
            time.sleep(delay)
        try:
            res = sync_emby_items_incremental(batch)
            with _WEBHOOK_LOCK:
                _WEBHOOK_LAST.update({"at": utcnow().isoformat(), "ok": True,
                                      "attempts": attempt + 1, "result": res})
            return
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
    with _WEBHOOK_LOCK:
        _WEBHOOK_LAST.update({"at": utcnow().isoformat(), "ok": False,
                              "attempts": 3, "error": last_err, "items": len(batch)})
    try:
        with Session() as s:
            s.add(AuditEvent(kind="emby_webhook_failed", actor="webhook",
                             detail={"items": len(batch), "error": last_err[:500]}))
            s.commit()
    except Exception:
        pass


def emby_webhook_status() -> Dict[str, Any]:
    with _WEBHOOK_LOCK:
        return {"pending": len(_WEBHOOK_PENDING), "last": dict(_WEBHOOK_LAST)}


_ITEM_FIELDS = (
    "ProviderIds,MediaSources,Path,DateCreated,Overview,CommunityRating,CriticRating,"
    "OfficialRating,Taglines,Studios,People,PremiereDate,ProductionYear,EndDate,Status,"
    "RunTimeTicks,Genres,ProductionLocations,OriginalTitle,Width,Height,SeriesId,"
    "ParentIndexNumber,IndexNumber,AirDays,AirTime"
)


def _fetch_emby_item(conn: EmbyConnector, uid: str, item_id: str) -> Optional[Dict[str, Any]]:
    path = f"/Users/{uid}/Items/{item_id}" if uid else f"/Items/{item_id}"
    try:
        data = conn.get(path, Fields=_ITEM_FIELDS)
    except Exception:
        return None
    return data if isinstance(data, dict) and data.get("Id") else None


def _match_source_library(s, source_id, libs: List[Dict[str, Any]], item: Dict[str, Any]):
    """按条目 Path 前缀匹配 VirtualFolders Locations，找不到返回 None（列可空）。"""
    path = str(item.get("Path") or "")
    best = None
    for lib in libs or []:
        for loc in lib.get("Locations") or []:
            loc = str(loc or "").rstrip("/")
            if loc and path.startswith(loc) and (best is None or len(loc) > best[0]):
                best = (len(loc), lib)
    if not best:
        return None, ""
    lib = best[1]
    lib_id = str(lib.get("ItemId") or "")
    slib = s.scalars(select(SourceLibrary).where(
        SourceLibrary.source_id == source_id, SourceLibrary.emby_library_id == lib_id)).first()
    if slib is None and lib_id:
        slib = SourceLibrary(source_id=source_id, emby_library_id=lib_id,
                             name=str(lib.get("Name") or ""),
                             collection_type=str(lib.get("CollectionType") or ""))
        s.add(slib)
        s.flush()
    return slib, str(lib.get("Name") or "")


def _upsert_work_from_emby_item(s, item, media_type, lib_name, dead_works):
    pids = item.get("ProviderIds") or {}
    w, created = _find_or_create_work(
        s,
        media_type=media_type,
        title=str(item.get("Name") or ""),
        original_title=str(item.get("OriginalTitle") or ""),
        year=item.get("ProductionYear"),
        overview=str(item.get("Overview") or ""),
        rating=item.get("CommunityRating"),
        genres=item.get("Genres") or [],
        origin_country=item.get("ProductionLocations") or [],
        meta_json=_extract_rich_meta(item),
        tmdb_id=_norm_provider_id(pids, "Tmdb"),
        imdb_id=_norm_provider_id(pids, "Imdb"),
        library_name=lib_name,
        emby_item_id=str(item.get("Id") or ""),
        source_key=config.SOURCE_NAME,
        intake_kind="emby_library",
        intake_label=config.SOURCE_NAME,
        asset_status="owned",
        dead_work_ids=dead_works,
    )
    if w is not None:
        _apply_emby_userdata(s, w, item.get("UserData") or {})
    return w, created


@without_base_filter
def sync_emby_items_incremental(batch: Dict[str, str]) -> Dict[str, Any]:
    """事件增量：只处理事件条目（电影/剧/单集），不扫全库、不推进 stale 状态机。"""
    started = time.time()
    stats: Dict[str, Any] = {"items": len(batch), "works_created": 0, "episodes_created": 0,
                             "resources_upserted": 0, "deleted_marked": 0, "skipped": 0, "error": ""}
    conn = EmbyConnector()
    try:
        uid = conn.primary_user_id()
        libs = conn.libraries()
        now = utcnow()
        with Session() as s:
            source = s.scalars(select(Source).where(Source.name == config.SOURCE_NAME)).first()
            if source is None:
                stats["error"] = "basic source not found"
                return stats
            source_id = source.source_id
            dead_works = set(s.scalars(select(Tombstone.work_id).where(
                Tombstone.active.is_(True), Tombstone.scope == "work",
                Tombstone.work_id.is_not(None))).all())
            touched_tv: set = set()
            for item_id, event in batch.items():
                if event == "library.deleted":
                    rvs = s.scalars(select(ResourceVersion).where(
                        ResourceVersion.source_id == source_id,
                        ResourceVersion.emby_item_id == item_id)).all()
                    for rv in rvs:
                        if rv.availability == "current":
                            rv.availability = "suspected_missing"
                            rv.missing_streak = int(rv.missing_streak or 0) + 1
                            stats["deleted_marked"] += 1
                    continue
                item = _fetch_emby_item(conn, uid, item_id)
                if item is None:
                    stats["skipped"] += 1
                    continue
                itype = str(item.get("Type") or "")
                slib, lib_name = _match_source_library(s, source_id, libs, item)
                # C1：Webhook 增量同步必须遵循库级 sync_domain，禁止将 AV/ignore 库条目误扫进影视域
                from ..domain.auth.sync_domain import resolve_library_sync_domain
                from ..domain.types import SyncDomain as _SyncDom
                _wh_dom = resolve_library_sync_domain(
                    getattr(source, "default_sync_domain", _SyncDom.FILM.value),
                    getattr(slib, "sync_domain", None) if slib else None,
                )
                if _wh_dom != _SyncDom.FILM:
                    stats["skipped"] += 1
                    continue
                slib_id = slib.id if slib else None
                if itype == "Movie":
                    w, created = _upsert_work_from_emby_item(s, item, "movie", lib_name, dead_works)
                    if w is None:
                        stats["skipped"] += 1
                        continue
                    stats["works_created"] += int(bool(created))
                    met = _extract_media_metrics(item)
                    if met["quality_summary"]:
                        w.best_quality = met["quality_summary"]
                    _upsert_resource(s, source_id, slib_id, w.work_id, item_id, "", met, item, now)
                    stats["resources_upserted"] += 1
                elif itype == "Series":
                    w, created = _upsert_work_from_emby_item(s, item, "tv", lib_name, dead_works)
                    if w is None:
                        stats["skipped"] += 1
                        continue
                    stats["works_created"] += int(bool(created))
                    touched_tv.add(w.work_id)
                elif itype == "Episode":
                    series_id = str(item.get("SeriesId") or "")
                    series_item = _fetch_emby_item(conn, uid, series_id) if series_id else None
                    if series_item is None:
                        stats["skipped"] += 1
                        continue
                    if not lib_name:
                        slib, lib_name = _match_source_library(s, source_id, libs, series_item)
                        slib_id = slib.id if slib else None
                    w, created = _upsert_work_from_emby_item(s, series_item, "tv", lib_name, dead_works)
                    if w is None:
                        stats["skipped"] += 1
                        continue
                    stats["works_created"] += int(bool(created))
                    touched_tv.add(w.work_id)
                    snum = int(item.get("ParentIndexNumber") if item.get("ParentIndexNumber") is not None else 1)
                    enum = int(item.get("IndexNumber") if item.get("IndexNumber") is not None else 0)
                    if enum <= 0:
                        stats["skipped"] += 1
                        continue
                    met = _extract_media_metrics(item)
                    ep = s.scalars(select(Episode).where(
                        Episode.work_id == w.work_id, Episode.season_number == snum,
                        Episode.episode_number == enum)).first()
                    ep_ud = item.get("UserData") or {}
                    ep_played = bool(ep_ud.get("Played"))
                    ep_ticks = int(ep_ud.get("PlaybackPositionTicks") or 0)
                    ep_lp = _parse_iso_dt(ep_ud.get("LastPlayedDate"))
                    ep_meta = {k: v for k, v in {
                        "premiere_date": item.get("PremiereDate"),
                        "date_created": item.get("DateCreated"),
                        "community_rating": item.get("CommunityRating"),
                        "runtime_ticks": int(item["RunTimeTicks"]) if item.get("RunTimeTicks") else None,
                        "emby_item_id": item_id,
                    }.items() if v is not None}
                    if ep is None:
                        ep = Episode(work_id=w.work_id, season_number=snum, episode_number=enum,
                                     title=str(item.get("Name") or "")[:512],
                                     overview=str(item.get("Overview") or ""), meta_json=ep_meta,
                                     best_quality=met["quality_summary"], is_played=ep_played,
                                     playback_position_ticks=0 if ep_played else ep_ticks,
                                     last_played_at=ep_lp, last_played_source=("emby" if ep_lp else ""), identity_status=w.identity_status,
                                     first_seen_at=now, last_seen_at=now)
                        s.add(ep)
                        s.flush()
                        stats["episodes_created"] += 1
                    else:
                        ep.last_seen_at = now
                        if ep_meta:
                            ep.meta_json = {**(ep.meta_json or {}), **ep_meta}
                        if met["quality_summary"]:
                            ep.best_quality = met["quality_summary"]
                        if ep_played:
                            ep.is_played = True
                            if ep_ticks <= 0:
                                # P0-2：远程已看不新于 VL 单集断点不清
                                if _played_clear_allowed(ep_lp, ep.last_played_at):
                                    ep.playback_position_ticks = 0
                            elif _played_clear_allowed(ep_lp, ep.last_played_at):
                                ep.playback_position_ticks = ep_ticks
                        elif ep_ticks > 0:
                            ep.is_played = False  # v3.5.28 远程在看中清存量已看
                            if ep_ticks > int(ep.playback_position_ticks or 0):
                                ep.playback_position_ticks = ep_ticks
                        _ep_vl = ep.last_played_at
                        if _ep_vl is not None and _ep_vl.tzinfo is None:
                            _ep_vl = _ep_vl.replace(tzinfo=timezone.utc)
                        if ep_lp:  # 出处规则内判新旧/可信度
                            record_last_played(ep, ep_lp, "emby")
                    if met["quality_summary"] and not w.best_quality:
                        w.best_quality = met["quality_summary"]
                    rv = _upsert_resource(s, source_id, slib_id, w.work_id, item_id, series_id, met, item, now)
                    stats["resources_upserted"] += 1
                    if not s.scalars(select(ResourceEpisodeLink.id).where(
                            ResourceEpisodeLink.resource_id == rv.resource_id,
                            ResourceEpisodeLink.episode_id == ep.episode_id)).first():
                        s.add(ResourceEpisodeLink(resource_id=rv.resource_id, episode_id=ep.episode_id))
                else:
                    stats["skipped"] += 1
            for wid in touched_tv:
                w = s.get(Work, wid)
                if w:
                    w.episode_count = int(s.scalar(select(func.count(Episode.episode_id)).where(
                        Episode.work_id == wid)) or 0)
                    w.season_count = int(s.scalar(select(func.count(func.distinct(Episode.season_number))).where(
                        Episode.work_id == wid)) or 0)
            s.add(AuditEvent(kind="emby_webhook_sync", actor="webhook", detail=dict(stats)))
            s.commit()
    finally:
        conn.close()
    stats["seconds"] = round(time.time() - started, 2)
    try:
        from .perf_cache import invalidate_all_read_caches
        invalidate_all_read_caches()
    except Exception:
        pass
    return stats
