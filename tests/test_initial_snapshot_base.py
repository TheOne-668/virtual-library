"""v2.4.34 基本盘初始源打通 + 向导不强制单测（sqlite 内存）。

覆盖：空库导入内置快照（只元信息、无个人数据）、基本盘未配置显示、
向导 Emby 自动登记补成员、存量 base=none 自动补登记、明确不设置不强加、
初始源默认/显示部数、向导 complete 可跳过 Emby/代理且给影响警告。
"""
import gzip
import json
import os
import pathlib
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.core import config
from app.models.schema import Base, Favorite, ResourceVersion, Source, Work
from app.services import base_sources as bs

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _session():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e, expire_on_commit=False)()


def _snapshot_file(tmp_path, n=3):
    works = []
    for i in range(n):
        works.append({
            "work_id": str(uuid.uuid4()), "media_type": "movie",
            "canonical_title": f"初始片{i}", "year": 2020 + i,
            "poster_path": f"/p{i}.jpg", "tmdb_id": str(100 + i),
            "primary_category": "华语电影", "asset_status": "intent",
            # 混入个人字段验证导入白名单剥离
            "is_favorite": True, "personal_rating": 10, "personal_note": "私密",
            "emby_primary_item_id": "owner-item",
        })
    data = {"format": "vl-initial-snapshot", "format_version": 1,
            "snapshot_at": "2026-12-16T00:00:00+00:00", "work_count": n,
            "works": works, "episodes": [], "external_ids": [
                {"work_id": works[0]["work_id"], "provider": "tmdb",
                 "provider_scope": "movie", "external_id": "100"},
                {"work_id": works[0]["work_id"], "provider": "emby",
                 "provider_scope": "", "external_id": "owner-emby-id"},
            ]}
    p = tmp_path / "initial_snapshot.json.gz"
    with gzip.open(p, "wt", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    return p


def test_fresh_install_imports_bundled_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("VL_INITIAL_SNAPSHOT", str(_snapshot_file(tmp_path, 3)))
    monkeypatch.setattr(config, "EMBY_NEW_HOST", "http://host.docker.internal:8096")
    monkeypatch.setattr(config, "EMBY_NEW_APIKEY", "")
    s = _session()
    ov = bs.overview(s)
    assert ov["initial"]["count"] == 3
    assert ov["initial"]["default_count"] == 3
    assert ov["initial"]["shown_count"] == 3
    assert ov["initial"]["bundled"] is True
    assert ov["base"]["kind"] == "none" and ov["base"]["name"] == "未配置"
    assert ov["base"]["count"] == 0 and ov["union_visible"] == 3
    works = s.scalars(select(Work)).all()
    assert len(works) == 3
    for w in works:  # 只元信息：个人收藏/评分/历史/线路全剥
        assert w.is_favorite is False and w.personal_rating is None
        assert w.personal_note == "" and w.emby_primary_item_id == ""
        assert w.asset_status == "owned" and w.poster_path
    assert s.scalar(select(func.count(Favorite.work_id))) == 0
    # 隐藏初始源真起作用（此前空快照隐藏无作用）
    ov2 = bs.set_initial_visible(s, False)
    assert ov2["initial"]["shown_count"] == 0 and ov2["union_visible"] == 0
    ov3 = bs.set_initial_visible(s, True)
    assert ov3["initial"]["shown_count"] == 3 and ov3["union_visible"] == 3


def test_wizard_emby_auto_registers_and_backfills_membership(tmp_path, monkeypatch):
    monkeypatch.setenv("VL_INITIAL_SNAPSHOT", str(_snapshot_file(tmp_path, 2)))
    monkeypatch.setattr(config, "EMBY_NEW_HOST", "http://host.docker.internal:8096")
    monkeypatch.setattr(config, "EMBY_NEW_APIKEY", "")
    s = _session()
    bs.overview(s)  # 新装：初始源 2 部、基本盘未配置
    # 向导填 Emby 后（配置生效 + 同步产生线路）自动登记
    monkeypatch.setattr(config, "EMBY_NEW_HOST", "http://192.168.1.10:8096")
    monkeypatch.setattr(config, "EMBY_NEW_APIKEY", "k")
    assert bs.register_configured_emby_base(s, server_name="我的Emby服", force=True)
    s.commit()
    ov = bs.overview(s)
    assert ov["base"]["kind"] == "emby" and ov["base"]["name"] == "我的Emby服"
    src = s.scalar(select(Source).where(Source.kind == "emby"))
    assert src is not None and src.base_url == "http://192.168.1.10:8096"
    # 同步线路出现后成员资格自动补齐（总览刷新）
    w = s.scalars(select(Work)).first()
    s.add(ResourceVersion(source_id=src.source_id, emby_item_id="1", work_id=w.work_id))
    s.commit()
    ov = bs.overview(s, force_refresh=True)
    assert ov["base"]["count"] == 1 and ov["overlap"] == 1
    ok, name = bs.emby_base_status(s)
    assert ok and name == "我的Emby服"


def test_stock_none_base_auto_reregisters_but_explicit_none_sticks(monkeypatch):
    monkeypatch.setattr(config, "EMBY_NEW_HOST", "http://192.168.1.10:8096")
    monkeypatch.setattr(config, "EMBY_NEW_APIKEY", "k")
    s = _session()
    # 存量缺陷态：已有作品+向导源线路，但 base=none、成员为空
    src = Source(kind="emby", name=config.SOURCE_NAME,
                 base_url="http://192.168.1.10:8096", enabled=True)
    s.add(src); s.flush()
    w = Work(media_type="movie", canonical_title="存量片")
    s.add(w); s.flush()
    s.add(ResourceVersion(source_id=src.source_id, emby_item_id="9", work_id=w.work_id))
    from app.models.schema import BaseSource
    s.add(BaseSource(source_key="initial-snapshot", name="初始源", kind="initial_snapshot",
                     role="initial", visible=True, enabled=True, config_json={}))
    s.add(BaseSource(source_key="base-source", name="基本盘源（未设置）", kind="none",
                     role="base", visible=True, enabled=False, config_json={}))
    s.commit()
    ov = bs.overview(s)
    assert ov["base"]["kind"] == "emby" and ov["base"]["count"] == 1, ov
    # 用户明确选不设置后，自动补登记不强行加回
    ov = bs.set_base_source(s, "none")
    assert ov["base"]["kind"] == "none" and ov["base"]["name"] == "未配置"
    ov = bs.overview(s)
    assert ov["base"]["kind"] == "none", ov


def test_wizard_complete_skips_emby_and_proxy_with_warnings():
    src = (ROOT / "backend/app/api/v1/setup_routes.py").read_text()
    assert "基本盘 Emby 地址必填" not in src and "API Key 必填" not in src
    assert "海报墙与资源信息获取会受影响" in src
    assert "未配置网络代理" in src and "register_configured_emby_base" in src
    html = (ROOT / "dist-release/build-tools/setup.html").read_text()
    assert "必填" not in html.split("连接基本盘 Emby")[1].split("</h2>")[0]
    assert "不强制填，可跳过" in html
    assert "海报墙与资源信息获取会受影响" in html  # Emby 没填提示
    assert "海报墙补图会受影响" in html  # 代理没填提示
    assert "'testEmby()','测试连接并继续',true" in html  # Emby 步有跳过按钮
    assert "'testProxy()','测试代理并继续',true" in html  # 代理步有跳过按钮


def test_runtime_title_dynamic_real_name_or_unconfigured():
    src = (ROOT / "backend/app/services/runtime_config.py").read_text()
    assert "基本盘 Emby（TheOne（New））" not in src
    assert "emby_base_status" in src and "未配置" in src
    assert "register_configured_emby_base" in src  # 设置页填后自动登记
