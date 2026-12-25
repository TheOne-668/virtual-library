"""Virtual Library 永久数据模型（v1.0.0-p1）。

核心铁律：
1. 内部永久 work_id 与外部 ID（TMDB/IMDb/Douban/Emby）解耦，收藏/片单/观看记录只绑 work_id。
2. 只增不减：任何外服删片或取消收藏永不自动删除，仅标记 stale；手动删除进三级墓碑防回流。
3. size_bytes / bitrate 全用 BigInteger，杜绝 32 位 2.14GB 溢出。
4. 逐入口 resource_versions 完整保留，不压扁；Work 保留派生汇总字段支持 23 万条级毫秒分页。
"""
import uuid
from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

JSONB_ = JSONB().with_variant(JSON, "sqlite")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()


class Base(DeclarativeBase):
    pass


class Work(Base):
    __tablename__ = "works"
    __table_args__ = (
        Index("ix_works_cat_type_seen", "primary_category", "media_type", "last_seen_at"),
        Index("ix_works_tmdb_type", "tmdb_id", "media_type"),
    )
    work_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    media_type: Mapped[str] = mapped_column(String(16), index=True)  # movie | tv
    canonical_title: Mapped[str] = mapped_column(String(512), default="", index=True)
    original_title: Mapped[str] = mapped_column(String(512), default="")
    sort_title: Mapped[str] = mapped_column(String(512), default="", index=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    overview: Mapped[str] = mapped_column(Text, default="")
    poster_path: Mapped[str] = mapped_column(String(1024), default="")
    backdrop_path: Mapped[str] = mapped_column(String(1024), default="")
    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    genres: Mapped[list] = mapped_column(JSONB_, default=list)
    origin_country: Mapped[list] = mapped_column(JSONB_, default=list)
    meta_json: Mapped[dict] = mapped_column(JSONB_, default=dict)  # critic_rating/official_rating/premiere_date/status/runtime_ticks/taglines/studios/people
    tmdb_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    imdb_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    douban_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    identity_status: Mapped[str] = mapped_column(String(16), default="provisional")  # confirmed | provisional | conflict

    # 自动二级分类（彻底摆脱手动建库）
    primary_category: Mapped[str] = mapped_column(String(64), default="未分类", index=True)
    category_source: Mapped[str] = mapped_column(String(16), default="auto")  # auto | library | manual
    category_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    # v2.5.77 两轴分类：内容状态与审核状态分离，REVIEW 不进 primary_category
    classification_state: Mapped[str] = mapped_column(String(16), default="normal", index=True)  # normal | midnight
    review_status: Mapped[str] = mapped_column(String(16), default="confirmed", index=True)  # confirmed | pending
    classification_evidence: Mapped[dict] = mapped_column(JSONB_, default=dict)
    # v2.5.77 观看时间出处：emby | trakt | manual | vidora | import | derived | unknown
    last_played_source: Mapped[str] = mapped_column(String(32), default="")
    # 手动锁定二级地区（韩国/日本/港台/大陆/东南亚/欧美/其他）；空=按自动地区判定
    sub_category: Mapped[str] = mapped_column(String(64), default="")

    # 派生汇总（加速 Emby 协议层与海报墙分页）
    asset_status: Mapped[str] = mapped_column(String(32), default="owned", index=True)  # owned | intent | suspected_missing
    best_quality: Mapped[str] = mapped_column(String(128), default="")
    season_count: Mapped[int] = mapped_column(Integer, default=0)
    episode_count: Mapped[int] = mapped_column(Integer, default=0)
    intake_tags: Mapped[list] = mapped_column(JSONB_, default=list)
    emby_primary_item_id: Mapped[str] = mapped_column(String(128), default="")
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_played: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    playback_position_ticks: Mapped[int] = mapped_column(BigInteger, default=0)
    last_played_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    # 个人评分与重刷体系（对齐实库 double precision，兼容 1~10 整数与半星分）
    personal_rating: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    # 个人评分最后修改时刻（v2.5.26）：与 Trakt rated_at 比新旧，最新修改为准；清分也更新
    personal_rating_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rewatch_worthy: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    rewatch_count: Mapped[int] = mapped_column(Integer, default=0)
    personal_tags: Mapped[list] = mapped_column(JSONB_, default=list)
    personal_note: Mapped[str] = mapped_column(Text, default="")
    # M0 ORM 对齐：补齐实库已存在但旧 ORM 遗漏的 personal_review 列
    personal_review: Mapped[str] = mapped_column(Text, default="")
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    merged_into_work_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("works.work_id"), nullable=True
    )
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ExternalId(Base):
    __tablename__ = "external_ids"
    __table_args__ = (
        UniqueConstraint("provider", "provider_scope", "external_id", "source_key", name="uq_external_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    provider: Mapped[str] = mapped_column(String(32), index=True)  # tmdb | imdb | douban | emby
    provider_scope: Mapped[str] = mapped_column(String(32), default="")  # movie | tv | ""
    external_id: Mapped[str] = mapped_column(String(128), index=True)
    source_key: Mapped[str] = mapped_column(String(128), default="")
    is_primary: Mapped[bool] = mapped_column(Boolean, default=True)
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Episode(Base):
    __tablename__ = "episodes"
    __table_args__ = (UniqueConstraint("work_id", "season_number", "episode_number", name="uq_episode"),)
    episode_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    season_number: Mapped[int] = mapped_column(Integer)
    episode_number: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(512), default="")
    overview: Mapped[str] = mapped_column(Text, default="")
    meta_json: Mapped[dict] = mapped_column(JSONB_, default=dict)  # premiere_date/community_rating/runtime_ticks
    best_quality: Mapped[str] = mapped_column(String(128), default="")
    is_played: Mapped[bool] = mapped_column(Boolean, default=False)
    playback_position_ticks: Mapped[int] = mapped_column(BigInteger, default=0)
    last_played_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_played_source: Mapped[str] = mapped_column(String(32), default="")
    identity_status: Mapped[str] = mapped_column(String(16), default="provisional")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Source(Base):
    __tablename__ = "sources"
    source_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    kind: Mapped[str] = mapped_column(String(32), default="emby")  # emby | emby_favorites | mp | trakt | douban | imdb
    # M1/V3.1：来源四角色（owned_media 基本盘 / ledger_index 记账索引 / provider_stream 供源池 / integration 外部业务集成）
    role: Mapped[str] = mapped_column(String(32), default="owned_media")
    # M1：整服默认采集大域（film 影视域 / av AV 域 / ignore 忽略），单库可覆盖
    default_sync_domain: Mapped[str] = mapped_column(String(16), default="film")
    name: Mapped[str] = mapped_column(String(128), unique=True)
    base_url: Mapped[str] = mapped_column(String(512), default="")
    secret_ref: Mapped[str] = mapped_column(String(128), default="env:EMBY_NEW_APIKEY")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # V3.1 (P1-8)：显式分离扫描能力、播放选线能力与默认基本盘标记
    scan_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    playback_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default_base: Mapped[bool] = mapped_column(Boolean, default=False)
    config_json: Mapped[dict] = mapped_column(JSONB_, default=dict)
    health_status: Mapped[str] = mapped_column(String(32), default="unknown")
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SourceLibrary(Base):
    __tablename__ = "source_libraries"
    __table_args__ = (UniqueConstraint("source_id", "emby_library_id", name="uq_source_library"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.source_id"), index=True)
    emby_library_id: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(256), default="")
    collection_type: Mapped[str] = mapped_column(String(64), default="")
    # M1：库级采集大域覆盖（NULL = 继承 Source.default_sync_domain；显式 film | av | ignore）
    sync_domain: Mapped[str | None] = mapped_column(String(16), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_complete_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ResourceVersion(Base):
    __tablename__ = "resource_versions"
    __table_args__ = (
        UniqueConstraint("source_id", "emby_item_id", "media_source_id", name="uq_resource_version"),
        Index("ix_rv_work_avail", "work_id", "availability"),
    )
    resource_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.source_id"), index=True)
    source_library_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("source_libraries.id"), nullable=True)
    emby_item_id: Mapped[str] = mapped_column(String(128), index=True)
    emby_series_id: Mapped[str] = mapped_column(String(128), default="")
    media_source_id: Mapped[str] = mapped_column(String(256), default="")
    work_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("works.work_id"), nullable=True, index=True)
    path_hash: Mapped[str] = mapped_column(String(64), default="")
    file_name: Mapped[str] = mapped_column(String(1024), default="")
    container: Mapped[str] = mapped_column(String(32), default="")
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    bitrate: Mapped[int] = mapped_column(BigInteger, default=0)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    video_codec: Mapped[str] = mapped_column(String(32), default="")
    dynamic_range: Mapped[str] = mapped_column(String(32), default="SDR")
    source_type: Mapped[str] = mapped_column(String(32), default="")
    # M3：AV 版本层属性（剥离 -C/-U/-UC 后下沉版本层，驱动有码/无码破解精准分流）
    censor_edition: Mapped[str] = mapped_column(String(32), default="unknown")  # censored | uncensored_cracked | uncensored_leaked | uncensored_native | unknown
    zh_sub_type: Mapped[str] = mapped_column(String(32), default="unknown")  # hardsub_zh | softsub_zh | ai_zh | none | unknown
    high_bitrate: Mapped[bool] = mapped_column(Boolean, default=False)
    quality_signals: Mapped[dict] = mapped_column(JSONB_, default=dict)
    audio_summary: Mapped[dict] = mapped_column(JSONB_, default=dict)
    subtitle_summary: Mapped[dict] = mapped_column(JSONB_, default=dict)
    emby_date_created: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    missing_streak: Mapped[int] = mapped_column(Integer, default=0)
    availability: Mapped[str] = mapped_column(String(32), default="current", index=True)
    provenance: Mapped[str] = mapped_column(String(32), default="emby_observed")
    raw_hash: Mapped[str] = mapped_column(String(64), default="")


class ResourceEpisodeLink(Base):
    __tablename__ = "resource_episode_links"
    __table_args__ = (UniqueConstraint("resource_id", "episode_id", name="uq_resource_episode"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    resource_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("resource_versions.resource_id"), index=True)
    episode_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("episodes.episode_id"), index=True)
    link_type: Mapped[str] = mapped_column(String(32), default="primary")
    part_number: Mapped[int | None] = mapped_column(Integer, nullable=True)


class IntakeRecord(Base):
    """多端收藏/入库轨迹：记录每部作品来自哪些入口（Vidora收藏/MP订阅/Emby/Trakt/豆瓣/IMDb）。"""
    __tablename__ = "intake_records"
    __table_args__ = (UniqueConstraint("work_id", "intake_kind", "intake_key", name="uq_intake_record"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    intake_kind: Mapped[str] = mapped_column(String(32), index=True)  # emby_library | emby_favorite | vidora_favorite | mp_subscribe | trakt | douban | imdb | manual
    intake_key: Mapped[str] = mapped_column(String(256), default="")
    label: Mapped[str] = mapped_column(String(256), default="")
    detail: Mapped[dict] = mapped_column(JSONB_, default=dict)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Tombstone(Base):
    __tablename__ = "tombstones"
    tombstone_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    scope: Mapped[str] = mapped_column(String(16))  # work | episode | resource
    work_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("works.work_id"), nullable=True, index=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("episodes.episode_id"), nullable=True)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("resource_versions.resource_id"), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    # v2.5.22 ARCH-06/RULE-01：批量墓碑快照字段（路由早已传、模型缺失致批量删除必报错）
    media_type: Mapped[str] = mapped_column(String(16), default="")
    title_snapshot: Mapped[str] = mapped_column(String(512), default="")
    year_snapshot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # v2.5.77 墓碑身份指纹：换服/无 TMDB 新身份重导入也拦截
    tmdb_snapshot: Mapped[str] = mapped_column(String(64), default="", index=True)
    imdb_snapshot: Mapped[str] = mapped_column(String(64), default="", index=True)
    identity_fingerprint: Mapped[str] = mapped_column(String(256), default="", index=True)
    actor: Mapped[str] = mapped_column(String(64), default="owner")
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    restored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    restored_by: Mapped[str] = mapped_column(String(64), default="")


class SyncRunStatus(StrEnum):
    """sync_runs.status 唯一枚举（v2.5.47 统一：旧 mp_sync 写 success、
    sync_engine 写 succeeded，同表两口径；存量 success 行保留可读，
    新写入一律走本枚举）。"""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class SyncRun(Base):
    __tablename__ = "sync_runs"
    __table_args__ = (Index("ix_sync_runs_started_at", "started_at"),)
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    source_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("sources.source_id"), nullable=True)
    trigger: Mapped[str] = mapped_column(String(32), default="manual")
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(32), default=SyncRunStatus.RUNNING.value)
    complete: Mapped[bool] = mapped_column(Boolean, default=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    counts: Mapped[dict] = mapped_column(JSONB_, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")


class SyncLibraryRun(Base):
    __tablename__ = "sync_library_runs"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sync_runs.run_id"), index=True)
    library_name: Mapped[str] = mapped_column(String(256), default="")
    expected: Mapped[int] = mapped_column(Integer, default=0)
    received: Mapped[int] = mapped_column(Integer, default=0)
    complete: Mapped[bool] = mapped_column(Boolean, default=False)
    counts: Mapped[dict] = mapped_column(JSONB_, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")


class IdentityReview(Base):
    __tablename__ = "identity_review_queue"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    detail: Mapped[dict] = mapped_column(JSONB_, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    actor: Mapped[str] = mapped_column(String(64), default="system")
    detail: Mapped[dict] = mapped_column(JSONB_, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LegacyImportMap(Base):
    __tablename__ = "legacy_import_map"
    entry_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    work_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("works.work_id"), nullable=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("episodes.episode_id"), nullable=True)
    batch: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SubscriptionIntent(Base):
    __tablename__ = "subscription_intents"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    work_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("works.work_id"), nullable=True)
    tmdb_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    media_type: Mapped[str] = mapped_column(String(16), default="")
    status: Mapped[str] = mapped_column(String(32), default="")
    detail: Mapped[dict] = mapped_column(JSONB_, default=dict)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Favorite(Base):
    __tablename__ = "favorites"
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), primary_key=True)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Collection(Base):
    __tablename__ = "collections"
    collection_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    # 多用户（v2.4.15）：NULL = 超级管理员存量片单；其余用户片单记 owner，互不可见
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(256))
    description: Mapped[str] = mapped_column(Text, default="")
    # M0 ORM 对齐：补齐实库已存在但旧 ORM 遗漏的 kind / rule_json 列
    kind: Mapped[str] = mapped_column(String(32), default="manual")
    rule_json: Mapped[dict] = mapped_column(JSONB_, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class CollectionItem(Base):
    __tablename__ = "collection_items"
    __table_args__ = (UniqueConstraint("collection_id", "work_id", name="uq_collection_item"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    collection_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("collections.collection_id"), index=True)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class WatchState(Base):
    __tablename__ = "watch_state"
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), default="unwatched")
    progress_seconds: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WatchEvent(Base):
    __tablename__ = "watch_events"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    # 多用户（v2.4.15）：NULL = 超级管理员存量事件；其余用户事件记 user_id
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("episodes.episode_id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(32))
    detail: Mapped[dict] = mapped_column(JSONB_, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PosterCache(Base):
    __tablename__ = "poster_cache"
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), default="")
    path: Mapped[str] = mapped_column(String(1024), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AppState(Base):
    __tablename__ = "app_state"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONB_, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class BaseSource(Base):
    """基本盘构成源登记（v2.3.106 初始源叠加基本盘，老板定）。

    role=initial：当前库冻结快照，可隐藏/删除；role=base：持续同步的基本盘源
    （Emby 服或 Trakt Collection）。稳定 source_key，改名只改显示名。
    删除留 deleted_at 墓碑，成员名单保留作审计、防同步加回。
    """

    __tablename__ = "base_sources"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    source_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(256), default="")
    kind: Mapped[str] = mapped_column(String(32), default="none")  # initial_snapshot | emby | trakt_collection | none
    role: Mapped[str] = mapped_column(String(16), default="base")  # initial | base
    visible: Mapped[bool] = mapped_column(Boolean, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    ref_source_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sources.source_id"), nullable=True
    )
    config_json: Mapped[dict] = mapped_column(JSONB_, default=dict)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WorkSourceMembership(Base):
    """作品在某个基本盘构成源里的成员资格：一部作品在几个源里就有几行。

    真正基本盘 = 可见源成员的并集（按内部 work_id 去重，只显示一部）。
    """

    __tablename__ = "work_source_membership"
    __table_args__ = (
        UniqueConstraint("work_id", "base_source_id", name="uq_work_source_membership"),
        Index("ix_wsm_source", "base_source_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    base_source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("base_sources.id"), index=True)
    external_ref: Mapped[str] = mapped_column(String(256), default="")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class VlUser(Base):
    """多用户账户（v2.4.15；v2.4.17 三级权限，老板定）。

    超级管理员唯一（现有 TheOne），存量个人数据归超级管理员不迁移；管理员管普通
    用户与日常同步配置、不能动超级管理员；管理员与普通用户个人数据走 overlay 隔离。
    密码只存 PBKDF2 哈希，不可查看原文，只能重设（老板 2026-12-16 定）。
    """

    __tablename__ = "vl_users"
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    password_hash: Mapped[str] = mapped_column(String(256), default="")
    role: Mapped[str] = mapped_column(String(16), default="user")  # super_admin | admin | user
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # M1：撤权水位版本号，每次收回授权/改密/全局撤权递增，缓存按版本即刻失效
    permission_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class VlSession(Base):
    """登录会话（Web cookie / 播放器 AccessToken 共用）：只存 token 的 sha256。"""

    __tablename__ = "vl_sessions"
    __table_args__ = (
        CheckConstraint(
            "mode_scope IS NULL OR mode_scope IN ('regular', 'midnight', 'av')",
            name="ck_vl_sessions_mode_scope",
        ),
    )
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="web")  # web | emby
    # M1：单空间 scope（新签发必填 regular|midnight|av；NULL 仅兼容存量未迁移会话并由严格校验拦截）
    mode_scope: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    permission_version: Mapped[int] = mapped_column(Integer, default=1)
    device: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserModeGrant(Base):
    """M1 三空间显式授权表（无第四 full scope）。"""

    __tablename__ = "user_mode_grants"
    __table_args__ = (
        CheckConstraint("mode IN ('regular', 'midnight', 'av')", name="ck_user_mode_grants_mode"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), primary_key=True)
    can_read: Mapped[bool] = mapped_column(Boolean, default=True)
    can_write_state: Mapped[bool] = mapped_column(Boolean, default=True)
    can_play: Mapped[bool] = mapped_column(Boolean, default=True)
    can_export: Mapped[bool] = mapped_column(Boolean, default=False)
    login_alias: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 可选：分空间独立登录用户名
    space_password_hash: Mapped[str | None] = mapped_column(String(256), nullable=True)  # 可选：分空间独立锁密码哈希
    space_permission_version: Mapped[int] = mapped_column(Integer, default=1)  # 分空间撤权水位（改锁只踢本空间）
    granted_by: Mapped[str] = mapped_column(String(64), default="system")
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApiToken(Base):
    """M1 单空间 API 凭据（标量 mode_scope，无数组、无 full、无通配）。"""

    __tablename__ = "api_tokens"
    __table_args__ = (
        CheckConstraint("mode_scope IN ('regular', 'midnight', 'av')", name="ck_api_tokens_mode_scope"),
        Index("ix_api_tokens_user_mode", "user_id", "mode_scope"),
    )
    token_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), index=True)
    mode_scope: Mapped[str] = mapped_column(String(16), nullable=False)
    purpose: Mapped[str] = mapped_column(String(128), default="client")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    permission_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AdminToken(Base):
    """M1 物理独立的管理凭据（仅限 /api/admin/*，禁止播放与个人状态写）。"""

    __tablename__ = "admin_tokens"
    token_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), index=True)
    purpose: Mapped[str] = mapped_column(String(128), default="admin")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    permission_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserWorkState(Base):
    """全员单轨（含超管）对一部作品的个人状态权威表（收藏/评分/已看/进度/手动锁/诚实三时间）。"""

    __tablename__ = "user_work_state"
    __table_args__ = (Index("ix_uws_user_fav", "user_id", "is_favorite"),)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), primary_key=True)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), primary_key=True, index=True)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False)
    favorite_intent: Mapped[str] = mapped_column(String(16), default="")  # want | loved
    favorite_suppressed: Mapped[bool] = mapped_column(Boolean, default=False)
    is_played: Mapped[bool] = mapped_column(Boolean, default=False)
    playback_position_ticks: Mapped[int] = mapped_column(BigInteger, default=0)
    last_played_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # M2：手动锁 + 诚实三时间（真实观看 / 真实 ticks 变动观测 / 同步元数据）
    manual_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    manual_locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_played_source: Mapped[str] = mapped_column(String(32), default="")
    watched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    personal_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    personal_rating_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rewatch_worthy: Mapped[bool] = mapped_column(Boolean, default=False)
    rewatch_count: Mapped[int] = mapped_column(Integer, default=0)
    personal_tags: Mapped[list] = mapped_column(JSONB_, default=list)
    personal_note: Mapped[str] = mapped_column(Text, default="")
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    queue_manual: Mapped[bool] = mapped_column(Boolean, default=False)
    queue_override: Mapped[str] = mapped_column(String(16), default="")  # dismissed | snoozed
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class UserEpisodeState(Base):
    """全员单轨（含超管）单集已看/进度/手动锁与诚实三时间权威表。"""

    __tablename__ = "user_episode_state"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), primary_key=True)
    episode_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("episodes.episode_id"), primary_key=True, index=True)
    is_played: Mapped[bool] = mapped_column(Boolean, default=False)
    playback_position_ticks: Mapped[int] = mapped_column(BigInteger, default=0)
    last_played_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    manual_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    manual_locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_played_source: Mapped[str] = mapped_column(String(32), default="")
    watched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class FavoriteSuppression(Base):
    """M2 收藏取消持续抑制（与墓碑分离：不删账本，只阻止自动同步/评分≥8 复活收藏）。"""

    __tablename__ = "favorite_suppressions"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), primary_key=True)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), primary_key=True, index=True)
    reason: Mapped[str] = mapped_column(String(64), default="manual_unfavorite")
    suppressed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlaybackEvent(Base):
    """M2 幂等播放与个人状态事件审计日志（防重放、防回声、记录手动锁拒绝）。"""

    __tablename__ = "playback_events"
    __table_args__ = (Index("ix_pe_user_work_created", "user_id", "work_id", "created_at"),)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), index=True)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("episodes.episode_id"), nullable=True, index=True)
    source_kind: Mapped[str] = mapped_column(String(32), default="emby")  # manual | client_player | emby | trakt | vidora(compat)
    client_kind: Mapped[str] = mapped_column(String(32), default="emby_gateway")  # emby_gateway | web_ui | native_client | sync_worker
    action: Mapped[str] = mapped_column(String(32), default="progress")  # progress | played | unplayed | favorite | unfavorite
    ticks: Mapped[int] = mapped_column(BigInteger, default=0)
    is_played: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    origin_event_id: Mapped[str] = mapped_column(String(128), default="")
    outcome: Mapped[str] = mapped_column(String(32), default="applied")  # applied | rejected_manual_lock | echo_verified | stale | duplicate
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserWorkProjection(Base):
    """M2 写时维护的“一剧一条”读投影表（Emby Resume 与 Web 观看队列唯一查询源）。"""

    __tablename__ = "user_work_projection"
    __table_args__ = (
        Index("ix_uwp_user_space_resume", "user_id", "space", "in_resume", "resume_sort_at"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), primary_key=True)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), primary_key=True, index=True)
    space: Mapped[str] = mapped_column(String(16), default="regular")  # regular | midnight | av
    in_resume: Mapped[bool] = mapped_column(Boolean, default=False)
    resume_episode_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("episodes.episode_id"), nullable=True)
    resume_ticks: Mapped[int] = mapped_column(BigInteger, default=0)
    resume_sort_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    watch_state: Mapped[str] = mapped_column(String(16), default="unwatched")  # unwatched | watching | watched
    favorite_state: Mapped[str] = mapped_column(String(16), default="none")  # none | want | loved
    watched_episode_count: Mapped[int] = mapped_column(Integer, default=0)
    total_episode_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SyncOutbox(Base):
    """M2 PG Outbox 外推队列：支持 SKIP LOCKED 异步消费与强制 GET 回读验真。"""

    __tablename__ = "sync_outbox"
    __table_args__ = (Index("ix_outbox_status_next", "status", "next_retry_at"),)
    outbox_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    target_source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.source_id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), index=True)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("episodes.episode_id"), nullable=True)
    action_type: Mapped[str] = mapped_column(String(32), default="push_progress")  # push_progress | push_played | push_unplayed
    payload_json: Mapped[dict] = mapped_column(JSONB_, default=dict)
    origin_event_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)  # pending | sent | verified | verify_failed | read_only_source | dead_letter
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_readback_json: Mapped[dict] = mapped_column(JSONB_, default=dict)
    last_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class PlaybackRoutingLog(Base):
    """M2 播放选线与故障切换审计表（绝不静默冒充用户所选线路）。"""

    __tablename__ = "playback_routing_logs"
    __table_args__ = (Index("ix_prl_user_work_played", "user_id", "work_id", "played_at"),)
    log_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("vl_users.user_id"), index=True)
    space: Mapped[str] = mapped_column(String(16), default="regular")
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    episode_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("episodes.episode_id"), nullable=True)
    requested_line: Mapped[str] = mapped_column(String(256), default="")
    actual_line: Mapped[str] = mapped_column(String(256), default="")
    is_fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    fallback_reason: Mapped[str] = mapped_column(String(256), default="")
    result: Mapped[str] = mapped_column(String(32), default="ok")  # ok | failed
    played_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AvWorkMeta(Base):
    """M3 AV 独立域作品扩展元信息（公共头 Works + AV 扩展表，一作一账不分裂）。"""

    __tablename__ = "av_work_meta"
    __table_args__ = (
        Index("ix_avm_canonical_code", "canonical_code"),
        Index("ix_avm_creator_group", "creator_group"),
    )
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), primary_key=True)
    identity_track: Mapped[str] = mapped_column(String(32), default="strict_code")  # strict_code | episodic | western_scene | uncoded_fingerprint
    canonical_code: Mapped[str] = mapped_column(String(128), default="")
    actresses: Mapped[list] = mapped_column(JSONB_, default=list)
    studio: Mapped[str] = mapped_column(String(128), default="")
    series_name: Mapped[str] = mapped_column(String(256), default="")
    release_date: Mapped[str] = mapped_column(String(32), default="")
    is_episodic: Mapped[bool] = mapped_column(Boolean, default=False)
    creator_group: Mapped[str] = mapped_column(String(128), default="")  # 碎片小视频创作者/主播/目录聚合合集键
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    primary_av_category: Mapped[str] = mapped_column(String(64), default="有码")
    version_categories: Mapped[list] = mapped_column(JSONB_, default=list)  # 版本驱动的多分类（如 ["有码", "无码破解", "VR专区"]）
    av_tags: Mapped[list] = mapped_column(JSONB_, default=list)  # V3.1 多标签（VR / FC2 / 中文字幕 / 无码破解 等）
    has_zh_sub: Mapped[bool] = mapped_column(Boolean, default=False)
    is_playable: Mapped[bool] = mapped_column(Boolean, default=False)  # 自有基本盘/外部 AV 供源服为 True，115 仅索引恒 False
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AvWorkIdentifier(Base):
    """V3.5 AV 跨服统一标识索引表（一作多键：norm_code / raw_code / dmm_cid / javdb_id / fc2_id / western_scene / episodic_key）。"""

    __tablename__ = "av_work_identifiers"
    __table_args__ = (
        UniqueConstraint("id_type", "id_value", name="uq_av_work_identifier"),
        Index("ix_avi_work_id", "work_id"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    id_type: Mapped[str] = mapped_column(String(32))  # norm_code | raw_code | dmm_cid | javdb_id | fc2_id | western_scene | episodic_key
    id_value: Mapped[str] = mapped_column(String(160))
    confidence: Mapped[float] = mapped_column(Float, default=0.95)
    source_kind: Mapped[str] = mapped_column(String(32), default="filename_rule")  # manual | avdb | emby_provider_id | filename_rule
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FileFingerprint(Base):
    """M3 无番号资产（探花/私拍/主播）三层指纹表：gcid > 体积+时长+去噪标题哈希 > source:item 兜底。"""

    __tablename__ = "file_fingerprints"
    __table_args__ = (
        Index("ix_ff_gcid", "gcid"),
        Index("ix_ff_norm_hash", "norm_title_hash"),
        Index("ix_ff_source_item", "source_item_key"),
    )
    fingerprint_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("resource_versions.resource_id"), nullable=True)
    gcid: Mapped[str] = mapped_column(String(64), default="")
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    norm_title_hash: Mapped[str] = mapped_column(String(64), default="")
    source_item_key: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ClassificationDecision(Base):
    """M3 多源分类决策事实表（记录多源证据与人工锁，驱动主分类投影）。"""

    __tablename__ = "classification_decisions"
    __table_args__ = (Index("ix_cd_work_space", "work_id", "space"),)
    decision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    work_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("works.work_id"), index=True)
    space: Mapped[str] = mapped_column(String(16), default="regular")
    source_kind: Mapped[str] = mapped_column(String(32), default="auto_rule")  # auto_rule | source_library | manual_single | manual_batch
    category: Mapped[str] = mapped_column(String(64), default="")
    confidence: Mapped[float] = mapped_column(Float, default=0.8)
    evidence_json: Mapped[dict] = mapped_column(JSONB_, default=dict)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    decision_status: Mapped[str] = mapped_column(String(32), default="confirmed")  # pending | conflict_pending | confirmed | undone
    previous_space: Mapped[str] = mapped_column(String(16), default="")
    previous_category: Mapped[str] = mapped_column(String(64), default="")
    reviewed_by: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProviderRequestHourly(Base):
    """供源 Emby API 请求小时桶统计（v2.4.53）：按源×小时×端点聚合，持久化防狂刷无账。

    只记计数/状态分类/延迟，不记 URL 查询串、不记任何凭据。bucket_hour 为 UTC 整点。
    """

    __tablename__ = "provider_request_hourly"
    __table_args__ = (Index("ix_prh_bucket", "bucket_hour"),)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.source_id"), primary_key=True)
    bucket_hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(32), primary_key=True)  # items|episodes|playback_info|search|test|relogin
    total: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[int] = mapped_column(Integer, default=0)
    auth_error: Mapped[int] = mapped_column(Integer, default=0)  # 401/403
    client_error: Mapped[int] = mapped_column(Integer, default=0)  # 其他 4xx
    server_error: Mapped[int] = mapped_column(Integer, default=0)  # 5xx
    network_error: Mapped[int] = mapped_column(Integer, default=0)
    timeout_error: Mapped[int] = mapped_column(Integer, default=0)
    latency_sum_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    latency_max_ms: Mapped[int] = mapped_column(Integer, default=0)
    last_status: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(String(240), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ProviderCircuitState(Base):
    """供源熔断状态（v2.4.53）：token 失效连续 401 熔断退避，跨 app/worker 进程共享。"""

    __tablename__ = "provider_circuit_state"
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.source_id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), default="closed")  # closed|open|half_open
    reason: Mapped[str] = mapped_column(String(32), default="")  # auth|server|network|manual
    consecutive_auth_failures: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    open_count: Mapped[int] = mapped_column(Integer, default=0)
    open_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    probe_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_auth_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(String(240), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ProviderLineStatus(Base):
    """供源线路级状态（v2.4.63）：每源每线最近结果，定位哪条线路有问题。

    只存脱敏线路名与状态分类，不存完整 URL/凭据。
    """

    __tablename__ = "provider_line_status"
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.source_id"), primary_key=True)
    line_key: Mapped[str] = mapped_column(String(32), primary_key=True)  # md5(url)[:10]
    label: Mapped[str] = mapped_column(String(128), default="")
    last_status: Mapped[int] = mapped_column(Integer, default=0)
    last_category: Mapped[str] = mapped_column(String(32), default="")  # ok|auth_error|server_error|timeout_error|network_error|client_error
    last_error: Mapped[str] = mapped_column(String(240), default="")
    last_latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ProviderLineHourly(Base):
    """供源逐线小时计数（v2.4.71）：与 ProviderRequestHourly 同窗口口径对账。

    线路状态表 ProviderLineStatus 是累计值、与所选时段 total 口径不同，曾致
    「逐线共 X 次」与卡面请求数对不上；本表按源×小时桶×线路记 total/ok/errors，
    overview 的 lines 改为窗口内计数，差额以未归线呈现使对账闭合。
    只存脱敏线路名与计数，不存完整 URL/凭据。bucket_hour 为 UTC 整点。
    create_all 自动建表，兼容旧库（历史请求无逐线小时数据，计入未归线）。
    """

    __tablename__ = "provider_line_hourly"
    __table_args__ = (Index("ix_plh_bucket", "bucket_hour"),)
    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sources.source_id"), primary_key=True)
    bucket_hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    line_key: Mapped[str] = mapped_column(String(32), primary_key=True)  # md5(url)[:10]
    label: Mapped[str] = mapped_column(String(128), default="")
    total: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    auth_error: Mapped[int] = mapped_column(Integer, default=0)
    server_error: Mapped[int] = mapped_column(Integer, default=0)
    latency_sum_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
