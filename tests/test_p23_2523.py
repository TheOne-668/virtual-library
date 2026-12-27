# -*- coding: utf-8 -*-
"""P2/P3 v2.5.23：出站网关/302 token、配置 CAS 信封、want 口径、
订阅 scope 保留首次、双入口不重复、人物样本跨档、缓存跨用户、
XSS escJs、明文 secret 扫除、手动分类锁定保护。"""
import sys
import uuid
from types import SimpleNamespace

sys.path.insert(0, "backend")

import pytest

from app.db.session import Session, init_db
from app.models.schema import AppState, Work
from app.services.app_state import (StateConflict, merge_state, read_state,
                                   unwrap_state, wrap_state)
from app.services.outbound import (strip_cross_host_credentials,
                                   validate_user_service_url)
from app.services.stream_redirect import (redirect_target,
                                          strip_credentials,
                                          url_has_credentials)
from app.services.watch_queue import is_loved_favorite, is_want_favorite

init_db()


def test_app_state_envelope_and_cas():
    assert unwrap_state({"a": 1}) == ({"a": 1}, 0)  # 存量无信封
    assert unwrap_state(wrap_state({"a": 1}, 3)) == ({"a": 1}, 3)
    key = f"test_cas_{uuid.uuid4().hex[:8]}"
    with Session() as s:
        assert merge_state(s, key, {"v": 1}) == 1
        s.commit()
    with Session() as s:
        data, rev = read_state(s, key)
        assert data == {"v": 1} and rev == 1
        assert merge_state(s, key, {"v": 2}, expected_rev=1) == 2
        s.commit()
    with Session() as s:
        with pytest.raises(StateConflict):
            merge_state(s, key, {"v": 3}, expected_rev=1)  # 旧 rev 被拒
        s.rollback()
        assert read_state(s, key) == ({"v": 2}, 2)


def test_runtime_config_cas_conflict_and_rev():
    from app.services.runtime_config import (public_runtime_config,
                                             save_runtime_config)
    out = save_runtime_config({"sync_interval_hours": 24}, [])
    rev = out["rev"]
    assert isinstance(rev, int) and rev >= 1
    with pytest.raises(StateConflict):
        save_runtime_config({"sync_interval_hours": 12}, [], expected_rev=rev - 1)
    out2 = save_runtime_config({"sync_interval_hours": 24}, [], expected_rev=rev)
    assert out2["rev"] == rev + 1
    assert public_runtime_config()["rev"] == rev + 1


def test_outbound_user_service_url_guard():
    assert validate_user_service_url("http://192.168.1.100:8096/") == \
        "http://192.168.1.100:8096"
    assert validate_user_service_url("http://100.64.0.10:3001")
    for bad in ("http://169.254.169.254/latest/meta-data",
                "http://metadata.google.internal/",
                "http://user:pass@192.168.1.1:8096",
                "ftp://192.168.1.1", "192.168.1.1:8096"):
        with pytest.raises(ValueError):
            validate_user_service_url(bad)


def test_outbound_cross_host_strips_credentials():
    h = {"Authorization": "Bearer x", "X-Emby-Token": "t", "Accept": "json"}
    same = strip_cross_host_credentials(h, "https://a.com/x", "https://a.com/y")
    assert same == h
    cross = strip_cross_host_credentials(h, "https://a.com/x", "https://b.com/y")
    assert cross == {"Accept": "json"}


def test_302_never_exposes_token():
    plain = "https://cdn.example.com/movie.mkv"
    assert redirect_target(plain) == plain  # 无凭据真 302 直连
    secret = "http://emby.example.com:8096/Videos/1/stream.mkv?Static=true&api_key=TOPSECRET"
    assert url_has_credentials(secret)
    loc = redirect_target(secret, ext="mkv", mode_slug="midnight")
    assert "TOPSECRET" not in loc and "api_key" not in loc
    assert loc.startswith("/midnight/emby/StreamProxy/")
    assert "TOPSECRET" not in strip_credentials(secret)


def test_want_only_watchlist_not_favorites():
    want = SimpleNamespace(is_favorite=True, meta_json={"favorite_intent": "want"})
    loved = SimpleNamespace(is_favorite=True, meta_json={"favorite_intent": "loved"})
    legacy = SimpleNamespace(is_favorite=True, meta_json={})
    assert is_want_favorite(want) and not is_loved_favorite(want)
    assert is_loved_favorite(loved) and is_loved_favorite(legacy)


def test_subscription_scope_keeps_first():
    from app.services.mp_sync import _apply_subscription_scope, subscription_scope
    d = {}
    _apply_subscription_scope(d, "midnight")
    # 模拟 push existing 分支口径：已有显式 scope 不覆盖
    if str(d.get("vl_scope") or "") not in ("midnight", "regular"):
        _apply_subscription_scope(d, "regular")
    assert subscription_scope(d, "电影") == "midnight"


def test_secret_sweep_encrypts_legacy_plaintext():
    from app.services.secret_vault import (decrypt_value, is_encrypted,
                                           sweep_plaintext_secrets)
    with Session() as s:
        s.merge(AppState(key="tmdb_settings", value={"api_key": "plain-tmdb-key"}))
        s.commit()
    with Session() as s:
        assert sweep_plaintext_secrets(s) >= 1
    with Session() as s:
        raw = s.get(AppState, "tmdb_settings").value
        assert is_encrypted(raw["api_key"])
        assert decrypt_value(raw["api_key"]) == "plain-tmdb-key"
        assert sweep_plaintext_secrets(s) == 0  # 幂等


def test_manual_category_only_locked_protected():
    from app.services.classifier import region_decision
    base = dict(sub_category="韩国", category_source="manual",
                origin_country=["US"], overview="", original_title="Test",
                tmdb_id="", imdb_id="")
    unlocked = SimpleNamespace(category_locked=False, **base)
    locked = SimpleNamespace(category_locked=True, **base)
    assert region_decision(unlocked)["source"] != "manual_locked"
    assert region_decision(locked)["source"] == "manual_locked"


def test_frontend_escjs_and_race_guards():
    import pathlib
    html = pathlib.Path("backend/app/static/index.html").read_text(encoding="utf-8")
    assert "const escJs=" in html
    assert "('${esc(" not in html and "','${esc(" not in html
    assert "_dashSeq" in html and "_worksSeq" in html and "_colSeq" in html
    assert 'aria-live="polite"' in html and ":focus-visible" in html
    assert "不在我的片单重复" in html  # 归属文案与双入口口径一致


def test_person_search_samples_filtered_by_mode():
    # 人物样本跨档：search_persons 必须先按 adult_mode 过滤 live_works
    import pathlib
    src = pathlib.Path("backend/app/api/v1/routes.py").read_text(encoding="utf-8")
    assert "_filter_works_adult_mode(_alive_works_list(s), adult_mode)" in src


def test_sub_groups_cache_not_cross_user():
    import pathlib
    src = pathlib.Path("backend/app/emby_server/router.py").read_text(encoding="utf-8")
    i = src.find("def _sub_groups")
    seg = src[i:i + 900]
    assert seg.find("is_privileged") < seg.find("_sub_groups_cache.get")
