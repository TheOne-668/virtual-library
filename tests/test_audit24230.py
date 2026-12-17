# -*- coding: utf-8 -*-
"""v2.4.30 审计修复单测：setup 权限、并发写、缓存分级失效、接口去冗余。

全部在 conftest 隔离 sqlite 上跑，不碰生产库。
"""
import threading

import pytest
from fastapi.testclient import TestClient

from app.db.session import Session, init_db
from app.main import app
from app.models.schema import VlUser, Work
from app.services import perf_cache, users as users_svc

init_db()
client = TestClient(app)
ADMIN_H = {"Authorization": "Bearer test-secret-token"}


def _make_user(username, role):
    with Session() as s:
        u = s.query(VlUser).filter_by(username=username).first()
        if u is None:
            u = VlUser(username=username, display_name=username, role=role, enabled=True)
            s.add(u)
            s.commit()
            s.refresh(u)
        u.password_hash = users_svc.hash_password("pw123456")
        s.commit()
        return u.user_id


def _login(username):
    r = client.post("/api/v1/auth/login", json={"username": username, "password": "pw123456"})
    assert r.status_code == 200, r.text
    cookie = r.cookies.get('vl_session')
    client.cookies.clear()  # 防 cookie jar 污染后续未登录断言
    return {"Cookie": f"vl_session={cookie}"}


SETUP_POSTS = [
    ("/api/v1/setup/test-emby", {"base_url": "http://127.0.0.1:9", "username": "x", "password": "y"}),
    ("/api/v1/setup/test-moviepilot", {"base_url": "http://127.0.0.1:9", "username": "x", "password": "y"}),
    ("/api/v1/setup/test-tmdb", {"api_key": ""}),  # 空 key 管理员侧 400，不出网
]


def test_setup_endpoints_require_admin_when_works_exist():
    """存量实例（已有作品）不开向导窗口：未登录 401、普通用户 403、管理员可过。"""
    with Session() as s:
        if not s.query(Work).first():
            s.add(Work(media_type="movie", canonical_title="权限测试片", tmdb_id="42424201"))
            s.commit()
    _make_user("audit_plain", "user")
    plain = _login("audit_plain")
    for path, body in SETUP_POSTS:
        assert client.post(path, json=body).status_code == 401, path
        assert client.post(path, json=body, headers=plain).status_code == 403, path
        r = client.post(path, json=body, headers=ADMIN_H)
        assert r.status_code not in (401, 403), (path, r.status_code, r.text)
    assert client.get("/api/v1/setup/sync-status").status_code == 401
    assert client.get("/api/v1/setup/sync-status", headers=plain).status_code == 403
    assert client.get("/api/v1/setup/sync-status", headers=ADMIN_H).status_code == 200
    # complete 不在管理员侧实跑（会写配置），只验未登录/普通用户被拦
    assert client.post("/api/v1/setup/complete", json={}).status_code == 401
    assert client.post("/api/v1/setup/complete", json={}, headers=plain).status_code == 403


def test_setup_status_and_opensource_license_status():
    r = client.get("/api/v1/setup/status")
    assert r.status_code == 200
    body = r.json()
    assert "defaults" not in body
    assert set(body) <= {"completed", "needs_setup", "version", "works", "initial_works", "configured"}
    assert all(isinstance(v, bool) for v in body["configured"].values())
    lic = client.get("/api/v1/setup/license/status").json()
    # 开源口径：无激活/试用/降级，全部功能可用，不透序列号等旧授权字段
    assert lic["edition"] == "open-source" and lic["enforcement"] is False
    for secret_key in ("serial", "issued_to", "features", "machine_id"):
        assert secret_key not in lic
    assert client.post("/api/v1/setup/license/activate", json={},
                       headers=ADMIN_H).status_code == 404


def test_mapping_settings_stay_per_user_not_admin():
    """映射设置保持普通用户各自独立：普通用户可保存，不收管理员。"""
    _make_user("audit_plain2", "user")
    plain = _login("audit_plain2")
    r = client.post("/api/v1/settings/emby-views",
                    json={"order": [], "hidden": []}, headers=plain)
    assert r.status_code == 200, r.text


def test_atomic_write_concurrent_same_target(tmp_path):
    from app.services.poster_cache import atomic_write_bytes, path_lock

    target = tmp_path / "poster.jpg"
    errors = []

    def worker(n):
        try:
            with path_lock(target):
                atomic_write_bytes(target, f"content-{n}".encode() * 100)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert target.exists() and target.stat().st_size > 0
    assert not list(tmp_path.glob("*.tmp.*"))


def test_poster_singleflight_concurrent(monkeypatch, tmp_path):
    """同图 12 并发只拉一次上游，其余等锁命中磁盘，零异常零残留。"""
    from app.core import config
    from app.services import poster_cache

    monkeypatch.setattr(config, "POSTER_DIR", tmp_path)
    monkeypatch.setattr(config, "EMBY_NEW_APIKEY", "")
    calls = {"n": 0}

    class FakeResp:
        status_code = 200
        content = b"\xff\xd8\xff" + b"x" * 5000
        headers = {"content-type": "image/jpeg"}

    def fake_get(url, **kwargs):
        calls["n"] += 1
        import time as _t
        _t.sleep(0.05)
        return FakeResp()

    monkeypatch.setattr(poster_cache.httpx, "get", fake_get)
    with Session() as s:
        w = s.query(Work).filter_by(tmdb_id="42424202").first()
        if w is None:
            w = Work(media_type="movie", canonical_title="并发海报片",
                     tmdb_id="42424202", poster_path="https://img.example/a.jpg")
            s.add(w)
            s.commit()
            s.refresh(w)
        else:
            w.poster_path = "https://img.example/a.jpg"
            s.commit()
        s.expunge(w)
    results, errors = [], []

    def worker():
        try:
            with Session() as sess:
                results.append(poster_cache.get_or_fetch_poster(sess, w))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors
    assert calls["n"] == 1
    assert all(r and len(r[0]) > 500 for r in results)
    assert not list(tmp_path.rglob("*.tmp.*"))


def test_light_invalidate_keeps_history_and_snapshot():
    """轻操作只失效轻量键：history/snapshot 不被连带清。"""
    import time as _t
    future = _t.time() + 3600
    perf_cache._history_cache["u:admin"] = {"at": future, "entries": [{"x": 1}], "refreshing": False}
    perf_cache._works_cache.update(at=future, alive=[], by_id={}, dead=set())
    perf_cache._response_cache["u:admin|dashboard:all:True"] = (future, b"{}")
    perf_cache.invalidate_light_caches()
    assert perf_cache._history_cache["u:admin"]["at"] == future
    assert perf_cache._works_cache["alive"] is not None
    assert "u:admin|dashboard:all:True" not in perf_cache._response_cache


def test_watch_queue_invalidate_default_no_cascade():
    import time as _t
    from app.services import watch_queue as wq

    future = _t.time() + 3600
    perf_cache._works_cache.update(at=future, alive=[], by_id={}, dead=set())
    wq._wq_cache["u:admin"] = {"at": future, "data": {}, "refreshing": False}
    wq.invalidate_watch_queue_cache()
    assert perf_cache._works_cache["alive"] is not None  # 默认不级联整库快照
    assert wq._wq_cache["u:admin"]["at"] == 0  # SWR 过期保留旧值
    assert wq._wq_cache["u:admin"]["data"] == {}
    wq.invalidate_watch_queue_cache(cascade_snapshot=True)
    assert perf_cache._works_cache["alive"] is None  # 结构性显式级联才清
    assert "u:admin" not in wq._wq_cache


def test_watch_queue_items_opt_in():
    r = client.get("/api/v1/watch-queue?bucket=watching", headers=ADMIN_H)
    assert r.status_code == 200
    assert "items" not in r.json()
    r2 = client.get("/api/v1/watch-queue?bucket=watching&include_items=true", headers=ADMIN_H)
    assert "items" in r2.json()


def test_favicon_no_404():
    r = client.get("/favicon.ico")
    assert r.status_code == 200
    assert "svg" in r.headers.get("content-type", "")
