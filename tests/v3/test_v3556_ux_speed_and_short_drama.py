"""v3.5.56 回归测试：成人短剧分类、侧边栏防折叠、映射加速与缺源角标口径。"""
from __future__ import annotations

import inspect
from pathlib import Path

from app.domain.av.classifier import (
    AV_CATEGORY_TREE,
    AV_VIRTUAL_LIBRARIES,
    av_path_category_hint,
    classify_av_work,
    decide_av_boxset_category,
)
from app.domain.av.identity import parse_av_identity
from app.infra.av_store import _av_ctx_matches_leaf


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_adult_short_drama_appended_without_shifting_existing_ids():
    """新增成人短剧必须追加在 AV_VIRTUAL_LIBRARIES 末尾，避免已有 av_cat_XX 索引漂移。"""
    assert AV_VIRTUAL_LIBRARIES[0] == "有码"
    assert AV_VIRTUAL_LIBRARIES[27] == "AV未分类（待复核）"
    assert AV_VIRTUAL_LIBRARIES[-1] == "成人短剧"
    cn_group = dict(AV_CATEGORY_TREE)["国产成人"]
    assert "成人短剧" in cn_group
    assert cn_group == ("国产传媒", "网红博主", "探花约拍", "私拍自拍", "成人短剧")


def test_ai_and_adult_short_drama_classification_and_isolation():
    """AI短剧 / 成人短剧应归入「成人短剧」并打 AI 标签，且不误伤标准日系番号，也不漏进有码。"""
    ident_ai = parse_av_identity(
        "AI短剧 霸道总裁的秘密 第01集.mp4",
        title="AI短剧 霸道总裁的秘密 第01集",
        library_name="国产成人",
    )
    assert ident_ai.is_short_drama is True
    assert ident_ai.is_ai_generated is True
    res_ai = classify_av_work(ident_ai, [], library_hint="国产成人")
    assert res_ai.primary_category == "成人短剧"
    assert "AI" in res_ai.av_tags
    assert "有码" not in res_ai.version_categories
    assert "2D 里番" not in res_ai.version_categories

    ident_cn = parse_av_identity(
        "都市迷情竖屏微短剧.mp4",
        title="都市迷情竖屏微短剧",
        folder_name="成人短剧",
    )
    res_cn = classify_av_work(ident_cn, [], library_hint="成人短剧")
    assert res_cn.primary_category == "成人短剧"
    assert "AI" not in res_cn.av_tags

    # 标准日系商业番号不受影响
    ident_jp = parse_av_identity("SSIS-123-C.mp4", title="SSIS-123 新人出道")
    res_jp = classify_av_work(ident_jp, [], library_hint="日本有码")
    assert res_jp.primary_category == "有码"

    # 地区门禁：成人短剧绝不出现在「有码」
    ctx = ({"成人短剧"}, {"AI"}, "", "", "", "成人短剧", False)
    assert _av_ctx_matches_leaf(ctx, "成人短剧") is True
    assert _av_ctx_matches_leaf(ctx, "有码") is False

    # 合集路径与自动归类兼容
    assert av_path_category_hint("/media/AV/AI短剧/系列A/ep1.mp4") == "AI短剧"
    dec = decide_av_boxset_category([], ["AI短剧", "AI短剧"])
    assert dec is not None and dec.category == "成人短剧"


def test_mapping_endpoints_avoid_dead_calendar_and_av_query_loop():
    """后端映射接口不得含 subscription_calendar 死调用与 AV 逐类 query_av_by_category 循环。"""
    from app.api.v1 import routes

    src_views = inspect.getsource(routes._read_emby_views_uncached)
    src_subs = inspect.getsource(routes._get_all_mapping_sublists_uncached)
    assert "subscription_calendar(" not in src_views
    assert "query_av_by_category(" not in src_views
    assert "count_av_categories(" in src_views
    assert "set_emby_mode_override(" in src_views
    assert "query_av_by_category(" not in src_subs
    assert "count_av_categories(" in src_subs
    assert "_get_emby_views_payload_cached(" in src_subs
    assert "_read_emby_views_uncached(" not in src_subs


def test_dashboard_missing_center_total_includes_stale_works():
    """侧边栏缺源中心角标必须纳入 suspected_missing / long_missing，与缺源中心全部问题对齐。"""
    from app.api.v1 import routes

    src_dash = inspect.getsource(routes._dashboard_uncached)
    assert "missing_center_ids |= _stale_wids" in src_dash


def test_sidebar_settings_group_stays_open_on_space_switch():
    """侧边栏切空间时须按 currentNavGroup() !== 'settings' 判断，防止缺源/墓碑/图解自动折叠。"""
    sidebar_src = (REPO_ROOT / "frontend/src/components/SidebarNav.vue").read_text(encoding="utf-8")
    assert "if (currentNavGroup() !== 'settings')" in sidebar_src
    assert "if (!route.path.startsWith('/settings'))" not in sidebar_src


def test_global_default_sort_is_recent_added_desc():
    """v3.5.57：Web 全局默认排序应为最新入库倒序，且后端 recent 排序使用真实入库时间而非扫库 last_seen_at。"""
    from app.api.v1 import routes

    lib_src = (REPO_ROOT / "frontend/src/views/LibraryView.vue").read_text(encoding="utf-8")
    assert "sort_by: 'recent'" in lib_src
    assert "sort_by: 'featured'" not in lib_src
    list_src = inspect.getsource(routes._list_works_uncached)
    assert "def _added_dt(" in list_src
    assert "_dt_k(_added_dt(w), is_asc)" in list_src
    warm_src = inspect.getsource(routes._warm_routes_caches)
    assert 'sort_by="recent"' in warm_src
