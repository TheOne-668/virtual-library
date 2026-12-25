"""V3 四类标准扩展协议（adapters/protocols.py）。

后续新增来源、新识别规则、新分类器或新虚拟视图时，仅需实现对应 Protocol
并在装配层注册，不得反向入侵 domain 核心或网关主路由。
"""
from __future__ import annotations

from typing import Any, Iterable, Protocol, Sequence, runtime_checkable

from app.domain.types import Space, WorkKind


@runtime_checkable
class SourceAdapter(Protocol):
    """外部来源适配器协议（Emby / MP / AVDB / mdc-ng / 115 索引 / Trakt）。"""

    source_kind: str

    def health_probe(self) -> dict[str, Any]:
        """扫描前健康探针：返回 ok、item_count_estimate、error 等。"""
        ...

    def fetch_items(self, checkpoint: str | None = None) -> Iterable[dict[str, Any]]:
        """幂等拉取标准化条目流。"""
        ...


@runtime_checkable
class IdentityResolver(Protocol):
    """作品/资源身份识别协议（TMDB/IMDb/TVDB/规范化番号/无番号指纹）。"""

    def resolve_keys(self, raw_item: dict[str, Any], kind: WorkKind) -> dict[str, str]:
        """提取可用于唯一匹配的外部键或稳定指纹，禁止仅凭标题返回高置信键。"""
        ...


@runtime_checkable
class ClassificationRule(Protocol):
    """多源分类判定规则协议（产出候选 ClassificationDecision，不直接覆写人工锁）。"""

    rule_version: str

    def evaluate(self, raw_item: dict[str, Any]) -> dict[str, Any]:
        """返回 space、primary_category、sub_category、confidence 与 evidence。"""
        ...


@runtime_checkable
class VirtualLibraryView(Protocol):
    """虚拟媒体库投影输出协议（面向 Vidora / Emby 兼容客户端）。"""

    space: Space

    def list_views(self, user_id: str) -> Sequence[dict[str, Any]]:
        """返回该空间授权可见的虚拟媒体库视图列表。"""
        ...
