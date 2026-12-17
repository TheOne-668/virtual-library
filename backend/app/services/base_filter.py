"""初始源隐藏的全局可见性过滤（v2.3.106）。

ORM 层 with_loader_criteria：只要查询涉及 Work 实体（含计数/列查询/get/联表），
只属于隐藏/已删源且不属于任何可见源的作品一律过滤，Web、播放器三地址、
搜索、计数、播放详情同口径。同步/导入/备份路径用 disable_base_filter() 豁免，
防隐藏作品被同步误判不存在而重复建片。无隐藏源时零开销直通。
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager

from sqlalchemy import select

from ..models.schema import BaseSource, WorkSourceMembership

_enabled: contextvars.ContextVar = contextvars.ContextVar("vl_base_filter", default=True)
_has_hidden = False


def set_has_hidden_source(value: bool) -> None:
    global _has_hidden
    _has_hidden = bool(value)


def has_hidden_source() -> bool:
    return _has_hidden


def base_filter_active() -> bool:
    return bool(_enabled.get()) and _has_hidden


@contextmanager
def disable_base_filter():
    token = _enabled.set(False)
    try:
        yield
    finally:
        _enabled.reset(token)


def hidden_work_ids_subquery():
    visible = (
        select(WorkSourceMembership.work_id)
        .join(BaseSource, BaseSource.id == WorkSourceMembership.base_source_id)
        .where(BaseSource.visible.is_(True), BaseSource.deleted_at.is_(None))
    )
    hidden = (
        select(WorkSourceMembership.work_id)
        .join(BaseSource, BaseSource.id == WorkSourceMembership.base_source_id)
        .where((BaseSource.visible.is_(False)) | (BaseSource.deleted_at.is_not(None)))
    )
    return hidden.where(WorkSourceMembership.work_id.not_in(visible))


def without_base_filter(fn):
    """装饰器：同步/导入/备份入口豁免隐藏过滤（防重复建片、备份不丢隐藏作品）。"""
    import functools

    @functools.wraps(fn)
    def _wrap(*args, **kwargs):
        with disable_base_filter():
            return fn(*args, **kwargs)

    return _wrap
