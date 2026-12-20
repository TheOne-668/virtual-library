"""多源片单解析器：支持文本清单（Gemini/Muse/聊天推荐）与豆瓣/IMDb/Trakt 公开片单链接导入。"""
from __future__ import annotations

import html
import re
from typing import Any, Dict, List

from .http_guard import fetch_capped

_RE_LINE_NUM = re.compile(r"^\s*(?:\d+[\.\)、\s]+|[-*•·]+\s*)")
_RE_YEAR = re.compile(r"[（(\[\s]((?:19|20)\d{2})[）)\]\s]?")
_RE_IMDB = re.compile(r"\b(tt\d{7,9})\b", re.I)
_RE_TMDB = re.compile(r"\btmdb[:：\s#]*(\d{2,9})\b", re.I)
_RE_TV_HINT = re.compile(r"(剧集|电视剧|美剧|韩剧|日剧|国产剧|动漫|国漫|日漫|番剧|综艺|第\s*\d+\s*季|\bS\d{1,2}\b|\btv\b)", re.I)


def parse_text_list(text: str, default_media_type: str = "movie") -> List[Dict[str, Any]]:
    """把任意多行文本清单解析为标准批量收录条目列表。"""
    out: List[Dict[str, Any]] = []
    seen = set()
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        line = _RE_LINE_NUM.sub("", line).strip()
        if not line:
            continue
        imdb_m = _RE_IMDB.search(line)
        tmdb_m = _RE_TMDB.search(line)
        year_m = _RE_YEAR.search(line)
        is_tv = bool(_RE_TV_HINT.search(line))
        media_type = "tv" if is_tv else default_media_type

        title = line
        if imdb_m:
            title = title.replace(imdb_m.group(0), "")
        if tmdb_m:
            title = title.replace(tmdb_m.group(0), "")
        if year_m:
            title = title.replace(year_m.group(0), " ")
        title = re.sub(r"[《》\[\]【】()（）]", " ", title)
        title = re.sub(r"\s*(电影|剧集|电视剧|TV|Movie)\s*$", "", title, flags=re.I)
        title = re.sub(r"\s+", " ", title).strip(" -—·:/")
        if not title and not (imdb_m or tmdb_m):
            continue
        key = (title.lower(), year_m.group(1) if year_m else "", imdb_m.group(1) if imdb_m else "")
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "title": title or (imdb_m.group(1) if imdb_m else f"TMDB-{tmdb_m.group(1)}"),
                "year": int(year_m.group(1)) if year_m else None,
                "media_type": media_type,
                "imdb_id": imdb_m.group(1) if imdb_m else "",
                "tmdb_id": tmdb_m.group(1) if tmdb_m else "",
                "asset_status": "intent",
            }
        )
    return out


def fetch_and_parse_list_url(url: str) -> Dict[str, Any]:
    """抓取公开豆瓣豆列 / IMDb 列表 / Trakt 公开片单链接并解析条目。"""
    u = (url or "").strip()
    if u.startswith("http://"):
        u = "https://" + u[len("http://"):]
    if not u.startswith("https://"):
        return {"ok": False, "error": "仅支持 https 链接", "items": [], "title": ""}
    # 0. 豆瓣个人主页 URL 自动转为公开 RSS（想看 / 在看 / 看过）
    pm = re.match(r"^https?://(?:www\.)?douban\.com/people/([^/?#]+)", u, re.I)
    if pm and "/feed/" not in u.lower():
        u = f"https://www.douban.com/feed/people/{pm.group(1)}/interests"

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    try:
        # SSRF 防护（v2.5.12）：仅豆瓣/IMDb/Trakt 白名单域名、公网解析、
        # 重定向逐跳复检、响应上限 5MB。
        raw, _ctype, u = fetch_capped(
            u, headers=headers,
            allowed_hosts=("douban.com", "imdb.com", "trakt.tv"),
            max_bytes=5 * 1024 * 1024, timeout=20.0)
        body = raw.decode("utf-8", "replace")
    except Exception as exc:
        return {"ok": False, "error": f"抓取链接失败：{type(exc).__name__}: {exc}", "items": [], "title": ""}

    page_title = ""
    tm = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    if tm:
        page_title = html.unescape(re.sub(r"\s+", " ", tm.group(1))).strip()
        page_title = re.sub(r"\s*[-|–]\s*(豆瓣|IMDb|Trakt).*$", "", page_title, flags=re.I).strip()

    items: List[Dict[str, Any]] = []
    seen = set()

    # 1. 豆瓣个人 RSS（想看 / 在看 / 看过）与豆瓣豆列 / 片单
    if "douban.com" in u.lower():
        if "<rss" in body[:500].lower() or "<item>" in body[:2000].lower():
            for blk in re.findall(r"<item>(.*?)</item>", body, re.S | re.I):
                t_m = re.search(r"<title>(.*?)</title>", blk, re.S | re.I)
                l_m = re.search(r"movie\.douban\.com/subject/(\d+)/", blk, re.I)
                if not t_m or not l_m:
                    continue
                db_id = l_m.group(1)
                if db_id in seen:
                    continue
                raw_t = html.unescape(re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", t_m.group(1), flags=re.S)).strip()
                mark_fav = raw_t.startswith(("想看", "在看"))
                mark_played = raw_t.startswith("看过")
                title = re.sub(r"^(想看|在看|看过)\s*", "", raw_t).strip()
                if not title:
                    continue
                seen.add(db_id)
                items.append(
                    {
                        "title": title,
                        "douban_id": db_id,
                        "media_type": "movie",
                        "asset_status": "intent",
                        "mark_favorite": mark_fav,
                        "mark_played": mark_played,
                    }
                )
        else:
            for m in re.finditer(r'href="https?://movie\.douban\.com/subject/(\d+)/"[^>]*>\s*([^<]{1,120})\s*<', body):
                db_id, raw_t = m.group(1), html.unescape(m.group(2)).strip()
                if not raw_t or db_id in seen:
                    continue
                seen.add(db_id)
                title = raw_t.split("/")[0].strip()
                items.append({"title": title, "douban_id": db_id, "media_type": "movie", "asset_status": "intent"})

    # 2. IMDb 公开片单
    elif "imdb.com" in u.lower():
        for m in re.finditer(r'"id"\s*:\s*"(tt\d{7,9})"[^}]{0,400}"titleText"\s*:\s*\{"text"\s*:\s*"([^"]+)"', body):
            tid, raw_t = m.group(1), html.unescape(m.group(2)).strip()
            if tid in seen:
                continue
            seen.add(tid)
            items.append({"title": raw_t, "imdb_id": tid, "media_type": "movie", "asset_status": "intent"})
        if not items:
            for m in re.finditer(r'href="/title/(tt\d{7,9})/[^"]*"[^>]*>\s*([^<]{2,120})\s*<', body):
                tid, raw_t = m.group(1), html.unescape(m.group(2)).strip()
                if tid in seen or raw_t.isdigit():
                    continue
                seen.add(tid)
                items.append({"title": raw_t, "imdb_id": tid, "media_type": "movie", "asset_status": "intent"})

    # 3. Trakt 公开片单
    elif "trakt.tv" in u.lower():
        for m in re.finditer(r'data-type="(movie|show)"[^>]*data-imdb-id="(tt\d{7,9})"[^>]*data-title="([^"]+)"', body):
            mt = "movie" if m.group(1) == "movie" else "tv"
            tid, raw_t = m.group(2), html.unescape(m.group(3)).strip()
            if tid in seen:
                continue
            seen.add(tid)
            items.append({"title": raw_t, "imdb_id": tid, "media_type": mt, "asset_status": "intent"})

    if not items:
        return {
            "ok": False,
            "error": "未从该链接提取到片单条目（可能需登录或站点反爬），建议复制片单文字使用「文本清单一键导入」",
            "items": [],
            "title": page_title,
        }
    return {"ok": True, "error": "", "items": items, "title": page_title or "导入片单"}
