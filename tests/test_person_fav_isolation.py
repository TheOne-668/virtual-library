"""人物收藏三档隔离 + 挂载主机校验单测（v2.3.71）。"""
from app.db.session import filter_favorite_persons, person_fav_scope
from app.services.runtime_config import _validate
import pytest

ITEMS=[{"name":"沈腾"},{"name":"文章","scope":"regular"},{"name":"午夜演员","scope":"midnight"}]

def test_scope_default_regular():
    assert person_fav_scope({"name":"x"})=="regular"
    assert person_fav_scope({"scope":"midnight"})=="midnight"

def test_filter_modes():
    assert [p["name"] for p in filter_favorite_persons(ITEMS,"exclude")]==["沈腾","文章"]
    assert [p["name"] for p in filter_favorite_persons(ITEMS,"only")]==["午夜演员"]
    assert len(filter_favorite_persons(ITEMS,"all"))==3
    assert len(filter_favorite_persons(ITEMS))==3

def test_mount_host_validate():
    assert _validate("mount_lan_host","192.168.1.100:18097")=="192.168.1.100:18097"
    assert _validate("mount_tailscale_host","")==""
    with pytest.raises(ValueError):
        _validate("mount_lan_host","http://192.168.1.100:18097")
    with pytest.raises(ValueError):
        _validate("mount_lan_host","192.168.1.100:99999")
