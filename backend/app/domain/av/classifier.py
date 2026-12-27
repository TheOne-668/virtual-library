"""M3 / V3.5 AV 八步强确定性分类引擎与版本驱动投影（纯领域逻辑，零外部依赖）。

核心锁定规则：
1. 「一作一账，版本下沉」：同号有码 / 无码破解 / 无码流出归并到唯一 work_id，总账不裂账；
2. 严格地区门禁：国产传媒、欧美成人、里番动漫绝不串台漏进「有码」或「日系原生无码」；
3. 「日系素人」彻底与「探花约拍」解耦，标题正文中的日语词「素人」绝不触发国产探花；
4. VR 仅作为正交交叉投影与标签，绝不抢占作品原本主归属分类；
5. L0 安全域边界 > L1 人工分类锁 > 自动分类引擎，低置信度（< 0.70）兜底入复核台。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from app.domain.av.identity import AvIdentityResult, JP_AMATEUR_CORE_PREFIXES
from app.domain.types import CensorEdition, Space, SyncDomain, ZhSubType

AV_VIRTUAL_LIBRARIES: tuple[str, ...] = (
    "有码",
    "无码破解",
    "无码流出",
    "原生无码",
    "日系素人",
    "中文字幕",
    "VR专区",
    "2D 里番",
    "3D 动漫",
    "里番",
    "里番动漫",
    "国产",
    "国产传媒",
    "网红博主",
    "探花素人",
    "探花约拍",
    "私拍合集",
    "私拍自拍",
    "中文主播",
    "韩国 BJ",
    "欧美主播",
    "欧美",
    "欧美成人",
    "欧美厂牌",
    "欧美素人",
    "FC2",
    "AV院线三级",
    "AV未分类（待复核）",
    "成人短剧",
    # V3.5.64 新增分类严格追加在末尾，保持既有 av_cat_XX 下标零漂移
    "国产剧情",
    "R18综艺",
    "其他精选",
    # V3.5.66 统一展示名（与飞牛 Emby 1:1 对齐，保持既有 av_cat_00..31 下标零漂移）
    "日本有码",
    "院线三级",
)

# V3.5.66 AV 侧边栏 6 一级 → 24 二级手风琴分类树（唯一权威标准）
AV_CATEGORY_TREE: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("日系 AV", ("日本有码", "中文字幕", "无码流出", "无码破解", "原生无码", "日系素人", "FC2")),
    ("国产成人", ("国产传媒", "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍")),
    ("主播直播", ("中文主播", "韩国 BJ", "欧美主播")),
    ("欧美成人", ("欧美厂牌", "欧美素人")),
    ("里番动漫", ("2D 里番", "3D 动漫")),
    ("特色专区", ("VR专区", "R18综艺", "院线三级", "其他精选")),
)

# 新旧分类别名映射（兼容存量数据与 M3/V3.1 历史名称，零破坏）
AV_CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    "日本有码": ("日本有码", "有码"),
    "有码": ("日本有码", "有码"),
    "院线三级": ("院线三级", "AV院线三级"),
    "AV院线三级": ("院线三级", "AV院线三级"),
    "国产传媒": ("国产传媒", "国产"),
    "国产": ("国产传媒", "国产"),
    "成人短剧": ("成人短剧", "AI短剧", "AI 短剧", "微短剧"),
    "AI短剧": ("成人短剧", "AI短剧", "AI 短剧", "微短剧"),
    "国产剧情": ("国产剧情",),
    "网红博主": ("网红博主",),
    "探花约拍": ("探花约拍", "探花素人"),
    "探花素人": ("探花约拍", "探花素人"),
    "私拍自拍": ("私拍自拍", "私拍合集"),
    "私拍合集": ("私拍自拍", "私拍合集"),
    "欧美成人": ("欧美成人", "欧美", "欧美厂牌", "欧美素人"),
    "欧美": ("欧美成人", "欧美", "欧美厂牌", "欧美素人"),
    "欧美厂牌": ("欧美厂牌", "欧美"),
    "欧美素人": ("欧美素人",),
    "里番动漫": ("里番动漫", "里番", "2D 里番", "3D 动漫"),
    "里番": ("里番动漫", "里番", "2D 里番", "3D 动漫"),
    "2D 里番": ("2D 里番", "里番"),
    "3D 动漫": ("3D 动漫",),
    "R18综艺": ("R18综艺", "R18 综艺"),
    "其他精选": ("其他精选",),
}

_DISPLAY_AV_CAT_MAP: dict[str, str] = {
    "有码": "日本有码",
    "AV院线三级": "院线三级",
}


def display_av_category(cat: str | None) -> str:
    """V3.5.66 统一 AV 二级分类对外展示名（有码 -> 日本有码、AV院线三级 -> 院线三级）。"""
    c = str(cat or "").strip()
    return _DISPLAY_AV_CAT_MAP.get(c, c)

# 日系素人（MGS / Prestige / S-CUTE 等）典型番号前缀（对外导出兼容）
JP_AMATEUR_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        {
            "SIRO", "200GANA", "GANA", "259LUXU", "LUXU", "300MIUM", "MIUM",
            "300MAAN", "MAAN", "261ARA", "ARA", "300NTK", "NTK", "230OREC",
            "OREC", "390JAC", "JAC", "277DCV", "DCV", "SCUTE", "S-CUTE", "GAREA", "G-AREA",
            "336KNB", "326EVA", "345SIMM", "420STH", "435MFC", "348NTR",
            *JP_AMATEUR_CORE_PREFIXES,
        }
    )
)

REVIEW_CONFIDENCE_THRESHOLD: float = 0.70


@dataclass(frozen=True, slots=True)
class AvVersionInput:
    resource_id: str
    censor_edition: CensorEdition
    zh_sub_type: ZhSubType
    is_playable: bool = True
    label: str = ""


@dataclass(frozen=True, slots=True)
class AvClassificationResult:
    primary_category: str
    version_categories: tuple[str, ...]
    has_zh_sub: bool
    av_tags: tuple[str, ...] = ()
    needs_review: bool = False
    confidence: float = 0.95


@dataclass(frozen=True, slots=True)
class SpaceBoundaryDecision:
    """L0 安全域边界 > L1 域内人工分类锁判定结果（规则 2 / P1-2）。"""
    effective_space: Space
    effective_category: str
    conflict_pending: bool = False
    conflict_reason: str = ""


def resolve_space_and_category(
    *,
    source_sync_domain: SyncDomain,
    current_space: Space,
    auto_space: Space,
    auto_category: str,
    manual_locked: bool = False,
    locked_space: Space | None = None,
    locked_category: str = "",
) -> SpaceBoundaryDecision:
    """L0 安全/隐私空间域边界（不可逾越）> L1 域内人工分类锁（域内最高）。"""
    if source_sync_domain == SyncDomain.AV:
        if manual_locked and locked_space is not None and locked_space != Space.AV:
            return SpaceBoundaryDecision(
                effective_space=Space.AV,
                effective_category=auto_category or "AV未分类（待复核）",
                conflict_pending=True,
                conflict_reason="manual_lock_cross_av_domain_denied",
            )
        eff_cat = locked_category if (manual_locked and locked_category) else (auto_category or "AV未分类（待复核）")
        return SpaceBoundaryDecision(
            effective_space=Space.AV,
            effective_category=eff_cat,
            conflict_pending=False,
        )

    if manual_locked:
        target_space = locked_space or current_space
        target_cat = locked_category or auto_category
        return SpaceBoundaryDecision(
            effective_space=target_space,
            effective_category=target_cat,
            conflict_pending=False,
        )

    return SpaceBoundaryDecision(
        effective_space=auto_space,
        effective_category=auto_category,
        conflict_pending=False,
    )


def classify_av_work(
    identity: AvIdentityResult,
    versions: Sequence[AvVersionInput],
    *,
    hide_censored_after_cracked: bool = False,
    library_hint: str = "",
) -> AvClassificationResult:
    """V3.5 八步强确定性分类漏斗 + 版本驱动多视图投影。

    铁律：
    - 严格地区门禁：非日系商业片（里番/欧美/国产/主播/三级/FC2/日系素人）绝不串入「有码」或「原生无码」；
    - 仅日系商业片根据名下版本自动投影到「无码流出 / 无码破解 / 有码」；
    - VR 仅作为正交交叉投影与标签，绝不抢占 primary_category。
    """
    editions = {v.censor_edition for v in versions} if versions else {identity.censor_edition}
    has_zh = any(v.zh_sub_type in (ZhSubType.HARDSUB_ZH, ZhSubType.SOFTSUB_ZH, ZhSubType.AI_ZH) for v in versions) or (
        identity.zh_sub_type in (ZhSubType.HARDSUB_ZH, ZhSubType.SOFTSUB_ZH, ZhSubType.AI_ZH)
    )
    has_cracked = CensorEdition.UNCENSORED_CRACKED in editions
    has_leaked = CensorEdition.UNCENSORED_LEAKED in editions
    has_native = CensorEdition.UNCENSORED_NATIVE in editions
    has_censored = CensorEdition.CENSORED in editions

    cats: list[str] = []
    tags: list[str] = []
    if identity.is_vr:
        tags.append("VR")
    if identity.is_ai_generated:
        tags.append("AI")
    if has_zh:
        tags.append("中文字幕")
    if identity.is_fc2:
        tags.append("FC2")
    if has_cracked:
        tags.append("无码破解")
    if has_leaked:
        tags.append("无码流出")
    # V3.5.64 透传受控主题/系列标签（主题:xxx / 系列:xxx），仅作展示筛选不抢主类
    for th in getattr(identity, "theme_tags", ()) or ():
        if th:
            tags.append(th)

    lib = str(library_hint or "")
    allow_jp_commercial_versions = False
    explicit_cat = str(getattr(identity, "explicit_vl_category", "") or "").strip()

    # === 最高优先 Step 0：上游 AI/NFO 显式「VL分类:{二级名}」结构化标签（置信度 0.95 直接过审） ===
    if explicit_cat:
        cats.append(explicit_cat)
    # === 八步强确定性主归属漏斗 ===
    # Step 1: 里番 / 3D 动漫（严禁串入有码）
    elif identity.identity_track == "episodic" or identity.is_episodic:
        cats.append("3D 动漫" if identity.is_3d_anime else "2D 里番")
    # Step 2a: FC2 独立归类
    elif identity.is_fc2:
        cats.append("FC2")
    # Step 2b: 日系原生无码（仅限日系原生无码厂牌）
    elif identity.is_jp_native:
        cats.append("原生无码")
    # Step 2c: 日系素人（彻底与探花解耦，不串入有码/探花）
    elif identity.is_jp_amateur:
        cats.append("日系素人")
    # Step 2c-2: 成人短剧 / AI 短剧（优先于国产传媒，严禁串入有码或日系原生无码）
    elif identity.is_short_drama or "短剧" in lib:
        cats.append("成人短剧")
    # Step 2d: 国产传媒（严禁串入有码或日系原生无码）
    elif identity.is_cn_studio or "国产传媒" in lib:
        cats.append("国产传媒")
    # Step 3: 欧美成人（欧美厂牌 / 欧美素人，严禁串入有码或日系原生无码）
    elif identity.is_western or identity.identity_track == "western_scene" or "欧美" in lib:
        cats.append("欧美素人" if identity.is_western_amateur else "欧美厂牌")
    # Step 4: R18 综艺 / AV 院线三级 / 其他精选
    elif "r18综艺" in lib.lower() or "综艺" in lib:
        cats.append("R18综艺")
    elif "三级" in lib or "伦理" in lib:
        cats.append("AV院线三级")
    elif "其他精选" in lib:
        cats.append("其他精选")
    # Step 5: 主播直播录屏（按地区细分；V3.5.64 不再附带串台「私拍合集」）
    elif identity.streamer_region or "主播" in lib:
        if identity.streamer_region == "kr" or "韩国" in lib or "bj" in lib.lower():
            cats.append("韩国 BJ")
        elif identity.streamer_region == "west":
            cats.append("欧美主播")
        else:
            cats.append("中文主播")
    # Step 6: 国产无番号细分（国产剧情 / 网红博主 / 探花约拍 / 私拍自拍）
    # V3.5.60 硬门禁：含日文假名绝不进入任何国产成人子类；V3.5.64 探花不再串台「私拍合集」
    elif not getattr(identity, "has_jp_kana", False) and ("国产剧情" in lib):
        cats.append("国产剧情")
    elif not getattr(identity, "has_jp_kana", False) and (identity.is_cn_influencer or "网红" in lib):
        cats.append("网红博主")
    elif not getattr(identity, "has_jp_kana", False) and (identity.is_tanhua_streamer or "探花" in lib):
        cats.append("探花约拍")
    elif identity.identity_track == "uncoded_fingerprint":
        if not getattr(identity, "has_jp_kana", False) and (
            getattr(identity, "has_cn_private_hint", False)
            or "国产" in lib
            or "自拍" in lib
            or "私拍" in lib
        ):
            cats.append("私拍自拍")
        else:
            cats.append("AV未分类（待复核）")
    else:
        # Step 2e: 日系商业标准番号 -> 进入版本驱动投影（有码 / 无码破解 / 无码流出 / 原生无码）
        allow_jp_commercial_versions = True

    # === 仅对日系商业片开启版本驱动多视图投影 ===
    if allow_jp_commercial_versions:
        # 洗版隐藏规则：若开启 hide_censored_after_cracked，同号有破解或流出时自动从「有码」隐藏
        hide_cens = bool(hide_censored_after_cracked and (has_cracked or has_leaked))
        if has_leaked:
            cats.append("无码流出")
        if has_cracked:
            cats.append("无码破解")
        if has_censored and not hide_cens:
            cats.append("有码")
        if has_native and not cats:
            cats.append("原生无码")

    if not cats:
        cats.append("AV未分类（待复核）" if identity.confidence < REVIEW_CONFIDENCE_THRESHOLD else "有码")

    # 低置信度（< 0.70）进复核台
    needs_review = bool(identity.confidence < REVIEW_CONFIDENCE_THRESHOLD or cats[0] == "AV未分类（待复核）")
    if identity.is_fc2 and editions == {CensorEdition.UNKNOWN}:
        tags.append("版本待确认")

    # VR 专区作为正交投影追加在末尾（绝不抢占 primary_category）
    if identity.is_vr and "VR专区" not in cats:
        cats.append("VR专区")

    deduped = tuple(dict.fromkeys(cats))
    primary = deduped[0]
    return AvClassificationResult(
        primary_category=primary,
        version_categories=deduped,
        has_zh_sub=has_zh,
        av_tags=tuple(dict.fromkeys(tags)),
        needs_review=needs_review,
        confidence=identity.confidence,
    )


def rank_av_versions_for_category(
    versions: Sequence[AvVersionInput],
    current_category: str,
) -> list[AvVersionInput]:
    """按当前浏览的 AV 虚拟库优先排序对应版本线路；无指定分区时默认「无码流出 > 无码破解 > 有码」（同级中字优先）。"""
    preferred_edition: dict[str, CensorEdition] = {
        "有码": CensorEdition.CENSORED,
        "无码破解": CensorEdition.UNCENSORED_CRACKED,
        "无码流出": CensorEdition.UNCENSORED_LEAKED,
        "原生无码": CensorEdition.UNCENSORED_NATIVE,
    }
    global_edition_rank: dict[CensorEdition, int] = {
        CensorEdition.UNCENSORED_LEAKED: 4,
        CensorEdition.UNCENSORED_NATIVE: 3,
        CensorEdition.UNCENSORED_CRACKED: 2,
        CensorEdition.CENSORED: 1,
        CensorEdition.UNKNOWN: 0,
    }
    target = preferred_edition.get(str(current_category or "").strip())

    def _score(v: AvVersionInput):
        match_ed = 1 if (target is not None and v.censor_edition == target) else 0
        ed_rank = global_edition_rank.get(v.censor_edition, 0)
        has_zh = 1 if v.zh_sub_type in (ZhSubType.HARDSUB_ZH, ZhSubType.SOFTSUB_ZH, ZhSubType.AI_ZH) else 0
        playable = 1 if v.is_playable else 0
        return (playable, match_ed, ed_rank, has_zh)

    return sorted(versions, key=_score, reverse=True)


# v3.5.46 AV 合集（BoxSet）按子条目自动分类：合集本身无番号，八步漏斗
# 判不了恒进待审核（2026-12-26 41 部再审实证）。改看子条目证据：
# 子条目在 VL 的既有分类（或子条目文件名身份分类）+ 子条目整理路径
# 分类目录，两者一致才归；混合合集（子条目跨类）保留待审核不硬分。
# 路径目录 -> 与之相容的 VL 分类集合（无码破解目录下既有破解版也有
# 流出版，VL 主分类按版本下沉，两者都相容）。
AV_PATH_CATEGORY_COMPAT: dict[str, frozenset[str]] = {
    "日本有码": frozenset({"有码", "中文字幕"}),
    "有码": frozenset({"有码", "中文字幕"}),
    "无码破解": frozenset({"无码破解", "无码流出"}),
    "破解流出": frozenset({"无码破解", "无码流出"}),
    "无码流出": frozenset({"无码流出", "无码破解"}),
    "日本无码": frozenset({"原生无码"}),
    "原生无码": frozenset({"原生无码"}),
    "FC2": frozenset({"FC2"}),
    "素人": frozenset({"日系素人"}),
    "日系素人": frozenset({"日系素人"}),
    "国产": frozenset({"国产传媒", "国产", "成人短剧", "探花约拍", "网红博主", "私拍自拍"}),
    "国产传媒": frozenset({"国产传媒", "国产"}),
    "成人短剧": frozenset({"成人短剧"}),
    "AI短剧": frozenset({"成人短剧"}),
    "短剧": frozenset({"成人短剧"}),
    "欧美": frozenset({"欧美厂牌", "欧美素人", "欧美成人", "欧美"}),
    "欧美厂牌": frozenset({"欧美厂牌", "欧美"}),
    "里番": frozenset({"2D 里番", "3D 动漫", "里番", "里番动漫"}),
    "主播": frozenset({"中文主播", "韩国 BJ", "欧美主播"}),
}

# 不作合集主分类证据的投影/占位分类
_AV_BOXSET_NON_EVIDENCE = frozenset({"", "AV未分类（待复核）", "VR专区", "中文字幕", "未分类", "AV"})


@dataclass(frozen=True, slots=True)
class AvBoxsetDecision:
    category: str
    confidence: float
    child_count: int
    evidence_categories: tuple[str, ...]
    path_hints: tuple[str, ...]


def av_path_category_hint(path: str) -> str:
    """从子条目整理路径里取分类目录名（如 …/日本有码/女优/番号/文件）。"""
    parts = [p.strip() for p in str(path or "").replace("\\", "/").split("/") if p.strip()]
    for part in parts:
        if part in AV_PATH_CATEGORY_COMPAT:
            return part
    return ""


def decide_av_boxset_category(
    child_categories: Sequence[str],
    child_path_hints: Sequence[str] = (),
) -> AvBoxsetDecision | None:
    """合集子条目证据投票：子条目分类一致且与路径目录相容才归类。

    - 子条目分类跨类（混合合集）-> None，保留待审核；
    - 无子条目分类证据时，路径目录一致且只映射到单一分类才归
      （无码破解/国产/欧美等一对多目录不单独定类）；
    - 路径与子条目分类冲突 -> None，不硬分。
    """
    cats = [str(c or "").strip() for c in child_categories]
    cats = [c for c in cats if c not in _AV_BOXSET_NON_EVIDENCE]
    hints = [str(h or "").strip() for h in child_path_hints if str(h or "").strip() in AV_PATH_CATEGORY_COMPAT]
    distinct = tuple(dict.fromkeys(cats))
    if len(distinct) > 1:
        return None
    if len(distinct) == 1:
        cat = distinct[0]
        for hint in hints:
            if cat not in AV_PATH_CATEGORY_COMPAT[hint]:
                return None
        return AvBoxsetDecision(
            category=cat, confidence=0.9, child_count=len(cats),
            evidence_categories=distinct, path_hints=tuple(dict.fromkeys(hints)),
        )
    distinct_hints = tuple(dict.fromkeys(hints))
    if len(distinct_hints) == 1:
        # 路径单独定类只认无歧义目录（无码破解/国产/欧美一对多不定）
        single = {
            "日本有码": "有码", "有码": "有码", "FC2": "FC2",
            "日本无码": "原生无码", "原生无码": "原生无码",
            "素人": "日系素人", "日系素人": "日系素人",
            "成人短剧": "成人短剧", "AI短剧": "成人短剧", "短剧": "成人短剧",
        }.get(distinct_hints[0])
        if single:
            return AvBoxsetDecision(
                category=single, confidence=0.8, child_count=len(hints),
                evidence_categories=(), path_hints=distinct_hints,
            )
    return None


def compute_av_kpi(work_playable_flags: Sequence[tuple[str, bool]]) -> dict[str, int]:
    """按唯一 work_id 去重统计 AV KPI，严格分离账本总数与已入库可播数。"""
    by_work: dict[str, bool] = {}
    for wid, playable in work_playable_flags:
        by_work[wid] = bool(by_work.get(wid, False) or playable)
    total = len(by_work)
    playable_cnt = sum(1 for v in by_work.values() if v)
    return {
        "ledger_total": total,
        "playable_total": playable_cnt,
        "ledger_only_total": total - playable_cnt,
    }
