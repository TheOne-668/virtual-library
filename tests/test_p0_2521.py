# -*- coding: utf-8 -*-
"""v2.5.21 P0 批次行为测试：SEC/RULE/SYNC/UX 核心判定。"""
import os
import sys
import uuid
from datetime import timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.security import is_trusted_request
from app.models.schema import (Base, Collection, CollectionItem, ResourceVersion,
                               Source, SourceLibrary, VlUser, Work, utcnow)
from app.services import users


def _session():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e, expire_on_commit=False)()


def _req(host):
    return SimpleNamespace(client=SimpleNamespace(host=host))


# SEC-03 可信网段收紧
@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1", True), ("192.168.1.237", True), ("100.64.0.10", True),
    ("10.0.0.5", False), ("172.21.0.1", False), ("8.8.8.8", False),
    ("fe80::1", False), ("fd00::1", False), ("", False),
])
def test_sec03_trusted_nets(host, ok):
    assert is_trusted_request(_req(host)) is ok


# SEC-02 空密码远程拒绝、可信放行
def test_sec02_empty_password_login():
    s = _session()
    admin = users.ensure_admin(s)
    admin.password_hash = ""
    s.commit()
    assert users.authenticate(s, admin.username, "") is None
    assert users.authenticate(s, admin.username, "",
                              allow_empty_password=True) is not None
    assert users.authenticate(s, admin.username, "wrong",
                              allow_empty_password=True) is None


# SEC-01 管理员经 runtime-config 改超管被拒
def test_sec01_admin_cannot_reset_super_via_runtime_config():
    from app.services.runtime_config import save_runtime_config
    tok = users.set_current_user({"user_id": str(uuid.uuid4()),
                                  "username": "adm", "role": "admin"})
    try:
        with pytest.raises(PermissionError):
            save_runtime_config({"emby_password": "hacked1"}, [])
        with pytest.raises(PermissionError):
            save_runtime_config({"emby_username": "hacked"}, [])
        with pytest.raises(PermissionError):
            save_runtime_config({}, ["emby_password"])
    finally:
        users.reset_current_user(tok)


# SEC-04 未授权个人封面 404
def test_sec04_unauth_personal_cover_blocked():
    from app.emby_server.router import HISTORY_ID, get_item_image
    req = SimpleNamespace(scope={"vl_auth_ok": False,
                                 "vl_trusted_super_available": False,
                                 "vl_trusted": True})
    with pytest.raises(HTTPException) as ei:
        get_item_image(req, HISTORY_ID, "Primary")
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException):
        get_item_image(req, "col_" + "0" * 32, "Primary")


# RULE-04/08 生效模式 fail-closed + 旧地址跨档断言
def test_rule04_effective_mode_fail_closed():
    from app.db.session import reset_emby_mode_override, set_emby_mode_override
    from app.emby_server.router import (_assert_mode_allows_item,
                                        _effective_midnight_mode)
    assert _effective_midnight_mode(None) == "living_room"
    s = _session()
    w = Work(media_type="movie", canonical_title="午夜片", primary_category="午夜剧场")
    s.add(w)
    s.commit()
    # 无前缀旧地址 + 无存储设置（sqlite 空库默认）跨档详情应 404
    with pytest.raises(HTTPException):
        _assert_mode_allows_item(s, w.work_id.hex)
    tok = set_emby_mode_override("midnight_only")
    try:
        _assert_mode_allows_item(s, w.work_id.hex)  # 午夜档放行
    finally:
        reset_emby_mode_override(tok)


# RULE-05 混合片单成员按档过滤
def test_rule05_mixed_collection_members_filtered():
    from app.db.session import reset_emby_mode_override, set_emby_mode_override
    from app.emby_server.router import _parent_work_ids
    s = _session()
    reg = Work(media_type="movie", canonical_title="常规", primary_category="欧美电影")
    mid = Work(media_type="movie", canonical_title="午夜", primary_category="午夜剧场")
    col = Collection(name="混合片单")
    s.add_all([reg, mid, col])
    s.flush()
    s.add_all([CollectionItem(collection_id=col.collection_id, work_id=reg.work_id),
               CollectionItem(collection_id=col.collection_id, work_id=mid.work_id)])
    s.commit()
    pid = f"col_{col.collection_id.hex}"
    tok = set_emby_mode_override("living_room")
    try:
        assert _parent_work_ids(s, set(), pid) == [reg.work_id]
    finally:
        reset_emby_mode_override(tok)
    tok = set_emby_mode_override("midnight_only")
    try:
        assert _parent_work_ids(s, set(), pid) == [mid.work_id]
    finally:
        reset_emby_mode_override(tok)
    tok = set_emby_mode_override("normal")
    try:
        assert set(_parent_work_ids(s, set(), pid)) == {reg.work_id, mid.work_id}
    finally:
        reset_emby_mode_override(tok)


# SYNC-02 外部 full 源连接不回落基本盘
def test_sync02_external_connector_no_fallback(monkeypatch):
    from app.db.session import Session as AppSession, init_db
    from app.services import sync_engine
    init_db()
    with AppSession() as s:
        src = Source(kind="emby", name="外部全量P0", base_url="http://ext.example:8096",
                     enabled=True, config_json={})
        s.add(src)
        s.commit()
        sid = str(src.source_id)
    with pytest.raises(ValueError):
        sync_engine._connector_for_source("外部全量P0", sid)
    with AppSession() as s:
        src = s.get(Source, uuid.UUID(sid))
        src.config_json = {"access_token": "ext-token"}
        s.commit()
    conn = sync_engine._connector_for_source("外部全量P0", sid)
    assert conn.host == "http://ext.example:8096"
    assert conn.apikey == "ext-token"


# SYNC-01 外部收藏同步可跑通（未定义函数已修）
def test_sync01_external_favorites_runs(monkeypatch):
    from app.db.session import Session as AppSession, init_db
    from app.services import sync_engine
    init_db()
    with AppSession() as s:
        src = Source(kind="emby_favorites", name="外部收藏P0",
                     base_url="http://ext.example:8096", enabled=True,
                     config_json={"access_token": "t", "user_id": "u1"})
        s.add(src)
        s.commit()
        sid = str(src.source_id)

    class FakeConn:
        def __init__(self, *a, **k):
            pass

        def fetch_user_favorites(self, uid, fields=""):
            return [{"Id": "m1", "Type": "Movie", "Name": "收藏片P0",
                     "ProductionYear": 2024,
                     "ProviderIds": {"Tmdb": "999001"},
                     "Genres": ["剧情"], "UserData": {}}]

        def fetch_image(self, *a, **k):
            return None

        def close(self):
            pass

    monkeypatch.setattr(sync_engine, "EmbyConnector", FakeConn)
    res = sync_engine.sync_emby_favorites_source(sid)
    assert res["ok"] is True and res["fetched"] == 1
    with AppSession() as s:
        w = s.scalar(select(Work).where(Work.tmdb_id == "999001"))
        assert w is not None and w.is_favorite


# SYNC-03 禁用库资源不推进 stale
def test_sync03_disabled_library_no_stale(monkeypatch):
    from app.db.session import Session as AppSession, init_db
    from app.services import sync_engine
    init_db()
    old = utcnow() - timedelta(days=30)
    with AppSession() as s:
        src = s.scalar(select(Source).where(Source.name == "TheOne（New）"))
        if src is None:
            src = Source(kind="emby", name="TheOne（New）", base_url="", enabled=True)
            s.add(src)
            s.flush()
        src.enabled = True
        lib_on = SourceLibrary(source_id=src.source_id, emby_library_id="lib-on",
                               name="启用库", enabled=True)
        lib_off = SourceLibrary(source_id=src.source_id, emby_library_id="lib-off",
                                name="禁用库", enabled=False)
        w1 = Work(media_type="movie", canonical_title="禁用库片P0")
        w2 = Work(media_type="movie", canonical_title="启用库片P0")
        s.add_all([lib_on, lib_off, w1, w2])
        s.flush()
        rv_off = ResourceVersion(source_id=src.source_id, source_library_id=lib_off.id,
                                 work_id=w1.work_id, emby_item_id="off1",
                                 media_source_id="off1", availability="current",
                                 missing_streak=0, first_seen_at=old, last_seen_at=old)
        rv_on = ResourceVersion(source_id=src.source_id, source_library_id=lib_on.id,
                                work_id=w2.work_id, emby_item_id="on1",
                                media_source_id="on1", availability="current",
                                missing_streak=0, first_seen_at=old, last_seen_at=old)
        s.add_all([rv_off, rv_on])
        s.commit()
        off_id, on_id = rv_off.resource_id, rv_on.resource_id

    class FakeConn:
        def __init__(self, *a, **k):
            pass

        def primary_user_id(self):
            return "u1"

        def libraries(self):
            return [{"ItemId": "lib-on", "Name": "启用库"},
                    {"ItemId": "lib-off", "Name": "禁用库"}]

        def iter_library_items(self, lib_id, itype, fields="", user_id=None):
            return [], 0, True

        def close(self):
            pass

    monkeypatch.setattr(sync_engine, "EmbyConnector", FakeConn)
    monkeypatch.setattr(sync_engine, "_connector_for_source",
                        lambda *a, **k: FakeConn())
    res = sync_engine.sync_emby_source(trigger="manual")
    assert not res.get("error"), res
    with AppSession() as s:
        assert s.get(ResourceVersion, off_id).missing_streak == 0
        assert s.get(ResourceVersion, off_id).availability == "current"
        assert s.get(ResourceVersion, on_id).missing_streak >= 1


# SYNC-16 Range 预检 body 封顶
def test_sync16_routed_request_body_cap():
    import httpx
    from app.services.route_policy import routed_request
    big = b"x" * 100000

    def handler(request):
        return httpx.Response(200, content=big)

    resp, _ = routed_request(
        "GET", "http://example.invalid/stream.mkv",
        headers={"Range": "bytes=0-0"}, max_body_bytes=1024,
        transport_factory=lambda route: httpx.MockTransport(handler))
    assert resp.status_code == 200
    assert len(resp.content) <= 1024


# SYNC-11/13 + UX：源码级守卫（行为由集成路径覆盖，此处防回归删改）
def test_sync11_13_ux_guards_present():
    root = os.path.join(os.path.dirname(__file__), "..", "backend", "app")
    sr = open(os.path.join(root, "services", "stream_resolver.py"),
              encoding="utf-8").read()
    assert "_partial" in sr and "not _partial" in sr
    assert "session.expire(src_obj)" in sr
    html = open(os.path.join(root, "static", "index.html"), encoding="utf-8").read()
    assert "_data.ok===false" in html          # UX-03
    assert "_boxsetDirty||force" in html       # UX-06
    assert "keys.concat(['tmdb_api_key'])" not in html  # UX-14
