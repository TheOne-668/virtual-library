"""Virtual Library 独立通用自动分类引擎。

常规分类按作品自身元数据（类型 + 体裁 + 地区/原名语言/分级）；
源库名含午夜/情色/伦理/成人等信号时归午夜剧场（v2.4.31 修复同步漏传库名）。
"""
import re
from datetime import datetime, timedelta
from typing import Iterable, Tuple

# 常规通用二级分类清单（顺序即 Vidora 虚拟媒体库展示顺序）
STANDARD_CATEGORIES: Tuple[str, ...] = (
    "华语电影",
    "日韩电影",
    "欧美电影",
    "动画电影",
    "国产剧",
    "日韩剧",
    "欧美剧",
    "国漫",
    "日漫",
    "欧美动漫",
    "综艺",
    "纪录片",
    "儿童片",
    "演唱会",
    "午夜剧场",
    "其他电影",
    "其他剧集",
)

# 对应标准 Emby CollectionType
CATEGORY_COLLECTION_TYPE = {
    "华语电影": "movies",
    "日韩电影": "movies",
    "欧美电影": "movies",
    "动画电影": "movies",
    "演唱会": "movies",
    "午夜剧场": "movies",
    "其他电影": "movies",
    "国产剧": "tvshows",
    "日韩剧": "tvshows",
    "欧美剧": "tvshows",
    "国漫": "tvshows",
    "日漫": "tvshows",
    "欧美动漫": "tvshows",
    "综艺": "tvshows",
    "纪录片": "mixed",
    "儿童片": "tvshows",
    "其他剧集": "tvshows",
}

_CN_REGIONS = {
    "CN", "HK", "TW", "MO", "CHINA", "HONG KONG", "TAIWAN",
    "HONG KONG SAR CHINA", "MACAU SAR CHINA", "MACAO SAR CHINA",
    "中国", "中国大陆", "中国香港", "中国台湾", "香港", "台湾", "澳门", "大陆", "内地",
}
_JP_REGIONS = {"JP", "JAPAN", "日本"}
_KR_REGIONS = {"KR", "SOUTH KOREA", "KOREA", "韩国"}

_RE_HANGUL = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
_RE_KANA = re.compile(r"[\u3040-\u30ff]")
_RE_CJK = re.compile(r"[\u4e00-\u9fff]")
_RE_LATIN = re.compile(r"[A-Za-z]")
_RE_EROTIC_WORD = re.compile(r"erotic|softcore|porn|hentai|adult|nsfw|情色|色情|伦理|成人|三级|里番|露点|午夜", re.I)
# 演唱会强信号（2026-12-17 修复）：TMDB 没有「演唱会」类型，只有「音乐」类型，
# 而音乐类型指音乐题材电影（歌舞片/音乐人传记/乐队故事），不能等同演唱会实录。
# 只认：标题/原名含演唱会等字样、源库名含演唱会、体裁明确写 concert/演唱会，
# 或体裁只有纯「音乐」（可带电视电影）——真演唱会在 TMDB 通常就这一个类型。
# 「音乐+剧情/喜剧/爱情」等组合一律回电影大类。标题里的 Live/现场单独出现
# 误判面太大（如 Live Free or Die Hard），不作信号，拿不准靠手动锁定分类。
_RE_CONCERT_TITLE = re.compile(r"演唱会|音乐会|巡回|巡演|live\s+concert|in\s+concert|concert\s+tour", re.I)
_RE_CONCERT_LIBRARY = re.compile(r"演唱会|音乐会|concert", re.I)
_MUSIC_GENRES = {"music", "音乐"}
_CONCERT_NEUTRAL_GENRES = {"电视电影", "tv movie", "television movie"}
# 真成人分级才归午夜：NC-17 / X / R18 / R21 / SAM18 / CAT III / 三级，
# 以及无国家前缀的裸 18/18+（存量午夜库口径）。
# 国家前缀+裸18（如加拿大电视剧分级 CA-18+）是普通分级，不触发午夜
# （2026-12-16《赘婿》2021 真人版被 CA-18+ 误判午夜后收紧）。
_RE_EROTIC_RATING = re.compile(
    r"^(?:(?:[A-Z]{2}[-\s]?)?(?:nc-?17|x{1,3}|r-?18\+?|r21|sam18|cat\s*iii|iii)|18\+?|三级)$",
    re.I,
)


def _infer_region(
    origin_country: Iterable[str] = (),
    original_title: str = "",
    official_rating: str = "",
) -> str:
    """推断作品语区：cn / jp / kr / western / unknown（完全不看 Emby 库名）。"""
    c_set = {str(c or "").strip().upper() for c in (origin_country or []) if c}
    if c_set:
        # 与 work_region_code 同口径（含合拍优先序），避免一级分类与地区子片单矛盾
        code = _origin_region_code(c_set)
        if code in ("cn", "hktw", "jp", "kr") and c_set & {"US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA", "GB", "UK", "UNITED KINGDOM"}:
            _ot = (original_title or "").strip()
            if _ot and _RE_LATIN.search(_ot) and not (_RE_CJK.search(_ot) or _RE_HANGUL.search(_ot) or _RE_KANA.search(_ot)):
                return "western"
        if code in ("cn", "hktw"):
            return "cn"
        if code in ("jp", "kr", "western", "sea"):
            return code
        return "unknown"

    # 分级前缀辅助（如 KR-15, JP-G, HK-IIB）
    rat = (official_rating or "").strip().upper()
    if rat.startswith(("KR-", "KR ")):
        return "kr"
    if rat.startswith(("JP-", "JP ")):
        return "jp"
    if rat.startswith(("CN-", "HK-", "TW-")):
        return "cn"

    # 原名文字特征（极高准确率）
    orig = (original_title or "").strip()
    if orig:
        if _RE_HANGUL.search(orig):
            return "kr"
        if _RE_KANA.search(orig):
            return "jp"
        cjk_n = len(_RE_CJK.findall(orig))
        lat_n = len(_RE_LATIN.findall(orig))
        if cjk_n >= 2 and cjk_n >= lat_n:
            return "cn"
        if lat_n >= 3:
            return "western"
    return "unknown"


def classify_work(
    media_type: str,
    title: str = "",
    library_name: str = "",
    genres: Iterable[str] = (),
    origin_country: Iterable[str] = (),
    original_title: str = "",
    official_rating: str = "",
    tags: Iterable[str] = (),
    is_erotic: bool = False,
) -> Tuple[str, str]:
    """完全基于作品自身元数据的通用自动分类，返回 (primary_category, 'auto')。

    library_name 含午夜/情色/伦理/成人等信号时作为午夜剧场依据。
    """
    mt = "movie" if str(media_type or "").lower() in ("movie", "电影") else "tv"
    g_list = [str(g or "").strip() for g in (genres or []) if g]
    g_low = {g.lower() for g in g_list}

    def _has_genre(*keys: str) -> bool:
        return any(any(k in g for k in keys) for g in g_low)

    # v2.5.93 与 assess_midnight 对齐：成人分级单独命中（如裸 III）、情色体裁
    # 单独命中、通用成人库名都只是弱信号（待审核），绝不直接判午夜；
    # 《灵笼》曾因 official_rating=III 被判午夜并写成持久强信号混入午夜。
    # 强/中信号才判午夜：策展标记(is_erotic)/策展午夜库/露点标签/
    # 里番等明确体裁/情色体裁+成人分级双命中。
    _rating_adult = bool(_RE_EROTIC_RATING.match((official_rating or "").strip()))
    _genre_erotic = any(_RE_EROTIC_WORD.search(g) for g in g_list)
    if (
        is_erotic
        or (library_name and re.search(r"午夜剧场|午夜.*(?:精选|专区|库)|midnight\s*(?:theatre|theater|collection)", library_name, re.I))
        or any(re.search(r"露点|裸露|nudity|nude", str(t or ""), re.I) for t in (tags or []))
        or any(re.search(r"里番|hentai|色情|porn|softcore", g, re.I) for g in g_list)
        or (_genre_erotic and _rating_adult)
    ):
        return "午夜剧场", "auto"

    region = _infer_region(origin_country, original_title, official_rating)

    if _has_genre("documentary", "纪录"):
        return "纪录片", "auto"

    def _is_concert() -> bool:
        if library_name and _RE_CONCERT_LIBRARY.search(library_name):
            return True
        if _RE_CONCERT_TITLE.search(title or "") or _RE_CONCERT_TITLE.search(original_title or ""):
            return True
        if _has_genre("concert", "演唱会"):
            return True
        # 纯音乐体裁（可带电视电影）才是演唱会实录；音乐+剧情等是音乐题材电影
        return bool(g_low) and g_low <= (_MUSIC_GENRES | _CONCERT_NEUTRAL_GENRES) and bool(g_low & _MUSIC_GENRES)

    if mt == "movie":
        # 动画优先于演唱会：「动画+音乐」归动画电影，不被演唱会截走
        if _has_genre("animation", "动画", "动漫"):
            return "动画电影", "auto"
        if _is_concert():
            return "演唱会", "auto"
        if region == "cn":
            return "华语电影", "auto"
        if region in ("jp", "kr"):
            return "日韩电影", "auto"
        if region == "western":
            return "欧美电影", "auto"
        return "其他电影", "auto"

    # 剧集（tv）
    if _has_genre("reality", "talk", "variety", "综艺", "真人秀", "脱口秀"):
        return "综艺", "auto"
    if _has_genre("kids", "儿童"):
        return "儿童片", "auto"
    if _has_genre("animation", "动画", "动漫"):
        if region == "cn":
            return "国漫", "auto"
        if region == "jp":
            return "日漫", "auto"
        return "欧美动漫", "auto"
    if region == "cn":
        return "国产剧", "auto"
    if region in ("jp", "kr"):
        return "日韩剧", "auto"
    if region == "western":
        return "欧美剧", "auto"
    return "其他剧集", "auto"


def stale_transition(
    availability: str,
    missing_streak: int,
    last_seen_at: datetime | None,
    now: datetime,
    seen: bool,
    complete_scan: bool,
) -> Tuple[str, int]:
    """返回 (availability, missing_streak)。核心铁律：只增不减，永不删除。"""
    if seen:
        return "current", 0
    if not complete_scan:
        return availability, missing_streak
    streak = missing_streak + 1
    if last_seen_at is not None and last_seen_at.tzinfo is None:
        from datetime import timezone as _tz
        last_seen_at = last_seen_at.replace(tzinfo=_tz.utc)
    if last_seen_at is not None and now - last_seen_at > timedelta(days=30):
        return "long_missing", streak
    if streak >= 2 or (last_seen_at is not None and now - last_seen_at > timedelta(days=7)):
        return "suspected_missing", streak
    return "missing_once", streak


def resolution_label(width: int | None, height: int | None) -> str:
    h = height or 0
    w = width or 0
    if h >= 2000 or w >= 3600:
        return "2160p"
    if h >= 1000 or w >= 1800:
        return "1080p"
    if h >= 700 or w >= 1200:
        return "720p"
    if h > 0:
        return f"{h}p"
    return "未知"


def dynamic_range_label(video_range: str | None) -> str:
    v = (video_range or "").lower()
    if "dolby" in v or "dovi" in v or "dv" == v:
        return "Dolby Vision"
    if "hdr10+" in v or "hdr10plus" in v:
        return "HDR10+"
    if "hdr" in v:
        return "HDR"
    if "hlg" in v:
        return "HLG"
    return "SDR"


def infer_source_type(path_or_name: str) -> str:
    s = (path_or_name or "").lower()
    if "remux" in s:
        return "REMUX"
    if "bdmv" in s or ".iso" in s or "bluray" in s or "blu-ray" in s:
        return "BluRay"
    if "web-dl" in s or "webdl" in s:
        return "WEB-DL"
    if "webrip" in s:
        return "WEBRip"
    if "hdtv" in s:
        return "HDTV"
    return ""


def format_quality_summary(width: int, height: int, source_type: str, dyn: str) -> str:
    parts = []
    res = resolution_label(width, height)
    if res != "未知":
        parts.append(res)
    if source_type:
        parts.append(source_type)
    if dyn and dyn != "SDR":
        parts.append("DV" if dyn == "Dolby Vision" else dyn)
    return " ".join(parts)


# 地区子分类统一顺序（老板 2026-12-18 定：大陆/港台/欧美/韩国/日本/东南亚/其他）
REGION_ORDER: Tuple[str, ...] = ("大陆", "港台", "欧美", "韩国", "日本", "东南亚", "其他")
REGION_CODE_ORDER: Tuple[str, ...] = ("cn", "hktw", "western", "kr", "jp", "sea", "other")
# 午夜剧场地区顺序（哥哥 2026-12-19 修正：东南亚放在欧美后面，只改午夜，其他大类保持统一序）
MIDNIGHT_SUBCATEGORIES: Tuple[str, ...] = ("大陆", "港台", "韩国", "日本", "欧美", "东南亚", "其他")

# 8 大标准一级形态分类（v2.0.0：Web 侧边栏与播放器首页 1:1 严格对齐，永不膨胀）
PRIMARY_TOP_GROUPS: Tuple[str, ...] = (
    "电影",
    "电视剧",
    "动漫",
    "综艺",
    "纪录片",
    "演唱会",
    "儿童片",
    "午夜剧场",
)

TOP_GROUP_TO_CATEGORIES = {
    "电影": ("华语电影", "欧美电影", "日韩电影", "动画电影", "其他电影"),
    "电视剧": ("欧美剧", "日韩剧", "国产剧", "其他剧集"),
    "动漫": ("国漫", "日漫", "欧美动漫"),
    "综艺": ("综艺",),
    "纪录片": ("纪录片",),
    "演唱会": ("演唱会",),
    "儿童片": ("儿童片",),
    "午夜剧场": ("午夜剧场",),
}

CATEGORY_TO_TOP_GROUP = {
    cat: grp for grp, cats in TOP_GROUP_TO_CATEGORIES.items() for cat in cats
}


def category_top_group(primary_category: str, media_type: str = "movie") -> str:
    c = str(primary_category or "").strip()
    if c in CATEGORY_TO_TOP_GROUP:
        return CATEGORY_TO_TOP_GROUP[c]
    return "电影" if media_type == "movie" else "电视剧"


_MAINLAND_CN = {"CN", "CHINA", "中国", "中国大陆", "大陆", "内地"}
_HKTW_REGIONS = {"HK", "TW", "MO", "HONG KONG", "TAIWAN", "MACAU", "MACAO",
    "HONG KONG SAR CHINA", "MACAU SAR CHINA", "MACAO SAR CHINA", "TAIWAN, PROVINCE OF CHINA",
    "香港", "中国香港", "台湾", "中国台湾", "澳门", "中国澳门"}
_WESTERN_REGIONS = {
    "US", "USA", "GB", "UK", "CA", "AU", "NZ", "FR", "DE", "IT", "ES", "SE", "NO", "DK",
    "NL", "BE", "CH", "AT", "IE", "PL", "RU", "BR", "MX", "AR", "CZ", "HU", "FI", "PT",
    "GR", "IS", "ZA", "UNITED STATES", "UNITED KINGDOM", "FRANCE", "GERMANY", "CANADA",
    "UNITED STATES OF AMERICA", "AUSTRALIA", "NEW ZEALAND", "ITALY", "SPAIN",
    "SWEDEN", "NORWAY", "DENMARK", "NETHERLANDS", "BELGIUM", "SWITZERLAND",
    "AUSTRIA", "IRELAND", "POLAND", "RUSSIA", "BRAZIL", "MEXICO", "ARGENTINA",
    "CZECH REPUBLIC", "CZECHIA", "HUNGARY", "FINLAND", "PORTUGAL", "GREECE",
    "ICELAND", "SOUTH AFRICA", "MONACO", "LUXEMBOURG", "CROATIA", "SERBIA",
    "ROMANIA", "BULGARIA", "UKRAINE", "ESTONIA", "LATVIA", "LITHUANIA",
    "CL", "CO", "PE", "UY", "CHILE", "COLOMBIA", "PERU", "URUGUAY",
    "SOVIET UNION", "CZECHOSLOVAKIA", "YUGOSLAVIA", "AE", "UNITED ARAB EMIRATES",
    "波兰", "美国", "英国", "法国", "德国", "意大利", "西班牙", "加拿大", "澳大利亚",
    "新西兰", "荷兰", "比利时", "瑞士", "奥地利", "爱尔兰", "俄罗斯", "巴西", "墨西哥",
    "阿根廷", "捷克", "匈牙利", "芬兰", "葡萄牙", "希腊", "冰岛", "南非", "瑞典",
    "挪威", "丹麦", "乌克兰", "克罗地亚", "塞尔维亚", "罗马尼亚", "保加利亚",
}
_SEA_REGIONS = {
    "PH", "TH", "VN", "ID", "MY", "SG", "MM", "KH", "LA", "BN", "TL",
    "PHILIPPINES", "THAILAND", "VIETNAM", "INDONESIA", "MALAYSIA", "SINGAPORE",
    "MYANMAR", "CAMBODIA", "LAOS", "BRUNEI", "TIMOR-LESTE",
    "菲律宾", "泰国", "越南", "印度尼西亚", "印尼", "马来西亚", "新加坡",
    "缅甸", "柬埔寨", "老挝", "文莱", "东帝汶",
}


REGION_CODE_LABELS = {
    "cn": "大陆", "hktw": "港台", "western": "欧美", "kr": "韩国",
    "jp": "日本", "sea": "东南亚", "other": "其他",
}

# 地区自动修复保护：已人工核实、且与 TMDB/Emby origin_country 明显冲突的作品。
# 只覆盖归类结果，不改原始 origin_country；每条必须留证据，禁止凭片名猜测扩充。
REGION_OVERRIDE_REGISTRY = {
    ("tmdb", "33194"): {
        "code": "cn",
        "title": "天浴",
        "evidence": "TMDB origin 仅 United States of America；中文维基产地为中国大陆，"
                    "Variety 记载资金来自台湾/香港/中国大陆、在川藏交界实地拍摄、"
                    "美国后期并以美国有限合伙名义发行，库内简介亦为文革知青题材且大陆禁映。",
        "recorded_at": "2026-12-15",
    },
    ("imdb", "tt0115005"): {
        "code": "cn",
        "title": "天浴",
        "evidence": "同 TMDB 33194：大陆题材/实地拍摄与华语合拍证据优先于 TMDB 单一美国 origin。",
        "recorded_at": "2026-12-15",
    },
}

# 简介里明确写出品/制作地区的强证据。只认制作表述，不认剧情发生地、演员国籍或片名语言。
_EXPLICIT_REGION_PATTERNS = (
    ("cn", re.compile(r"(?:中国大陆|大陆)(?:出品|制作|制片)|国产(?:电影|电视剧|片)")),
    ("hktw", re.compile(r"香港电影工作者总会|(?:香港|台湾)(?:出品|制作|制片)|(?:港产|台产)(?:电影|电视剧|片)")),
    ("jp", re.compile(r"日本(?:出品|制作|制片)|日产(?:电影|电视剧|片)")),
    ("kr", re.compile(r"韩国(?:出品|制作|制片)|韩产(?:电影|电视剧|片)")),
    ("sea", re.compile(r"(?:菲律宾|泰国|越南|印度尼西亚|印尼|马来西亚|新加坡)(?:出品|制作|制片)")),
    ("western", re.compile(r"(?:美国|英国|法国|德国|意大利|西班牙|加拿大|澳大利亚)(?:出品|制作|制片)")),
)
_MAINLAND_BANNED_RE = re.compile(r"中国大陆禁映|大陆禁映|内地禁映")
_MAINLAND_THEME_RE = re.compile(r"(?:文革|文化大革命).{0,40}(?:知青|上山下乡)|(?:知青).{0,40}(?:上山下乡)")


def _origin_region_code(c_set, midnight: bool = False) -> str:
    if not c_set:
        return "other"
    if c_set & _HKTW_REGIONS:
        return "hktw"
    if c_set & _MAINLAND_CN:
        return "cn"
    # 午夜既有口径韩国优先于日本（老板排序韩国在前），其他大类日本优先于韩国。
    if midnight and c_set & _KR_REGIONS:
        return "kr"
    if c_set & _JP_REGIONS:
        return "jp"
    if c_set & _KR_REGIONS:
        return "kr"
    if c_set & _SEA_REGIONS:
        return "sea"
    if c_set & _WESTERN_REGIONS:
        return "western"
    return "other"


def region_decision(work, midnight: bool = False) -> dict:
    """地区归类决策与可追溯证据。

    顺序：已核实覆盖表 > 简介明确制作地区/大陆强题材/原名韩文日文强信号
    > origin_country 合拍优先序。中文原名、拉丁原名、演职姓名、片厂名、
    primary_category 都是弱信号，单独出现不纠正；无地区且无强证据归其他。
    强信号只纠正 western/sea/other 这类明显冲突，不推翻 cn/hktw/jp/kr
    已有亚洲合拍优先序，避免把合拍片误改。
    """
    # 手动锁定二级地区优先于一切自动判定（哥哥 2026-12-16 定：分类可手动改到一级/二级）
    manual_sub = str(getattr(work, "sub_category", "") or "").strip()
    if manual_sub and getattr(work, "category_locked", False) and str(getattr(work, "category_source", "") or "") == "manual":
        for code, label in REGION_CODE_LABELS.items():
            if manual_sub == label:
                return {"code": code, "origin_code": code, "source": "manual_locked",
                        "evidence": f"手动锁定二级地区：{manual_sub}", "conflict": False}
    countries = [str(c or "").strip().upper() for c in (getattr(work, "origin_country", None) or []) if c]
    c_set = set(countries)
    origin_code = _origin_region_code(c_set, midnight=midnight)
    for provider, attr in (("tmdb", "tmdb_id"), ("imdb", "imdb_id")):
        ext_id = str(getattr(work, attr, "") or "").strip()
        hit = REGION_OVERRIDE_REGISTRY.get((provider, ext_id))
        if hit:
            return {"code": hit["code"], "origin_code": origin_code,
                    "source": "verified_override", "evidence": hit["evidence"],
                    "conflict": hit["code"] != origin_code}

    overview = str(getattr(work, "overview", "") or "")
    original_title = str(getattr(work, "original_title", "") or "")
    weak_origin = origin_code in ("western", "sea", "other")
    if weak_origin:
        for code, pattern in _EXPLICIT_REGION_PATTERNS:
            m = pattern.search(overview)
            if m and code != origin_code:
                return {"code": code, "origin_code": origin_code,
                        "source": "explicit_overview_production",
                        "evidence": f"简介明确制作表述：{m.group(0)}",
                        "conflict": True}
        cjk_n = len(_RE_CJK.findall(original_title))
        if cjk_n >= 2 and (_MAINLAND_BANNED_RE.search(overview) or _MAINLAND_THEME_RE.search(overview)):
            return {"code": "cn", "origin_code": origin_code,
                    "source": "mainland_theme_strong_signal",
                    "evidence": "中文原名 + 简介文革知青/上山下乡或大陆禁映强题材信号",
                    "conflict": True}
        if _RE_HANGUL.search(original_title):
            return {"code": "kr", "origin_code": origin_code,
                    "source": "original_title_script",
                    "evidence": "原名含韩文且 origin 无亚洲合拍地区",
                    "conflict": True}
        if _RE_KANA.search(original_title):
            return {"code": "jp", "origin_code": origin_code,
                    "source": "original_title_script",
                    "evidence": "原名含日文假名且 origin 无亚洲合拍地区",
                    "conflict": True}
    if origin_code in ("cn", "hktw", "jp", "kr") and c_set & {"US", "USA", "UNITED STATES", "UNITED STATES OF AMERICA", "GB", "UK", "UNITED KINGDOM"}:
        if original_title and _RE_LATIN.search(original_title) and not (
                _RE_CJK.search(original_title) or _RE_HANGUL.search(original_title) or _RE_KANA.search(original_title)):
            return {"code": "western", "origin_code": origin_code,
                    "source": "coproduction_western_original",
                    "evidence": "亚洲与美英合拍且原名无中日韩文字，按欧美片归类",
                    "conflict": True}
    return {"code": origin_code, "origin_code": origin_code,
            "source": "origin_country" if c_set else "no_region_other",
            "evidence": "origin_country=" + (",".join(countries) if countries else "空"),
            "conflict": False}


_region_code_cache: dict = {}


def work_region_code(work, midnight: bool = False) -> str:
    """将作品归一化为库内切片地区码：cn(大陆) / hktw(港台) / jp(日本) / kr(韩国) /
    sea(东南亚) / western(欧美) / other(其他)。

    老板 2026-12-15 定：无出品地区且无强证据直接归其他，不按中文原名/分类猜地区；
    出品地与强证据明显冲突时自动修复保护（见 region_decision），原始数据不改。
    合拍优先序 港台 > 大陆 > 日本 > 韩国 > 东南亚 > 欧美（与午夜口径一致）。
    v2.3.84 性能优化：按身份字段记忆化，模板/仪表盘逐部重复判定只算一次；
    字段变化即新键，不会串旧结果。缓存上限防无限增长。
    """
    key = (
        str(getattr(work, "sub_category", "") or ""),
        bool(getattr(work, "category_locked", False)),
        str(getattr(work, "category_source", "") or ""),
        str(getattr(work, "tmdb_id", "") or ""),
        str(getattr(work, "imdb_id", "") or ""),
        tuple(str(c or "") for c in (getattr(work, "origin_country", None) or [])),
        str(getattr(work, "original_title", "") or ""),
        str(getattr(work, "overview", "") or ""),  # 精确键：hash() 碰撞会串地区结果
        bool(midnight),
    )
    hit = _region_code_cache.get(key)
    if hit is not None:
        return hit
    code = region_decision(work, midnight=midnight)["code"]
    if len(_region_code_cache) > 20000:
        _region_code_cache.clear()
    _region_code_cache[key] = code
    return code


def work_matches_decade(year, decade: str) -> bool:
    if not decade:
        return True
    if not year:
        return False
    y = int(year)
    if decade == "2020s":
        return y >= 2020
    if decade == "2010s":
        return 2010 <= y <= 2019
    if decade == "2000s":
        return 2000 <= y <= 2009
    if decade in ("1990s", "90s"):
        return 1990 <= y <= 1999
    if decade == "classic":
        return y < 1990
    return True


def midnight_quality_tier(work, curated_high_wids: set | None = None) -> str:
    """午夜剧场两档质感分级：'art'(艺术情色/佳作) vs 'adult'(感官三级)。
    防 1 票 10 分误判：仅手动锁定、情色高分片单、个人打分>=8、或(评分>=6.8 且投票数>=100)归入艺术情色。
    """
    meta = getattr(work, "meta_json", None)
    meta = meta if isinstance(meta, dict) else {}
    manual = str(meta.get("midnight_tier") or "").strip().lower()
    if manual in ("art", "adult"):
        return manual
    if curated_high_wids and getattr(work, "work_id", None) in curated_high_wids:
        return "art"
    pr = getattr(work, "personal_rating", None)
    if pr is not None and int(pr) >= 8:
        return "art"
    rating = float(getattr(work, "rating", 0) or 0)
    votes = int(meta.get("tmdb_vote_count") or meta.get("vote_count") or 0)
    if rating >= 6.8 and votes >= 100:
        return "art"
    return "adult"


def midnight_subcategory(
    origin_country: Iterable[str] = (),
    original_title: str = "",
    official_rating: str = "",
    work=None,
) -> str:
    """午夜剧场作品按地区归入子分类：大陆/港台/东南亚/韩国/日本/欧美/其他。

    与 work_region_code 同口径并共用地区自动修复保护：传 work 时按完整
    证据决策（覆盖表/简介强证据/原名强信号）；不传时只按 origin_country。
    无出品地区且无强证据直接归其他，不按中文原名猜大陆。
    """
    if work is not None:
        return REGION_CODE_LABELS[region_decision(work, midnight=True)["code"]]
    c_set = {str(c or "").strip().upper() for c in (origin_country or []) if c}
    return REGION_CODE_LABELS[_origin_region_code(c_set, midnight=True)]

# ---------------------------------------------------------------- v2.5.77 两轴分类
# 内容分类 classification_state: normal | midnight
# 审核状态 review_status: confirmed | pending（低置信不进常规、全库可见）
# REVIEW 不是 primary_category，避免污染展示分类/计数/虚拟服目录。
CLASSIFIER_VERSION = "2577"
_RE_NUDE_TAG = re.compile(r"露点|裸露|nudity|nude|explicit\s*nudity", re.I)
_RE_CURATED_MIDNIGHT_LIBRARY = re.compile(r"午夜剧场|午夜.*(?:精选|专区|库)|midnight\s*(?:theatre|theater|collection)", re.I)
_RE_GENERIC_ADULT_LIBRARY = re.compile(r"情色|伦理|成人|porn|adult|erotic|nsfw|三级", re.I)
_RE_EXPLICIT_GENRE = re.compile(r"里番|hentai|色情|porn|softcore", re.I)

def assess_midnight(*, genres=(), tags=(), official_rating="", library_name="",
                    source_name="", is_erotic=False, curated_midnight=False,
                    source_midnight=False) -> dict:
    """信号分级评估（v2.5.77 独立审查六步之二）。

    强：策展午夜库 / 露点标签 / nude_curated 等人工策展标记；
    中：成人分级 + 情色体裁双命中、里番/色情等明确体裁；
    弱：单体裁、单分级、通用成人库名、服名含 Porn/成人（服名绝不一刀切）；
    无信号：normal/confirmed。弱信号只 pending，不自动午夜、不进常规。
    """
    g_list = [str(g or "").strip() for g in (genres or []) if str(g or "").strip()]
    t_list = [str(t or "").strip() for t in (tags or []) if str(t or "").strip()]
    signals = []
    genre_erotic = any(_RE_EROTIC_WORD.search(g) for g in g_list)
    genre_explicit = any(_RE_EXPLICIT_GENRE.search(g) for g in g_list)
    tag_erotic = any(_RE_EROTIC_WORD.search(t) for t in t_list)
    tag_nude = any(_RE_NUDE_TAG.search(t) for t in t_list) or any(_RE_NUDE_TAG.search(g) for g in g_list)
    rating_adult = bool(_RE_EROTIC_RATING.match((official_rating or "").strip()))
    lib = str(library_name or "").strip()
    src = str(source_name or "").strip()
    if curated_midnight or source_midnight or is_erotic:
        signals.append({"kind": "curated_midnight", "level": "strong"})
    if lib and _RE_CURATED_MIDNIGHT_LIBRARY.search(lib):
        signals.append({"kind": "curated_library", "level": "strong", "value": lib[:80]})
    if tag_nude:
        signals.append({"kind": "nude_tag", "level": "strong"})
    if genre_explicit:
        signals.append({"kind": "explicit_genre", "level": "medium"})
    if genre_erotic and rating_adult:
        signals.append({"kind": "genre+rating", "level": "medium"})
    # 弱信号（仅在无强/中时决定 pending；仍记录证据）
    if genre_erotic and not genre_explicit:
        signals.append({"kind": "erotic_genre", "level": "weak"})
    if tag_erotic and not tag_nude:
        signals.append({"kind": "erotic_tag", "level": "weak"})
    if rating_adult and not genre_erotic:
        signals.append({"kind": "adult_rating", "level": "weak", "value": str(official_rating)[:32]})
    if lib and not _RE_CURATED_MIDNIGHT_LIBRARY.search(lib) and _RE_GENERIC_ADULT_LIBRARY.search(lib):
        signals.append({"kind": "generic_adult_library", "level": "weak", "value": lib[:80]})
    if src and _RE_GENERIC_ADULT_LIBRARY.search(src):
        signals.append({"kind": "adult_source_name", "level": "weak", "value": src[:80]})
    levels = {s["level"] for s in signals}
    if "strong" in levels:
        state, review, conf = "midnight", "confirmed", 0.95
    elif "medium" in levels:
        state, review, conf = "midnight", "confirmed", 0.8
    elif "weak" in levels:
        state, review, conf = "normal", "pending", 0.45
    else:
        state, review, conf = "normal", "confirmed", 0.9
    return {"classification_state": state, "review_status": review,
            "confidence": conf, "signals": signals,
            "classifier_version": CLASSIFIER_VERSION}

def category_lock_kind(work) -> str:
    """v2.5.83 自动/手动锁区分，手动最高：
    manual_single=单部手动锁（绝对优先）/ manual_bulk=批量手动锁 /
    auto=自动锁（系统锁定，强信号与手动可纠正）/ none=未锁。"""
    meta = getattr(work, "meta_json", None) or {}
    trust = str(meta.get("lock_trust") or "") if isinstance(meta, dict) else ""
    locked = bool(getattr(work, "category_locked", False))
    src = str(getattr(work, "category_source", "") or "")
    if trust == "single_manual" or (locked and src == "manual" and isinstance(meta, dict) and meta.get("manual_category_override")):
        return "manual_single"
    if locked and src == "manual":
        return "manual_bulk"
    if locked:
        return "auto"
    return "none"


def category_lock_label(work) -> str:
    return {"manual_single": "手动锁·最高优先", "manual_bulk": "批量手动锁",
            "auto": "自动锁", "none": ""}.get(category_lock_kind(work), "")


def apply_assessment(work, assessment: dict, *, manual_single: bool = False,
                     bulk_lock: bool = False) -> bool:
    """把评估落到 Work 两轴字段。单部人工锁定绝对优先（只记建议）；
    批量未核实锁定遇强/中午夜信号可纠正。返回是否改了分类状态。
    v2.5.83：手动最高在中央判定，调用方误传 bulk_lock=True 也不得
    覆盖单部手动锁（此前 reclassify 按 category_locked 传 bulk_lock，
    单部手动锁会被强信号纠正串台）。"""
    ev = dict(assessment or {})
    meta = dict(getattr(work, "meta_json", None) or {})
    if category_lock_kind(work) == "manual_single":
        manual_single = True
        bulk_lock = False
    elif category_lock_kind(work) == "auto":
        bulk_lock = True  # 自动锁可被强/中信号纠正，不冒充手动
    if manual_single:
        meta["classification_suggestion"] = ev
        work.meta_json = meta
        return False
    old_state = getattr(work, "classification_state", "") or ""
    old_review = getattr(work, "review_status", "") or ""
    state = ev.get("classification_state") or "normal"
    review = ev.get("review_status") or "confirmed"
    # 已确认午夜的存量不因一次弱/无信号评估被自动翻回常规（防翻转洪水）；
    # 只有人工单部改分类或强普通证据流程才移出。此处无信号时保留现状态。
    _midnight_provenance = bool(
        meta.get("source_midnight") or meta.get("nude_curated")
        or meta.get("midnight_intake") or meta.get("curated_list")
        or meta.get("midnight精选"))
    if state == "normal" and not ev.get("signals") and (
            old_state == "midnight"
            or getattr(work, "primary_category", "") == "午夜剧场"):
        # v2.6.3 防误放回流：有策展/来源证据或已锁定的存量午夜，
        # 无信号评估不翻出（防翻转洪水）；无任何午夜来源证据、未锁定
        # 的误放（如《好女孩》2013、拆分继承午夜的同名异片）放行移回
        # 常规，primary 按作品自身元数据重算，不再被旧 primary 强留。
        if _midnight_provenance or getattr(work, "category_locked", False) \
                or getattr(work, "category_source", "") == "manual":
            state, review = "midnight", old_review or "confirmed"
        elif getattr(work, "primary_category", "") == "午夜剧场":
            work.primary_category, _src = classify_work(
                getattr(work, "media_type", "movie") or "movie",
                title=getattr(work, "canonical_title", "") or "",
                genres=getattr(work, "genres", None) or [],
                origin_country=getattr(work, "origin_country", None) or [],
                original_title=getattr(work, "original_title", "") or "",
                official_rating=str(meta.get("official_rating") or ""))
            work.category_source = "auto"
    work.classification_state = state
    work.review_status = review
    work.classification_evidence = ev
    if state == "midnight":
        work.primary_category = "午夜剧场"
        if getattr(work, "category_source", "") != "manual" or bulk_lock:
            work.category_source = "auto"
    return old_state != state or old_review != review

def is_av_visible(work) -> bool:
    """AV 独立空间作品：与常规/午夜严格互斥，绝不混入常规或午夜视图。"""
    return (getattr(work, "classification_state", "") == "av"
            or getattr(work, "primary_category", "") == "AV")


def is_midnight_visible(work) -> bool:
    # 两轴为准，primary_category 兼容存量/手工构造对象；AV 作品永不进入午夜
    if is_av_visible(work):
        return False
    return (getattr(work, "classification_state", "") == "midnight"
            or getattr(work, "primary_category", "") == "午夜剧场")


def is_regular_visible(work) -> bool:
    """常规模式可见：非午夜、非 AV 且已确认；pending 低置信不进常规。"""
    if is_av_visible(work):
        return False
    review = getattr(work, "review_status", "") or "confirmed"
    return not is_midnight_visible(work) and review != "pending"

def identity_fingerprint(media_type="", title="", year=None, tmdb_id="", imdb_id="") -> str:
    """墓碑身份指纹：官方 ID 优先，其次规范化标题+年份+类型。"""
    mt = "movie" if str(media_type or "").lower() in ("movie", "电影") else "tv"
    tmdb = str(tmdb_id or "").strip()
    imdb = str(imdb_id or "").strip().lower()
    if tmdb:
        return f"tmdb:{mt}:{tmdb}"
    if imdb:
        return f"imdb:{mt}:{imdb}"
    norm = re.sub(r"[\s\-_:：·・'\"“”‘’()（）\[\]【】]+", "", str(title or "").strip().lower())
    if norm:
        return f"title:{mt}:{norm}:{int(year) if year else 0}"
    return ""

def identity_fingerprints(media_type="", title="", year=None, tmdb_id="", imdb_id="") -> list:
    """全部可比指纹（TMDB/IMDb/标题年份），墓碑与导入两侧都生成后求交集。"""
    out = []
    mt = "movie" if str(media_type or "").lower() in ("movie", "电影") else "tv"
    if str(tmdb_id or "").strip():
        out.append(f"tmdb:{mt}:{str(tmdb_id).strip()}")
    if str(imdb_id or "").strip():
        out.append(f"imdb:{mt}:{str(imdb_id).strip().lower()}")
    norm = re.sub(r"[\s\-_:：·・'\"“”‘’()（）\[\]【】]+", "", str(title or "").strip().lower())
    if norm:
        if year:
            out.append(f"title:{mt}:{norm}:{int(year)}")
        else:
            out.append(f"title:{mt}:{norm}:0")
    return out
