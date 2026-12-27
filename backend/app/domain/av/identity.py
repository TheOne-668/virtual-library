"""M3 / V3.5 AV 四轨身份解析器与跨服统一标识引擎（纯领域逻辑，零 FastAPI / DB / Adapter 依赖）。

四轨严格分治，彻底避免番号、里番、欧美场景、无番号探花/私拍混为一谈：
1. strict_code         : 商业/日系素人/FC2/原生无码/国产厂牌番号（剥离 -C/-U/-UC/CD1 下沉版本层，work_id 一作一账）
2. episodic            : 里番 / Hentai / OVA / 3D 动漫 / 连载成人短剧（系列主档 + 集号，不碎成多卡）
3. western_scene       : 欧美商业厂牌场景（禁跑日系番号正则，兼容 4 位与 2 位年份，以 厂牌+日期+场景名 定锚）
4. uncoded_fingerprint : 网红博主 / 探花 / 无编号国产 / 主播录屏 / 私拍小视频
                         （115 gcid > 体积+时长(±2s)+去噪标题哈希 > source:item 兜底，
                          短视频按创作者/主播/目录聚合为 creator_group 合集卡）
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Sequence

from app.domain.types import CensorEdition, ZhSubType

# 欧美商业主流厂牌白名单（命中优先走轨 3，绝不跑日系正则）
_WESTERN_STUDIOS = (
    "blacked",
    "blackedraw",
    "vixen",
    "vixen media group",
    "tushy",
    "tushyraw",
    "slayed",
    "deeper",
    "brazzers",
    "naughtyamerica",
    "naughty america",
    "bangbros",
    "realitykings",
    "reality kings",
    "rkprime",
    "mofos",
    "teamskeet",
    "team skeet",
    "evilangel",
    "evil angel",
    "digitalplayground",
    "digital playground",
    "babes",
    "twistys",
    "metart",
    "hegre",
    "nubilefilms",
    "nubile films",
    "puretaboo",
    "pure taboo",
    "adulttime",
    "adult time",
    "adult prime",
    "adultprime",
    "julesjordan",
    "jules jordan",
    "hardx",
    "private",
    "morepov",
    "it's pov",
    "milfy",
    "teen mega world",
    "teenmegaworld",
    "filthy kings",
    "filthykings",
    "filthytaboo",
    "fuckstudies",
    "pornhub",
    "onlyfans",
    "fansly",
    "wankzvr",
    "sexlikeareal",
    "slr",
)
_WESTERN_STUDIO_RE = re.compile(
    r"(?:^|[^a-z0-9])(" + "|".join(re.escape(s) for s in sorted(_WESTERN_STUDIOS, key=len, reverse=True)) + r")(?=$|[^a-z0-9])",
    re.IGNORECASE,
)
# 欧美场景日期：兼容 2026.05.17 与 26.05.17 两种写法
_WESTERN_DATE_RE = re.compile(
    r"(?:^|[\s._\-\[\(])(?:(20\d{2}|19\d{2})|(\d{2}))[._\-](\d{2})[._\-](\d{2})(?:$|[\s._\-\]\)])"
)

# 严格番号正则（尾部用 (?=$|[^0-9]) 避免 _中文字幕 等下划线破坏 \b 边界）
_FC2_RE = re.compile(r"(?:^|[^A-Z0-9])FC2[\s_\-]*(?:PPV[\s_\-]*)?(\d{5,8})(?=$|[^0-9])", re.IGNORECASE)
_CARIB_HEYZO_RE = re.compile(
    r"(?:^|[^A-Z0-9])(CARIB|CARIBBEANCOM|1PON|1PONDO|HEYZO|PACO|PACOPACOMAMA|10MUSUME|TOKYO[\-_]?HOT)[\s_\-]*([A-Z0-9]{4,12}(?:[\-_]\d{2,4})?)(?=$|[^A-Z0-9])",
    re.IGNORECASE,
)
# 单字母+两位数字前缀（如 T28-612, T38-067）
_SINGLE_ALPHA_CODE_RE = re.compile(r"(?:^|[^A-Z0-9])([TNK]\d{2})[\s_\-]+(\d{2,5})(?=$|[^0-9])", re.IGNORECASE)
# 标准带连字符/下划线番号（含 3 位数字素人前缀如 259LUXU-1234）
_STD_CODE_RE = re.compile(
    r"(?:^|[^A-Z0-9])(\d{2,4}[A-Z]{2,6}|[A-Z]{2,6})[\s_\-]+(\d{2,6})(?=$|[^0-9])",
    re.IGNORECASE,
)
# 无连字符紧凑番号（如 SSIS001, CZ0006, 259LUXU1234，仅接受明确高置信格式）
_COMPACT_CODE_RE = re.compile(
    r"(?:^|[^A-Z0-9])(\d{3}[A-Z]{3,5}|[A-Z]{2,5})(\d{3,5})(?=$|[^A-Z0-9])",
    re.IGNORECASE,
)
# 日系经典原生无码日期型番号（如 052626_01, 010124-001）
_JP_DATE_CODE_RE = re.compile(r"(?:^|[^A-Z0-9])(\d{6})[_\-](\d{2,3})(?=$|[^0-9])")
# Tokyo-Hot 紧凑号（k1363 / n1234）
_TOKYO_HOT_CODE_RE = re.compile(r"(?:^|[^A-Z0-9])([KN]\d{4})(?=$|[^0-9])", re.IGNORECASE)

# 排除明显非番号的技术词前缀（防止 1080P、H264、MP4、CD1、2025 等误识别）
_NON_CODE_PREFIXES = frozenset(
    {
        "MP", "MKV", "AVI", "WMV", "MOV", "H", "X", "HEVC", "AVC", "AAC",
        "HDR", "SDR", "DV", "FPS", "KBPS", "MBPS", "CD", "PART", "DISC",
        "EP", "OVA", "OAD", "VOL", "NO", "CH", "SUB", "RAW", "HD", "FHD", "UHD",
        "WEB", "DL", "RIP", "BD", "DVD", "ISO", "ZIP", "RAR", "1080P", "2160P",
        "CLIP", "VIDEO", "FILE", "MOVIE", "IMG", "VID", "REC", "CAM", "TEST",
        "SAMPLE", "UNKNOWN", "RANDOM", "VIP", "AV", "BT", "STRM", "HTTP", "HTTPS",
        "XVID", "DIVX", "AC3", "DTS", "FLAC", "OPUS", "VP9", "AV1", "H264", "H265",
        "X264", "X265", "COM", "NET", "ORG", "TOP", "TV", "CC",
        "TMDBID", "IMDBID", "TVDBID", "TMDB", "IMDB", "TVDB",
    }
)

# 日系素人（MGS / Prestige / S-CUTE / ナンパTV 等）番号前缀（去 3 位数字前缀后的核心词干）
JP_AMATEUR_CORE_PREFIXES = frozenset(
    {
        "SIRO", "GANA", "LUXU", "MIUM", "MAAN", "ARA", "NTK", "OREC", "JAC",
        "DCV", "SCUTE", "GAREA", "STH", "MFC", "KNB", "EVA", "SIMM", "SUKE",
        "NAMA", "OTIM", "DDH", "NTR", "MY", "BGN", "CHU", "DOCP", "HODV",
        "LUXU", "MAAN", "MIUM", "NTK", "OREC", "SIRO", "SWEET",
    }
)
_JP_AMATEUR_STUDIO_HINTS = (
    "シロウトtv", "ナンパtv", "s级素人", "s級素人", "prestigepremium",
    "プレステージプレミアム", "ラグジュtv", "s-cute", "doc", "kanbi",
)

# 日系原生无码厂牌前缀与厂牌名特征
JP_NATIVE_PREFIXES = frozenset(
    {
        "CARIB", "CARIBBEANCOM", "1PON", "1PONDO", "HEYZO", "10MUSUME",
        "PACO", "PACOPACOMAMA", "TOKYOHOT", "TOKYO-HOT", "SKY", "SKYHD",
        "LAFBD", "C0930", "H4610", "H0930", "RED", "KIBI", "KIN8", "MESUBUTA",
        "MURAMURA", "GACHINCO", "MKD", "SMD", "S2M",
    }
)
_JP_NATIVE_STUDIO_HINTS = (
    "heyzo", "1pon", "一本道", "carib", "加勒比", "10musume", "天然むすめ",
    "tokyo-hot", "tokyohot", "pacopacomama", "sky high", "ラフォーレ",
    "laforet", "kin8tengoku", "金8天国", "muramura", "カムカム", "comecome",
    "heydouga", "カリビアン", "パコパコママ",
)
_JP_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_JP_AMATEUR_TEXT_RE = re.compile(
    r"(?:素人|初撮り|初撮影|シロウト|ナンパ|ラグジュ|街角素人|素人撮影|素人妻|素人娘)",
    re.IGNORECASE,
)
_CN_PRIVATE_HINT_RE = re.compile(
    r"(?:私拍|自拍|国产自拍|国产私拍|泄密|流出合集|反差婊|良家|偷拍|门事件|推特福利|福利合集)",
    re.IGNORECASE,
)
# 日系原生无码特殊短号（如 カムカムぴゅっ！ COM-2）
_COM_JP_CODE_RE = re.compile(r"(?:^|[^A-Z0-9.])COM[\-_](\d{1,4})(?=$|[^0-9])", re.IGNORECASE)

# 国产传媒厂牌番号前缀与厂牌名特征
_CN_STUDIO_PREFIXES = frozenset(
    {
        "MD", "MDX", "MSD", "MDS", "MCY", "MKY", "MDAG", "MDCM", "MHG", "MDWP",
        "PMC", "PM", "PME", "PMX", "PMS", "PMFC", "PMD", "PMV",
        "TM", "TMW", "TMG", "TMY", "TMBC", "TMQ",
        "XK", "XKG", "XKTC", "XKQP", "XKVP", "XKCY",
        "91CM", "91KCM", "91MS", "91YCM", "91BCM", "91TCM",
        "CUS", "FSOG", "GDCM", "JDSY", "JD", "JDXYX", "JDYP",
        "LY", "MMZ", "PH", "RAS", "SA", "SATM", "SZL", "TZ", "WMOG", "YTV",
        "QQOG", "CZ", "IDG", "ID", "EMG", "BLX", "XJX", "DYX", "DA", "QY", "MGL",
        "RS", "SX", "WM", "WTB", "XHX", "XSJ", "YK", "YX", "ZJZ",
        "NHAV", "MXJ", "MTVQ", "EDMOSAIC", "SWAG",
    }
)
_CN_STUDIO_HINTS = (
    "麻豆", "蜜桃", "天美", "星空", "精东", "果冻", "皇家华人", "三只狼",
    "长治传媒", "sa国际传媒", "爱豆传媒", "91制片", "兔子先生", "杏吧",
    "乌鸦传媒", "大象传媒", "香蕉视频", "性视界", "糖心传媒",
)

# 国产网红博主（付费墙/个人 IP）信号
_CN_INFLUENCER_RE = re.compile(
    r"(?:糖心|tangxin|玩偶姐姐|hongkongdoll|柚子猫|yuzukitty|nana_taipei|娜娜台北|麻酥酥|饼干姐姐|小欣奈|米娜学姐|冉冉学姐|桥本香菜|福利姬|推特网红|华语of)",
    re.IGNORECASE,
)
# 探花约拍信号（严禁再包含裸词「素人」，防止误杀日系素人与日系商业片！）
_TANHUA_RE = re.compile(
    r"(?:探花|李寻欢|小宝寻花|七天高端|91大神|大神约拍|约炮实录|外围实录|选妃|酒店约拍|高端外围)",
    re.IGNORECASE,
)
# 主播直播录屏信号
_STREAMER_KR_RE = re.compile(r"(?:韩国\s*bj|afreeca|pandatv|flextv|韩国主播|韩播)", re.IGNORECASE)
_STREAMER_WEST_RE = re.compile(r"(?:chaturbate|stripchat|myfreecams|cam4|欧美主播|bongacams)", re.IGNORECASE)
_STREAMER_CN_RE = re.compile(r"(?:直播录屏|黄播|大秀录屏|中文主播|国产主播|直播间大秀|女主播录屏)", re.IGNORECASE)
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")

# 成人短剧 / AI 短剧信号（优先于国产传媒，严禁误伤标准日系番号）
_SHORT_DRAMA_RE = re.compile(
    r"(?:成人短剧|AI\s*短剧|AI\s*漫剧|微短剧|竖屏短剧|连载短剧|情色短剧|色情短剧|国产短剧|短剧)",
    re.IGNORECASE,
)
_AI_GENERATED_RE = re.compile(
    r"(?:AI\s*短剧|AI\s*漫剧|AI\s*换脸|AI\s*生成|AI\s*成人|AIGC|deepfake)",
    re.IGNORECASE,
)

# 里番 / 动漫信号（OVA / OAD 必须带严格词边界，绝不误杀 Ellie Nova / Lana Sharapova！）
_EPISODIC_HINT_RE = re.compile(
    r"(?:里番|裏番|hentai|\bova\b|\boad\b|the\s+motion\s+anime|3d动漫|3d同人|成人动漫|animation)",
    re.IGNORECASE,
)
_ANIME_3D_RE = re.compile(r"(?:3d动漫|3d同人|3d\s*hentai|\bsfm\b|\bblender\b|\bmmd\b|国漫3d)", re.IGNORECASE)
_HENTAI_STUDIOS = (
    "poro", "porore", "survivemore", "world-pg", "worldpg", "アパタイト",
    "アンモライト", "ピンクパイナップル", "pink pineapple", "ルネピクチャーズ",
    "bunnywalker", "queen bee", "mary jane", "t-rex", "milky", "collaboration works",
    "nur", "chippai", "bootleg", "gold bear", "majin", "pashmina", "showten",
    "king bee", "white bear", "black bear", "suzuki mirano", "lune pictures",
    "mediabank", "selfish",
    # V3.5.63 补全主流日文片假名/汉字里番厂牌，防止 Mary Jane(アムモ/メリー・ジェーン) 等滑入有码
    "メリージェーン", "メリー・ジェーン", "アムモ", "バニーウォーカー", "ばにぃうぉ",
    "クイーンビー", "キングビー", "ミルキー", "ティ・レックス", "ティーレックス",
    "ルネ", "ブートレグ", "ゴールドベア", "ホワイトベア", "ブラックベア",
    "ショーテン", "パシュミナ", "魔人", "あんてきぬす", "コラボワークス",
    "ちっぱい", "せるふぃっしゅ", "すずきみら乃", "サバイブモア", "メディアバンク",
)
# 高置信度专属里番番号前缀（与日系真人 AV 厂牌前缀零冲突）
_HENTAI_CODE_PREFIXES = frozenset({
    "MJAD",    # Mary Jane Anime DVD
    "AMCP",    # SurviveMORE The Motion Anime
    "ACNDP",   # Anime DVD
    "ACPDPR",  # PoRO / Anime DVD
    "AICST",   # A1C / Anime
    "SGCP",    # Anime DVD
    "APCP",    # Apatite Anime
    "ACRN",    # Lune / Anime
    "QNBM",    # Queen Bee
    "KNBM",    # King Bee
    "TOCP",    # Anime DVD
    "JDXA",    # Anime DVD
})
_HENTAI_CODE_RE = re.compile(
    r"(?:^|[^A-Z0-9])(" + "|".join(sorted(_HENTAI_CODE_PREFIXES)) + r")[\-_]?(\d{2,5})(?:$|[^0-9])",
    re.IGNORECASE,
)

# 版本后缀与中字/无码信号
_CRACKED_TOKEN_RE = re.compile(r"(?:[\-_.\[\(\s](?:UC|U|UNCENSORED[\-_]?LEAK|CRACKED|无码破解|破解版?)(?:[\-_.\]\)\s]|$))", re.IGNORECASE)
_LEAKED_TOKEN_RE = re.compile(r"(?:无码流出|流出版|LEAKED)", re.IGNORECASE)
_NATIVE_UNCENSORED_RE = re.compile(r"(?:原生无码|步兵|无码(?!破解|流出)|CARIB|1PON|HEYZO|PACO|10MUSUME|TOKYO[\-_]?HOT)", re.IGNORECASE)
_VR_TOKEN_RE = re.compile(
    r"(?:^|[^A-Z0-9])(?:SIVR|KMVR|DSVR|VRKM|IPVR|SAVR|KSVR|WVR|VR[\-_]?\d{2,}|180°|360°|3DVR|SBS)(?:$|[^A-Z0-9])"
    r"|(?:[\-_.\[\(\s]VR(?:[\-_.\]\)\s]|$))",
    re.IGNORECASE,
)
_ZH_SUB_RE = re.compile(r"(?:[\-_.\[\(\s](?:UC|C|CH|CHS|CHT|ZH|CN)(?:[\-_.\]\)\s]|$)|中文字幕|中字|中文硬字幕)", re.IGNORECASE)
_AI_ZH_RE = re.compile(r"(?:AI中字|机翻中字|AI字幕|GPT字幕)", re.IGNORECASE)
_PART_RE = re.compile(r"(?:[\-_.\s](?:CD|PART|DISC)[\-_.\s]?(\d{1,2})(?:[\-_.\s\]]|$))", re.IGNORECASE)
_EP_NUM_RE = re.compile(r"(?:第\s*(\d{1,3})\s*[集话話回]|(?:EP|E|OVA|VOL)[\s._\-]*(\d{1,3})\b|\b(\d{1,2})\s*/\s*\d{1,2}\b)", re.IGNORECASE)

# 广告域名与噪音清洗
_DOMAIN_NOISE_RE = re.compile(r"(?:https?://)?(?:www\.)?[a-z0-9\-]+\.(?:com|net|org|cc|tv|me|xyz|top|vip|info|site|club|live|pro)\b", re.IGNORECASE)
_BRACKET_AD_RE = re.compile(r"[\[【\(（][^\]】\)）]{1,40}(?:\.com|\.cc|\.tv|福利|首发|论坛|社区|加群|vx|qq)[^\]】\)）]{0,20}[\]】\)）]", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[^\w\u4e00-\u9fff]+")

# 脏演员名黑名单（屏蔽刮削残留 HTML / UI 文案）
_DIRTY_PERSON_RE = re.compile(
    r"(?:画像を拡大|サンプル|もっと見る|<img|<div|<span|<a\b|^<i$|https?://|\.com\b|\.net\b|点击|下载|预览图|javbus|javdb|磁力)",
    re.IGNORECASE,
)

# 常见视频文件扩展名
_VIDEO_EXTS = frozenset({"mp4", "mkv", "avi", "wmv", "mov", "ts", "flv", "m4v", "strm", "iso", "webm", "rmvb", "mpg", "mpeg"})


@dataclass(frozen=True, slots=True)
class AvIdentityResult:
    identity_track: str  # strict_code | episodic | western_scene | uncoded_fingerprint
    canonical_code: str
    censor_edition: CensorEdition
    zh_sub_type: ZhSubType
    part_number: int | None
    is_episodic: bool
    episode_number: int | None
    studio_hint: str
    creator_group: str
    norm_title_hash: str
    is_cn_studio: bool = False
    is_fc2: bool = False
    is_vr: bool = False
    is_tanhua_streamer: bool = False
    confidence: float = 0.95
    # V3.5 细粒度身份标记（向后兼容默认值）
    is_jp_amateur: bool = False
    is_jp_native: bool = False
    is_cn_influencer: bool = False
    is_3d_anime: bool = False
    is_western: bool = False
    is_western_amateur: bool = False
    is_short_drama: bool = False
    is_ai_generated: bool = False
    streamer_region: str = ""  # "" | "cn" | "kr" | "west"
    raw_code_aliases: tuple[str, ...] = ()
    has_jp_kana: bool = False
    has_cn_private_hint: bool = False
    # V3.5.64 上游 AI/NFO 结构化显式标签契约：仅认「VL分类:{合法二级名}」定主类；主题/系列标签只保留展示
    explicit_vl_category: str = ""
    theme_tags: tuple[str, ...] = ()


def normalize_av_code(prefix: str, num: str) -> tuple[str, tuple[str, ...]]:
    """标准化番号：去除 DMM 5 位多余前导零（保留至少 3 位），并输出日系素人去 3 位数字前缀主码与原码别名。"""
    pref = str(prefix or "").strip().upper()
    raw_num = str(num or "").strip()
    # 去 DMM 5 位以上多余前导零（保留至少 3 位；4 位国产号如 MD-0215 / CZ-0006 保持原样不误截断）
    if len(raw_num) >= 5 and raw_num.startswith("0"):
        norm_num = raw_num.lstrip("0") or "0"
        if len(norm_num) < 3:
            norm_num = norm_num.zfill(3)
    else:
        norm_num = raw_num

    raw_full = f"{pref}-{raw_num}"
    norm_full = f"{pref}-{norm_num}"
    aliases: list[str] = [norm_full]
    if raw_full != norm_full:
        aliases.append(raw_full)

    # 日系素人 3 位数字前缀归一（例：259LUXU-1234 -> 主码 259LUXU-1234，同时附带核心别名 LUXU-1234 供跨服统一索引）
    m_ama = re.match(r"^(\d{3})([A-Z]{2,6})$", pref)
    if m_ama and m_ama.group(2) in JP_AMATEUR_CORE_PREFIXES:
        core_alias = f"{m_ama.group(2)}-{norm_num}"
        if core_alias not in aliases:
            aliases.append(core_alias)

    return norm_full, tuple(dict.fromkeys(aliases))


def is_emby_empty_shell(
    raw_name: str,
    *,
    path: str = "",
    media_sources_count: int = 0,
    duration_seconds: int = 0,
    is_folder: bool = False,
    item_type: str = "",
    has_code: bool = False,
    has_actresses: bool = False,
    has_studio: bool = False,
    has_overview: bool = False,
) -> bool:
    """判定是否为 Emby 合集 / 系列 / 目录空壳（防止 491 条假影片污染 AV 账本）。"""
    if is_folder:
        return True
    itype = str(item_type or "").strip().lower()
    if itype and itype not in ("movie", "video", "episode"):
        return True
    p = str(path or "").strip()
    rn = str(raw_name or "").strip()
    ext = ""
    for cand in (p, rn):
        if "." in cand:
            e = cand.rsplit(".", 1)[-1].lower()
            if e in _VIDEO_EXTS:
                ext = e
                break
    # 无视频扩展名 + 无实体媒体源 + 无时长 -> 确定是 Emby 合集/目录/人物空壳（即便被误刮了简介/厂牌/TMDB 也严禁当成影片入库）
    if not ext and media_sources_count <= 0 and duration_seconds <= 0:
        return True
    return False


def _is_dirty_person_name(name: str) -> bool:
    s = str(name or "").strip()
    if not s or len(s) > 48:
        return True
    if _DIRTY_PERSON_RE.search(s):
        return True
    # 纯标点/纯数字
    if re.fullmatch(r"[\W\d_]+", s):
        return True
    return False


def _simplify_jp_zh_chars(s: str) -> str:
    """轻量异体字/繁简归一，用于比对标题中是否点名某位女优（例：彩月七緒 vs 彩月七绪）。"""
    trans = str.maketrans({
        "緒": "绪", "亞": "亚", "亜": "亚", "澤": "泽", "沢": "泽",
        "櫻": "樱", "桜": "樱", "瀨": "濑", "瀬": "濑", "愛": "爱",
        "夢": "梦", "葉": "叶", "繪": "绘", "絵": "绘", "鈴": "铃",
        "紗": "纱", "麗": "丽", "華": "华", "優": "优", "実": "实",
        "實": "实", "穂": "穗", "廣": "广", "広": "广", "邉": "边",
        "邊": "边", "辺": "边", "嶋": "岛", "島": "岛", "國": "国",
        "国": "国", "真": "真", "眞": "真", "恵": "惠", "遙": "遥",
    })
    return str(s or "").translate(trans).lower()


# 常见日本/欧美 AV 导演与男优名单（部分上游 Emby 刮削器将导演/男优一并写入 Actor 列表，须强制降权置后，保证女优稳居首位）
_KNOWN_AV_DIRECTORS = frozenset({
    "タイガー小堺", "k.c.武田", "kc武田", "take-d", "イナバール", "苺原", "ぬまモン", "ラムチョップ",
    "嵐山みちる", "さもあり", "紋℃", "キョウセイ", "豆沢豆太郎", "豆沢", "真咲南朋", "智子p",
    "ザック荒井", "肉尊", "天野九十八", "paul dodd", "川尻", "c:mo", "c：mo", "朝霧浄",
    "溜池ゴロー", "紋", "うさぴょん。", "ミチロウ", "くろいぬ", "ひむろっく", "ナオミ", "キノシタケイタ",
    "前田文豪", "紋°c", "紋°", "zazameta", "ドラゴン西川", "宇佐美忠則", "三島六三郎", "黒澤那智",
})
_KNOWN_AV_MALE_ACTORS = frozenset({
    "しみけん", "吉村卓", "黒田悠斗", "森林原人", "小田切ジュン", "鮫島", "貞松大輔",
    "藍井優太", "蓝井优太", "タツ", "イセドン内村", "ナイアガラ翔", "結城結弦", "向理来",
    "澤野ヒロム", "沢野ヒロム", "トニー大木", "沢井亮", "大島丈", "田淵正浩", "南佳也", "武田大輔",
})


def clean_and_rank_av_people(
    raw_people: Sequence[dict[str, Any]] = (),
    *,
    actresses: Sequence[str] = (),
    title: str = "",
    creator_group: str = "",
) -> tuple[list[dict[str, str]], list[str]]:
    """清洗脏人物、分离角色（女优 / 导演 / 男优 / 创作者），并按标题点名位置排定「一番主女优」。

    返回：(structured_people, ranked_actresses)
    - structured_people: [{"name": "...", "role": "女优"|"导演"|"男优"|"创作者"}]（女优在前，导演在后，严格去重）
    - ranked_actresses: 仅含女优（无女优时回退创作者），排第 0 位即卡片主演员，绝不混入导演！
    """
    role_map = {
        "actor": "女优",
        "actress": "女优",
        "female": "女优",
        "女优": "女优",
        "主演": "女优",
        "演员": "女优",
        "male": "男优",
        "male_actor": "男优",
        "男优": "男优",
        "director": "导演",
        "导演": "导演",
        "writer": "导演",
        "producer": "导演",
        "creator": "创作者",
        "创作者": "创作者",
        "主播": "创作者",
    }

    buckets: dict[str, list[str]] = {"女优": [], "创作者": [], "男优": [], "导演": []}
    seen_low: dict[str, str] = {}  # low_name -> assigned role

    def _add(name: str, role_raw: str) -> None:
        clean = str(name or "").strip()
        if _is_dirty_person_name(clean):
            return
        key = clean.lower()
        role = role_map.get(str(role_raw or "").strip().lower(), "女优")
        # 强制校正混入 Actor 列表的知名 AV 导演 / 男优，绝不抢占主演女优首位
        if key in _KNOWN_AV_DIRECTORS:
            role = "导演"
        elif key in _KNOWN_AV_MALE_ACTORS:
            role = "男优"
        # 若同一个人既在导演又在演员，保留优先级更高的角色（女优 > 创作者 > 男优 > 导演）
        prio = {"女优": 4, "创作者": 3, "男优": 2, "导演": 1}
        if key in seen_low:
            old_role = seen_low[key]
            if prio[role] <= prio[old_role]:
                return
            buckets[old_role] = [x for x in buckets[old_role] if x.lower() != key]
        seen_low[key] = role
        buckets[role].append(clean)

    for p in raw_people or ():
        if isinstance(p, dict):
            nm = p.get("Name") or p.get("name") or ""
            tp = p.get("Type") or p.get("type") or p.get("role") or p.get("Role") or "Actor"
            _add(str(nm), str(tp))
        elif isinstance(p, str):
            _add(p, "Actor")

    for a in actresses or ():
        _add(str(a), "女优")

    if creator_group and not buckets["女优"]:
        _add(creator_group, "创作者")

    # 按标题点名位置给女优排定「一番位」（如 HSODA-124 彩月七緒 ... -> 彩月七緒 必排第 0 位）
    norm_title = _simplify_jp_zh_chars(title)
    if norm_title and len(buckets["女优"]) > 1:
        def _actress_sort_key(pair: tuple[int, str]):
            orig_idx, nm = pair
            snm = _simplify_jp_zh_chars(nm)
            pos = norm_title.find(snm) if snm else -1
            hit = 0 if pos >= 0 else 1
            return (hit, pos if pos >= 0 else 999999, orig_idx)

        buckets["女优"] = [nm for _, nm in sorted(enumerate(buckets["女优"]), key=_actress_sort_key)]

    structured: list[dict[str, str]] = []
    for rname in ("女优", "创作者", "男优", "导演"):
        for nm in buckets[rname]:
            structured.append({"name": nm, "role": rname})

    ranked_actresses = list(buckets["女优"]) if buckets["女优"] else list(buckets["创作者"])
    return structured, ranked_actresses


def clean_title_for_hash(raw_title: str) -> str:
    """去除广告域名、扩展名、括号推广水印与空白符号，得到稳定去噪文本。"""
    s = str(raw_title or "").strip()
    s = re.sub(r"\.(?:mp4|mkv|avi|wmv|mov|ts|flv|m4v|strm)$", "", s, flags=re.IGNORECASE)
    s = _BRACKET_AD_RE.sub(" ", s)
    s = _DOMAIN_NOISE_RE.sub(" ", s)
    s = _NON_WORD_RE.sub("", s).lower()
    return s


def compute_norm_title_hash(raw_title: str) -> str:
    cleaned = clean_title_for_hash(raw_title)
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:32]


def detect_version_attributes(
    raw_name: str,
    *,
    emby_subtitle_langs: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    library_name: str = "",
) -> tuple[CensorEdition, ZhSubType, int | None]:
    """剥离并判定版本层属性（马赛克/破解/流出 + 中字形态 + 分卷号）。"""
    blob = " ".join([str(raw_name or ""), " ".join(tags or ()), str(library_name or "")])
    stem = re.sub(r"\.(?:mp4|mkv|avi|wmv|mov|ts|flv|m4v|strm)$", "", str(raw_name or ""), flags=re.IGNORECASE)
    check_str = f" {stem} {' '.join(tags or ())} {library_name} "

    # 1. 马赛克 / 流出 / 破解判定（流出库/流出标签优先于 -U/-UC 破解判定）
    if _LEAKED_TOKEN_RE.search(check_str) or "流出" in str(library_name or ""):
        edition = CensorEdition.UNCENSORED_LEAKED
    elif _CRACKED_TOKEN_RE.search(check_str) or "破解" in str(library_name or ""):
        edition = CensorEdition.UNCENSORED_CRACKED
    elif _NATIVE_UNCENSORED_RE.search(check_str) or "原生无码" in blob or "无码" in str(library_name or ""):
        edition = CensorEdition.UNCENSORED_NATIVE
    elif "有码" in blob or _STD_CODE_RE.search(stem) or _SINGLE_ALPHA_CODE_RE.search(stem):
        edition = CensorEdition.CENSORED
    else:
        edition = CensorEdition.UNKNOWN

    # 2. 中文字幕形态判定（Emby 真实字幕流优先于文件名后缀）
    langs_low = {str(x or "").strip().lower() for x in (emby_subtitle_langs or ())}
    has_emby_zh = bool(langs_low & {"chi", "zho", "zh", "zh-cn", "zh-tw", "chs", "cht", "chinese"})
    if _AI_ZH_RE.search(check_str):
        zh = ZhSubType.AI_ZH
    elif has_emby_zh:
        zh = ZhSubType.SOFTSUB_ZH
    elif _ZH_SUB_RE.search(check_str):
        zh = ZhSubType.HARDSUB_ZH
    else:
        zh = ZhSubType.NONE

    # 3. 分卷号（CD1 / CD2）
    pm = _PART_RE.search(f" {stem} ")
    part_no = int(pm.group(1)) if pm else None
    return edition, zh, part_no


def extract_creator_group(
    raw_title: str,
    *,
    folder_name: str = "",
    actresses: tuple[str, ...] = (),
    duration_seconds: int = 0,
) -> str:
    """为碎片短视频 / 主播录屏 / 私拍提取创作者聚合合集键（仅对无番号/短视频生效）。"""
    if actresses:
        first = str(actresses[0] or "").strip()
        if first and not _is_dirty_person_name(first):
            return first[:128]
    generic_dirs = {
        "", "未分类", "短视频", "小视频", "私拍", "主播", "探花", "国产",
        "合集", "av", "video", "videos", "杂项", "其他", "misc", "other", "115", "115索引",
    }
    fld = str(folder_name or "").strip()
    if fld and fld.lower() not in generic_dirs:
        return fld[:128]
    m_at = re.search(r"@([\w\u4e00-\u9fff\-]{2,24})", str(raw_title or ""))
    if m_at:
        return m_at.group(1)
    m_brk = re.match(r"^\s*[【\[]([^】\]]{2,24})[】\]]", str(raw_title or ""))
    if m_brk:
        cand = m_brk.group(1).strip()
        if not _DOMAIN_NOISE_RE.search(cand) and cand.lower() not in generic_dirs:
            return cand
    if 0 < duration_seconds < 600:
        return "未归组短视频合集"
    return ""


def _parse_western_date(text: str) -> str:
    dm = _WESTERN_DATE_RE.search(text)
    if not dm:
        return ""
    y4, y2, mm, dd = dm.groups()
    if y4:
        yr = y4
    else:
        yi = int(y2)
        yr = f"20{y2}" if yi <= 50 else f"19{y2}"
    if not (1 <= int(mm) <= 12 and 1 <= int(dd) <= 31):
        return ""
    return f"{yr}-{mm}-{dd}"


def _is_valid_jp_date_code(d6: str) -> bool:
    """校验 6 位日系无码日期号（一本道/加勒比/10musume/pacopacomama：MMDDYY，兼容 YYMMDD）。"""
    if len(d6) != 6 or not d6.isdigit():
        return False
    a, b, c = int(d6[0:2]), int(d6[2:4]), int(d6[4:6])
    # 主流 MMDDYY（如 090126 / 062126 / 122713）
    if 1 <= a <= 12 and 1 <= b <= 31 and 0 <= c <= 45:
        return True
    # 少量 YYMMDD（如 260517）
    if 10 <= a <= 45 and 1 <= b <= 12 and 1 <= c <= 31:
        return True
    return False


# V3.5.64 显式主分类标签白名单（严格只认「VL分类:{二级名}」前缀，裸标签绝不抢占主类）
_EXPLICIT_VL_CAT_NORM_MAP: dict[str, str] = {
    "有码": "日本有码",
    "日本有码": "日本有码",
    "无码流出": "无码流出",
    "无码破解": "无码破解",
    "原生无码": "原生无码",
    "日系素人": "日系素人",
    "fc2": "FC2",
    "国产传媒": "国产传媒",
    "成人短剧": "成人短剧",
    "探花约拍": "探花约拍",
    "网红博主": "网红博主",
    "国产剧情": "国产剧情",
    "私拍自拍": "私拍自拍",
    "中文主播": "中文主播",
    "韩国bj": "韩国 BJ",
    "欧美主播": "欧美主播",
    "欧美厂牌": "欧美厂牌",
    "欧美素人": "欧美素人",
    "2d里番": "2D 里番",
    "3d动漫": "3D 动漫",
    "r18综艺": "R18综艺",
    "院线三级": "院线三级",
    "av院线三级": "院线三级",
    "其他精选": "其他精选",
}
_EXPLICIT_VL_CAT_PREFIX_RE = re.compile(r"^VL分类\s*[:：]\s*(.+?)\s*$", re.IGNORECASE)
_THEME_OR_SERIES_TAG_RE = re.compile(r"^(?:主题|系列)\s*[:：]\s*(.+?)\s*$")


def _extract_structured_av_tags(tags: Sequence[str] | None) -> tuple[str, tuple[str, ...]]:
    """从 Emby Tags/Genres 中提取显式主分类（仅认 VL分类: 前缀）与受控主题/系列标签。"""
    explicit_cat = ""
    themes: list[str] = []
    for raw in tags or ():
        s = str(raw or "").strip()
        if not s:
            continue
        m_cat = _EXPLICIT_VL_CAT_PREFIX_RE.match(s)
        if m_cat and not explicit_cat:
            norm_k = re.sub(r"\s+", "", m_cat.group(1)).lower()
            if norm_k in _EXPLICIT_VL_CAT_NORM_MAP:
                explicit_cat = _EXPLICIT_VL_CAT_NORM_MAP[norm_k]
            continue
        m_th = _THEME_OR_SERIES_TAG_RE.match(s)
        if m_th:
            prefix = "系列" if s.startswith("系列") else "主题"
            val = m_th.group(1).strip()
            if val:
                themes.append(f"{prefix}:{val}")
    return explicit_cat, tuple(dict.fromkeys(themes))


def parse_av_identity(
    raw_name: str,
    *,
    title: str = "",
    original_title: str = "",
    folder_name: str = "",
    library_name: str = "",
    studio: str = "",
    tags: tuple[str, ...] = (),
    actresses: tuple[str, ...] = (),
    emby_subtitle_langs: tuple[str, ...] = (),
    duration_seconds: int = 0,
) -> AvIdentityResult:
    """V3.5 分槽四轨 AV 身份解析入口（纯函数，无 IO）。"""
    explicit_vl_cat, theme_tags = _extract_structured_av_tags(tags)
    res = _parse_av_identity_core(
        raw_name,
        title=title,
        original_title=original_title,
        folder_name=folder_name,
        library_name=library_name,
        studio=studio,
        tags=tags,
        actresses=actresses,
        emby_subtitle_langs=emby_subtitle_langs,
        duration_seconds=duration_seconds,
    )
    if not explicit_vl_cat and not theme_tags:
        return res
    from dataclasses import replace as _dc_replace
    new_conf = max(res.confidence, 0.95) if explicit_vl_cat else res.confidence
    return _dc_replace(
        res,
        explicit_vl_category=explicit_vl_cat,
        theme_tags=theme_tags,
        confidence=new_conf,
    )


def _parse_av_identity_core(
    raw_name: str,
    *,
    title: str = "",
    original_title: str = "",
    folder_name: str = "",
    library_name: str = "",
    studio: str = "",
    tags: tuple[str, ...] = (),
    actresses: tuple[str, ...] = (),
    emby_subtitle_langs: tuple[str, ...] = (),
    duration_seconds: int = 0,
) -> AvIdentityResult:
    display = title or raw_name or ""
    stem = re.sub(r"\.(?:mp4|mkv|avi|wmv|mov|ts|flv|m4v|strm)$", "", str(raw_name or display), flags=re.IGNORECASE)
    norm_hash = compute_norm_title_hash(display or stem)
    edition, zh, part_no = detect_version_attributes(
        raw_name or display,
        emby_subtitle_langs=emby_subtitle_langs,
        tags=tags,
        library_name=library_name,
    )
    studio_clean = str(studio or "").strip()
    studio_low = studio_clean.lower()
    struct_blob = f"{stem} {original_title} {display}"
    path_blob = f"{folder_name} {library_name} {' '.join(tags or ())}"
    hint_blob = f"{struct_blob} {path_blob} {studio_clean}"
    is_vr = bool(_VR_TOKEN_RE.search(hint_blob))
    is_short_drama = bool(_SHORT_DRAMA_RE.search(f"{stem} {display} {path_blob}"))
    is_ai_generated = bool(_AI_GENERATED_RE.search(hint_blob))

    # 轨 2（第 1 步优先拦截：明确里番/OVA/3D动漫，使用严格词边界避免误杀 Ellie Nova / Lana Sharapova！）
    is_hentai_studio = bool(studio_low and any(hs in studio_low for hs in _HENTAI_STUDIOS))
    hentai_code_m = _HENTAI_CODE_RE.search(stem) or _HENTAI_CODE_RE.search(original_title) or _HENTAI_CODE_RE.search(display)
    if is_hentai_studio or hentai_code_m or _EPISODIC_HINT_RE.search(f"{stem} {display} {path_blob}"):
        ep_m = _EP_NUM_RE.search(display) or _EP_NUM_RE.search(stem)
        ep_num = None
        if ep_m:
            for g in ep_m.groups():
                if g:
                    ep_num = int(g)
                    break
        series_clean = _EP_NUM_RE.sub("", display)
        series_key = clean_title_for_hash(series_clean or folder_name or display)[:48]
        is_3d = bool(_ANIME_3D_RE.search(hint_blob))
        if hentai_code_m:
            h_code, h_aliases = normalize_av_code(hentai_code_m.group(1).upper(), hentai_code_m.group(2))
        else:
            h_code = f"EPISODIC:{series_key}" if series_key else ""
            h_aliases = ()
        return AvIdentityResult(
            identity_track="episodic",
            canonical_code=h_code,
            censor_edition=edition,
            zh_sub_type=zh,
            part_number=part_no,
            is_episodic=True,
            episode_number=ep_num,
            studio_hint=studio_clean,
            creator_group="",
            norm_title_hash=norm_hash,
            is_vr=is_vr,
            is_3d_anime=is_3d,
            confidence=0.95,
            raw_code_aliases=h_aliases,
        )

    # 轨 3（欧美商业厂牌：严禁跑日系番号正则；支持 2 位与 4 位年份！）
    w_m = _WESTERN_STUDIO_RE.search(f"{stem} {display} {studio_clean} {library_name}")
    if w_m or "欧美" in library_name:
        w_studio = (w_m.group(1).lower() if w_m else studio_low or "western").replace(" ", "")
        date_str = _parse_western_date(f"{stem} {display} {original_title}")
        scene_key = f"{w_studio}:{date_str}:{norm_hash[:12]}" if (w_studio and date_str) else (f"{w_studio}:{norm_hash[:16]}" if w_m else "")
        w_edition = edition if edition != CensorEdition.UNKNOWN else CensorEdition.UNCENSORED_NATIVE
        is_w_amateur = bool(w_studio in ("onlyfans", "fansly", "pornhub") or "欧美素人" in path_blob)
        return AvIdentityResult(
            identity_track="western_scene" if scene_key else "uncoded_fingerprint",
            canonical_code=scene_key.upper() if scene_key else "",
            censor_edition=w_edition,
            zh_sub_type=zh,
            part_number=part_no,
            is_episodic=False,
            episode_number=None,
            studio_hint=studio_clean or w_studio,
            creator_group="" if scene_key else extract_creator_group(display, folder_name=folder_name, actresses=actresses, duration_seconds=duration_seconds),
            norm_title_hash=norm_hash,
            is_vr=is_vr,
            is_western=True,
            is_western_amateur=is_w_amateur,
            confidence=0.93 if scene_key else 0.80,
        )

    # 轨 1（严格番号：FC2 / 日系原生无码 / 单字母+两位数字 / 标准番号 / 紧凑无横杠番号）
    for src_txt in (stem, original_title, display):
        if not src_txt:
            continue
        fc2_m = _FC2_RE.search(src_txt)
        if fc2_m:
            code = f"FC2-PPV-{fc2_m.group(1)}"
            fc2_edition = edition
            if fc2_edition == CensorEdition.CENSORED and "有码" not in hint_blob:
                fc2_edition = CensorEdition.UNKNOWN
            return AvIdentityResult(
                identity_track="strict_code",
                canonical_code=code,
                censor_edition=fc2_edition,
                zh_sub_type=zh,
                part_number=part_no,
                is_episodic=False,
                episode_number=None,
                studio_hint=studio_clean or "FC2",
                creator_group="",
                norm_title_hash=norm_hash,
                is_fc2=True,
                is_vr=is_vr,
                confidence=0.96,
                raw_code_aliases=(code, f"FC2-{fc2_m.group(1)}"),
            )

    for src_txt in (stem, original_title, display):
        if not src_txt:
            continue
        carib_m = _CARIB_HEYZO_RE.search(src_txt)
        if carib_m:
            pref = carib_m.group(1).upper().replace("_", "-")
            num = carib_m.group(2).upper().replace("_", "-")
            code = f"{pref}-{num}"
            return AvIdentityResult(
                identity_track="strict_code",
                canonical_code=code,
                censor_edition=CensorEdition.UNCENSORED_NATIVE,
                zh_sub_type=zh,
                part_number=part_no,
                is_episodic=False,
                episode_number=None,
                studio_hint=studio_clean or pref,
                creator_group="",
                norm_title_hash=norm_hash,
                is_vr=is_vr,
                is_jp_native=True,
                confidence=0.98,
                raw_code_aliases=(code, num),
            )

    # Tokyo-Hot k1363 / n1234（需厂牌/路径佐证）
    if "tokyo" in studio_low or "tokyo" in path_blob.lower():
        th_m = _TOKYO_HOT_CODE_RE.search(stem) or _TOKYO_HOT_CODE_RE.search(display)
        if th_m:
            code = f"TOKYO-HOT-{th_m.group(1).upper()}"
            return AvIdentityResult(
                identity_track="strict_code",
                canonical_code=code,
                censor_edition=CensorEdition.UNCENSORED_NATIVE,
                zh_sub_type=zh,
                part_number=part_no,
                is_episodic=False,
                episode_number=None,
                studio_hint=studio_clean or "TOKYO-HOT",
                creator_group="",
                norm_title_hash=norm_hash,
                is_vr=is_vr,
                is_jp_native=True,
                confidence=0.96,
                raw_code_aliases=(code, th_m.group(1).upper()),
            )

    # 日系原生无码日期号（如 052626_01 / 090126-001 一本道/加勒比/天然むすめ/Pacopacomama）
    # V3.5.60：不强依赖 studio 非空——只要 6 位数字通过合法日期校验且无国产特征，直接识别为日系原生无码
    is_native_studio = bool(studio_low and any(h in studio_low for h in _JP_NATIVE_STUDIO_HINTS))
    has_jp_kana_text = bool(_JP_KANA_RE.search(f"{display} {original_title} {studio_clean}"))
    has_cn_studio_hint = bool(
        (studio_clean and any(h in studio_clean for h in _CN_STUDIO_HINTS))
        or any(h in display for h in ("【麻豆】", "[麻豆]", "麻豆传媒", "麻豆傳媒", "长治传媒", "三只狼", "SA国际传媒", "蜜桃影像"))
    )
    dt_m = _JP_DATE_CODE_RE.search(stem) or _JP_DATE_CODE_RE.search(original_title) or _JP_DATE_CODE_RE.search(display)
    if dt_m and not has_cn_studio_hint and (
        is_native_studio
        or "无码" in library_name
        or "一本道" in hint_blob
        or "加勒比" in hint_blob
        or "天然" in studio_low
        or _is_valid_jp_date_code(dt_m.group(1))
    ):
        code = f"{dt_m.group(1)}-{dt_m.group(2)}"
        return AvIdentityResult(
            identity_track="strict_code",
            canonical_code=code,
            censor_edition=CensorEdition.UNCENSORED_NATIVE,
            zh_sub_type=zh,
            part_number=part_no,
            is_episodic=False,
            episode_number=None,
            studio_hint=studio_clean or "NATIVE",
            creator_group="",
            norm_title_hash=norm_hash,
            is_vr=is_vr,
            is_jp_native=True,
            has_jp_kana=has_jp_kana_text,
            confidence=0.95,
            raw_code_aliases=(code, f"{dt_m.group(1)}_{dt_m.group(2)}"),
        )

    # 日系特殊短号（如 カムカムぴゅっ！ COM-2，避免因 _NON_CODE_PREFIXES 含 COM 被误杀进国产私拍）
    if has_jp_kana_text or is_native_studio:
        com_m = _COM_JP_CODE_RE.search(stem) or _COM_JP_CODE_RE.search(display)
        if com_m:
            code = f"COM-{com_m.group(1)}"
            return AvIdentityResult(
                identity_track="strict_code",
                canonical_code=code,
                censor_edition=CensorEdition.UNCENSORED_NATIVE if is_native_studio else (
                    edition if edition != CensorEdition.UNKNOWN else CensorEdition.UNCENSORED_NATIVE
                ),
                zh_sub_type=zh,
                part_number=part_no,
                is_episodic=False,
                episode_number=None,
                studio_hint=studio_clean or "COM",
                creator_group="",
                norm_title_hash=norm_hash,
                is_vr=is_vr,
                is_jp_native=True,
                has_jp_kana=has_jp_kana_text,
                confidence=0.92,
                raw_code_aliases=(code,),
            )

    # 标准番号 / 单字母+两位数字（T38-067）/ 紧凑无横杠番号（SSIS001, CZ0006）
    matched_pref, matched_num = "", ""
    for src_txt in (stem, original_title, display):
        if not src_txt:
            continue
        m_std = _STD_CODE_RE.search(src_txt)
        if m_std:
            p_cand = m_std.group(1).upper()
            if p_cand not in _NON_CODE_PREFIXES and not p_cand.isdigit():
                matched_pref, matched_num = p_cand, m_std.group(2)
                break
        m_sgl = _SINGLE_ALPHA_CODE_RE.search(src_txt)
        if m_sgl:
            matched_pref, matched_num = m_sgl.group(1).upper(), m_sgl.group(2)
            break
        m_cmp = _COMPACT_CODE_RE.search(src_txt)
        if m_cmp:
            p_cand = m_cmp.group(1).upper()
            core_c = re.sub(r"^\d{3}", "", p_cand)
            if p_cand not in _NON_CODE_PREFIXES and core_c not in _NON_CODE_PREFIXES and (
                p_cand in _CN_STUDIO_PREFIXES or core_c in JP_AMATEUR_CORE_PREFIXES or len(core_c) >= 3
            ):
                matched_pref, matched_num = p_cand, m_cmp.group(2)
                break

    if matched_pref and matched_num:
        code, aliases = normalize_av_code(matched_pref, matched_num)
        stripped_pref = re.sub(r"^\d{3}", "", matched_pref)
        is_cn = (
            matched_pref in _CN_STUDIO_PREFIXES
            or any(h in studio_clean for h in _CN_STUDIO_HINTS)
            or any(h in display for h in ("【麻豆】", "[麻豆]", "长治传媒", "三只狼", "SA国际传媒", "蜜桃影像", "麻豆传媒", "麻豆傳媒"))
        )
        is_jp_nat = (matched_pref in JP_NATIVE_PREFIXES) or is_native_studio
        is_jp_ama = (
            not is_cn
            and not is_jp_nat
            and (
                matched_pref in JP_AMATEUR_CORE_PREFIXES
                or stripped_pref in JP_AMATEUR_CORE_PREFIXES
                or any(h in studio_low for h in _JP_AMATEUR_STUDIO_HINTS)
            )
        )
        if is_cn or is_jp_nat:
            if edition in (CensorEdition.UNKNOWN, CensorEdition.CENSORED):
                edition = CensorEdition.UNCENSORED_NATIVE
        elif edition == CensorEdition.UNKNOWN:
            edition = CensorEdition.CENSORED
        return AvIdentityResult(
            identity_track="strict_code",
            canonical_code=code,
            censor_edition=edition,
            zh_sub_type=zh,
            part_number=part_no,
            is_episodic=False,
            episode_number=None,
            studio_hint=studio_clean or matched_pref,
            creator_group="",
            norm_title_hash=norm_hash,
            is_cn_studio=is_cn,
            is_vr=is_vr,
            is_jp_amateur=is_jp_ama,
            is_jp_native=is_jp_nat,
            is_short_drama=bool(is_cn and is_short_drama),
            is_ai_generated=is_ai_generated,
            confidence=0.98,
            raw_code_aliases=aliases,
        )

    # 轨 4（无番号：主播直播 / 网红博主 / 探花约拍 / 国产私拍 / 日系素人合集 / 碎片短视频）
    streamer_region = ""
    if _STREAMER_KR_RE.search(hint_blob) or (_HANGUL_RE.search(display) and ("bj" in hint_blob.lower() or "直播" in path_blob)):
        streamer_region = "kr"
    elif _STREAMER_WEST_RE.search(hint_blob):
        streamer_region = "west"
    elif not has_jp_kana_text and (_STREAMER_CN_RE.search(hint_blob) or "主播" in library_name):
        streamer_region = "cn"

    # V3.5.60 硬门禁：含日文假名的作品绝不触发国产网红/探花/国产传媒/国产私拍
    is_cn_inf = (not has_jp_kana_text) and bool(_CN_INFLUENCER_RE.search(hint_blob))
    is_tanhua = (not has_jp_kana_text) and bool(_TANHUA_RE.search(hint_blob))
    is_cn_by_studio = (not has_jp_kana_text) and bool(studio_clean and any(h in studio_clean for h in _CN_STUDIO_HINTS))
    is_jp_ama_studio = bool(
        (studio_low and any(h in studio_low for h in _JP_AMATEUR_STUDIO_HINTS))
        or (has_jp_kana_text and _JP_AMATEUR_TEXT_RE.search(f"{display} {original_title} {studio_clean}"))
    )
    has_cn_text = bool(re.search(r"[\u4e00-\u9fff]", f"{stem} {display} {folder_name}"))
    has_cn_private = (not has_jp_kana_text) and bool(
        _CN_PRIVATE_HINT_RE.search(f"{stem} {display} {path_blob}")
        or "私拍" in library_name
        or "自拍" in library_name
        or ("国产" in library_name and not is_cn_by_studio)
        or (0 < duration_seconds < 600 and has_cn_text and bool(str(folder_name or "").strip()))
    )

    creator = (
        ""
        if has_jp_kana_text
        else extract_creator_group(
            display,
            folder_name=folder_name,
            actresses=actresses,
            duration_seconds=duration_seconds,
        )
    )
    # V3.5.64 库名强信号兜底（三级/网红/探花/主播/短剧/国产剧情/R18综艺/其他精选）：补库后自动过审可见不卡 pending
    lib_low = str(library_name or "").lower()
    has_lib_strong_hint = any(
        k in library_name for k in ("三级", "伦理", "网红", "探花", "主播", "短剧", "国产剧情", "其他精选", "综艺")
    ) or ("r18综艺" in lib_low)
    conf = (
        0.90
        if is_short_drama
        else (
            0.85
            if (
                streamer_region
                or is_cn_inf
                or is_tanhua
                or is_cn_by_studio
                or is_jp_ama_studio
                or has_cn_private
                or has_lib_strong_hint
            )
            else 0.55
        )
    )
    return AvIdentityResult(
        identity_track="uncoded_fingerprint",
        canonical_code="",
        censor_edition=edition,
        zh_sub_type=zh,
        part_number=part_no,
        is_episodic=False,
        episode_number=None,
        studio_hint=studio_clean,
        creator_group=creator,
        norm_title_hash=norm_hash,
        is_cn_studio=is_cn_by_studio,
        is_vr=is_vr,
        is_tanhua_streamer=bool(is_tanhua or streamer_region),
        is_jp_amateur=is_jp_ama_studio,
        is_jp_native=is_native_studio,
        is_cn_influencer=is_cn_inf,
        is_short_drama=(not has_jp_kana_text) and is_short_drama,
        is_ai_generated=is_ai_generated,
        streamer_region=streamer_region,
        has_jp_kana=has_jp_kana_text,
        has_cn_private_hint=has_cn_private,
        confidence=conf,
    )


def extract_av_identifiers(
    identity: AvIdentityResult,
    *,
    provider_ids: dict[str, Any] | None = None,
) -> list[tuple[str, str, float, str]]:
    """产出当前作品的全部跨服统一标识键：(id_type, id_value, confidence, source_kind)。"""
    out: list[tuple[str, str, float, str]] = []
    seen: set[tuple[str, str]] = set()

    def _push(id_type: str, id_val: str, conf: float, src: str) -> None:
        v = str(id_val or "").strip().upper()
        if not v:
            return
        k = (id_type, v)
        if k in seen:
            return
        seen.add(k)
        out.append((id_type, v, conf, src))

    # 1. 上游 Emby / 独立元数据 ProviderIds（跨服强键）
    pids = provider_ids or {}
    for raw_k, raw_v in pids.items():
        lk = str(raw_k or "").strip().lower()
        sv = str(raw_v or "").strip()
        if not sv:
            continue
        if lk in ("javdb", "javdb_id", "javdbid"):
            _push("javdb_id", sv, 0.99, "emby_provider_id")
        elif lk in ("dmm", "dmm_cid", "cid", "fanza"):
            _push("dmm_cid", sv, 0.98, "emby_provider_id")
        elif lk in ("metatube", "javbus", "avdb"):
            _push(f"ext_{lk}", sv, 0.96, "emby_provider_id")

    # 2. 规范番号与所有等价别名（含素人去数字前缀、去前导零、FC2）
    if identity.canonical_code:
        if identity.is_fc2:
            _push("fc2_id", identity.canonical_code, 0.99, "filename_rule")
        elif identity.identity_track == "western_scene":
            _push("western_scene", identity.canonical_code, 0.94, "filename_rule")
        elif identity.identity_track == "episodic":
            _push("episodic_key", identity.canonical_code, 0.94, "filename_rule")
        else:
            _push("norm_code", identity.canonical_code, 0.98, "filename_rule")
    for alias in (identity.raw_code_aliases or ()):
        if alias and alias.upper() != identity.canonical_code.upper():
            _push("raw_code", alias, 0.94, "filename_rule")
            # 同时把去 3 位素人前缀后的核心号也注册为 norm_code 以便跨服直接命中
            if re.match(r"^[A-Z]{2,6}-\d{2,6}$", alias.upper()):
                _push("norm_code", alias, 0.95, "filename_rule")

    return out
