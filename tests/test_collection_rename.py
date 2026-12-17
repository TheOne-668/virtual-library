"""v2.3.100 片单改名：重名/保留名校验、现名放行、午夜标记判定。"""
import sys
import uuid

sys.path.insert(0, "/app")
import pytest
from fastapi import HTTPException

from app.api.v1.routes import _is_midnight_collection_name, _validate_playlist_name
from app.models.schema import Collection


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, cols, smart_items=None):
        self._cols = cols
        self._smart = smart_items or []

    def scalars(self, _stmt):
        return _Scalars(self._cols)

    def get(self, _model, key):
        if key == "smart_playlists" and self._smart:
            class _Row:
                value = {"items": self._smart}
            return _Row()
        return None


def _col(name):
    c = Collection(name=name, description="")
    c.collection_id = uuid.uuid4()
    return c


def test_ok_and_trim():
    s = _FakeSession([_col("私藏反差神作")])
    assert _validate_playlist_name(s, "  周末片单 ") == "周末片单"


def test_duplicate_custom_and_smart():
    s = _FakeSession([_col("私藏反差神作")],
                     smart_items=[{"id": "abc", "name": "港台高分"}])
    with pytest.raises(HTTPException):
        _validate_playlist_name(s, "私藏反差神作")
    with pytest.raises(HTTPException):
        _validate_playlist_name(s, "港台高分")
    # 排除自身后可保留现名（智能调参数场景）
    assert _validate_playlist_name(s, "港台高分", exclude_smart_id="abc") == "港台高分"


def test_reserved_and_prefix():
    s = _FakeSession([])
    for bad in ("电影", "我的片单", "订阅中心", "情色高分精选", "高分未看", ""):
        with pytest.raises(HTTPException):
            _validate_playlist_name(s, bad)


def test_current_name_passthrough():
    s = _FakeSession([_col("电影")])
    assert _validate_playlist_name(s, "电影", current_name="电影") == "电影"


def test_midnight_marker():
    assert _is_midnight_collection_name("午夜 · 大陆风月合集")
    assert _is_midnight_collection_name("情欲精选")
    assert not _is_midnight_collection_name("大陆风月合集")
