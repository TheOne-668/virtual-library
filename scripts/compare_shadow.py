#!/usr/bin/env python3
"""只读双跑对比：Python v3.5.90 (18097) vs Rust v3.5.90 影子容器 (18098)。"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

PY_BASE = os.environ.get("VL_PY_URL", "http://127.0.0.1:18097").rstrip("/")
RS_BASE = os.environ.get("VL_RS_URL", "http://127.0.0.1:18098").rstrip("/")
TOKEN = os.environ.get("VL_API_TOKEN", "")


def req(url: str, headers=None):
    hdrs = dict(headers or {})
    r = urllib.request.Request(url, headers=hdrs)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (time.monotonic() - t0) * 1000, body, dict(resp.headers)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        return e.code, (time.monotonic() - t0) * 1000, body, dict(e.headers)
    except Exception as e:
        return -1, (time.monotonic() - t0) * 1000, str(e), {}


def check(name: str, path: str, auth: bool = False):
    hdrs = {"Authorization": f"Bearer {TOKEN}"} if (auth and TOKEN) else {}
    ps, pt, pb, _ = req(PY_BASE + path, hdrs)
    rs, rt, rb, rh = req(RS_BASE + path, hdrs)
    print(f"[{name:28s}] PY={ps:3d} ({pt:6.1f}ms) | RS={rs:3d} ({rt:6.1f}ms)")
    try:
        pj = json.loads(pb)
        rj = json.loads(rb)
        if isinstance(pj, dict) and isinstance(rj, dict):
            pk, rk = set(pj.keys()), set(rj.keys())
            miss = sorted(pk - rk)
            extra = sorted(rk - pk)
            if miss or extra:
                print(f"    字段差异: 缺={miss[:10]} 多={extra[:10]}")
            for k in ("status", "version", "total", "total_works", "works", "TotalRecordCount"):
                if k in pj and k in rj and pj[k] != rj[k]:
                    print(f"    值差异 [{k}]: PY={pj[k]} vs RS={rj[k]}")
            # 安全检查：AV 绝不下发 Tmdb/Imdb
            if "/AV/" in path and "Items" in rj:
                leaked = [it.get("Id") for it in rj["Items"] if it.get("ProviderIds")]
                if leaked:
                    print(f"    [REDLINE VIOLATION] AV 下发了 ProviderIds: {leaked[:5]}")
            # 安全检查：sources 绝不泄 secret_ref
            if path == "/api/v1/sources" and "sources" in rj:
                bad = [s.get("name") for s in rj["sources"] if "secret_ref" in s or "api_key" in s]
                if bad:
                    print(f"    [SECURITY VIOLATION] sources 泄露凭据字段: {bad}")
    except Exception:
        pass
    return ps, rs


def main():
    print(f"=== 双跑只读对比: PY={PY_BASE} vs RS={RS_BASE} ===")
    cases = [
        ("health(未登录)", "/api/v1/health", False),
        ("health(已登录)", "/api/v1/health", True),
        ("auth/me", "/api/v1/auth/me", True),
        ("/full 必须 404", "/full/emby/Items", False),
        ("/全库 必须 404", "/全库/emby/Items", False),
        ("regular/System/Public", "/regular/emby/System/Info/Public", False),
        ("midnight/System/Public", "/midnight/emby/System/Info/Public", False),
        ("AV/System/Public", "/AV/emby/System/Info/Public", False),
        ("dashboard(regular)", "/api/v1/dashboard?adult_mode=exclude", True),
        ("dashboard(midnight)", "/api/v1/dashboard?adult_mode=only", True),
        ("dashboard(av)", "/api/v1/dashboard?adult_mode=av", True),
        ("works(regular,5)", "/api/v1/works?page=1&page_size=5&adult_mode=exclude", True),
        ("works(av,5)", "/api/v1/works?page=1&page_size=5&adult_mode=av", True),
        ("sources", "/api/v1/sources", True),
        ("regular/Items(5)", "/regular/emby/Items?Limit=5", True),
        ("AV/Items(5)", "/AV/emby/Items?Limit=5", True),
        ("v3 SPA 首页", "/v3/", False),
        ("经典页首页", "/", False),
    ]
    for name, path, auth in cases:
        check(name, path, auth)


if __name__ == "__main__":
    main()
