# -*- coding: utf-8 -*-
"""v2.5.49 外部 Emby 页：···菜单实底不透明/点外关闭；
同步进度状态接口真实阶段步数、无进度 percent=None。"""
import pathlib

from app.db.session import init_db
from app.services import progress_sync as ps

init_db()
HTML = (pathlib.Path(__file__).resolve().parents[1]
        / "backend/app/static/index.html").read_text(encoding="utf-8")


def test_src_menu_opaque_high_z():
    assert ".src-menu-pop{" in HTML
    pop = HTML.split(".src-menu-pop{", 1)[1].split("}", 1)[0]
    assert "background:#161d2b" in pop
    assert "opacity:1" in pop
    assert "z-index:999" in pop
    assert "box-shadow:" in pop
    assert "var(--card," not in pop  # 半透明 --card 是透字根因
    assert "details.src-menu[open]" in HTML  # 点外关闭
    assert "e.key==='Escape'" in HTML


def test_sync_progress_ui_no_fake_percent():
    assert "/api/v1/sources/progress-sync/status" in HTML
    assert "第 ${Math.min(3,dn+1)}/3 阶段" in HTML  # v2.5.50 通俗阶段文案
    assert "src-sync-spin" in HTML
    assert "已用时" in HTML
    assert "同步完成 " in HTML
    assert "同步失败：" in HTML


def test_progress_status_real_steps():
    ps._set_sync_state(running=True, stage="pull", done_steps=1,
                       total_steps=3, sources={})
    st = ps.progress_sync_status()
    assert st["percent"] == 33.3
    assert st["stage_label"] == "拉取播放进度"
    ps._set_sync_state(running=True, stage="starting", done_steps=0,
                       total_steps=None, sources={})
    st = ps.progress_sync_status()
    assert st["percent"] is None  # 无真实进度不假报
    ps._set_sync_state(running=False, stage="done", done_steps=3,
                       total_steps=3, sources={})


def test_trakt_immediate_sync_button_progress():
    assert 'id="traktSyncBtn"' in HTML and "立即同步" in HTML
    assert 'id="traktSyncProgress"' in HTML
    assert "_applyTraktState" in HTML
    assert "ss.percent!=null" in HTML  # 无真实进度不假报百分比
    from app.services.trakt_sync import _TRAKT_STAGES, _set_trakt_stage, _TRAKT_ASYNC_STATE
    _set_trakt_stage(3)
    assert _TRAKT_ASYNC_STATE["percent"] == 30.0
    assert _TRAKT_ASYNC_STATE["stage_label"] == _TRAKT_STAGES[3]
    _set_trakt_stage(len(_TRAKT_STAGES))
    assert _TRAKT_ASYNC_STATE["percent"] == 100.0
