"""V3.5 可插拔 AV 元数据与图片适配器链（零强依赖，优雅降级）。

设计原则（兼容「装了 AVDB」与「没装 AVDB」及「AVDB 也没收录」全部场景）：
- Tier 1：本机 AVDB（若已配置且启用）-> R18/DMM 高清主海报与横版图 / JavDB 元数据与封面 / Gfriends 头像；
          未配置或不可达时熔断 60s 并零报错静默跳过；
- Tier 2：预留可选外挂元数据网关（如 Metatube Server，未配置自动跳过）；
- Tier 3：AV Emby 来源原生兜底（按 work 名下全部可用 AV Source，含自有基本盘与外部 Porn 供源服，
          使用其自有 base_url/access_token 拉取 Primary/Backdrop/Thumb，绝不向前端泄露任何上游地址或凭据）；
- Tier 4：VL 离线规则引擎与本地永久落盘缓存（脱离上游仍可稳定展示）。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.avdb.client import AvdbApiError, AvdbClient
from app.connectors.emby import EmbyConnector
from app.models.schema import AvWorkMeta, ResourceVersion, Source, Work

_avdb_client_lock = threading.Lock()
_avdb_client_cache: dict[str, Any] = {"sig": "", "client": None, "fail_until": 0.0}


def _get_avdb_client(session: Session) -> Optional[AvdbClient]:
    """懒加载并复用已登录的 AVDB 客户端；未配置/未启用/熔断期内返回 None。"""
    from app.services.avdb_sync import _build_client, get_avdb_source

    now = time.time()
    with _avdb_client_lock:
        if _avdb_client_cache["fail_until"] > now:
            return None
    src = get_avdb_source(session)
    if src is None or not (src.base_url or "").strip():
        return None
    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    if not (cfg.get("username") or "").strip():
        return None
    sig = f"{src.base_url}|{cfg.get('username')}|{bool(cfg.get('password_enc'))}"
    with _avdb_client_lock:
        if _avdb_client_cache["client"] is not None and _avdb_client_cache["sig"] == sig:
            return _avdb_client_cache["client"]
        cli = _build_client(src)
        cli.timeout = 8.0
        _avdb_client_cache["sig"] = sig
        _avdb_client_cache["client"] = cli
        return cli


def _trip_avdb_breaker(seconds: float = 45.0) -> None:
    with _avdb_client_lock:
        _avdb_client_cache["fail_until"] = time.time() + seconds


def _pick_image_url_from_gallery(payload: dict[str, Any], *, is_backdrop: bool) -> tuple[str, str]:
    """从 AVDB r18-gallery / javdb-gallery 响应中提取最佳图片路径或 source_url。"""
    if not isinstance(payload, dict):
        return "", ""
    # 常见字段：primary / cover / jacket / poster / backdrop / fanart / images / stills
    direct_keys = (
        ("backdrop", "fanart", "cover", "jacket", "primary", "poster")
        if is_backdrop
        else ("primary", "poster", "cover", "jacket", "backdrop")
    )
    for k in direct_keys:
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip(), ""
        if isinstance(v, dict):
            u = str(v.get("proxy_url") or v.get("image_url") or v.get("url") or v.get("source_url") or "").strip()
            su = str(v.get("source_url") or "").strip()
            if u or su:
                return u, su
    for list_key in ("images", "items", "stills", "gallery"):
        arr = payload.get(list_key)
        if isinstance(arr, list) and arr:
            for item in arr:
                if isinstance(item, str) and item.strip():
                    return item.strip(), ""
                if isinstance(item, dict):
                    kind = str(item.get("kind") or item.get("role") or "").lower()
                    if is_backdrop and kind in ("backdrop", "fanart", "cover", "still"):
                        u = str(item.get("proxy_url") or item.get("image_url") or item.get("url") or "").strip()
                        su = str(item.get("source_url") or "").strip()
                        if u or su:
                            return u, su
                    if not is_backdrop and kind in ("primary", "poster", "cover", "jacket"):
                        u = str(item.get("proxy_url") or item.get("image_url") or item.get("url") or "").strip()
                        su = str(item.get("source_url") or "").strip()
                        if u or su:
                            return u, su
            first = arr[0]
            if isinstance(first, dict):
                u = str(first.get("proxy_url") or first.get("image_url") or first.get("url") or "").strip()
                su = str(first.get("source_url") or "").strip()
                if u or su:
                    return u, su
    return "", ""


def _fetch_from_avdb(session: Session, code: str, *, is_backdrop: bool) -> Optional[Tuple[bytes, str, str]]:
    """Tier 1：从本机 AVDB（R18 高清图库 -> JavDB 图库）拉取图片二进制。"""
    clean_code = str(code or "").strip().upper()
    if not clean_code or clean_code.startswith("EPISODIC:") or ":" in clean_code:
        return None
    cli = _get_avdb_client(session)
    if cli is None:
        return None

    # 1a. 优先尝试 R18 高清主图/横版图（仅商业/素人番号最有效）
    if not clean_code.startswith("FC2"):
        try:
            gal = cli.get_r18_gallery(clean_code, include_primary=True, high_resolution=True)
            url, src_url = _pick_image_url_from_gallery(gal, is_backdrop=is_backdrop)
            if url.startswith("/"):
                got = cli.fetch_binary(url)
                if got:
                    return got[0], got[1], "avdb_r18"
            if src_url or (url and url.startswith("http")):
                got = cli.fetch_binary(
                    "/api/v1/articles/r18-gallery/image",
                    params={
                        "number": clean_code,
                        "source_url": src_url or url,
                        "kind": "backdrop" if is_backdrop else "primary",
                        "high_resolution": "true",
                    },
                )
                if got:
                    return got[0], got[1], "avdb_r18"
        except AvdbApiError as exc:
            if exc.status_code in (0, 502, 503, 504):
                _trip_avdb_breaker()
                return None
        except Exception:
            pass

    # 1b. 回退 JavDB 图库（覆盖 FC2 / 无码 / 国产等）
    try:
        jgal = cli.get_javdb_gallery(clean_code)
        url, src_url = _pick_image_url_from_gallery(jgal, is_backdrop=is_backdrop)
        if url.startswith("/"):
            got = cli.fetch_binary(url)
            if got:
                return got[0], got[1], "avdb_javdb"
        if src_url or (url and url.startswith("http")):
            img_target = src_url or url
            got = cli.fetch_binary(
                "/api/v1/img-proxy/",
                params={"url": img_target, "referer": "https://javdb.com/"},
            )
            if not got:
                got = cli.fetch_binary(
                    "/api/v1/articles/javdb-gallery/image",
                    params={"number": clean_code, "source_url": img_target},
                )
            if got:
                return got[0], got[1], "avdb_javdb"
    except AvdbApiError as exc:
        if exc.status_code in (0, 502, 503, 504):
            _trip_avdb_breaker()
            return None
    except Exception:
        pass
    return None


def _connector_for_av_source(src: Source) -> Optional[EmbyConnector]:
    host = str(src.base_url or "").strip()
    cfg = src.config_json if isinstance(src.config_json, dict) else {}
    from app.services.provider_credentials import resolve_access_token
    tok = resolve_access_token(cfg)
    if not host or not tok:
        return None
    from app.services.stream_resolver import line_mode_for_base, line_route_key

    return EmbyConnector(
        host=host,
        apikey=tok,
        timeout=15.0,
        route_mode=line_mode_for_base(src, host),
        route_key=line_route_key(str(src.source_id), host),
    )


def _fetch_from_av_emby_sources(session: Session, work: Work, *, is_backdrop: bool) -> Optional[Tuple[bytes, str, str]]:
    """Tier 3：遍历该 AV 作品名下所有可用 Emby 源（基本盘优先，外部 Porn 供源服兜底）拉取原生图片。"""
    candidates: list[tuple[uuid.UUID, str]] = []
    seen: set[tuple[str, str]] = set()

    mj = work.meta_json if isinstance(work.meta_json, dict) else {}
    p_sid = str(mj.get("av_primary_source_id") or "").strip()
    p_iid = str(mj.get("av_primary_item_id") or work.emby_primary_item_id or "").strip()
    if p_sid and p_iid:
        try:
            su = uuid.UUID(p_sid)
            candidates.append((su, p_iid))
            seen.add((p_sid, p_iid))
        except ValueError:
            pass

    rvs = session.scalars(
        select(ResourceVersion)
        .where(ResourceVersion.work_id == work.work_id)
        .order_by(ResourceVersion.availability.asc(), ResourceVersion.last_seen_at.desc())
    ).all()
    for rv in rvs:
        if rv.source_id and rv.emby_item_id:
            key = (str(rv.source_id), str(rv.emby_item_id))
            if key not in seen:
                seen.add(key)
                candidates.append((rv.source_id, str(rv.emby_item_id)))

    # 若 Backdrop 在 Emby 缺失，优雅尝试 Thumb -> Primary 避免背景黑屏；方案 A 均衡高清档
    img_types = ("Backdrop", "Thumb", "Primary") if is_backdrop else ("Primary", "Thumb")
    max_w = 1920 if is_backdrop else 900

    for sid, item_id in candidates[:4]:
        src = session.get(Source, sid)
        if src is None or not (src.base_url or "").strip():
            continue
        conn = _connector_for_av_source(src)
        if conn is None:
            continue
        try:
            for itype in img_types:
                try:
                    got = conn.fetch_image(item_id, image_type=itype, max_width=max_w, quality=92)
                    if got and got[0] and len(got[0]) > 500:
                        return got[0], got[1], "av_emby"
                except Exception:
                    continue
        finally:
            conn.close()
    return None


def fetch_av_poster_bytes(
    session: Session,
    work: Work,
    img_type: str = "Primary",
) -> Optional[Tuple[bytes, str, str]]:
    """统一 AV 图片拉取入口：返回 (bytes, content_type, source_label) 或 None。

    优先级：
    1. 有规范日系番号且已配置 AVDB -> 优先尝试本机 AVDB（R18 高清图 / JavDB）；
    2. 未配置 AVDB、AVDB 未收录（如国产/欧美/自拍/主播/合集）或查询未命中 -> 自动无缝降级至 AV Emby 源原生海报；
    3. 全链缺失 -> 返回 None（前端展示统一占位图，支持管理员人工上传锁定）。
    """
    is_bd = str(img_type or "").lower() == "backdrop"
    meta = session.get(AvWorkMeta, work.work_id)
    code = str(meta.canonical_code or "").strip().upper() if meta else ""
    cat = str(meta.primary_av_category or "") if meta else ""

    # 1. 有标准番号且属于日系/FC2/无码体系，优先尝试 AVDB 独立高清图
    should_try_avdb = bool(
        code
        and not code.startswith("EPISODIC:")
        and ":" not in code
        and cat not in ("欧美厂牌", "欧美素人", "欧美成人", "欧美", "中文主播", "韩国 BJ", "欧美主播", "私拍自拍", "私拍合集", "探花约拍", "探花素人", "成人短剧")
    )
    if should_try_avdb:
        got = _fetch_from_avdb(session, code, is_backdrop=is_bd)
        if got is not None:
            return got

    # 2. AV Emby 来源（自有基本盘 + 外部 Porn 供源服）高可靠兜底
    got_emby = _fetch_from_av_emby_sources(session, work, is_backdrop=is_bd)
    if got_emby is not None:
        return got_emby

    return None


def lookup_av_metadata(session: Session, code: str) -> Optional[dict[str, Any]]:
    """通过本机 AVDB 查询单部番号的标准元数据（未配置 AVDB 时返回 None，零报错）。"""
    clean_code = str(code or "").strip().upper()
    if not clean_code:
        return None
    cli = _get_avdb_client(session)
    if cli is None:
        return None
    try:
        hits = cli.search_javdb(clean_code, limit=5)
        best = None
        for h in hits:
            num = str(h.get("number") or h.get("code") or h.get("uid") or "").strip().upper()
            if num == clean_code:
                best = h
                break
        if best is None and hits:
            best = hits[0]
        if not best:
            return None
        mid = str(best.get("id") or best.get("movie_id") or best.get("javdb_id") or "").strip()
        detail = cli.get_javdb_movie(mid) if mid else best
        merged = {**best, **(detail if isinstance(detail, dict) else {})}
        return merged
    except AvdbApiError as exc:
        if exc.status_code in (0, 502, 503, 504):
            _trip_avdb_breaker()
        return None
    except Exception:
        return None


def search_av_external(session: Session, q: str, *, limit: int = 20) -> dict[str, Any]:
    """AV 模式站外联合搜索（通过本机 AVDB 检索 JavDB；未装 AVDB 时明确返回 configured=False）。"""
    kw = str(q or "").strip()
    if not kw:
        return {"configured": True, "provider": "avdb", "items": [], "warning": ""}
    cli = _get_avdb_client(session)
    if cli is None:
        return {
            "configured": False,
            "provider": "avdb",
            "items": [],
            "warning": "未配置本机 AVDB，仅展示本地 AV 片库结果（配置 AVDB 后可直搜 JavDB 全网番号并一键订阅）",
        }
    try:
        raw_items = cli.search_javdb(kw, limit=limit)
    except AvdbApiError as exc:
        if exc.status_code in (0, 502, 503, 504):
            _trip_avdb_breaker()
        return {"configured": True, "provider": "avdb", "items": [], "warning": str(exc)}
    except Exception as exc:
        _trip_avdb_breaker()
        return {"configured": True, "provider": "avdb", "items": [], "warning": f"AVDB 搜索异常：{exc}"}

    # 与本地 AV 账本交叉标记「已入库 / 已建账」
    codes_up = {
        str(x.get("number") or x.get("code") or x.get("uid") or "").strip().upper()
        for x in raw_items
        if isinstance(x, dict)
    }
    codes_up.discard("")
    local_map: dict[str, tuple[str, bool]] = {}
    if codes_up:
        rows = session.execute(
            select(AvWorkMeta.canonical_code, AvWorkMeta.work_id, AvWorkMeta.is_playable)
            .where(AvWorkMeta.canonical_code.in_(codes_up))
        ).all()
        for c_code, wid, playable in rows:
            local_map[str(c_code or "").upper()] = (str(wid), bool(playable))

    out: list[dict[str, Any]] = []
    for it in raw_items[:limit]:
        num = str(it.get("number") or it.get("code") or it.get("uid") or "").strip().upper()
        mid = str(it.get("id") or it.get("movie_id") or it.get("javdb_id") or "").strip()
        title = str(it.get("title") or it.get("name") or num).strip()
        rdate = str(it.get("release_date") or it.get("date") or it.get("publish_date") or "")[:10]
        score = it.get("score") or it.get("rating")
        actors_raw = it.get("actors") or it.get("actresses") or []
        actresses = [
            str(a.get("name") if isinstance(a, dict) else a).strip()
            for a in (actors_raw if isinstance(actors_raw, list) else [])
            if (a.get("name") if isinstance(a, dict) else a)
        ]
        studio = it.get("maker") or it.get("studio") or ""
        if isinstance(studio, dict):
            studio = str(studio.get("name") or "")
        cover = str(it.get("cover_url") or it.get("thumb_url") or it.get("poster_url") or it.get("cover") or "").strip()
        import urllib.parse as _up_ext
        cover_proxied = (
            f"/api/v1/persons/avdb-image?url={_up_ext.quote(cover, safe='')}&number={_up_ext.quote(num, safe='')}"
            if cover
            else ""
        )
        loc = local_map.get(num)
        out.append(
            {
                "number": num,
                "movie_id": mid,
                "title": title,
                "release_date": rdate,
                "year": int(rdate[:4]) if len(rdate) >= 4 and rdate[:4].isdigit() else None,
                "rating": float(score) if score not in (None, "") else None,
                "actresses": actresses[:4],
                "studio": str(studio or ""),
                "has_cnsub": bool(it.get("has_cnsub") or it.get("is_cnsub") or "中字" in title),
                "cover_url": cover_proxied,
                "poster_url": f"/AV/emby/Items/{loc[0].replace('-', '')}/Images/Primary?raw=1" if (loc and loc[0]) else cover_proxied,
                "in_library": bool(loc and loc[1]),
                "work_id": loc[0] if loc else "",
            }
        )
    return {"configured": True, "provider": "avdb", "items": out, "warning": ""}


def search_av_actor_avatar_bytes(session: Session, name: str) -> Optional[Tuple[bytes, str]]:
    """通过本机 AVDB 的 Gfriends 代理拉取 AV 女优头像（未配置 AVDB 时静默返回 None）。"""
    nm = str(name or "").strip()
    if not nm:
        return None
    cli = _get_avdb_client(session)
    if cli is None:
        return None
    try:
        imgs = cli.search_gfriends_avatar(nm)
        for im in imgs[:3]:
            u = str(im.get("proxy_url") or im.get("url") or im.get("image_url") or "").strip()
            if not u:
                continue
            if u.startswith("/"):
                got = cli.fetch_binary(u)
            else:
                got = cli.fetch_binary("/api/v1/actors/gfriends/image-proxy", params={"url": u})
            if got:
                return got
    except AvdbApiError as exc:
        if exc.status_code in (0, 502, 503, 504):
            _trip_avdb_breaker()
        return None
    except Exception:
        return None
    return None


def fetch_avdb_cover_proxy_bytes(session: Session, url: str, *, number: str = "") -> Optional[Tuple[bytes, str]]:
    """通过本机 AVDB 专用图片代理（/api/v1/img-proxy/）拉取 JavDB 封面并缓存至 POSTER_DIR/av/。

    安全硬门禁（C1/P0-8）：严格白名单校验相对路径前缀，拒绝任意内网/回环 URL 防止 SSRF 携带 AVDB Token。
    """
    import hashlib as _hl
    import ipaddress as _ipaddr
    import urllib.parse as _up_sec
    from app.core import config as _cfg
    from app.services.poster_cache import atomic_write_bytes

    u = str(url or "").strip()
    if not u:
        return None
    _ALLOWED_REL_PREFIXES = (
        "/api/v1/img-proxy",
        "/api/v1/articles/r18-gallery/image",
        "/api/v1/articles/javdb-gallery/image",
        "/api/v1/actors/gfriends/image-proxy",
        "/static/",
    )
    if u.startswith("/"):
        if ".." in u or not u.startswith(_ALLOWED_REL_PREFIXES):
            return None
    elif u.startswith(("http://", "https://")):
        try:
            parsed = _up_sec.urlparse(u)
            host = (parsed.hostname or "").strip().lower()
            if not host or host in ("localhost", "localhost.localdomain"):
                return None
            try:
                ip = _ipaddr.ip_address(host)
                if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                    return None
            except ValueError:
                pass
        except Exception:
            return None
    else:
        return None
    cache_dir = _cfg.POSTER_DIR / "av"
    cache_fp = cache_dir / f"ext_{_hl.md5(u.encode('utf-8')).hexdigest()}.jpg"
    try:
        if cache_fp.is_file() and cache_fp.stat().st_size > 500:
            return cache_fp.read_bytes(), "image/jpeg"
    except OSError:
        pass

    cli = _get_avdb_client(session)
    if cli is None:
        return None
    got: Optional[Tuple[bytes, str]] = None
    try:
        if u.startswith("/"):
            got = cli.fetch_binary(u)
        elif u.startswith(("http://", "https://")):
            got = cli.fetch_binary(
                "/api/v1/img-proxy/",
                params={"url": u, "referer": "https://javdb.com/"},
            )
            if not got and number:
                got = cli.fetch_binary(
                    "/api/v1/articles/javdb-gallery/image",
                    params={"number": number, "source_url": u},
                )
            if not got:
                got = cli.fetch_binary(u)
    except AvdbApiError as exc:
        if exc.status_code in (0, 502, 503, 504):
            _trip_avdb_breaker()
        got = None
    except Exception:
        got = None
    if got and got[0] and len(got[0]) > 500:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(cache_fp, got[0])
        except OSError:
            pass
        return got
    return None


def fetch_av_provider_item_image_bytes(
    session: Session,
    source_id: str,
    item_id: str,
    *,
    max_width: int = 600,
) -> Optional[Tuple[bytes, str]]:
    """C20 契约：从已配置 AV 供源服代理拉取库外作品原生封面并缓存至 POSTER_DIR/av/。"""
    import hashlib as _hl
    from app.core import config as _cfg
    from app.services.poster_cache import atomic_write_bytes

    sid_s = str(source_id or "").strip()
    iid_s = str(item_id or "").strip()
    if not sid_s or not iid_s:
        return None
    try:
        su = uuid.UUID(sid_s)
    except ValueError:
        return None

    cache_dir = _cfg.POSTER_DIR / "av"
    cache_fp = cache_dir / f"prov_{_hl.md5(f'{sid_s}:{iid_s}'.encode('utf-8')).hexdigest()}.jpg"
    try:
        if cache_fp.is_file() and cache_fp.stat().st_size > 500:
            return cache_fp.read_bytes(), "image/jpeg"
    except OSError:
        pass

    src = session.get(Source, su)
    if src is None:
        return None
    # 严格限制仅允许 AV 域或名称含 Porn/🔞 的 Emby 源，防越权访问影视源
    dom = str(getattr(src, "default_sync_domain", "") or "").strip().lower()
    nm = str(getattr(src, "name", "") or "").lower()
    if dom != "av" and "porn" not in nm and "🔞" not in nm:
        return None
    conn = _connector_for_av_source(src)
    if conn is None:
        return None
    try:
        for itype in ("Primary", "Thumb"):
            try:
                got = conn.fetch_image(iid_s, image_type=itype, max_width=max_width, quality=88)
                if got and got[0] and len(got[0]) > 500:
                    try:
                        cache_dir.mkdir(parents=True, exist_ok=True)
                        atomic_write_bytes(cache_fp, got[0])
                    except OSError:
                        pass
                    return got[0], got[1]
            except Exception:
                continue
    finally:
        conn.close()
    return None


def get_av_person_all_works(session: Session, person_name: str) -> dict[str, Any]:
    """AV 女优全集墙：合并本地 AV 账本已入库作品 + 本机 AVDB/JavDB 库外未入库全集（绝不碰 TMDB）。"""
    import urllib.parse as _up
    from app.models.schema import Tombstone
    from app.services.avdb_sync import get_cached_avdb_subscriptions

    nm = str(person_name or "").strip()
    nl = nm.lower()
    dead = set(session.scalars(select(Tombstone.work_id).where(Tombstone.active.is_(True), Tombstone.work_id.is_not(None))).all())

    # 1. 拉本地所有 AV 活作品并按女优名匹配 + 建番号索引
    rows = session.execute(
        select(Work, AvWorkMeta)
        .join(AvWorkMeta, AvWorkMeta.work_id == Work.work_id)
        .where(Work.classification_state == "av", Work.merged_into_work_id.is_(None))
    ).all()

    by_code: dict[str, tuple[Work, AvWorkMeta]] = {}
    local_matched: list[tuple[Work, AvWorkMeta]] = []
    for w, m in rows:
        if w.work_id in dead:
            continue
        code_u = str(m.canonical_code or "").strip().upper()
        if code_u:
            by_code.setdefault(code_u, (w, m))
        acts = [str(a or "").strip().lower() for a in (m.actresses or [])]
        mj = w.meta_json if isinstance(w.meta_json, dict) else {}
        ppl = [str(p.get("name") or p.get("Name") or "").strip().lower() for p in (mj.get("av_people") or []) if isinstance(p, dict)]
        if nl in acts or nl in ppl:
            local_matched.append((w, m))

    # 已订阅番号集合
    sub_codes: set[str] = set()
    try:
        for ai in (get_cached_avdb_subscriptions(session).get("items") or []):
            if not ai.get("completed") and ai.get("number"):
                sub_codes.add(str(ai.get("number")).strip().upper())
    except Exception:
        pass

    items: list[dict[str, Any]] = []
    seen_codes: set[str] = set()
    seen_wids: set[str] = set()

    def _pack_local(w: Work, m: AvWorkMeta) -> dict[str, Any]:
        code_u = str(m.canonical_code or "").strip().upper()
        mj = w.meta_json if isinstance(w.meta_json, dict) else {}
        return {
            "work_id": str(w.work_id),
            "tmdb_id": code_u or str(w.work_id),
            "number": code_u,
            "movie_id": "",
            "media_type": "movie",
            "title": w.canonical_title or code_u,
            "year": w.year,
            "release_date": m.release_date or "",
            "rating": float(w.rating) if w.rating else None,
            "poster_url": f"/AV/emby/Items/{w.work_id.hex}/Images/Primary?raw=1",
            "state": "owned" if m.is_playable else "intent",
            "is_favorite": bool(w.is_favorite),
            "favorite_intent": str(mj.get("favorite_intent") or ""),
            "is_played": bool(w.is_played),
            "is_finished": bool(w.is_played),
            "personal_rating": w.personal_rating,
            "rewatch_worthy": bool(w.rewatch_worthy),
            "rewatch_count": int(w.rewatch_count or 0),
            "is_pinned": bool(w.is_pinned),
            "is_subscribed": code_u in sub_codes,
            "studio": m.studio or "",
            "has_zh_sub": bool(m.has_zh_sub),
            "primary_av_category": m.primary_av_category or "有码",
            "actresses": list(m.actresses or []),
            "overview": (w.overview or "")[:140],
        }

    # 先收集本地匹配作品
    for w, m in local_matched:
        code_u = str(m.canonical_code or "").strip().upper()
        if code_u:
            seen_codes.add(code_u)
        seen_wids.add(str(w.work_id))
        items.append(_pack_local(w, m))

    # 2. 若本机 AVDB 可用，拉取该女优的 JavDB 全部作品并合并去重
    avdb_ok = False
    avdb_warning = ""
    outside_from_avdb = 0
    cli = _get_avdb_client(session)
    if cli is None:
        avdb_warning = "未启用本机 AVDB 或处于异常熔断期，优先展示本地库与 AV 供源服库外作品"
    else:
        try:
            actors = cli.search_javdb_actors(nm, limit=8)
            actor_id = ""
            for a in actors:
                aname = str(a.get("name") or a.get("actor_name") or a.get("title") or "").strip()
                if aname.lower() == nl or nl in aname.lower():
                    actor_id = str(a.get("id") or a.get("actor_id") or a.get("javdb_id") or "").strip()
                    if actor_id:
                        break
            if not actor_id and actors:
                actor_id = str(actors[0].get("id") or actors[0].get("actor_id") or actors[0].get("javdb_id") or "").strip()

            ext_movies = cli.get_javdb_actor_movies(actor_id, max_pages=3, limit=40) if actor_id else []
            if not ext_movies:
                # 兜底：直接按女优名搜 JavDB 作品
                ext_movies = cli.search_javdb(nm, limit=40)
            avdb_ok = True
            for it in ext_movies:
                num = str(it.get("number") or it.get("code") or it.get("uid") or "").strip().upper()
                if not num:
                    continue
                if num in seen_codes:
                    continue
                if num in by_code:
                    w_loc, m_loc = by_code[num]
                    if str(w_loc.work_id) not in seen_wids:
                        seen_wids.add(str(w_loc.work_id))
                        seen_codes.add(num)
                        items.append(_pack_local(w_loc, m_loc))
                    continue
                seen_codes.add(num)
                mid = str(it.get("id") or it.get("movie_id") or it.get("javdb_id") or "").strip()
                title = str(it.get("title") or it.get("name") or num).strip()
                rdate = str(it.get("release_date") or it.get("date") or it.get("publish_date") or "")[:10]
                yr = int(rdate[:4]) if len(rdate) >= 4 and rdate[:4].isdigit() else None
                cover = str(it.get("cover_url") or it.get("thumb_url") or it.get("poster_url") or it.get("cover") or "").strip()
                studio = it.get("maker") or it.get("studio") or ""
                if isinstance(studio, dict):
                    studio = str(studio.get("name") or "")
                poster_proxy = (
                    f"/api/v1/persons/avdb-image?url={_up.quote(cover, safe='')}&number={_up.quote(num, safe='')}"
                    if cover
                    else ""
                )
                _score = it.get("score") or it.get("rating")
                items.append(
                    {
                        "work_id": "",
                        "tmdb_id": mid or num,
                        "number": num,
                        "movie_id": mid,
                        "media_type": "movie",
                        "title": f"{nm} {num}" if nm and nm not in title else (f"{num} {title}" if num not in title else title),
                        "raw_title": title,
                        "year": yr,
                        "release_date": rdate,
                        "rating": float(_score) if _score not in (None, "") else None,
                        "poster_url": poster_proxy,
                        "state": "outside",
                        "is_favorite": False,
                        "favorite_intent": "",
                        "is_played": False,
                        "is_finished": False,
                        "personal_rating": None,
                        "rewatch_worthy": False,
                        "rewatch_count": 0,
                        "is_pinned": False,
                        "is_subscribed": num in sub_codes,
                        "studio": str(studio or ""),
                        "has_zh_sub": bool(it.get("has_cnsub") or it.get("is_cnsub") or "中字" in title),
                        "primary_av_category": "AVDB",
                        "actresses": [nm],
                        "overview": title[:140],
                    }
                )
                outside_from_avdb += 1
        except AvdbApiError as exc:
            if exc.status_code in (0, 502, 503, 504):
                _trip_avdb_breaker()
            avdb_warning = f"查询本机 AVDB 女优全集失败（已回退 AV 供源服）：{exc}"
        except Exception as exc:
            _trip_avdb_breaker()
            avdb_warning = f"查询本机 AVDB 女优全集失败（已回退 AV 供源服）：{exc}"

    # 3. C20 契约：当本机 AVDB 不可用（503/未配置）或返回 0 条库外时，
    # 从已启用 AV 供源服通过标准 /emby/Persons -> PersonIds 拉取库外作品与封面兜底
    provider_fallback_added = 0
    if not avdb_ok or outside_from_avdb == 0:
        try:
            from app.services.stream_resolver import (
                _extract_av_codes_from_text,
                _query_provider_person_items,
            )
            av_providers = session.scalars(
                select(Source).where(
                    Source.kind == "emby_provider",
                    Source.default_sync_domain == "av",
                    Source.enabled.is_(True),
                ).order_by(Source.created_at)
            ).all()
            if not av_providers:
                av_providers = [
                    sr for sr in session.scalars(
                        select(Source).where(Source.kind == "emby_provider", Source.enabled.is_(True))
                    ).all()
                    if "porn" in str(sr.name or "").lower()
                ]
            for sr in av_providers[:2]:
                raw_hits = _query_provider_person_items(sr, nm, limit=60)
                for hit in raw_hits:
                    htitle = str(hit.get("Name") or "").strip()
                    horig = str(hit.get("OriginalTitle") or "").strip()
                    hpath = str(hit.get("Path") or "").strip()
                    codes = (
                        _extract_av_codes_from_text(htitle)
                        or _extract_av_codes_from_text(horig)
                        or _extract_av_codes_from_text(hpath)
                    )
                    if not codes:
                        continue
                    num = str(next(iter(codes))).strip().upper()
                    if not num or num in seen_codes:
                        continue
                    if num in by_code:
                        w_loc, m_loc = by_code[num]
                        if str(w_loc.work_id) not in seen_wids:
                            seen_wids.add(str(w_loc.work_id))
                            seen_codes.add(num)
                            items.append(_pack_local(w_loc, m_loc))
                        continue
                    seen_codes.add(num)
                    yr = None
                    try:
                        if hit.get("ProductionYear"):
                            yr = int(hit["ProductionYear"])
                    except Exception:
                        yr = None
                    rdate = str(hit.get("PremiereDate") or "")[:10]
                    studios = hit.get("Studios") or []
                    studio_nm = ""
                    if studios and isinstance(studios[0], dict):
                        studio_nm = str(studios[0].get("Name") or "")
                    prov_iid = str(hit.get("Id") or "").strip()
                    prov_sid = str(sr.source_id)
                    prov_poster = (
                        f"/api/v1/persons/provider-image?source_id={_up.quote(prov_sid, safe='')}&item_id={_up.quote(prov_iid, safe='')}"
                        if prov_iid
                        else ""
                    )
                    items.append(
                        {
                            "work_id": "",
                            "tmdb_id": num,
                            "number": num,
                            "movie_id": "",
                            "media_type": "movie",
                            "title": htitle if num in htitle.upper() else f"{num} {htitle}",
                            "raw_title": htitle,
                            "year": yr,
                            "release_date": rdate,
                            "rating": float(hit["CommunityRating"]) if hit.get("CommunityRating") not in (None, "") else None,
                            "poster_url": prov_poster,
                            "provider_source_id": prov_sid,
                            "provider_item_id": prov_iid,
                            "state": "outside",
                            "is_favorite": False,
                            "favorite_intent": "",
                            "is_played": False,
                            "is_finished": False,
                            "personal_rating": None,
                            "rewatch_worthy": False,
                            "rewatch_count": 0,
                            "is_pinned": False,
                            "is_subscribed": num in sub_codes,
                            "studio": studio_nm,
                            "has_zh_sub": ("中字" in htitle or "字幕" in htitle or "-C" in htitle.upper()),
                            "primary_av_category": str(sr.name or "供源服"),
                            "actresses": [nm],
                            "overview": str(hit.get("Overview") or htitle)[:140],
                            "source": "provider_fallback",
                        }
                    )
                    provider_fallback_added += 1
        except Exception:
            pass
    if provider_fallback_added and avdb_warning:
        avdb_warning = f"{avdb_warning}；已从 AV 供源服补充 {provider_fallback_added} 部库外作品"

    # 排序：已入库优先，其次按发行日期/年份倒序
    items.sort(
        key=lambda x: (
            0 if x["state"] == "owned" else (1 if x["state"] == "intent" else 2),
            -(int(x["year"] or 0)),
            str(x.get("release_date") or ""),
        )
    )
    owned_cnt = sum(1 for x in items if x["state"] == "owned")
    intent_cnt = sum(1 for x in items if x["state"] == "intent")
    outside_cnt = sum(1 for x in items if x["state"] == "outside")
    return {
        "name": nm,
        "provider": "avdb",
        "tmdb_ok": avdb_ok,
        "avdb_ok": avdb_ok,
        "warning": avdb_warning,
        "counts": {
            "total": len(items),
            "owned": owned_cnt,
            "intent": intent_cnt,
            "outside": outside_cnt,
            "movie": len(items),
            "tv": 0,
        },
        "items": items,
    }
