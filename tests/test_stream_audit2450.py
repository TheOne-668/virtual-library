"""审计修复 v2.4.50 单测：HLS 键续期 LRU、401/403 切候选、备份 tmp 清理。

口径（哥哥批准一起修复）：
1. 流代理键命中滑动续期并移到队尾，8000 上限淘汰只落最久未用；
2. 上游 401/403 切下一条候选，全失败 502 明示授权失效，416 仍透传；
3. 备份导出失败不残留 .tmp 隐藏文件。
"""
import asyncio
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import pytest
from fastapi import HTTPException

from app.emby_server import router as emby_router
from app.services import stream_resolver as sr


@pytest.fixture(autouse=True)
def _clean_registry():
    sr._STREAM_URL_REGISTRY.clear()
    yield
    sr._STREAM_URL_REGISTRY.clear()


def test_lookup_renews_and_moves_to_tail():
    sr._register_stream_url("px_a", "http://x/a.ts", {"kind": "hls-segment"})
    sr._register_stream_url("px_b", "http://x/b.ts", {"kind": "hls-segment"})
    # 把 a 的过期时间压到只剩 10 秒，命中后应续满 TTL 并排到队尾
    exp, url, meta = sr._STREAM_URL_REGISTRY["px_a"]
    sr._STREAM_URL_REGISTRY["px_a"] = (time.time() + 10, url, meta)
    assert sr.lookup_stream_url("px_a") == "http://x/a.ts"
    assert sr._STREAM_URL_REGISTRY["px_a"][0] > time.time() + sr.TOKEN_TTL_SECONDS - 60
    assert list(sr._STREAM_URL_REGISTRY) == ["px_b", "px_a"]


def test_expired_key_not_revived():
    sr._register_stream_url("px_old", "http://x/old.ts", {})
    exp, url, meta = sr._STREAM_URL_REGISTRY["px_old"]
    sr._STREAM_URL_REGISTRY["px_old"] = (time.time() - 1, url, meta)
    assert sr.lookup_stream_url("px_old") is None
    assert "px_old" not in sr._STREAM_URL_REGISTRY
    assert sr.lookup_stream_meta("px_old") == {}


def test_prune_evicts_least_recently_used():
    for i in range(8001):
        sr._STREAM_URL_REGISTRY[f"px_{i}"] = (time.time() + 3600, f"http://x/{i}.ts", {})
    # 正在播的 px_0 命中续期移到队尾，淘汰应落到 px_1 而不是 px_0
    assert sr.lookup_stream_url("px_0") == "http://x/0.ts"
    sr._prune_caches()
    assert len(sr._STREAM_URL_REGISTRY) == 8000
    assert "px_0" in sr._STREAM_URL_REGISTRY
    assert "px_1" not in sr._STREAM_URL_REGISTRY


class _FakeResp:
    def __init__(self, status, body=b"video-bytes"):
        self.status_code = status
        self.headers = {"content-type": "video/mp4", "content-length": str(len(body))}
        self.url = "http://upstream/movie.mkv"
        self._body = body

    async def aclose(self):
        pass

    async def aread(self):
        return self._body

    async def aiter_bytes(self, n):
        yield self._body


class _FakeClient:
    """按 URL 映射返回预设状态码，记录实际尝试顺序。"""
    statuses = {}
    tried = []

    def __init__(self, **kw):
        pass

    def build_request(self, method, url, headers=None):
        return SimpleNamespace(method=method, url=url)

    async def send(self, req, stream=True):
        _FakeClient.tried.append(req.url)
        return _FakeResp(_FakeClient.statuses[req.url])

    async def aclose(self):
        pass


def _fake_request(method="GET"):
    return SimpleNamespace(method=method, headers={},
                           url=SimpleNamespace(hostname="192.168.1.100"))


def test_proxy_401_403_switches_candidate(monkeypatch):
    monkeypatch.setattr(emby_router.httpx, "AsyncClient", _FakeClient)
    _FakeClient.statuses = {"http://a/movie.mkv": 403, "http://b/movie.mkv": 401,
                            "http://c/movie.mkv": 200}
    _FakeClient.tried = []
    resp = asyncio.run(emby_router._proxy_upstream(
        _fake_request(), ["http://a/movie.mkv", "http://b/movie.mkv", "http://c/movie.mkv"],
        filename="stream.mkv"))
    assert _FakeClient.tried == ["http://a/movie.mkv", "http://b/movie.mkv", "http://c/movie.mkv"]
    assert resp.status_code == 200


def test_proxy_all_auth_failed_502_clear_detail(monkeypatch):
    monkeypatch.setattr(emby_router.httpx, "AsyncClient", _FakeClient)
    _FakeClient.statuses = {"http://a/movie.mkv": 403}
    _FakeClient.tried = []
    with pytest.raises(HTTPException) as ei:
        asyncio.run(emby_router._proxy_upstream(
            _fake_request(), ["http://a/movie.mkv"], filename="stream.mkv"))
    assert ei.value.status_code == 502
    assert "authorization" in ei.value.detail


def test_proxy_416_still_passthrough(monkeypatch):
    monkeypatch.setattr(emby_router.httpx, "AsyncClient", _FakeClient)
    _FakeClient.statuses = {"http://a/movie.mkv": 416, "http://b/movie.mkv": 200}
    _FakeClient.tried = []
    resp = asyncio.run(emby_router._proxy_upstream(
        _fake_request(), ["http://a/movie.mkv", "http://b/movie.mkv"], filename="stream.mkv"))
    assert resp.status_code == 416
    assert _FakeClient.tried == ["http://a/movie.mkv"]


def test_export_failure_leaves_no_tmp(monkeypatch, tmp_path):
    from app import worker
    from app.core import config
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path)
    from app.db.session import init_db
    init_db()

    def boom(*a, **kw):
        raise RuntimeError("disk full simulated")

    # 让写文件阶段抛错：json.dumps 首次调用即失败
    monkeypatch.setattr(worker.json, "dumps", boom)
    with pytest.raises(RuntimeError):
        worker.export_portable_backup()
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob(".*.tmp")) == []
