"""详情剧照多图（Backdrop 画廊，v3.5.24，哥哥定剧照多一些）。

口径：
- 详情 BackdropImageTags[0] 恒为原背景图（不换图、不破播放器缓存），
  [1:] 为额外剧照，最多共 10 张。
- 常规/午夜：TMDB /{movie|tv}/{id}/images backdrops（排除当前
  backdrop_path，按评分排序取 w1280）；无 TMDB 时回退上游 Emby
  Backdrop 索引 1..n。
- AV：AVDB r18/javdb gallery 的 images/stills 清单；AVDB 不可用时
  回退 AV 上游 Emby Backdrop 索引（多数只有 1 张，诚实只有 1 张）。
- 清单落盘缓存 30 天（负缓存 6 小时），图片按需下载落盘；
  三空间物理分目录 POSTER_DIR/{space}/backdrop_gallery/，不串图。
- 详情首开同步拉清单（TMDB 实测约 1 秒、超时 5 秒封顶），
  拉不到静默只有 1 张，绝不拖垮详情。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

from ..core import config
from ..models.schema import Work
from .http_guard import fetch_capped
from .poster_cache import atomic_write_bytes, path_lock, work_poster_space

MAX_BACKDROPS = 10
_MANIFEST_TTL = 30 * 24 * 3600
_NEGATIVE_TTL = 6 * 3600
_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        lk = _locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _locks[key] = lk
        return lk


def _gallery_dir(work: Work) -> Path:
    return config.POSTER_DIR / work_poster_space(work) / "backdrop_gallery"


def _manifest_path(work: Work) -> Path:
    return _gallery_dir(work) / f"{work.work_id.hex}.json"


def _extra_tag(src: str) -> str:
    return "bd" + hashlib.md5(src.encode("utf-8")).hexdigest()[:10]


def _read_manifest(work: Work) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(_manifest_path(work).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    age = time.time() - float(data.get("fetched_at") or 0)
    ttl = _MANIFEST_TTL if data.get("extras") else _NEGATIVE_TTL
    return data if age < ttl else None


def _write_manifest(work: Work, extras: list[dict[str, Any]]) -> dict[str, Any]:
    data = {"fetched_at": time.time(), "extras": extras}
    try:
        atomic_write_bytes(
            _manifest_path(work),
            json.dumps(data, ensure_ascii=False).encode("utf-8"),
        )
    except Exception:
        pass
    return data


def _tmdb_extras(session, work: Work) -> list[dict[str, Any]]:
    tid = str(work.tmdb_id or "").strip()
    if not tid:
        return []
    try:
        import httpx

        from .tmdb_enricher import TMDB_API_BASE, get_tmdb_api_key

        key = get_tmdb_api_key(session)
        if not key:
            return []
        mt = "tv" if work.media_type == "tv" else "movie"
        with httpx.Client(timeout=5.0, trust_env=True) as cli:
            r = cli.get(
                f"{TMDB_API_BASE}/{mt}/{tid}/images",
                params={"api_key": key, "include_image_language": "zh,en,null"},
            )
        if r.status_code != 200:
            return []
        backs = (r.json() or {}).get("backdrops") or []
    except Exception:
        return []
    cur = str(work.backdrop_path or "").strip()
    backs = [
        b for b in backs
        if isinstance(b, dict) and b.get("file_path")
        and str(b["file_path"]) != cur
        and int(b.get("width") or 0) >= 780
    ]
    backs.sort(key=lambda b: float(b.get("vote_average") or 0), reverse=True)
    return [
        {"kind": "url",
         "src": f"https://image.tmdb.org/t/p/w1280{b['file_path']}"}
        for b in backs[: MAX_BACKDROPS - 1]
    ]


def _gallery_urls(payload: Any) -> list[str]:
    """从 AVDB gallery 响应提取剧照 URL 清单（images/stills/gallery）。"""
    urls: list[str] = []
    if not isinstance(payload, dict):
        return urls
    for list_key in ("stills", "images", "gallery", "items"):
        arr = payload.get(list_key)
        if not isinstance(arr, list):
            continue
        for item in arr:
            u = ""
            if isinstance(item, str):
                u = item.strip()
            elif isinstance(item, dict):
                kind = str(item.get("kind") or item.get("role") or "").lower()
                if kind in ("primary", "poster", "cover", "jacket"):
                    continue
                u = str(item.get("source_url") or item.get("proxy_url")
                        or item.get("image_url") or item.get("url") or "").strip()
            if u and u not in urls:
                urls.append(u)
    return urls


def _avdb_extras(session, work: Work) -> list[dict[str, Any]]:
    try:
        from ..adapters.av_metadata.provider import _get_avdb_client, _trip_avdb_breaker
        from ..adapters.avdb.client import AvdbApiError
        from ..models.schema import AvWorkMeta

        meta = session.get(AvWorkMeta, work.work_id)
        code = str(meta.canonical_code or "").strip().upper() if meta else ""
        if not code or ":" in code or code.startswith("EPISODIC:"):
            return []
        cli = _get_avdb_client(session)
        if cli is None:
            return []
        urls: list[str] = []
        for getter in (lambda: cli.get_r18_gallery(code, include_primary=False,
                                                   high_resolution=True),
                       lambda: cli.get_javdb_gallery(code)):
            try:
                urls = _gallery_urls(getter())
            except AvdbApiError as exc:
                if exc.status_code in (0, 502, 503, 504):
                    _trip_avdb_breaker()
                return []
            except Exception:
                urls = []
            if urls:
                break
        return [{"kind": "avdb", "src": u, "code": code}
                for u in urls[: MAX_BACKDROPS - 1]]
    except Exception:
        return []


def _emby_extras(session, work: Work) -> list[dict[str, Any]]:
    """上游 Emby Backdrop 索引 1..n（常规基本盘 / AV 来源服）。"""
    try:
        from sqlalchemy import select

        from ..models.schema import ResourceVersion, Source

        candidates: list[tuple[Any, str]] = []
        if work_poster_space(work) == "av":
            from ..adapters.av_metadata.provider import _connector_for_av_source

            rvs = session.scalars(
                select(ResourceVersion)
                .where(ResourceVersion.work_id == work.work_id)
                .order_by(ResourceVersion.last_seen_at.desc())
            ).all()
            for rv in rvs:
                if rv.source_id and rv.emby_item_id:
                    src = session.get(Source, rv.source_id)
                    if src is not None:
                        candidates.append((src, str(rv.emby_item_id)))
            for src, item_id in candidates[:3]:
                conn = _connector_for_av_source(src)
                if conn is None:
                    continue
                try:
                    conn.timeout = 6.0
                    uid = conn.primary_user_id()
                    d = conn.get(f"/Users/{uid}/Items/{item_id}")
                    n = len(d.get("BackdropImageTags") or [])
                    if n > 1:
                        return [{"kind": "emby", "src": f"{src.source_id}|{item_id}|{i}"}
                                for i in range(1, min(n, MAX_BACKDROPS))]
                except Exception:
                    continue
                finally:
                    conn.close()
            return []
        if work.emby_primary_item_id and config.EMBY_NEW_APIKEY:
            from ..connectors.emby import EmbyConnector

            conn = EmbyConnector(timeout=6.0)
            try:
                uid = conn.primary_user_id()
                d = conn.get(f"/Users/{uid}/Items/{work.emby_primary_item_id}")
                n = len(d.get("BackdropImageTags") or [])
                if n > 1:
                    return [{"kind": "emby",
                             "src": f"basic|{work.emby_primary_item_id}|{i}"}
                            for i in range(1, min(n, MAX_BACKDROPS))]
            finally:
                conn.close()
    except Exception:
        return []
    return []


def backdrop_extras(session, work: Work) -> list[dict[str, Any]]:
    """额外剧照清单（带落盘缓存）；拉不到返回 []。"""
    hit = _read_manifest(work)
    if hit is not None:
        return list(hit.get("extras") or [])
    with _lock(work.work_id.hex):
        hit = _read_manifest(work)
        if hit is not None:
            return list(hit.get("extras") or [])
        if work_poster_space(work) == "av":
            extras = _avdb_extras(session, work) or _emby_extras(session, work)
        else:
            extras = _tmdb_extras(session, work) or _emby_extras(session, work)
        _write_manifest(work, extras)
        return extras


def backdrop_tags(session, work: Work, primary_tag: str) -> list[str]:
    """详情 BackdropImageTags：[原背景 tag] + 额外剧照 tags。"""
    try:
        extras = backdrop_extras(session, work)
    except Exception:
        extras = []
    return [primary_tag] + [_extra_tag(str(e.get("src") or "")) for e in extras]


def _fetch_extra_bytes(session, work: Work, extra: dict[str, Any]) -> Optional[bytes]:
    kind = str(extra.get("kind") or "")
    src = str(extra.get("src") or "")
    try:
        if kind == "url" and src.startswith("http"):
            content, ctype, _ = fetch_capped(src, max_bytes=16 * 1024 * 1024,
                                             timeout=15.0)
            if content and len(content) > 500:
                return content
        elif kind == "avdb":
            from ..adapters.av_metadata.provider import _get_avdb_client

            cli = _get_avdb_client(session)
            if cli is None:
                return None
            if src.startswith("/"):
                got = cli.fetch_binary(src)
            else:
                got = cli.fetch_binary(
                    "/api/v1/img-proxy/",
                    params={"url": src, "referer": "https://javdb.com/"})
                if not got:
                    got = cli.fetch_binary(
                        "/api/v1/articles/javdb-gallery/image",
                        params={"number": str(extra.get("code") or ""),
                                "source_url": src})
            if got and got[0] and len(got[0]) > 500:
                return got[0]
        elif kind == "emby":
            parts = src.split("|")
            if len(parts) != 3:
                return None
            sid, item_id, idx = parts[0], parts[1], int(parts[2])
            if sid == "basic":
                from ..connectors.emby import EmbyConnector

                conn = EmbyConnector(timeout=15.0)
            else:
                import uuid as _uuid

                from ..adapters.av_metadata.provider import _connector_for_av_source
                from ..models.schema import Source

                src_row = session.get(Source, _uuid.UUID(sid))
                conn = _connector_for_av_source(src_row) if src_row else None
                if conn is None:
                    return None
            try:
                r = conn._request(f"/Items/{item_id}/Images/Backdrop/{idx}",
                                  params={"maxWidth": 1920, "quality": 92},
                                  timeout=20.0)
                if r.status_code == 200 and r.content and len(r.content) > 500:
                    return r.content
            finally:
                conn.close()
    except Exception:
        return None
    return None


def backdrop_extra_bytes(session, work: Work, index: int) -> Optional[bytes]:
    """取第 index 张 Backdrop（index>=1 为额外剧照），落盘缓存。"""
    if index < 1:
        return None
    extras = backdrop_extras(session, work)
    if index - 1 >= len(extras):
        return None
    fp = _gallery_dir(work) / f"{work.work_id.hex}_{index}.jpg"
    try:
        if fp.is_file() and fp.stat().st_size > 500:
            return fp.read_bytes()
    except OSError:
        pass
    with path_lock(fp):
        try:
            if fp.is_file() and fp.stat().st_size > 500:
                return fp.read_bytes()
        except OSError:
            pass
        data = _fetch_extra_bytes(session, work, extras[index - 1])
        if data:
            try:
                atomic_write_bytes(fp, data)
            except Exception:
                pass
        return data
