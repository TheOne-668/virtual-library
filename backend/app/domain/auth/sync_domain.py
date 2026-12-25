"""M1 库级采集大域分流与 Trakt 空间硬边界（纯领域逻辑，零外部依赖）。

核心分工：
- source_libraries.sync_domain ∈ {'film', 'av', 'ignore'}（NULL 继承 Source.default_sync_domain）
- film 域：常规/午夜完全交给 VL 两轴分类引擎自动归纳，绝不靠库名一刀切
- av 域：强制走 AV 身份解析与 /AV 空间，100% 阻断无番号 AV 泄漏进常规
- ignore 域：跳过家庭录像/测试库等，不入任何账本
"""
from __future__ import annotations

from app.domain.types import TRAKT_ALLOWED_SPACES, Space, SyncDomain


def resolve_library_sync_domain(
    source_default: str | SyncDomain | None,
    library_override: str | SyncDomain | None = None,
) -> SyncDomain:
    """解析某媒体库的生效采集大域：库级覆盖优先，缺省继承整服默认，非法值 fail-closed 降为 ignore。"""
    raw = library_override if library_override not in (None, "") else source_default
    if isinstance(raw, SyncDomain):
        return raw
    try:
        return SyncDomain(str(raw or "").strip().lower())
    except ValueError:
        return SyncDomain.IGNORE


def allowed_spaces_for_domain(sync_domain: SyncDomain) -> frozenset[Space]:
    if sync_domain == SyncDomain.FILM:
        return frozenset({Space.REGULAR, Space.MIDNIGHT})
    if sync_domain == SyncDomain.AV:
        return frozenset({Space.AV})
    return frozenset()


def assert_sync_domain_allows_space(sync_domain: SyncDomain, target_space: Space) -> None:
    """硬护栏：av 域产物绝不能落入 regular/midnight，film 域产物绝不能落入 av。"""
    allowed = allowed_spaces_for_domain(sync_domain)
    if target_space not in allowed:
        raise ValueError(
            f"采集大域 {sync_domain.value} 禁止写入空间 {target_space.value}"
        )


def assert_trakt_allowed(space: Space) -> None:
    """硬安全边界：Space.AV 永久禁止进入 Trakt 同步通道。"""
    if space not in TRAKT_ALLOWED_SPACES:
        raise PermissionError(f"空间 {space.value} 永久禁止外发至 Trakt")
