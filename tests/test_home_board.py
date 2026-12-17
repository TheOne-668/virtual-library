"""Emby 看板独立页（老板 2026-12-15）：左上角标题进入，影院首页不变，虚拟服口径、三模式隔离。"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
ROUTES = (ROOT / "backend/app/api/v1/routes.py").read_text()
INDEX = (ROOT / "backend/app/static/index.html").read_text()


def test_backend_board_payload():
    assert "_home_board_payload" in ROUTES
    for key in ('"overview"', '"libraries"', '"recent"', '"continue"', '"trends"', '"ranking"'):
        assert key in ROUTES
    assert "虚拟服口径" in ROUTES and "TTD 看板" in ROUTES
    # 三模式过滤观看历史
    assert 'amode == "only" and cat != "午夜剧场"' in ROUTES
    assert 'amode == "exclude" and cat == "午夜剧场"' in ROUTES


def test_frontend_board_own_page_title_entry():
    assert 'id="homeBoard"' in INDEX
    for label in ("虚拟 Emby 服看板", "我的媒体库", "最近入库", "继续播放", "趋势追踪", "观影排行榜"):
        assert label in INDEX
    # 独立页 + 标题入口；影院首页不再嵌看板
    assert 'id="tab-board"' in INDEX
    assert "switchTab('board')" in INDEX
    assert "isPureHome?'':'none'" not in INDEX
    lib = INDEX.split('id="tab-library"')[1].split('id="tab-board"')[0]
    assert 'id="homeBoard"' not in lib


def test_board_libraries_use_primary_library_covers():
    # 看板媒体库必须读一级库封面（一键生成宽版/手动上传），不再取代表作品海报
    # v2.4.33 封面层级：看板一级库封面带 level=primary（升主横版口径）
    assert 'f"/{cover_prefix}/emby/Items/{cover_id}/Images/Backdrop?level=primary&v={cover_version}"' in ROUTES
    assert '"cover_id": cover_id' in ROUTES
    assert '"has_custom": bool(custom_tag)' in ROUTES
    assert 'cands.sort' not in ROUTES.split('# 我的媒体库')[1].split('# 最近入库')[0]
    assert 'hb-lib-generated' in INDEX and 'x.has_custom' in INDEX


def test_cover_style_independent_group_five_and_orientation_preview():
    # 封面风格独立第 5 组，系统与兜底顺延第 6 组；副标题同步
    assert "④ 播放出口 · ⑤ 封面风格 · ⑥ 系统与兜底" in INDEX
    assert INDEX.index(">⑤ 封面风格</div>") < INDEX.index('id="coverStyleCard"')
    assert INDEX.index('id="coverStyleCard"') < INDEX.index(">⑥ 系统与兜底</div>")
    assert INDEX.index(">⑥ 系统与兜底</div>") < INDEX.index('id="runtimeCfgCard"')
    # 一级预览横版、二级预览竖版
    assert 'id="coverUploadPreviewPrimary" alt="一级横版封面预览" style="width:160px;height:90px' in INDEX
    assert 'id="coverUploadPreviewSecondary" alt="二级封面预览" style="width:90px;height:135px' in INDEX
