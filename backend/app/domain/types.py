"""VL V3 领域基础枚举与不变量定义。

本模块仅依赖 Python 标准库，用于全系统统一口径：
- Space 仅含 regular / midnight / av，严禁出现 full 或通配空间。
- 七阶段资产状态严格分离，账本存在绝不等同于当前可播放。
- 三类凭据物理分离，admin_token 严禁用于播放与个人状态写。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Space(StrEnum):
    REGULAR = "regular"
    MIDNIGHT = "midnight"
    AV = "av"


class WorkKind(StrEnum):
    MOVIE = "movie"
    TV = "tv"
    AV = "av"


class CredentialType(StrEnum):
    CLIENT_SESSION = "client_session"
    API_TOKEN = "api_token"
    ADMIN_TOKEN = "admin_token"


class Action(StrEnum):
    READ = "read"
    WRITE_STATE = "write_state"
    PLAY = "play"
    EXPORT = "export"
    ADMIN = "admin"


class FavoriteState(StrEnum):
    NONE = "none"
    WANT = "want"
    LOVED = "loved"


class LockKind(StrEnum):
    MANUAL_SINGLE = "manual_single"
    MANUAL_BULK = "manual_bulk"
    AUTO = "auto"


class AssetState(StrEnum):
    """VL 资产轴（只看 Emby 基本盘库有没有 + 账本，不管整理中等外部中间态）。"""
    UNTRACKED = "untracked"            # 普通未入库（蓝灰，不计总数）
    LEDGER_ONLY = "ledger_only"        # VL 未入库·仅记账（橙标，计总数不可播）
    OWNED_PLAYABLE = "owned_playable"  # Emby 基本盘已有（已入库可播）
    STALE_SUSPECTED = "stale_suspected"  # 连续完整扫描未见（受读空熔断保护）
    TOMBSTONED = "tombstoned"          # 手动删除墓碑（移出总数）


class SubscriptionState(StrEnum):
    """VL 订阅轴（仅联动 MP / AVDB 发起与同步订阅状态，与资产轴正交）。"""
    NONE = "none"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    SOURCE_ERROR = "source_error"


class SourceRole(StrEnum):
    """接入来源四角色严格分离，禁止外部供源或集成源污染个人账本与播放选线。"""
    OWNED_MEDIA = "owned_media"        # 自有基本盘 Emby（支持多台 + 库级空间绑定，可随时更换）
    LEDGER_INDEX = "ledger_index"      # 记账索引源（115 索引 / 初始快照 / Trakt，只记账不可播）
    PROVIDER_STREAM = "provider_stream"  # 外部供源池（只借线路，不扫全库建账）
    INTEGRATION = "integration"        # 外部业务集成源（如 MoviePilot 订阅联动，非媒体源、不可播、不扫库）


class SyncDomain(StrEnum):
    """媒体库采集入口大域分流：film 内常规/午夜由 VL 自动归纳，av 硬隔离防漏。"""
    FILM = "film"
    AV = "av"
    IGNORE = "ignore"


class CensorEdition(StrEnum):
    """AV 资源版本马赛克/破解形态（版本层属性，驱动「有码进有码、无码破解进无码破解」）。"""
    CENSORED = "censored"
    UNCENSORED_CRACKED = "uncensored_cracked"
    UNCENSORED_LEAKED = "uncensored_leaked"
    UNCENSORED_NATIVE = "uncensored_native"
    UNKNOWN = "unknown"


class ZhSubType(StrEnum):
    """中文字幕形态（版本层正交维度，不占主分类名额）。"""
    HARDSUB_ZH = "hardsub_zh"
    SOFTSUB_ZH = "softsub_zh"
    AI_ZH = "ai_zh"
    NONE = "none"
    UNKNOWN = "unknown"


# 硬安全边界：Trakt 仅允许同步影视域，Space.AV 永久禁止外发 Trakt
TRAKT_ALLOWED_SPACES: frozenset[Space] = frozenset({Space.REGULAR, Space.MIDNIGHT})


class TimeProvenance(StrEnum):
    """观看时间出处：永不将 sync 伪造成真实观看时间。

    CLIENT_PLAYER 为客户端无关标准出处；VIDORA 保留仅用于向后兼容存量数据反序列化。
    """
    MANUAL = "manual"
    CLIENT_PLAYER = "client_player"
    VIDORA = "vidora"
    EMBY = "emby"
    TRAKT = "trakt"
    IMPORT = "import"
    DERIVED = "derived"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class AuthContext:
    user_id: str
    cred_type: CredentialType
    mode_scope: Space | None
    permission_version: int
    is_owner: bool = False
