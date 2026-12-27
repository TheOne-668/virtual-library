"""Virtual Library 后台 Worker：心跳 + 定时礼貌同步（有人播放自动让路）+ 定时全量 JSONL 资产备份。"""
import json
import logging
import os
import shutil
import signal
import uuid
import time
from datetime import datetime, timezone

from sqlalchemy import select

from .connectors.emby import EmbyConnector
from .core import config
from .db.session import (
    Session,
    _get_collections_mode_orders,
    _stored_midnight_mode,
    get_backup_settings,
    get_collections_order,
    get_emby_views_settings,
    get_favorite_persons,
    get_provider_settings,
    get_sync_policy_settings,
    get_smart_playlists,
    init_db,
)
from .models.schema import AppState, Collection, CollectionItem, Source, Tombstone, Work
from .services.app_state import merge_state as _merge_state
from .services.classifier import identity_fingerprint
from .services.mp_sync import sync_mp_subscriptions
from .services.runtime_config import apply_runtime_config
from .services.stream_resolver import run_targeted_watch_probe, run_today_airing_probe
from .services.sync_engine import batch_intake_items, sync_emby_source
from .services.progress_sync import sync_progress_all
from .services.trakt_sync import effective_trakt_credentials, get_trakt_settings_raw, sync_trakt_account

STOP = False
logger = logging.getLogger(__name__)


def _stop(*_):
    global STOP
    STOP = True


def prune_old_backups(max_keep: int = 3) -> int:
    """仅清理超出上限的自动快照 vl-assets-*.jsonl，绝不触碰历史冷备份文件。"""
    keep = max(1, int(max_keep or 3))
    if not config.BACKUP_DIR.exists():
        return 0
    files = sorted(
        config.BACKUP_DIR.glob("vl-assets-*.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for old in files[keep:]:
        try:
            old.unlink()
            removed += 1
        except Exception:
            pass
    return removed


def _prune_dir(d, max_keep: int) -> int:
    # 便携与全量（明文+旧加密）分别按保留份数轮换，不互相挤占名额
    from pathlib import Path as _P
    keep = max(1, int(max_keep or 3))
    removed = 0
    for patterns in (("vl-assets-*.jsonl",), ("vl-full-*.jsonl", "vl-full-*.jsonl.enc")):
        files = sorted(
            [p for pat in patterns for p in _P(d).glob(pat)],
            key=lambda x: x.stat().st_mtime, reverse=True)
        for old in files[keep:]:
            try:
                old.unlink(); removed += 1
            except Exception:
                pass
    return removed


def probe_backup_destination(d) -> dict:
    """保存目的地后自动监测连通性（v2.4.93）：本地测目录可写，WebDAV 测读写。
    返回 {id,name,ok,detail}；detail 为可直接显示的中文原因，不含密码。"""
    import time as _t
    from pathlib import Path as _P
    name = d.get("name") or d.get("type") or "目的地"
    t0 = _t.time()
    def _ms():
        return int((_t.time() - t0) * 1000)
    try:
        if not d.get("enabled", True):
            return {"id": d.get("id"), "name": name, "ok": None, "detail": "已停用，未监测"}
        if d.get("type") == "local":
            dest_dir = _P(str(d.get("target") or ""))
            if not dest_dir.is_absolute():
                raise ValueError("须填容器内绝对路径（如 /data/backups2，需在 compose 挂载）")
            dest_dir.mkdir(parents=True, exist_ok=True)
            probe_fp = dest_dir / ".vl-probe.txt"
            probe_fp.write_text("vl probe", encoding="utf-8")
            probe_fp.unlink(missing_ok=True)
            return {"id": d.get("id"), "name": name, "ok": True,
                    "detail": f"目录可写（{_ms()}ms）"}
        if d.get("type") == "webdav":
            import httpx
            from .services.provider_credentials import decrypt_password
            from .services.outbound import validate_user_service_url
            base = validate_user_service_url(str(d.get("target") or ""))
            auth = None
            if d.get("username"):
                pw = decrypt_password(d["password_enc"]) if d.get("password_enc") else ""
                auth = (d["username"], pw)
            # 先 PROPFIND 探活+鉴权，再 PUT 小文件验可写、DELETE 清理
            try:
                r = httpx.request("PROPFIND", base + "/", auth=auth,
                                  headers={"Depth": "0"}, timeout=10)
            except httpx.ConnectTimeout:
                raise RuntimeError("连接超时：地址/端口不通，或 WebDAV 服务未开启")
            except httpx.ConnectError as e:
                msg = str(e)
                if "SSL" in msg or "certificate" in msg.lower():
                    raise RuntimeError("SSL 证书错误：多半是自签名证书，改用 http 地址或换有效证书")
                raise RuntimeError("连不上：地址/端口不通，或 WebDAV 服务未开启")
            except httpx.TimeoutException:
                raise RuntimeError("请求超时：服务无响应")
            if r.status_code == 401:
                raise RuntimeError("账号或密码不对（HTTP 401）")
            if r.status_code == 403:
                raise RuntimeError("无权限访问该目录（HTTP 403）")
            if r.status_code == 404:
                raise RuntimeError("目录不存在（HTTP 404）：先在网盘里建好备份文件夹，或检查地址路径")
            if r.status_code not in (200, 207, 301, 302, 405):
                raise RuntimeError(f"WebDAV 探活失败 HTTP {r.status_code}")
            probe_url = f"{base}/.vl-probe.txt"
            pr = httpx.put(probe_url, content=b"vl probe", auth=auth, timeout=15)
            if pr.status_code == 401:
                raise RuntimeError("账号或密码不对（HTTP 401）")
            if pr.status_code not in (200, 201, 204):
                raise RuntimeError(f"目录不可写：上传探活文件失败 HTTP {pr.status_code}")
            try:
                httpx.request("DELETE", probe_url, auth=auth, timeout=10)
            except Exception:
                pass
            return {"id": d.get("id"), "name": name, "ok": True,
                    "detail": f"WebDAV 可读写（{_ms()}ms）"}
        raise ValueError("未知目的地类型")
    except Exception as e:
        return {"id": d.get("id"), "name": name, "ok": False, "detail": str(e)[:300]}


def distribute_backup(fp, destinations, max_keep: int = 3) -> list:
    """把快照分发到各目的地（v2.4.83）：本地目录复制 / WebDAV 网盘 PUT。
    单处失败不影响其他处；结果逐处记录。WebDAV 兼容 CD2/115/123 等网盘的 WebDAV 入口。"""
    from pathlib import Path as _P
    src = _P(fp)
    results = []
    for d in destinations or []:
        if not d.get("enabled", True):
            continue
        name = d.get("name") or d.get("type")
        try:
            if d.get("type") == "local":
                dest_dir = _P(str(d.get("target") or ""))
                if not dest_dir.is_absolute():
                    raise ValueError("本地目的地须填容器内绝对路径（如 /data/backups2，需在 compose 挂载）")
                dest_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest_dir / src.name)
                try:
                    os.chmod(dest_dir / src.name, 0o600)
                except Exception:
                    pass
                _prune_dir(dest_dir, max_keep)
                results.append({"id": d.get("id"), "name": name, "ok": True, "detail": f"已复制到 {dest_dir}"})
            elif d.get("type") == "webdav":
                import httpx
                from .services.provider_credentials import decrypt_password
                from .services.outbound import validate_user_service_url
                base = validate_user_service_url(str(d.get("target") or ""))
                auth = None
                if d.get("username"):
                    pw = decrypt_password(d["password_enc"]) if d.get("password_enc") else ""
                    auth = (d["username"], pw)
                url = f"{base}/{src.name}"
                # P0-5 原子上传：先 PUT 临时名，校验远端大小与本地一致，
                # 再 MOVE 成正式名，成功后才 prune。半截/截断上传不冒充
                # 正式备份、不挤掉旧备份名额；失败清理临时文件。
                import re as _re
                _size = src.stat().st_size
                _tmp_name = f"{src.name}.tmp-{uuid.uuid4().hex[:12]}"
                _tmp_url = f"{base}/{_tmp_name}"
                try:
                    with src.open("rb") as fh:
                        r = httpx.put(_tmp_url, content=fh, auth=auth, timeout=600)
                    if r.status_code not in (200, 201, 204):
                        raise RuntimeError(f"WebDAV 上传失败 HTTP {r.status_code}")
                    pr0 = httpx.request("PROPFIND", _tmp_url, auth=auth,
                                        headers={"Depth": "0"}, timeout=60)
                    _m = _re.search(r"getcontentlength[^>]*>\s*(\d+)\s*<",
                                    pr0.text or "", _re.I)
                    if pr0.status_code not in (200, 207) or not _m \
                            or int(_m.group(1)) != _size:
                        raise RuntimeError(
                            f"WebDAV 上传大小校验失败（本地 {_size} 字节，"
                            f"远端 {_m.group(1) if _m else '未知'}），已放弃本次上传")
                    mr = httpx.request("MOVE", _tmp_url, auth=auth,
                                       headers={"Destination": url,
                                                "Overwrite": "T"}, timeout=180)
                    if mr.status_code not in (200, 201, 204):
                        raise RuntimeError(f"WebDAV MOVE 失败 HTTP {mr.status_code}")
                except BaseException:
                    try:
                        httpx.request("DELETE", _tmp_url, auth=auth, timeout=30)
                    except Exception:
                        pass
                    raise
                # 清理网盘旧快照（MOVE 成功后才 prune；PROPFIND 失败不算备份失败）
                try:
                    pr = httpx.request("PROPFIND", base + "/", auth=auth, headers={"Depth": "1"}, timeout=60)
                    # 便携与全量（明文+旧加密）分别轮换，修全量只增不删
                    for pat in (r"vl-assets-[0-9-]+\.jsonl",
                                r"vl-full-[0-9-]+\.jsonl(?:\.enc)?"):
                        names = sorted(set(__import__("re").findall(pat, pr.text)), reverse=True)
                        for old in names[max(1, int(max_keep or 3)):]:
                            httpx.request("DELETE", f"{base}/{old}", auth=auth, timeout=60)
                except Exception:
                    pass
                results.append({"id": d.get("id"), "name": name, "ok": True, "detail": "已上传 WebDAV 网盘"})
            else:
                continue
        except Exception as e:
            results.append({"id": d.get("id"), "name": name, "ok": False, "detail": str(e)[:300]})
    return results


def list_backup_files() -> list:
    """列出备份目录下所有 JSONL 快照（含自动快照与历史冷备），按时间倒序。"""
    if not config.BACKUP_DIR.exists():
        return []
    out = []
    _files = list(config.BACKUP_DIR.glob("*.jsonl")) + list(
        config.BACKUP_DIR.glob("vl-full-*.jsonl.enc"))
    for p in sorted(_files, key=lambda x: x.stat().st_mtime, reverse=True):
        st = p.stat()
        out.append(
            {
                "name": p.name,
                "size_bytes": int(st.st_size),
                "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                "is_legacy": not p.name.startswith(("vl-assets-", "vl-full-")),
                "kind": "full" if p.name.startswith("vl-full-") else "portable",
                "encrypted": p.name.endswith(".enc"),
            }
        )
    return out


def _merge_collections_order_state(s, value) -> bool:
    """恢复「我的片单」三模式编排：只补空缺，绝不覆盖现有编排（v2.4.47）。

    新备份带 mode_orders：逐模式仅当现有该模式 order/hidden 皆空时套用。
    旧备份只有 order：仅当三模式现有编排全空时种子写入，避免打掉 hidden/其他模式。
    """
    if not isinstance(value, dict):
        return False
    current = _get_collections_mode_orders(s)
    changed = False
    raw_modes = value.get("mode_orders")
    if isinstance(raw_modes, dict) and raw_modes:
        for mode, mv in raw_modes.items():
            if mode not in current or not isinstance(mv, dict):
                continue
            if current[mode]["order"] or current[mode]["hidden"]:
                continue
            current[mode] = {
                "order": [str(x) for x in (mv.get("order") or []) if str(x).strip()],
                "hidden": [str(x) for x in (mv.get("hidden") or []) if str(x).strip()],
            }
            changed = changed or bool(current[mode]["order"] or current[mode]["hidden"])
    else:
        order = [str(x) for x in (value.get("order") or []) if str(x).strip()]
        hidden = [str(x) for x in (value.get("hidden") or []) if str(x).strip()]
        if (order or hidden) and not any(v["order"] or v["hidden"] for v in current.values()):
            for mode in current:
                current[mode] = {"order": list(order), "hidden": list(hidden)}
            changed = True
    if changed:
        cur = current[_stored_midnight_mode(s)]
        s.merge(AppState(key="collections_order",
                         value={"order": cur["order"], "hidden": cur["hidden"],
                                "mode_orders": current}))
    return changed


def restore_portable_backup(filename: str) -> dict:
    """从便携 JSONL 快照增量安全恢复（只增不减合并，不删除现有作品）。

    v2.4.47 补全：个人标注（收藏/已看/评分/重刷/标签/备注/置顶/分类锁定）、
    asset_status 原值、自定义片单及成员、删除墓碑、三模式编排。
    合并语义：只补缺失/取并集，旧备份标注不覆盖现有更新的标注。
    """
    # 与下载端点同口径校验（v2.5.12 审计中7）：仅 .jsonl、解析后须在备份目录内
    if (not filename or "/" in filename or "\\" in filename or ".." in filename
            or not filename.lower().endswith(".jsonl")):
        return {"ok": False, "error": "备份文件不存在"}
    try:
        safe_name = (config.BACKUP_DIR / filename).resolve()
        if safe_name.parent != config.BACKUP_DIR.resolve() or not safe_name.is_file():
            return {"ok": False, "error": "备份文件不存在"}
    except Exception:
        return {"ok": False, "error": "备份文件不存在"}
    items = []
    work_objs = []
    collections = []
    tombstones = []
    extra_states = {}
    skipped_lines = 0
    with safe_name.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                skipped_lines += 1
                continue
            kind = obj.get("kind")
            if kind == "work" and obj.get("title"):
                work_objs.append(obj)
                items.append(
                    {
                        "media_type": obj.get("media_type") or "movie",
                        "title": obj.get("title"),
                        "year": obj.get("year"),
                        "tmdb_id": obj.get("tmdb_id") or "",
                        "imdb_id": obj.get("imdb_id") or "",
                        "category": obj.get("category") or "",
                        # 旧备份没导 asset_status 时维持原口径 owned；新备份按原值
                        "asset_status": obj.get("asset_status") or "owned",
                        "mark_favorite": bool(obj.get("is_favorite")),
                        "mark_played": bool(obj.get("is_played")),
                    }
                )
            elif kind == "collection" and obj.get("name"):
                collections.append(obj)
            elif kind == "tombstone":
                tombstones.append(obj)
            elif kind == "app_state" and obj.get("key") in (
                "collections_order",
                "smart_playlists",
                "favorite_persons",
                "emby_views_settings",
                "provider_settings",
            ):
                extra_states[obj["key"]] = obj.get("value")
    if not items and not extra_states and not collections:
        return {"ok": False, "error": "快照中未解析出可恢复作品（仅支持 vl-assets-*.jsonl 便携快照）",
                "skipped_lines": skipped_lines}
    res = batch_intake_items(items=items, intake_kind="backup_restore", intake_label=f"快照恢复:{filename}") if items else {"created": 0, "updated": 0}

    # 旧 work_id -> 恢复后 work_id 映射（同 ID 命中优先，其次 TMDB/IMDb/标题+年份）
    id_map = {}
    annotations_applied = 0
    collections_restored = 0
    collection_items_added = 0
    tombstones_restored = 0
    with Session() as s:
        for obj in work_objs:
            w = None
            old_id = str(obj.get("work_id") or "")
            if old_id:
                try:
                    w = s.get(Work, uuid.UUID(old_id))
                except Exception:
                    w = None
            if w is None and obj.get("tmdb_id"):
                w = s.scalars(select(Work).where(Work.tmdb_id == str(obj["tmdb_id"]),
                                                Work.media_type == (obj.get("media_type") or "movie"))).first()
            if w is None and obj.get("imdb_id"):
                w = s.scalars(select(Work).where(Work.imdb_id == str(obj["imdb_id"]))).first()
            if w is None and obj.get("year"):
                # v2.5.48：恢复标题回退须同类型+同年且官方 ID 不冲突，
                # 同名异 ID 绝不把个人标注串到另一部。
                q = select(Work).where(
                    Work.canonical_title == obj.get("title"),
                    Work.media_type == (obj.get("media_type") or "movie"),
                    Work.year == obj["year"],
                    Work.merged_into_work_id.is_(None))
                for cand in s.scalars(q).all():
                    if obj.get("tmdb_id") and cand.tmdb_id and str(cand.tmdb_id) != str(obj["tmdb_id"]):
                        continue
                    if obj.get("imdb_id") and cand.imdb_id and str(cand.imdb_id).lower() != str(obj["imdb_id"]).lower():
                        continue
                    w = cand; break
            if w is None:
                continue
            if old_id:
                id_map[old_id] = w.work_id
            # 个人标注只补缺失/取并集，不覆盖现有
            touched = False
            if obj.get("is_favorite"):
                if not w.is_favorite:
                    w.is_favorite = True; touched = True
                from .services.watch_queue import ensure_loved_intent, favorite_intent_of
                if not favorite_intent_of(w):
                    ensure_loved_intent(w); touched = True  # 恢复收藏=真收藏（v2.5.29）
            if obj.get("is_played") and not w.is_played:
                w.is_played = True; touched = True
            if obj.get("personal_rating") is not None and w.personal_rating is None:
                w.personal_rating = int(obj["personal_rating"])
                w.personal_rating_updated_at = datetime.now(timezone.utc); touched = True
            if obj.get("rewatch_worthy") and not w.rewatch_worthy:
                w.rewatch_worthy = True; touched = True
            if int(obj.get("rewatch_count") or 0) > int(w.rewatch_count or 0):
                w.rewatch_count = int(obj["rewatch_count"]); touched = True
            tags = [str(t) for t in (obj.get("personal_tags") or []) if str(t).strip()]
            if tags:
                merged = list(dict.fromkeys(list(w.personal_tags or []) + tags))
                if merged != list(w.personal_tags or []):
                    w.personal_tags = merged; touched = True
            if obj.get("personal_note") and not (w.personal_note or ""):
                w.personal_note = str(obj["personal_note"]); touched = True
            if obj.get("is_pinned") and not w.is_pinned:
                w.is_pinned = True; touched = True
            if obj.get("category_locked") and not w.category_locked:
                w.category_locked = True
                if obj.get("category"):
                    w.primary_category = str(obj["category"])
                if obj.get("sub_category"):
                    w.sub_category = str(obj["sub_category"])
                w.category_source = str(obj.get("category_source") or "manual")
                touched = True
            if touched:
                annotations_applied += 1
        # 自定义片单及成员（按稳定 ID 优先、其次同名超管片单；成员只增不减）
        for col_obj in collections:
            col = None
            cid = str(col_obj.get("collection_id") or "")
            if cid:
                try:
                    col = s.get(Collection, uuid.UUID(cid))
                except Exception:
                    col = None
            if col is None:
                col = s.scalars(select(Collection).where(Collection.name == col_obj["name"],
                                                       Collection.owner_user_id.is_(None))).first()
            if col is None:
                col = Collection(name=str(col_obj["name"]),
                                 description=str(col_obj.get("description") or ""))
                s.add(col)
                s.flush()
                collections_restored += 1
            existing = set(s.scalars(select(CollectionItem.work_id).where(
                CollectionItem.collection_id == col.collection_id)).all())
            for idx, old_wid in enumerate(col_obj.get("work_ids") or []):
                wid = id_map.get(str(old_wid))
                if wid and wid not in existing:
                    s.add(CollectionItem(collection_id=col.collection_id, work_id=wid,
                                         sort_order=idx))
                    existing.add(wid)
                    collection_items_added += 1
        # 删除墓碑（目标库已有活跃墓碑不重复建；作品不存在则跳过）
        for tb in tombstones:
            wid = id_map.get(str(tb.get("work_id") or ""))
            if not wid:
                continue
            exists = s.scalars(select(Tombstone).where(
                Tombstone.work_id == wid, Tombstone.scope == (tb.get("scope") or "work"),
                Tombstone.active.is_(True))).first()
            if not exists:
                _w = s.get(Work, wid)
                s.add(Tombstone(scope=str(tb.get("scope") or "work"), work_id=wid,
                                reason=str(tb.get("reason") or "快照恢复"), actor="backup_restore",
                                active=True,
                                media_type=_w.media_type if _w else "",
                                title_snapshot=_w.canonical_title if _w else "",
                                year_snapshot=_w.year if _w else None,
                                tmdb_snapshot=(_w.tmdb_id or "") if _w else "",
                                imdb_snapshot=(_w.imdb_id or "") if _w else "",
                                identity_fingerprint=identity_fingerprint(
                                    _w.media_type, _w.canonical_title, _w.year,
                                    _w.tmdb_id, _w.imdb_id) if _w else ""))
                tombstones_restored += 1
        # app_state：collections_order 走只补空缺合并，其余维持整体恢复
        states_restored = 0
        for k, v in extra_states.items():
            if not isinstance(v, dict):
                continue
            if k == "collections_order":
                if _merge_collections_order_state(s, v):
                    states_restored += 1
            else:
                s.merge(AppState(key=k, value=v))
                states_restored += 1
        s.commit()
    return {"ok": True, "file": filename, "states_restored": states_restored,
            "annotations_applied": annotations_applied,
            "collections_restored": collections_restored,
            "collection_items_added": collection_items_added,
            "tombstones_restored": tombstones_restored,
            "skipped_lines": skipped_lines, **res}


def _collections_order_export(s) -> dict:
    """导出三模式完整编排（order+hidden+mode_orders），不再只导当前模式 order。"""
    modes = _get_collections_mode_orders(s)
    cur = modes[_stored_midnight_mode(s)]
    return {"order": cur["order"], "hidden": cur["hidden"], "mode_orders": modes}


def export_portable_backup() -> str:
    """导出人类可读的便携 JSONL 资产快照，确保极端情况下一键 100% 恢复个人影视资产。"""
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    fp = config.BACKUP_DIR / f"vl-assets-{ts}.jsonl"
    tmp_fp = config.BACKUP_DIR / f".vl-assets-{ts}.jsonl.tmp"
    try:
        with Session() as s:
            works = s.scalars(select(Work)).all()
            tombstones = s.scalars(select(Tombstone).where(Tombstone.active.is_(True))).all()
            with tmp_fp.open("w", encoding="utf-8") as fh:
                for w in works:
                    fh.write(
                        json.dumps(
                            {
                                "kind": "work",
                                "work_id": str(w.work_id),
                                "media_type": w.media_type,
                                "title": w.canonical_title,
                                "year": w.year,
                                "tmdb_id": w.tmdb_id,
                                "imdb_id": w.imdb_id,
                                "category": w.primary_category,
                                "sub_category": getattr(w, "sub_category", "") or "",
                                "category_source": w.category_source,
                                "asset_status": w.asset_status,
                                "category_locked": w.category_locked,
                                "is_favorite": w.is_favorite,
                                "is_played": w.is_played,
                                "personal_rating": w.personal_rating,
                                "rewatch_worthy": bool(w.rewatch_worthy),
                                "rewatch_count": int(w.rewatch_count or 0),
                                "personal_tags": list(w.personal_tags or []),
                                "personal_note": w.personal_note or "",
                                "is_pinned": bool(w.is_pinned),
                                "intake_tags": w.intake_tags,
                                "episode_count": w.episode_count,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                for tb in tombstones:
                    fh.write(
                        json.dumps(
                            {
                                "kind": "tombstone",
                                "scope": tb.scope,
                                "work_id": str(tb.work_id) if tb.work_id else None,
                                "reason": tb.reason,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                # 全状态防灾快照：自定义片单 + 成员 + 智能规则片单 + 收藏人物 + 映射设置 + 供源策略（绝不含任何密钥）
                for col in s.scalars(select(Collection)).all():
                    c_wids = [
                        str(x)
                        for x in s.scalars(
                            select(CollectionItem.work_id)
                            .where(CollectionItem.collection_id == col.collection_id)
                            .order_by(CollectionItem.sort_order.asc(), CollectionItem.created_at.asc())
                        ).all()
                    ]
                    fh.write(
                        json.dumps(
                            {
                                "kind": "collection",
                                "collection_id": str(col.collection_id),
                                "name": col.name,
                                "description": col.description or "",
                                "work_ids": c_wids,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                for st_key, st_val in (
                    ("collections_order", _collections_order_export(s)),
                    ("smart_playlists", {"items": get_smart_playlists(s)}),
                    ("favorite_persons", {"items": get_favorite_persons(s)}),
                    ("emby_views_settings", get_emby_views_settings(s)),
                    ("provider_settings", get_provider_settings(s)),
                ):
                    fh.write(
                        json.dumps({"kind": "app_state", "key": st_key, "value": st_val}, ensure_ascii=False) + "\n"
                    )
            try:
                os.chmod(tmp_fp, 0o600)  # 便携快照含个人数据，与全量同口径收紧
            except Exception:
                pass
            os.replace(tmp_fp, fp)  # 原子落盘：半截文件不进备份列表、不占保留名额
            cfg_snapshot = dict(get_backup_settings(s, public=False) or {})
        # C22 短事务铁律：关闭上方 DB Session 后，再执行全量导出与 WebDAV 长耗时外网上传（最长 600s），
        # 彻底杜绝 PG 60s idle-in-transaction 杀连接！
        max_keep = int(cfg_snapshot.get("max_keep", 3) or 3)
        destinations = list(cfg_snapshot.get("destinations") or [])
        full_fp = None
        try:
            from .services.full_backup import export_full_backup, prune_full_backups

            full_fp = export_full_backup(encrypt=False)
            prune_full_backups(max_keep)
        except Exception as _fe:
            logger.warning("[backup] 真全量备份失败（便携快照已成）：%s", type(_fe).__name__)
        _attempt_at = datetime.now(timezone.utc).isoformat()
        prune_old_backups(max_keep)
        results = distribute_backup(fp, destinations, max_keep)
        if full_fp:
            results = results + distribute_backup(full_fp, destinations, max_keep)

        with Session() as s_fin:
            cfg = get_backup_settings(s_fin, public=False)
            cfg["last_results"] = results
            # P0-5：任一目的地失败或真全量未产出，不推进 last_backup_at/
            # last_backup_file（worker 计时认它，推进了失败也要等满周期）；
            # 只记尝试时间与错误，下轮短退避重试。
            _all_ok = bool(full_fp) and all(r.get("ok") for r in results)
            if _all_ok:
                cfg["last_backup_at"] = _attempt_at
                cfg["last_backup_file"] = fp.name
                cfg["last_full_backup_file"] = full_fp.rsplit("/", 1)[-1]
                cfg.pop("last_backup_error", None)
            else:
                cfg["last_backup_attempt_at"] = _attempt_at
                cfg["last_backup_error"] = (
                    "真全量备份未产出" if not full_fp else
                    "；".join(f"{r.get('name')}：{r.get('detail')}"
                              for r in results if not r.get("ok"))[:300])
            by_id = {r.get("id"): r for r in results}
            for d in cfg.get("destinations") or []:
                r = by_id.get(d.get("id"))
                if r:
                    d["last_status"] = ("成功：" if r["ok"] else "失败：") + r["detail"]
                    d["last_at"] = _attempt_at
            _merge_state(s_fin, "backup_settings", cfg)
            s_fin.commit()
    except BaseException:
        # 导出失败不残留 .tmp 隐藏垃圾文件（v2.4.50）；成功时 tmp 已被 replace 走，unlink 无操作
        tmp_fp.unlink(missing_ok=True)
        raise
    return str(fp)


def _bump_cache_epoch() -> None:
    """worker 写库后递增 cache_epoch，vl-app 请求前感知清缓存（v2.5.48）。"""
    try:
        from .services.cache_epoch import bump_cache_epoch
        bump_cache_epoch()
    except Exception:
        pass


def _daily_full_window(now=None) -> bool:
    """每日/每月全量固定凌晨 2 点开始（哥哥 2026-12-23 定，Asia/Shanghai）：
    到期后只在 02:00–02:59 窗口内启动，手动立即同步不受限。"""
    try:
        from zoneinfo import ZoneInfo
        local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Asia/Shanghai"))
    except Exception:
        local = datetime.now()
    return local.hour == 2


def _av_daily_sync_window(now=None) -> tuple[bool, str]:
    """V3.5.64 AV 每日定时同步窗口（Asia/Shanghai 20:30–21:59）：
    衔接飞牛 19:00 AI 归档 → 20:00 TTD STRM → 20:30 VL 记账；忙则退避 15 分钟在窗口内自动补跑。"""
    try:
        from zoneinfo import ZoneInfo
        local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Asia/Shanghai"))
    except Exception:
        local = datetime.now()
    in_win = (local.hour == 20 and local.minute >= 30) or (local.hour == 21)
    return in_win, local.strftime("%Y-%m-%d")


def _run_scheduled_av_daily_sync(now=None) -> dict | None:
    """执行每日一次 AV 基本盘礼貌全量 + AVDB 订阅同步（有人播放自动让路退避）。"""
    in_win, today_str = _av_daily_sync_window(now)
    if not in_win:
        return None
    from .services.app_state import read_state as _read_state
    with Session() as s:
        st, _ = _read_state(s, "av_daily_sync_last_run")
    if st.get("last_date") == today_str:
        return None
    last_try = float(st.get("last_attempt_ts") or 0.0)
    if time.time() - last_try < 900:
        return None

    # 查找所有已启用 AV 基本盘源
    with Session() as s:
        from .models.schema import SourceLibrary
        av_sources = []
        for src in s.scalars(
            select(Source).where(
                Source.enabled.is_(True),
                Source.kind == "emby",
                Source.role == "owned_media",
                Source.scan_enabled.is_(True),
            )
        ).all():
            cfg = src.config_json or {}
            has_av_lib = bool(
                s.scalar(
                    select(SourceLibrary.id).where(
                        SourceLibrary.source_id == src.source_id,
                        SourceLibrary.sync_domain == "av",
                    ).limit(1)
                )
            )
            if has_av_lib or str(getattr(src, "default_sync_domain", "") or "").lower() == "av":
                av_sources.append((src.name, str(src.base_url or "").strip(), cfg))

    if not av_sources:
        return None

    # 礼貌检测：若任一 AV 基本盘有人正在播放则推迟 15 分钟在 21:00 前补跑
    for sname, base_url, cfg in av_sources:
        try:
            url = base_url or str(cfg.get("url") or "").strip()
            api_key = str(cfg.get("api_key") or "").strip()
            if url and api_key:
                conn = EmbyConnector(base_url=url, api_key=api_key, user_id=str(cfg.get("user_id") or ""))
                try:
                    if conn.active_playback_count() > 0:
                        with Session() as s:
                            _merge_state(s, "av_daily_sync_last_run", {**st, "last_attempt_ts": time.time(), "status": "deferred_busy"})
                            s.commit()
                        logger.info("[av-daily-sync] %s 正在播放，顺延 15 分钟重试", sname)
                        return {"status": "deferred_busy", "source": sname}
                finally:
                    conn.close()
        except Exception:
            pass

    results = []
    any_ok = False
    for sname, _, _ in av_sources:
        try:
            res = sync_emby_source(source_name=sname, trigger="scheduled")
            results.append({"source": sname, "ok": not (isinstance(res, dict) and res.get("error"))})
            if isinstance(res, dict) and not res.get("error") and res.get("status") != "skipped":
                any_ok = True
        except Exception as exc:
            logger.warning("[av-daily-sync] 同步 %s 异常: %s", sname, exc)
            results.append({"source": sname, "ok": False, "error": str(exc)[:180]})

    avdb_ok = False
    try:
        from .services.avdb_sync import sync_avdb_subscriptions
        with Session() as s:
            avdb_res = sync_avdb_subscriptions(s)
            s.commit()
            avdb_ok = bool(isinstance(avdb_res, dict) and avdb_res.get("ok"))
    except Exception as exc:
        logger.warning("[av-daily-sync] AVDB 订阅同步异常: %s", exc)

    now_iso = datetime.now(timezone.utc).isoformat()
    new_state = {
        "last_attempt_ts": time.time(),
        "last_attempt_at": now_iso,
        "sources": results,
        "avdb_ok": avdb_ok,
        "status": "ok" if any_ok else "partial",
    }
    if any_ok:
        new_state["last_date"] = today_str
        new_state["last_success_at"] = now_iso
        _bump_cache_epoch()
    else:
        new_state["last_date"] = st.get("last_date") or ""
    with Session() as s:
        _merge_state(s, "av_daily_sync_last_run", new_state)
        s.commit()
    return new_state


def main() -> None:
    # v2.5.47：worker 此前无 logging 配置，logger.warning 靠 lastResort
    # 裸输出无时间/级别；统一格式与 app 一致，docker logs 可定位。
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # v2.5.81 URL 含 api_key 不进日志
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    from .services.base_filter import _enabled as _bf_enabled
    _bf_enabled.set(False)  # worker 同步/备份豁免初始源隐藏过滤
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    init_db()
    try:  # 启动回收僵尸 running（进程重启打断残留，不等前端查询触发）
        from .services.sync_engine import recover_stale_sync_runs

        _recovered = recover_stale_sync_runs()
        if _recovered:
            logger.warning("[sync] 回收僵尸 running 同步任务 %s 条", _recovered)
    except Exception:
        pass
    apply_runtime_config()
    try:  # 基本盘补登记（v2.4.34，同 app 启动口径）
        from .services.base_sources import ensure_base_sources
        with Session() as _s:
            ensure_base_sources(_s)
    except Exception:
        pass
    # 启动时从数据库读取上次成功同步与备份时间，避免每次重启立刻重复跑同步
    last_sync = 0.0
    last_backup_ts = 0.0
    with Session() as s:
        from .models.schema import Source
        src = s.scalars(select(Source).where(Source.name == config.SOURCE_NAME)).first()
        if src and src.last_success_at:
            last_sync = src.last_success_at.timestamp()
        bcfg0 = get_backup_settings(s)
        if bcfg0.get("last_backup_at"):
            try:
                last_backup_ts = datetime.fromisoformat(str(bcfg0["last_backup_at"])).timestamp()
            except Exception:
                last_backup_ts = 0.0
    interval_sec = config.SYNC_INTERVAL_HOURS * 3600
    # MP 订阅中心：每小时同步（事件触发走 webhook 及时同步，见 mp_sync）
    last_mp_sync = 0.0
    with Session() as s:
        mp_src = s.scalars(select(Source).where(Source.name == "MoviePilot订阅中心")).first()
        if mp_src and mp_src.last_success_at:
            last_mp_sync = mp_src.last_success_at.timestamp()
    mp_interval_sec = config.MP_SYNC_INTERVAL_MINUTES * 60
    last_trakt_attempt = 0.0  # v2.5.54 Trakt 每日自动同步失败退避

    while not STOP:
      try:
          try:
              apply_runtime_config()
          except Exception:
              pass
          interval_sec = config.SYNC_INTERVAL_HOURS * 3600
          mp_interval_sec = config.MP_SYNC_INTERVAL_MINUTES * 60
          now = datetime.now(timezone.utc)
          with Session() as s:
              s.merge(AppState(key="worker_heartbeat", value={"at": now.isoformat(), "version": config.VERSION}))
              bcfg = get_backup_settings(s)
              s.commit()

          # 全局同步每月一次（v2.5.41 哥哥定；v2.5.73 到期后固定凌晨 2 点开始）：
          # 开开关服拉收藏/历史/进度 + 分发进度，独立 30 天计时（读上次完成时间，重启不重复刷）
          try:
              from .services.app_state import read_state as _read_state
              with Session() as s:
                  _ps_last, _ = _read_state(s, "progress_sync_last_run")
              # P1-6：成功认 finished_at 走 30 天；partial（失败/守卫中止）
              # 不写 finished_at，认 partial_at + 短退避到期重试，不等满月
              _ps_due = True
              _ps_when = _ps_last.get("finished_at") or _ps_last.get("partial_at")
              if _ps_when:
                  try:
                      _ps_ts = datetime.fromisoformat(
                          str(_ps_when).replace("Z", "+00:00")).timestamp()
                      _ps_wait = (30 * 24 * 3600 if _ps_last.get("finished_at")
                                  else int(_ps_last.get("retry_after_seconds") or 6 * 3600))
                      _ps_due = (time.time() - _ps_ts) >= _ps_wait
                  except Exception:
                      _ps_due = True
              if _ps_due and _daily_full_window(now):
                  sync_progress_all(trigger="monthly")
                  _bump_cache_epoch()
          except Exception:
              pass

          # V3.5.64 AV 基本盘 + AVDB 订阅每日 20:30 礼貌定时全量同步（忙则延后，21:00+ 窗口内补跑）
          try:
              _run_scheduled_av_daily_sync(now)
          except Exception:
              pass

          # 礼貌定时同步：每 N 小时跑一次；若 Emby 有人播放则推迟 10 分钟让路
          if config.EMBY_NEW_APIKEY and (time.time() - last_sync) >= interval_sec and _daily_full_window(now):
              busy = 0
              try:
                  conn = EmbyConnector()
                  try:
                      busy = conn.active_playback_count()
                  finally:
                      conn.close()
              except Exception:
                  busy = 0
              if busy == 0:
                  sync_res = sync_emby_source(source_name=config.SOURCE_NAME, trigger="scheduled")
                  _bump_cache_epoch()
                  # 集信息补全：连载剧未播集/播出日/简介/标题（TMDB，限量防打爆）
                  try:
                      from .services.tmdb_enricher import backfill_all_episode_metadata, backfill_chinese_metadata, enrich_missing_works
                      # v2.5.50 TMDB 未补全自动全部补齐（限流+退避重试，
                      # 补不上的记原因），不靠手动逐批点
                      backfill_chinese_metadata(limit=200)
                      backfill_all_episode_metadata(limit=120)
                  except Exception:
                      pass
                  # v2.5.54 哥哥定：Trakt 真定时每日同步（见下方独立计时，
                  # 不再绑基本盘周期；手动立即同步照常）
                  # v2.4.47：失败/被跳过不当成功——10 分钟后重试，不吞掉整个同步周期
                  if isinstance(sync_res, dict) and (sync_res.get("error") or sync_res.get("status") == "skipped"):
                      last_sync = time.time() - interval_sec + 600
                  else:
                      last_sync = time.time()
              else:
                  last_sync = time.time() - interval_sec + 600

          # TMDB 独立连续补全（哥哥定）：不绑基本盘周期，worker 每轮
          # 触发异步线程分批限流补完为止；已在跑则跳过，补不上退避重试。
          try:
              from .services.tmdb_enricher import trigger_tmdb_enrich_async
              trigger_tmdb_enrich_async(trigger="worker")
          except Exception:
              pass

          # v2.5.54 Trakt 真定时每日同步：开关 auto_sync 生效，
          # 距上次成功满 24 小时且到凌晨 2 点窗口跑一轮双向；失败次日 2 点重试。
          try:
              with Session() as s:
                  _tcfg = get_trakt_settings_raw(s)
              _tauth = bool(str(_tcfg.get("access_token") or "").strip()
                            or str(_tcfg.get("username") or "").strip())
              if _tcfg.get("auto_sync", True) and _tauth:
                  _tlast = 0.0
                  if _tcfg.get("last_sync_at"):
                      try:
                          _tlast = datetime.fromisoformat(
                              str(_tcfg["last_sync_at"]).replace("Z", "+00:00")).timestamp()
                      except Exception:
                          _tlast = 0.0
                  if (time.time() - _tlast >= 24 * 3600
                          and time.time() - last_trakt_attempt >= 3600
                          and _daily_full_window(now)):
                      last_trakt_attempt = time.time()
                      _tres = sync_trakt_account()
                      if isinstance(_tres, dict) and not _tres.get("error"):
                          _bump_cache_epoch()
          except Exception:
              pass

          # MP 订阅每小时同步（轻量，不让路播放；失败下轮重试）
          if config.MP_API_TOKEN and (time.time() - last_mp_sync) >= mp_interval_sec:
              mp_res = None
              try:
                  mp_res = sync_mp_subscriptions(trigger="scheduled")
                  _bump_cache_epoch()
              except Exception:
                  mp_res = None
              # MP 同步失败同样不当成功：10 分钟后重试
              if isinstance(mp_res, dict) and mp_res.get("ok"):
                  last_mp_sync = time.time()
              else:
                  last_mp_sync = time.time() - mp_interval_sec + 600

          # 定向「活跃盯源」轻巡检（待观看/观看中/订阅未入库/缺源橙点/勾选片单，绝不扫全库）
          try:
              with Session() as s:
                  ps = get_provider_settings(s)
              wt_hours = int(ps.get("watch_interval_hours") or 0)
              if ps.get("watch_enabled", True) and wt_hours > 0:
                  last_wt = 0.0
                  if ps.get("last_watch_probe_at"):
                      try:
                          last_wt = datetime.fromisoformat(str(ps["last_watch_probe_at"]).replace("Z", "+00:00")).timestamp()
                      except Exception:
                          last_wt = 0.0
                  if (time.time() - last_wt) >= wt_hours * 3600:
                      with Session() as s:
                          run_targeted_watch_probe(s, max_items=60, force=False)
                      _bump_cache_epoch()
          except Exception:
              pass

          # 今日播出优先巡检（v2.4.57 定稿）：默认每 6 小时一轮（一天 4 次）小批量查新集；
          # 普通活跃盯源默认每周一轮（watch_interval_hours=168），点开详情/播放按需单独询问。
          try:
              with Session() as s:
                  sp = get_sync_policy_settings(s)
              td_hours = int(sp.get("today_watch_interval_hours") or 0)
              if td_hours > 0:
                  last_td = 0.0
                  if sp.get("last_today_watch_probe_at"):
                      try:
                          last_td = datetime.fromisoformat(str(sp["last_today_watch_probe_at"]).replace("Z", "+00:00")).timestamp()
                      except Exception:
                          last_td = 0.0
                  if (time.time() - last_td) >= td_hours * 3600:
                      with Session() as s:
                          run_today_airing_probe(s, max_items=30,
                                                 fresh_skip_hours=max(0.5, min(4.0, td_hours - 1)) if td_hours > 1 else 0.5)
                      _bump_cache_epoch()
          except Exception:
              pass

          # 按设置开关与频次自动备份便携 JSONL 快照
          if bcfg.get("enabled"):
              b_interval = max(1, int(bcfg.get("interval_hours") or 24)) * 3600
              if (time.time() - last_backup_ts) >= b_interval:
                  try:
                      export_portable_backup()
                      # P0-5：last_backup_at 未推进（分发/全量失败）则
                      # 30 分钟后重试，不按成功等满备份周期
                      with Session() as s:
                          _ba = get_backup_settings(s).get("last_backup_at")
                      _ba_ts = 0.0
                      if _ba:
                          try:
                              _ba_ts = datetime.fromisoformat(
                                  str(_ba).replace("Z", "+00:00")).timestamp()
                          except Exception:
                              _ba_ts = 0.0
                      if _ba_ts > last_backup_ts:
                          last_backup_ts = _ba_ts
                      else:
                          last_backup_ts = time.time() - b_interval + 1800
                  except Exception:
                      last_backup_ts = time.time() - b_interval + 1800

          for _ in range(30):
              if STOP:
                  break
              time.sleep(1)


      except Exception:
        # v2.4.47：单轮异常不退出 worker，下一轮继续（心跳/备份/盯源不全停）
        time.sleep(5)
    try:  # 退出前 flush 请求统计缓冲
        from .services.provider_stats import flush_stats
        flush_stats()
    except Exception:
        pass

if __name__ == "__main__":
    main()
