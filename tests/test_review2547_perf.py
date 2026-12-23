# -*- coding: utf-8 -*-
"""v2.5.47 审查清单 + 加载性能回归：TtlCache、封面负缓存、首页预压缩。"""
import time

import pytest

pytestmark = pytest.mark.perf


def test_ttl_cache_get_set_expire_invalidate():
    from app.core.ttl_cache import TtlCache

    c = TtlCache(ttl=0.05)
    assert c.get("k") is None
    c.set("k", 1)
    assert c.get("k") == 1
    time.sleep(0.06)
    assert c.get("k") is None  # 过期即删
    assert c.peek("k") is None
    c.set("a", 1)
    c.set("b", None)  # 负缓存：哨兵区分未命中
    miss = object()
    assert c.get("b", miss) is None
    assert c.get("nope", miss) is miss
    c.invalidate("a")
    assert c.get("a") is None
    c.clear()
    assert len(c) == 0


def test_ttl_cache_peek_stale_and_maxsize():
    from app.core.ttl_cache import TtlCache

    c = TtlCache(ttl=0.01, maxsize=2)
    c.set("k", "old")
    time.sleep(0.02)
    assert c.peek("k") == "old"  # 兜底旧值
    assert c.peek("nope", "normal") == "normal"
    c.set("x", 1)
    c.set("y", 2)  # 超限整表清空后只剩 y
    assert len(c) == 1 and c.get("y") == 2


def test_router_simple_caches_migrated_to_ttlcache():
    from app.core.ttl_cache import TtlCache
    from app.emby_server import router as R

    assert isinstance(R._stored_mode_cache, TtlCache)
    assert isinstance(R._promoted_ids_cache, TtlCache)
    assert isinstance(R._sub_groups_cache, TtlCache)
    # v2.5.48：_root_boxsets_cache 已迁 TtlCache SWR 版
    assert isinstance(R._root_boxsets_cache, TtlCache)


def test_custom_cover_find_negative_cache_and_invalidate(tmp_path, monkeypatch):
    from app.core import config
    from app.services import custom_covers as cc

    monkeypatch.setattr(config, "POSTER_DIR", tmp_path)
    cc._find_cache.clear()
    assert cc.custom_cover_tag("shared", "item_x", "Primary") == ""
    assert len(cc._find_cache) == 1  # 未命中也缓存，免海报墙 stat 风暴
    # 上传走 save_custom_cover 同步失效，立即可见
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (10, 10), (255, 0, 0)).save(buf, format="JPEG")
    cc.save_custom_cover("shared", "item_x", "Primary", buf.getvalue())
    assert cc.custom_cover_tag("shared", "item_x", "Primary") != ""
    assert cc.load_custom_cover("shared", "item_x", "Primary") is not None
    cc.delete_custom_cover("shared", "item_x", "Primary")
    assert cc.custom_cover_tag("shared", "item_x", "Primary") == ""


def test_index_precompressed_etag_304():
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app, raise_server_exceptions=False)
    r1 = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert r1.status_code == 200
    etag = r1.headers.get("etag")
    assert etag
    r2 = client.get("/", headers={"If-None-Match": etag})
    assert r2.status_code == 304
    assert r2.content == b""


def test_no_alembic_references_in_backend():
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "backend"
    assert not (root / "alembic").exists()
    assert not (root / "alembic.ini").exists()
    for name in ("Dockerfile", "Dockerfile.release", "requirements.txt",
                 "requirements.lock"):
        for line in (root / name).read_text().lower().splitlines():
            # Dockerfile 保留 rm 清理基础镜像残留，其余不得再引用
            assert "alembic" not in line or line.strip().startswith("run rm"), (name, line)


def test_probe_api_key_uses_system_info_not_users_me():
    """P0：无 uid（API Key）测速不得打 /Users/Me 误判 degraded。"""
    import pathlib

    src = (pathlib.Path(__file__).resolve().parents[1]
           / "backend/app/services/stream_resolver.py").read_text()
    assert "/emby/Users/Me" not in src
    assert "/emby/System/Info" in src


def test_sync_run_status_unified_enum():
    from app.models.schema import SyncRunStatus

    assert SyncRunStatus.RUNNING.value == "running"
    assert SyncRunStatus.SUCCEEDED.value == "succeeded"
    assert SyncRunStatus.FAILED.value == "failed"
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "backend/app/services"
    assert 'run.status = "success"' not in (root / "mp_sync.py").read_text()


def test_webhook_token_log_redaction():
    import logging

    from app.main import _RedactTokenLogFilter

    rec = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/1.1" %d',
        ("127.0.0.1", "POST", "/api/v1/emby-webhook?token=SECRET123&x=1", 200),
        None)
    assert _RedactTokenLogFilter().filter(rec) is True
    assert "SECRET123" not in rec.getMessage()
    assert "token=***" in rec.getMessage()


def test_security_headers_present():
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app, raise_server_exceptions=False)
    r = client.get("/api/v1/health")
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert "camera=()" in (r.headers.get("permissions-policy") or "")
    assert r.headers.get("x-frame-options") == "SAMEORIGIN"
