"""海报与背景图本地磁盘持久化缓存服务（V3.5 三空间物理目录隔离 + AV 双路独立取图）。

安全与持久化契约：
1. 按空间物理分目录落盘：
   - POSTER_DIR/regular/
   - POSTER_DIR/midnight/
   - POSTER_DIR/av/
   （常规/午夜兼容只读旧版扁平 POSTER_DIR 历史缓存；AV 严禁读写扁平目录，彻底杜绝跨空间串图）
2. 保证即使上游 Emby 服下线、删片、换基本盘或 AVDB 离线，已落盘海报依然按 work_id 永久可用；
3. 同一目标 singleflight 锁 + 唯一临时名原子替换，高并发零 500。
"""
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple

import httpx

from ..connectors.emby import EmbyConnector
from ..core import config
from ..models.schema import PosterCache, Work, utcnow
from .http_guard import fetch_capped

_POSTER_MISS_UNTIL: Dict[str, float] = {}

_path_locks: Dict[str, threading.Lock] = {}
_path_locks_guard = threading.Lock()


@contextmanager
def path_lock(fp: Path) -> Iterator[None]:
    key = str(fp)
    with _path_locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _path_locks[key] = lock
    with lock:
        yield


def atomic_write_bytes(fp: Path, content: bytes) -> None:
    """唯一临时名（pid+线程+uuid）写入后原子 replace；异常清理残留 tmp。"""
    fp.parent.mkdir(parents=True, exist_ok=True)
    tmp = fp.with_name(
        f".{fp.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:12]}"
    )
    try:
        tmp.write_bytes(content)
        tmp.replace(fp)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def work_poster_space(work: Work) -> str:
    """返回作品所属物理海报隔离空间：av | midnight | regular。"""
    if getattr(work, "classification_state", "") == "av" or (work.primary_category or "") == "AV":
        return "av"
    if (work.primary_category or "") == "午夜剧场" or getattr(work, "classification_state", "") == "midnight":
        return "midnight"
    return "regular"


def poster_file_for_space(space: str, work_id: str, img_type: str) -> Path:
    sp = space if space in ("regular", "midnight", "av") else "regular"
    kind = "backdrop" if img_type.lower() == "backdrop" else "primary"
    return config.POSTER_DIR / sp / f"{work_id}_{kind}.jpg"


def _legacy_flat_poster_file(work_id: str, img_type: str) -> Path:
    kind = "backdrop" if img_type.lower() == "backdrop" else "primary"
    return config.POSTER_DIR / f"{work_id}_{kind}.jpg"


def _poster_file(work_id: str, img_type: str, space: str = "regular") -> Path:
    return poster_file_for_space(space, work_id, img_type)


def _read_existing_poster(work: Work, img_type: str) -> Optional[Tuple[bytes, str]]:
    space = work_poster_space(work)
    wid = str(work.work_id)
    whex = work.work_id.hex
    # 1. 优先读三空间隔离目录
    for stem in (wid, whex):
        fp = poster_file_for_space(space, stem, img_type)
        try:
            if fp.is_file() and fp.stat().st_size > 0:
                return fp.read_bytes(), "image/jpeg"
        except OSError:
            pass
    # 2. 仅常规/午夜兼容历史扁平缓存（AV 严禁读取扁平目录！）
    if space != "av":
        for stem in (wid, whex):
            fp_old = _legacy_flat_poster_file(stem, img_type)
            try:
                if fp_old.is_file() and fp_old.stat().st_size > 0:
                    return fp_old.read_bytes(), "image/jpeg"
            except OSError:
                pass
    return None


def get_or_fetch_poster(session, work: Work, img_type: str = "Primary") -> Optional[Tuple[bytes, str]]:
    """同目标 singleflight 入口：并发同图只拉一次，其余等锁后命中磁盘。"""
    if str(img_type or "").lower() == "thumb":
        img_type = "Backdrop"  # 剧照 Thumb 与背景图同源（v3.5.15）
    hit = _read_existing_poster(work, img_type)
    if hit is not None:
        return hit
    space = work_poster_space(work)
    fp = poster_file_for_space(space, str(work.work_id), img_type)
    with path_lock(fp):
        return _get_or_fetch_poster_locked(session, work, img_type)


def _fetch_fresh_poster(session, work: Work, img_type: str = "Primary") -> Tuple[Optional[Tuple[bytes, str]], str]:
    """按空间分轨从上游拉取最新高清图（方案 A 均衡高清档：主海报 900px / TMDB w780；背景图 1920px / TMDB original）。"""
    space = work_poster_space(work)
    wid = str(work.work_id)
    fetched: Optional[Tuple[bytes, str]] = None
    source_label = ""
    is_bd = img_type.lower() == "backdrop"

    # === AV 独立域取图管道（AVDB 高清 R18/JavDB 优先 -> AV Emby 多源原生兜底，绝不走 TMDB 或影视基本盘）===
    if space == "av":
        miss_key = f"av:{wid}:{img_type.lower()}"
        now_ts = time.time()
        if _POSTER_MISS_UNTIL.get(miss_key, 0.0) < now_ts:
            try:
                from ..adapters.av_metadata import fetch_av_poster_bytes

                got = fetch_av_poster_bytes(session, work, img_type=img_type)
                if got is not None:
                    fetched = (got[0], got[1])
                    source_label = got[2]
            except Exception:
                fetched = None
            if fetched is None:
                _POSTER_MISS_UNTIL[miss_key] = now_ts + 600.0
        return fetched, source_label

    # === 影视域（常规 / 午夜）取图管道（方案 A 均衡高清档）===
    # 1. 上游影视基本盘 Emby item_id
    if work.emby_primary_item_id and config.EMBY_NEW_APIKEY:
        try:
            conn = EmbyConnector()
            try:
                fetched = conn.fetch_image(
                    work.emby_primary_item_id,
                    image_type="Backdrop" if is_bd else "Primary",
                    max_width=1920 if is_bd else 900,
                    quality=92,
                )
                if fetched:
                    source_label = "emby"
            finally:
                conn.close()
        except Exception:
            fetched = None

    # 2. TMDB 相对路径或完整图片 URL
    if fetched is None:
        raw_path = str((work.backdrop_path if is_bd else work.poster_path) or "").strip()
        img_url = ""
        if raw_path.startswith(("http://", "https://")):
            img_url = raw_path
        elif raw_path.startswith("/"):
            size = "original" if is_bd else "w780"
            img_url = f"https://image.tmdb.org/t/p/{size}{raw_path}"
        if img_url:
            try:
                if img_url.startswith("http://"):
                    img_url = "https://" + img_url[len("http://"):]
                content, ctype, _final = fetch_capped(
                    img_url, max_bytes=16 * 1024 * 1024, timeout=18.0
                )
                if content and len(content) > 500 and (
                    ctype.lower().startswith("image/") or not ctype
                ):
                    fetched = (content, ctype or "image/jpeg")
                    source_label = "tmdb"
            except Exception:
                fetched = None

    # 3. 仍无图但有 TMDB ID：实时向 TMDB 补查
    if fetched is None and work.tmdb_id and str(work.tmdb_id).strip().isdigit():
        miss_key = f"tmdb:{wid}:{img_type.lower()}"
        now_ts = time.time()
        if _POSTER_MISS_UNTIL.get(miss_key, 0.0) < now_ts:
            try:
                from .tmdb_enricher import get_tmdb_api_key

                api_key = get_tmdb_api_key(session)
                if api_key:
                    kind = "tv" if work.media_type == "tv" else "movie"
                    tid = str(work.tmdb_id).strip()
                    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                        found_path = ""
                        for lang in ("zh-CN", "en-US"):
                            rr = client.get(
                                f"https://api.themoviedb.org/3/{kind}/{tid}",
                                params={"api_key": api_key, "language": lang},
                            )
                            if rr.status_code == 200:
                                dd = rr.json()
                                cand = dd.get("backdrop_path" if is_bd else "poster_path") or ""
                                if cand:
                                    found_path = str(cand)
                                    break
                        if found_path:
                            size = "original" if is_bd else "w780"
                            ir = client.get(f"https://image.tmdb.org/t/p/{size}{found_path}")
                            if ir.status_code == 200 and ir.content and len(ir.content) > 500:
                                fetched = (ir.content, ir.headers.get("content-type", "image/jpeg"))
                                source_label = "tmdb"
                                if is_bd and not work.backdrop_path:
                                    work.backdrop_path = found_path
                                elif not is_bd and not work.poster_path:
                                    work.poster_path = found_path
            except Exception:
                fetched = None
            if fetched is None:
                _POSTER_MISS_UNTIL[miss_key] = now_ts + 600.0
    return fetched, source_label


def _get_or_fetch_poster_locked(session, work: Work, img_type: str = "Primary") -> Optional[Tuple[bytes, str]]:
    """优先读本地持久化磁盘；未命中则按空间分轨补图并落盘至对应空间目录。"""
    hit = _read_existing_poster(work, img_type)
    if hit is not None:
        return hit

    space = work_poster_space(work)
    wid = str(work.work_id)
    fp = poster_file_for_space(space, wid, img_type)
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    if session is not None and not session.new and not session.dirty and not session.deleted:
        try:
            session.rollback()  # C22 短事务：拉图走外部网络前不占 PG 事务
        except Exception:
            pass
    fetched, source_label = _fetch_fresh_poster(session, work, img_type=img_type)

    if not fetched:
        return None

    content, content_type = fetched
    cached = False
    try:
        atomic_write_bytes(fp, content)
        cached = True
    except OSError:
        cached = False

    if cached and img_type.lower() != "backdrop":
        session.merge(
            PosterCache(
                work_id=work.work_id,
                source=source_label,
                path=str(fp),
                status="cached",
                fetched_at=utcnow(),
            )
        )
        session.commit()
    return content, content_type


def image_pixel_width(data: bytes) -> int:
    """读取图片真实像素宽度（仅读头信息，零全图解码开销）。"""
    if not data or len(data) < 24:
        return 0
    try:
        import io
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            return int(im.size[0] or 0)
    except Exception:
        return 0


def _is_manual_locked_poster(session, work: Work) -> bool:
    mj = work.meta_json if isinstance(work.meta_json, dict) else {}
    if mj.get("poster_locked"):
        return True
    pc = session.get(PosterCache, work.work_id)
    if pc is not None and str(pc.source or "").lower() in ("manual", "upload", "custom"):
        return True
    return False


_HD_UPGRADE_LOCK = threading.Lock()
_HD_UPGRADE_STATE: dict[str, object] = {
    "running": False,
    "space": "all",
    "min_width": 650,
    "scanned": 0,
    "lowres_found": 0,
    "upgraded": 0,
    "skipped_manual": 0,
    "failed": 0,
    "started_at": None,
    "finished_at": None,
    "last_error": "",
}


def get_poster_hd_upgrade_status() -> dict[str, object]:
    with _HD_UPGRADE_LOCK:
        return dict(_HD_UPGRADE_STATE)


def upgrade_lowres_posters(
    session,
    *,
    space: str = "all",
    min_width: int = 650,
    limit: int = 0,
    include_missing: bool = False,
    delay_sec: float = 0.12,
    state_cb=None,
) -> dict[str, int]:
    """静默升级本地低分存量海报（仅覆盖像素宽 < min_width 且非人工锁定的主海报，可选同时预热未落盘海报）。"""
    from sqlalchemy import select

    sp_want = str(space or "all").strip().lower()
    works = session.scalars(select(Work).where(Work.merged_into_work_id.is_(None))).all()
    stats = {"scanned": 0, "lowres_found": 0, "upgraded": 0, "skipped_manual": 0, "failed": 0}
    for w in works:
        w_space = work_poster_space(w)
        if sp_want not in ("all", "") and w_space != sp_want:
            continue
        stats["scanned"] += 1
        if _is_manual_locked_poster(session, w):
            stats["skipped_manual"] += 1
            continue
        existing = _read_existing_poster(w, "Primary")
        if existing is None:
            if not include_missing:
                continue
            old_w = 0
        else:
            old_w = image_pixel_width(existing[0])
            if old_w <= 0 or old_w >= min_width:
                continue
        stats["lowres_found"] += 1
        if limit > 0 and stats["lowres_found"] > limit:
            break
        try:
            fetched, src_label = _fetch_fresh_poster(session, w, img_type="Primary")
            if fetched and fetched[0]:
                new_w = image_pixel_width(fetched[0])
                if old_w == 0 or new_w > old_w:
                    fp = poster_file_for_space(w_space, str(w.work_id), "Primary")
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    with path_lock(fp):
                        atomic_write_bytes(fp, fetched[0])
                    session.merge(
                        PosterCache(
                            work_id=w.work_id,
                            source=src_label or "hd_upgrade",
                            path=str(fp),
                            status="cached",
                            fetched_at=utcnow(),
                        )
                    )
                    session.commit()
                    stats["upgraded"] += 1
            else:
                stats["failed"] += 1
        except Exception:
            stats["failed"] += 1
        if state_cb:
            state_cb(stats)
        if delay_sec > 0:
            time.sleep(delay_sec)
    if state_cb:
        state_cb(stats)
    return stats


def start_poster_hd_upgrade_async(
    *,
    space: str = "all",
    min_width: int = 650,
    limit: int = 0,
    include_missing: bool = False,
) -> dict[str, object]:
    """后台异步启动低分存量海报高清重拉与缺失海报预热，单飞防重入、零阻塞前台请求。"""
    with _HD_UPGRADE_LOCK:
        if _HD_UPGRADE_STATE.get("running"):
            return {"started": False, "already_running": True, **dict(_HD_UPGRADE_STATE)}
        _HD_UPGRADE_STATE.update(
            {
                "running": True,
                "space": space,
                "min_width": int(min_width),
                "scanned": 0,
                "lowres_found": 0,
                "upgraded": 0,
                "skipped_manual": 0,
                "failed": 0,
                "started_at": utcnow().isoformat(),
                "finished_at": None,
                "last_error": "",
            }
        )

    def _run():
        from ..db.session import Session

        def _sync(st: dict[str, int]):
            with _HD_UPGRADE_LOCK:
                _HD_UPGRADE_STATE.update(st)

        try:
            with Session() as s:
                upgrade_lowres_posters(
                    s,
                    space=space,
                    min_width=min_width,
                    limit=limit,
                    include_missing=include_missing,
                    delay_sec=0.12,
                    state_cb=_sync,
                )
        except Exception as exc:
            with _HD_UPGRADE_LOCK:
                _HD_UPGRADE_STATE["last_error"] = str(exc)
        finally:
            with _HD_UPGRADE_LOCK:
                _HD_UPGRADE_STATE["running"] = False
                _HD_UPGRADE_STATE["finished_at"] = utcnow().isoformat()

    t = threading.Thread(target=_run, name="poster-hd-upgrade", daemon=True)
    t.start()
    return {"started": True, **get_poster_hd_upgrade_status()}


# ---------------- C26 AV 容器画幅无损适配与异形图高斯模糊合成 ----------------

_ASPECT_DIMS: Dict[str, Tuple[int, int]] = {
    "avl169": (960, 540),
    "avl32": (960, 640),
    "avp23": (600, 900),
}


def aspect_tag_for(target_aspect: str, landscape_ratio: str = "16:9") -> str:
    if str(target_aspect or "").strip().lower() == "portrait":
        return "avp23"
    return "avl32" if str(landscape_ratio or "").strip() == "3:2" else "avl169"


def parse_aspect_from_params(aspect: str = "", ratio: str = "", tag: str = "") -> Optional[str]:
    """从查询参数或 ImageTag 中解析目标画幅档位：avl169 | avl32 | avp23 | None。"""
    a = str(aspect or "").strip().lower()
    r = str(ratio or "").strip()
    if a in ("avl169", "avl32", "avp23"):
        return a
    if a in ("landscape", "wide"):
        return "avl32" if r == "3:2" else "avl169"
    if a in ("portrait", "tall"):
        return "avp23"
    t = str(tag or "").strip().lower()
    for code in ("avl169", "avl32", "avp23"):
        if code in t:
            return code
    return None


def _image_dimensions(content: bytes) -> Optional[Tuple[int, int]]:
    try:
        import io
        from PIL import Image

        with Image.open(io.BytesIO(content)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None


def adapt_poster_to_aspect(
    content: bytes,
    *,
    aspect_code: str,
) -> Tuple[bytes, str]:
    """C26 异形图无损适配：
    - 源图与目标容器比例相近（差异 <= 16%）时温和等比铺满，不留黑边；
    - 异形源图（如竖图进横版菜单，或横图进竖版菜单）采用「高斯模糊压暗底图 + 完整居中叠放原图」，
      确保网格 100% 统一比例、主体人物 100% 不切脸不变形。
    """
    dims = _ASPECT_DIMS.get(aspect_code)
    if not dims or not content:
        return content, "image/jpeg"
    tw, th = dims
    target_ratio = tw / th
    try:
        import io
        from PIL import Image, ImageEnhance, ImageFilter, ImageOps

        with Image.open(io.BytesIO(content)) as src_im:
            im = ImageOps.exif_transpose(src_im).convert("RGB")
            sw, sh = im.size
            if sw <= 0 or sh <= 0:
                return content, "image/jpeg"
            src_ratio = sw / sh
            ratio_diff = abs(src_ratio - target_ratio) / target_ratio

            if ratio_diff <= 0.16:
                out = ImageOps.fit(im, (tw, th), method=Image.Resampling.LANCZOS, centering=(0.5, 0.35))
            else:
                # 1. 高斯模糊压暗铺满底图
                bg = ImageOps.fit(im, (tw, th), method=Image.Resampling.BILINEAR, centering=(0.5, 0.5))
                bg = bg.filter(ImageFilter.GaussianBlur(radius=22))
                bg = ImageEnhance.Brightness(bg).enhance(0.52)

                # 2. 居中完整缩放原图（绝不裁切人脸与标题）
                scale = min(tw / sw, th / sh)
                nw = max(1, int(round(sw * scale)))
                nh = max(1, int(round(sh * scale)))
                fg = im.resize((nw, nh), Image.Resampling.LANCZOS)

                ox = (tw - nw) // 2
                oy = (th - nh) // 2
                bg.paste(fg, (ox, oy))
                out = bg

            buf = io.BytesIO()
            out.save(buf, format="JPEG", quality=90, optimize=True)
            return buf.getvalue(), "image/jpeg"
    except Exception:
        return content, "image/jpeg"


def get_or_fetch_adapted_av_poster(
    session,
    work: Work,
    *,
    aspect_code: str,
) -> Optional[Tuple[bytes, str]]:
    """按目标容器画幅获取（并缓存）AV 作品适配封面：
    1. 优先命中磁盘已适配缓存；
    2. 横版优先择优取宽图（Backdrop 优先，若宽>高用之，否则 Primary）；竖版优先取竖图；
    3. 调用 adapt_poster_to_aspect 原子落盘缓存，后续 0ms 读盘。
    """
    if aspect_code not in _ASPECT_DIMS:
        return get_or_fetch_poster(session, work, img_type="Primary")

    wid = str(work.work_id)
    cache_fp = config.POSTER_DIR / "av" / f"{wid}_primary_{aspect_code}.jpg"
    try:
        if cache_fp.is_file() and cache_fp.stat().st_size > 200:
            return cache_fp.read_bytes(), "image/jpeg"
    except OSError:
        pass

    want_landscape = aspect_code in ("avl169", "avl32")
    chosen: Optional[Tuple[bytes, str]] = None

    if want_landscape:
        bd = get_or_fetch_poster(session, work, img_type="Backdrop")
        if bd:
            d = _image_dimensions(bd[0])
            if d and d[0] > d[1]:
                chosen = bd
        if chosen is None:
            pri = get_or_fetch_poster(session, work, img_type="Primary")
            if pri:
                chosen = pri
            elif bd:
                chosen = bd
    else:
        pri = get_or_fetch_poster(session, work, img_type="Primary")
        if pri:
            chosen = pri
        else:
            bd = get_or_fetch_poster(session, work, img_type="Backdrop")
            if bd:
                chosen = bd

    if not chosen:
        return None

    with path_lock(cache_fp):
        try:
            if cache_fp.is_file() and cache_fp.stat().st_size > 200:
                return cache_fp.read_bytes(), "image/jpeg"
        except OSError:
            pass
        adapted_bytes, ctype = adapt_poster_to_aspect(chosen[0], aspect_code=aspect_code)
        try:
            atomic_write_bytes(cache_fp, adapted_bytes)
        except OSError:
            pass
        return adapted_bytes, ctype

