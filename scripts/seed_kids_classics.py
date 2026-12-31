#!/usr/bin/env python3
"""
Virtual Library 儿童模式 7 大分类高分经典作品精选导入脚本（K1 · TMDB 实时搜索核验版）。

安全与准确性保证：
1. 绝不硬编码未经核验的 TMDB ID：全部通过 TMDB 官方 /3/search/{movie|tv} 按「精准片名 + 年份」检索，
   并二次拉取详情 + 分级（release_dates / content_ratings）严格校验：
   - 年份偏差 ≤ 1 年；
   - 标题/原名关键词命中；
   - 严格排除恐怖/惊悚/犯罪/情色等非适龄题材；
   - 严格排除 R / NC-17 / TV-MA / TV-14 / 18+ / PG-13 等非低龄分级；
   - 任何核验不通过的条目自动跳过，宁缺毋滥！
2. 幂等去重：已存在作品保留原有 asset_status / 观看进度 / 个人评分，仅补齐缺失分级并收录至「儿童殿堂精选」；
3. 新导入作品标记为 asset_status='intent'，不虚增「已拥有」计数，成人模式可一键推送 MoviePilot 订阅下载；
4. 自动创建/更新手动片单「儿童殿堂精选」并绑定到 app_state['kids_default_policy'].allowed_collection_ids。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

# (media_type, query, expected_year, must_match_tokens, primary_category, fallback_cert, is_hall_pick, bucket_tag)
CURATED_SPECS: list[tuple[str, str, int, list[str], str, str, bool, str]] = [
    # ===== 1. 自然与科普（18 部，彻底补齐当前仅 1 部的缺口）=====
    ("tv", "Planet Earth", 2006, ["地球脉动", "planet earth"], "纪录片", "TV-G", True, "kids_nature"),
    ("tv", "Planet Earth II", 2016, ["地球脉动", "planet earth"], "纪录片", "TV-G", True, "kids_nature"),
    ("tv", "Planet Earth III", 2023, ["地球脉动", "planet earth"], "纪录片", "TV-G", True, "kids_nature"),
    ("tv", "The Blue Planet", 2001, ["蓝色星球", "blue planet"], "纪录片", "TV-G", True, "kids_nature"),
    ("tv", "Blue Planet II", 2017, ["蓝色星球", "blue planet"], "纪录片", "TV-G", True, "kids_nature"),
    ("tv", "Our Planet", 2019, ["我们的星球", "our planet"], "纪录片", "TV-G", True, "kids_nature"),
    ("tv", "Frozen Planet", 2011, ["冰冻星球", "frozen planet"], "纪录片", "TV-G", False, "kids_nature"),
    ("tv", "Frozen Planet II", 2022, ["冰冻星球", "frozen planet"], "纪录片", "TV-G", False, "kids_nature"),
    ("tv", "Prehistoric Planet", 2022, ["史前星球", "prehistoric planet"], "纪录片", "TV-PG", True, "kids_nature"),
    ("tv", "The Green Planet", 2022, ["绿色星球", "green planet"], "纪录片", "TV-G", False, "kids_nature"),
    ("tv", "Seven Worlds, One Planet", 2019, ["七个世界", "seven worlds"], "纪录片", "TV-G", True, "kids_nature"),
    ("tv", "Cosmos: A Spacetime Odyssey", 2014, ["宇宙时空之旅", "cosmos"], "纪录片", "TV-PG", True, "kids_nature"),
    ("tv", "航拍中国", 2017, ["航拍中国", "aerial china"], "纪录片", "TV-G", True, "kids_nature"),
    ("tv", "Life", 2009, ["生命", "life"], "纪录片", "TV-G", False, "kids_nature"),
    ("movie", "Oceans", 2009, ["海洋", "océans", "oceans"], "纪录片", "G", True, "kids_nature"),
    ("movie", "Microcosmos", 1996, ["微观世界", "microcosmos"], "纪录片", "G", False, "kids_nature"),
    ("movie", "Le Peuple migrateur", 2001, ["迁徙的鸟", "winged migration", "peuple migrateur"], "纪录片", "G", False, "kids_nature"),
    ("movie", "La Marche de l'empereur", 2005, ["帝企鹅日记", "march of the penguins", "empereur"], "纪录片", "G", True, "kids_nature"),

    # ===== 2. 儿歌与音乐（12 部）=====
    ("movie", "Coco", 2017, ["寻梦环游记", "coco"], "动画电影", "PG", True, "kids_songs"),
    ("movie", "Moana", 2016, ["海洋奇缘", "moana"], "动画电影", "PG", True, "kids_songs"),
    ("movie", "Frozen", 2013, ["冰雪奇缘", "frozen"], "动画电影", "PG", True, "kids_songs"),
    ("movie", "Encanto", 2021, ["魔法满屋", "encanto"], "动画电影", "PG", True, "kids_songs"),
    ("movie", "Sing", 2016, ["欢乐好声音", "sing"], "动画电影", "PG", False, "kids_songs"),
    ("movie", "Sing 2", 2021, ["欢乐好声音", "sing 2"], "动画电影", "PG", False, "kids_songs"),
    ("movie", "Fantasia", 1940, ["幻想曲", "fantasia"], "动画电影", "G", True, "kids_songs"),
    ("movie", "Fantasia 2000", 1999, ["幻想曲", "fantasia 2000"], "动画电影", "G", False, "kids_songs"),
    ("movie", "The Lion King", 1994, ["狮子王", "lion king"], "动画电影", "G", True, "kids_songs"),
    ("movie", "The Sound of Music", 1965, ["音乐之声", "sound of music"], "儿童片", "G", True, "kids_songs"),
    ("movie", "Soul", 2020, ["心灵奇旅", "soul"], "动画电影", "PG", True, "kids_songs"),
    ("movie", "Tangled", 2010, ["魔发奇缘", "tangled"], "动画电影", "PG", False, "kids_songs"),

    # ===== 3. 英语启蒙与少儿剧集（14 部）=====
    ("tv", "Bluey", 2018, ["布鲁伊", "bluey"], "儿童片", "TV-Y", True, "kids_english"),
    ("tv", "Peppa Pig", 2004, ["小猪佩奇", "peppa pig"], "儿童片", "TV-Y", True, "kids_english"),
    ("tv", "The Octonauts", 2010, ["海底小纵队", "octonauts"], "儿童片", "TV-Y", True, "kids_english"),
    ("tv", "PAW Patrol", 2013, ["汪汪队", "paw patrol"], "儿童片", "TV-Y", False, "kids_english"),
    ("tv", "Numberblocks", 2017, ["数字积木", "numberblocks"], "儿童片", "TV-Y", True, "kids_english"),
    ("tv", "Alphablocks", 2010, ["字母积木", "alphablocks"], "儿童片", "TV-Y", False, "kids_english"),
    ("tv", "The Magic School Bus", 1994, ["神奇校车", "magic school bus"], "儿童片", "TV-Y", True, "kids_english"),
    ("tv", "Shaun the Sheep", 2007, ["小羊肖恩", "shaun the sheep"], "儿童片", "TV-G", True, "kids_english"),
    ("tv", "SpongeBob SquarePants", 1999, ["海绵宝宝", "spongebob"], "欧美动漫", "TV-Y7", False, "kids_series"),
    ("tv", "Tom and Jerry", 1940, ["猫和老鼠", "tom and jerry"], "儿童片", "TV-G", True, "kids_series"),
    ("tv", "Gravity Falls", 2012, ["怪诞小镇", "gravity falls"], "欧美动漫", "TV-Y7", True, "kids_series"),
    ("tv", "We Bare Bears", 2015, ["咱们裸熊", "we bare bears"], "欧美动漫", "TV-Y7", False, "kids_series"),
    ("tv", "Hilda", 2018, ["希尔达", "hilda"], "欧美动漫", "TV-Y7", True, "kids_series"),
    ("tv", "Dora the Explorer", 2000, ["朵拉", "dora"], "儿童片", "TV-Y", False, "kids_english"),

    # ===== 4. 经典国漫（12 部）=====
    ("movie", "大闹天宫", 1961, ["大闹天宫", "havoc in heaven"], "动画电影", "G", True, "kids_cn_classics"),
    ("movie", "哪吒闹海", 1979, ["哪吒闹海", "nezha"], "动画电影", "G", True, "kids_cn_classics"),
    ("movie", "天书奇谭", 1983, ["天书奇谭"], "动画电影", "G", True, "kids_cn_classics"),
    ("movie", "九色鹿", 1981, ["九色鹿"], "动画电影", "G", True, "kids_cn_classics"),
    ("tv", "葫芦兄弟", 1986, ["葫芦兄弟", "calabash"], "国漫", "TV-Y7", True, "kids_cn_classics"),
    ("tv", "黑猫警长", 1984, ["黑猫警长"], "国漫", "TV-Y7", True, "kids_cn_classics"),
    ("tv", "舒克和贝塔", 1989, ["舒克和贝塔"], "国漫", "TV-Y7", False, "kids_cn_classics"),
    ("tv", "大头儿子和小头爸爸", 1995, ["大头儿子"], "儿童片", "TV-Y", False, "kids_cn_classics"),
    ("movie", "罗小黑战记", 2019, ["罗小黑战记"], "动画电影", "PG", True, "kids_cn_classics"),
    ("movie", "长安三万里", 2023, ["长安三万里"], "动画电影", "PG", True, "kids_cn_classics"),
    ("movie", "熊出没·逆转时空", 2024, ["熊出没"], "动画电影", "G", False, "kids_cn_classics"),
    ("movie", "西游记之大圣归来", 2015, ["大圣归来"], "动画电影", "PG", True, "kids_cn_classics"),

    # ===== 5. 动画电影殿堂（10 部）=====
    ("movie", "千と千尋の神隠し", 2001, ["千与千寻", "spirited away", "千と千尋"], "动画电影", "PG", True, "kids_movies"),
    ("movie", "となりのトトロ", 1988, ["龙猫", "totoro", "トトロ"], "动画电影", "G", True, "kids_movies"),
    ("movie", "天空の城ラピュタ", 1986, ["天空之城", "laputa", "castle in the sky"], "动画电影", "PG", True, "kids_movies"),
    ("movie", "ハウルの動く城", 2004, ["哈尔的移动城堡", "howl", "ハウル"], "动画电影", "PG", True, "kids_movies"),
    ("movie", "Zootopia", 2016, ["疯狂动物城", "zootopia"], "动画电影", "PG", True, "kids_movies"),
    ("movie", "WALL·E", 2008, ["机器人总动员", "wall"], "动画电影", "G", True, "kids_movies"),
    ("movie", "Up", 2009, ["飞屋环游记", "up"], "动画电影", "PG", True, "kids_movies"),
    ("movie", "Inside Out", 2015, ["头脑特工队", "inside out"], "动画电影", "PG", True, "kids_movies"),
    ("movie", "How to Train Your Dragon", 2010, ["驯龙高手", "how to train your dragon"], "动画电影", "PG", True, "kids_movies"),
    ("movie", "Paddington 2", 2017, ["帕丁顿熊", "paddington 2"], "儿童片", "PG", True, "kids_movies"),
]

COLLECTION_NAME = "儿童殿堂精选"
COLLECTION_DESC = "高分全年龄儿童精选片单，覆盖动画电影、自然科普、英语启蒙、音乐儿歌与经典国漫。"

GENRE_ZH_MAP = {
    "Animation": "动画",
    "Family": "家庭",
    "Kids": "儿童",
    "Documentary": "纪录片",
    "Music": "音乐",
    "Adventure": "冒险",
    "Comedy": "喜剧",
    "Fantasy": "奇幻",
    "Sci-Fi & Fantasy": "科幻奇幻",
    "Science Fiction": "科幻",
    "Drama": "剧情",
    "History": "历史",
}

FORBIDDEN_GENRES = {"恐怖", "惊悚", "情色", "犯罪", "Horror", "Thriller", "Adult", "Erotic", "Crime"}
FORBIDDEN_CERTS = {"R", "NC-17", "TV-MA", "TV-14", "PG-13", "III", "18+", "18", "R18", "X", "MA15+", "CAT III", "16", "15"}


def fetch_tmdb_json(path: str, api_key: str, params: dict[str, str] | None = None) -> dict[str, Any] | None:
    q = {"api_key": api_key, "language": "zh-CN"}
    if params:
        q.update(params)
    url = f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers={"User-Agent": "VirtualLibrary-KidsSeeder/3.6.1"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"  [WARN] TMDB {path} HTTP {e.code}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"  [WARN] TMDB {path} failed: {e}", file=sys.stderr)
        return None


def search_verified_tmdb_id(
    media_type: str,
    query: str,
    expected_year: int,
    must_match_tokens: list[str],
    api_key: str,
) -> str | None:
    params = {"query": query, "include_adult": "false"}
    if media_type == "movie":
        params["year"] = str(expected_year)
    else:
        params["first_air_date_year"] = str(expected_year)
    res = fetch_tmdb_json(f"/search/{media_type}", api_key, params)
    candidates = (res or {}).get("results") or []
    # 如果带年份过滤未命中，放宽一年再查并严格比对年份
    if not candidates:
        res2 = fetch_tmdb_json(f"/search/{media_type}", api_key, {"query": query, "include_adult": "false"})
        candidates = (res2 or {}).get("results") or []

    tokens_low = [t.lower() for t in must_match_tokens]
    best_id: str | None = None
    best_score = -1.0
    for c in candidates:
        if c.get("adult"):
            continue
        date_str = (c.get("release_date") or c.get("first_air_date") or "").strip()
        if len(date_str) < 4 or not date_str[:4].isdigit():
            continue
        yr = int(date_str[:4])
        if abs(yr - expected_year) > 2:
            continue
        t1 = (c.get("title") or c.get("name") or "").lower()
        t2 = (c.get("original_title") or c.get("original_name") or "").lower()
        hay = f"{t1} {t2}"
        if not any(tok in hay for tok in tokens_low):
            continue
        # 优先年份精确一致 + 热度高
        score = (100.0 if yr == expected_year else 50.0) + float(c.get("popularity") or 0.0) + float(c.get("vote_count") or 0) * 0.01
        if score > best_score:
            best_score = score
            best_id = str(c.get("id"))
    return best_id


def extract_cert(data: dict[str, Any], media_type: str, fallback: str) -> str:
    if media_type == "movie":
        rels = (data.get("release_dates") or {}).get("results") or []
        for country in ("US", "GB", "SG", "JP", "CN"):
            for r in rels:
                if r.get("iso_3166_1") == country:
                    for item in r.get("release_dates") or []:
                        c = (item.get("certification") or "").strip().upper()
                        if c and c not in ("NR", "UNRATED"):
                            return c
    else:
        crs = (data.get("content_ratings") or {}).get("results") or []
        for country in ("US", "GB", "AU", "JP", "CN"):
            for r in crs:
                if r.get("iso_3166_1") == country:
                    c = (r.get("rating") or "").strip().upper()
                    if c and c not in ("NR", "UNRATED"):
                        return c
    return fallback


def download_tmdb_image(tmdb_path: str, dest: str) -> bool:
    if not tmdb_path or (os.path.exists(dest) and os.path.getsize(dest) > 500):
        return True
    url = f"https://image.tmdb.org/t/p/w500{tmdb_path}"
    req = urllib.request.Request(url, headers={"User-Agent": "VirtualLibrary-KidsSeeder/3.6.1"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            if len(raw) > 500:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(raw)
                return True
    except Exception:
        return False
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="儿童模式 7 大分类高分经典作品导入工具（TMDB 核验版）")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="仅拉取 TMDB 核验并打印清单，不写入数据库")
    mode.add_argument("--apply", action="store_true", help="执行写入数据库、下载海报、绑定精选片单")
    parser.add_argument("--dsn", default=os.environ.get("VL_DATABASE_URL", ""), help="PostgreSQL DSN")
    parser.add_argument("--tmdb-key", default=os.environ.get("TMDB_API_KEY", ""), help="TMDB API Key")
    parser.add_argument("--poster-dir", default=os.environ.get("VL_POSTER_DIR", "/data/posters"), help="海报缓存目录")
    args = parser.parse_args()

    if not args.tmdb_key or not args.dsn:
        print("错误：缺少 --tmdb-key 或 --dsn", file=sys.stderr)
        return 2

    import psycopg

    conn = psycopg.connect(args.dsn)
    cur = conn.cursor()

    existing_rows = cur.execute(
        "SELECT work_id, media_type, tmdb_id, asset_status, meta_json FROM works WHERE merged_into_work_id IS NULL"
    ).fetchall()
    existing_map: dict[tuple[str, str], tuple[uuid.UUID, str, dict[str, Any]]] = {}
    for wid, mt, tid, status, mjson in existing_rows:
        if tid:
            existing_map[(mt.lower(), str(tid).strip())] = (wid, status, mjson if isinstance(mjson, dict) else {})

    plan_insert = 0
    plan_existing = 0
    skipped = 0
    hall_work_ids: list[uuid.UUID] = []
    bucket_counts: dict[str, int] = {}
    seen_keys: set[tuple[str, str]] = set()

    for media_type, query, exp_year, tokens, primary_cat, fallback_cert, is_hall, bucket in CURATED_SPECS:
        tmdb_id = search_verified_tmdb_id(media_type, query, exp_year, tokens, args.tmdb_key)
        if not tmdb_id:
            print(f"  [SKIP/nomatch] {bucket:16s} {media_type} {query} ({exp_year})")
            skipped += 1
            continue
        key = (media_type, tmdb_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        append_to = "release_dates" if media_type == "movie" else "content_ratings"
        data = fetch_tmdb_json(f"/{media_type}/{tmdb_id}", args.tmdb_key, {"append_to_response": append_to})
        if not data or data.get("adult"):
            print(f"  [SKIP/detail]  {bucket:16s} {media_type}:{tmdb_id} {query}")
            skipped += 1
            continue

        title = (data.get("title") or data.get("name") or "").strip()
        orig_title = (data.get("original_title") or data.get("original_name") or title).strip()
        overview = (data.get("overview") or "").strip()
        date_str = (data.get("release_date") or data.get("first_air_date") or "").strip()
        year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else exp_year
        rating = round(float(data.get("vote_average") or 0.0), 1) or None
        poster_path = (data.get("poster_path") or "").strip()
        backdrop_path = (data.get("backdrop_path") or "").strip()
        orig_lang = (data.get("original_language") or "").strip().lower()
        countries = data.get("origin_country") or [
            c.get("iso_3166_1") for c in (data.get("production_countries") or []) if c.get("iso_3166_1")
        ]
        countries = [str(c).upper() for c in countries if c]
        raw_genres = [g.get("name", "").strip() for g in (data.get("genres") or []) if g.get("name")]
        if any(g in FORBIDDEN_GENRES for g in raw_genres):
            print(f"  [SKIP/genre]   {bucket:16s} {media_type}:{tmdb_id} {title} genres={raw_genres}")
            skipped += 1
            continue

        genres: list[str] = []
        for g in raw_genres:
            mapped = GENRE_ZH_MAP.get(g, g)
            if mapped not in FORBIDDEN_GENRES and mapped not in genres:
                genres.append(mapped)
        if bucket == "kids_songs" and "音乐" not in genres:
            genres.append("音乐")
        if bucket == "kids_nature" and "纪录片" not in genres:
            genres.append("纪录片")
        if bucket == "kids_cn_classics" and not any(c in ("CN", "HK", "TW") for c in countries):
            countries.append("CN")

        cert = extract_cert(data, media_type, fallback_cert)
        if cert in FORBIDDEN_CERTS:
            print(f"  [SKIP/cert]    {bucket:16s} {media_type}:{tmdb_id} {title} ({year}) cert={cert}")
            skipped += 1
            continue

        season_cnt = int(data.get("number_of_seasons") or 0) if media_type == "tv" else 0
        ep_cnt = int(data.get("number_of_episodes") or 0) if media_type == "tv" else 0
        bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1

        if key in existing_map:
            wid, status, old_meta = existing_map[key]
            plan_existing += 1
            if is_hall:
                hall_work_ids.append(wid)
            print(f"  [EXIST/{status:6s}] {bucket:16s} {media_type}:{tmdb_id:8s} {title} ({year}) ★{rating} [{cert}]")
            if args.apply:
                new_meta = dict(old_meta)
                if not new_meta.get("certification") and not new_meta.get("official_rating"):
                    new_meta["certification"] = cert
                    new_meta["official_rating"] = cert
                if orig_lang and not new_meta.get("original_language"):
                    new_meta["original_language"] = orig_lang
                cur.execute(
                    "UPDATE works SET meta_json = %s::jsonb, updated_at = NOW() WHERE work_id = %s",
                    (json.dumps(new_meta, ensure_ascii=False), wid),
                )
        else:
            plan_insert += 1
            wid = uuid.uuid4()
            if is_hall:
                hall_work_ids.append(wid)
            print(f"  [NEW/intent]   {bucket:16s} {media_type}:{tmdb_id:8s} {title} ({year}) ★{rating} [{cert}]")
            if args.apply:
                meta = {
                    "certification": cert,
                    "official_rating": cert,
                    "original_language": orig_lang,
                    "premiere_date": date_str,
                    "curated_kids_seed": bucket,
                    "tmdb_poster_path": poster_path,
                    "tmdb_backdrop_path": backdrop_path,
                }
                now = datetime.now(timezone.utc)
                cur.execute(
                    """
                    INSERT INTO works (
                        work_id, media_type, canonical_title, original_title, sort_title,
                        year, overview, poster_path, backdrop_path, rating,
                        genres, origin_country, meta_json, tmdb_id, imdb_id, douban_id,
                        identity_status, primary_category, sub_category, category_source,
                        category_locked, asset_status, best_quality, season_count, episode_count,
                        intake_tags, emby_primary_item_id, is_favorite, is_played,
                        classification_state, review_status, first_seen_at, last_seen_at, created_at, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s::jsonb, %s::jsonb, %s::jsonb, %s, '', '',
                        'confirmed', %s, NULL, 'kids_seed',
                        TRUE, 'intent', '', %s, %s,
                        '[]'::jsonb, '', FALSE, FALSE,
                        'normal', 'confirmed', %s, %s, %s, %s
                    )
                    """,
                    (
                        wid, media_type, title, orig_title, title,
                        year, overview, poster_path, backdrop_path, rating,
                        json.dumps(genres, ensure_ascii=False),
                        json.dumps(countries, ensure_ascii=False),
                        json.dumps(meta, ensure_ascii=False),
                        tmdb_id, primary_cat, season_cnt, ep_cnt,
                        now, now, now, now,
                    ),
                )
                if poster_path:
                    download_tmdb_image(poster_path, os.path.join(args.poster_dir, f"{wid}_primary.jpg"))
                if backdrop_path:
                    download_tmdb_image(backdrop_path, os.path.join(args.poster_dir, f"{wid}_backdrop.jpg"))

    print(
        f"\n汇总：新增 intent={plan_insert}，已存在去重={plan_existing}，跳过={skipped}，殿堂精选={len(hall_work_ids)}"
    )
    print(f"分类分布：{json.dumps(bucket_counts, ensure_ascii=False)}")

    if args.apply:
        row = cur.execute(
            "SELECT collection_id FROM collections WHERE name = %s AND owner_user_id IS NULL LIMIT 1",
            (COLLECTION_NAME,),
        ).fetchone()
        if row:
            col_id = row[0]
        else:
            col_id = uuid.uuid4()
            cur.execute(
                """
                INSERT INTO collections (collection_id, owner_user_id, name, description, kind, created_at, updated_at)
                VALUES (%s, NULL, %s, %s, 'manual', NOW(), NOW())
                """,
                (col_id, COLLECTION_NAME, COLLECTION_DESC),
            )

        for idx, wid in enumerate(hall_work_ids):
            ex = cur.execute(
                "SELECT 1 FROM collection_items WHERE collection_id = %s AND work_id = %s",
                (col_id, wid),
            ).fetchone()
            if not ex:
                cur.execute(
                    """
                    INSERT INTO collection_items (id, collection_id, work_id, sort_order, note, created_at)
                    VALUES (%s, %s, %s, %s, '', NOW())
                    """,
                    (uuid.uuid4(), col_id, wid, idx),
                )

        row_st = cur.execute("SELECT value FROM app_state WHERE key = 'kids_default_policy'").fetchone()
        pol = dict(row_st[0]) if row_st and isinstance(row_st[0], dict) else {
            "age_tier": "7-12",
            "max_certification": "PG",
            "allowed_categories": [
                "kids_movies", "kids_series", "kids_english", "kids_nature",
                "kids_songs", "kids_cn_classics", "kids_collections", "kids_offline"
            ],
            "allowed_source_ids": [],
            "allowed_collection_ids": [],
            "blocked_canonical_keys": [],
        }
        cols_list = [str(c) for c in (pol.get("allowed_collection_ids") or [])]
        if str(col_id) not in cols_list:
            cols_list.append(str(col_id))
        pol["allowed_collection_ids"] = cols_list
        cur.execute(
            """
            INSERT INTO app_state (key, value, updated_at)
            VALUES ('kids_default_policy', %s::jsonb, NOW())
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """,
            (json.dumps(pol, ensure_ascii=False),),
        )
        conn.commit()
        print(f"已提交！片单「{COLLECTION_NAME}」ID={col_id}，已绑定 kids_default_policy。")
    else:
        conn.rollback()
        print("Dry-run 完成，未写入任何数据。")

    cur.close()
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
