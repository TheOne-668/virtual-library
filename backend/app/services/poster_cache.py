"""海报与背景图本地磁盘持久化缓存服务。

保证即使上游 Emby 服下线、删片或不可达，虚拟库已缓存的海报依然永久可用、不裂图。
"""
import io
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple

import httpx
from PIL import Image, ImageDraw, ImageFilter

from ..connectors.emby import EmbyConnector
from ..core import config
from ..models.schema import PosterCache, Work, utcnow
from .http_guard import fetch_capped

_TMDB_POSTER_MISS_UNTIL: Dict[str, float] = {}

# 同一目标路径级锁（singleflight）：并发请求同一海报/封面只让一个写入方
# 拉取/渲染，其余等待后命中磁盘缓存；锁表按目标路径登记，条目数受作品/
# 封面数量约束。配合唯一临时名，杜绝固定 .tmp 被并发 replace 移走的 500。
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
        f".{fp.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:12]}")
    try:
        tmp.write_bytes(content)
        tmp.replace(fp)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def render_missing_dot_poster(raw_bytes: bytes) -> bytes:
    """在海报右上角绘制精致、无损抗锯齿的橙色小圆点（标识聚合后仍无可用片源）。"""
    try:
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    except Exception:
        return raw_bytes
    W, H = img.size
    if W < 40 or H < 40:
        return raw_bytes

    # 3x 超采样抗锯齿绘制右上角橙色状态点 + 柔和光晕 + 深色细描边
    scale = 3
    r = max(8, int(round(W * 0.036)))
    margin = max(12, int(round(W * 0.048)))
    cx = W - margin - r
    cy = margin + r

    # 柔和橙色光晕层
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    gr = int(r * 1.9)
    gdraw.ellipse((cx - gr, cy - gr, cx + gr, cy + gr), fill=(249, 115, 22, 130))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(4, r // 2)))
    out = Image.alpha_composite(img, glow)

    # 超采样小圆点本体（深色外环 + 亮橙色实心 + 微高光）
    box = int((r * 2 + 12) * scale)
    dot = Image.new("RGBA", (box, box), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dot)
    bc = box // 2
    rs = r * scale
    ring = max(2, int(round(r * 0.24))) * scale
    dd.ellipse((bc - rs - ring, bc - rs - ring, bc + rs + ring, bc + rs + ring), fill=(10, 14, 22, 225))
    dd.ellipse((bc - rs, bc - rs, bc + rs, bc + rs), fill=(249, 115, 22, 255))
    # 左上微亮高光点增加宝石质感
    hr = max(2, int(rs * 0.42))
    dd.ellipse((bc - int(rs * 0.55), bc - int(rs * 0.55), bc - int(rs * 0.55) + hr, bc - int(rs * 0.55) + hr), fill=(253, 186, 116, 175))
    dot_sm = dot.resize((box // scale, box // scale), Image.Resampling.LANCZOS)
    dw, dh = dot_sm.size
    out.alpha_composite(dot_sm, (cx - dw // 2, cy - dh // 2))

    buf = io.BytesIO()
    out.convert("RGB").save(buf, format="JPEG", quality=90, optimize=True)
    return buf.getvalue()


def _poster_file(work_id: str, img_type: str) -> Path:
    kind = "backdrop" if img_type.lower() == "backdrop" else "primary"
    return config.POSTER_DIR / f"{work_id}_{kind}.jpg"


def get_or_fetch_poster(session, work: Work, img_type: str = "Primary") -> Optional[Tuple[bytes, str]]:
    """同目标 singleflight 入口：并发同图只拉一次，其余等锁后命中磁盘。"""
    fp = _poster_file(str(work.work_id), img_type)
    # 已有缓存零锁直出（热路径不排队）
    try:
        if fp.is_file() and fp.stat().st_size > 0:
            return fp.read_bytes(), "image/jpeg"
    except OSError:
        pass
    with path_lock(fp):
        return _get_or_fetch_poster_locked(session, work, img_type)


def _get_or_fetch_poster_locked(session, work: Work, img_type: str = "Primary") -> Optional[Tuple[bytes, str]]:
    """优先读本地持久化磁盘；未命中则按 Emby -> poster_path(相对/完整URL) -> TMDB ID 实时补图并落盘。"""
    wid = str(work.work_id)
    fp = _poster_file(wid, img_type)
    try:
        if fp.is_file() and fp.stat().st_size > 0:
            return fp.read_bytes(), "image/jpeg"
    except OSError:
        pass
    # 兼容 tmdb_enricher 使用 32 位 hex 文件名落盘的历史离线图
    fp_hex = _poster_file(work.work_id.hex, img_type)
    try:
        if fp_hex.is_file() and fp_hex.stat().st_size > 0:
            return fp_hex.read_bytes(), "image/jpeg"
    except OSError:
        pass

    try:
        config.POSTER_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # 缓存目录不可写时仍直接返回图片，不裂图不 500
    fetched: Optional[Tuple[bytes, str]] = None
    source_label = ""
    is_bd = img_type.lower() == "backdrop"

    # 1. 若有上游 Emby item_id 且配置了凭据，从上游拉取一次并永久落盘
    if work.emby_primary_item_id and config.EMBY_NEW_APIKEY:
        try:
            conn = EmbyConnector()
            try:
                fetched = conn.fetch_image(
                    work.emby_primary_item_id,
                    image_type="Backdrop" if is_bd else "Primary",
                    max_width=1280 if is_bd else 450,
                )
                if fetched:
                    source_label = "emby"
            finally:
                conn.close()
        except Exception:
            fetched = None

    # 2. 若有 TMDB 相对路径或完整图片 URL（如 MP/豆瓣/Trakt 导入条目），直接拉取落盘
    if fetched is None:
        raw_path = str((work.backdrop_path if is_bd else work.poster_path) or "").strip()
        img_url = ""
        if raw_path.startswith(("http://", "https://")):
            img_url = raw_path
        elif raw_path.startswith("/"):
            size = "w1280" if is_bd else "w500"
            img_url = f"https://image.tmdb.org/t/p/{size}{raw_path}"
        if img_url:
            try:
                # SSRF 防护（v2.5.12）：完整 URL 海报仅 https 公网、上限 12MB、须图片类型
                if img_url.startswith("http://"):
                    img_url = "https://" + img_url[len("http://"):]
                content, ctype, _final = fetch_capped(
                    img_url, max_bytes=12 * 1024 * 1024, timeout=15.0)
                if content and len(content) > 500 and (
                        ctype.lower().startswith("image/") or not ctype):
                    fetched = (content, ctype or "image/jpeg")
                    source_label = "tmdb"
            except Exception:
                fetched = None

    # 3. 仍无图但有 TMDB ID：实时向 TMDB 补查 poster_path/backdrop_path 并落盘（缺失冷却 10 分钟防刷）
    if fetched is None and work.tmdb_id and str(work.tmdb_id).strip().isdigit():
        miss_key = f"{wid}:{img_type.lower()}"
        now_ts = time.time()
        if _TMDB_POSTER_MISS_UNTIL.get(miss_key, 0.0) < now_ts:
            try:
                from .tmdb_enricher import get_tmdb_api_key
                api_key = get_tmdb_api_key(session)
                if api_key:
                    kind = "tv" if work.media_type == "tv" else "movie"
                    tid = str(work.tmdb_id).strip()
                    with httpx.Client(timeout=12.0, follow_redirects=True) as client:
                        # 先查 zh-CN，没有海报再查 en-US 兜底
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
                            size = "w1280" if is_bd else "w500"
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
                _TMDB_POSTER_MISS_UNTIL[miss_key] = now_ts + 600.0

    if not fetched:
        return None

    content, content_type = fetched
    cached = False
    try:
        atomic_write_bytes(fp, content)
        cached = True
    except OSError:
        cached = False  # 落盘失败（权限等）直接返图，下次再试缓存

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
