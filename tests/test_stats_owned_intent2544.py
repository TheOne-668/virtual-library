"""v2.5.44 资源统计口径 + UHD 污染防复发（哥哥 2026-12-23 批准清理）。

1. 看板 KPI 电影/剧集/总集数主数只数已入库 owned，意向 intent 单列副行，
   总数保留 *_total；totals 同步拆 works/movies/series 的 owned/intent。
2. totals.episodes/resources/stale 按当前模式过滤（此前全库数）。
3. 单服单轮收藏+历史 distinct 超守卫上限整服中止，不新建作品。
"""
import pathlib
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
ROUTES = (ROOT / "backend/app/api/v1/routes.py").read_text(encoding="utf-8")
INDEX = (ROOT / "backend/app/static/index.html").read_text(encoding="utf-8")
PS = (ROOT / "backend/app/services/progress_sync.py").read_text(encoding="utf-8")


def test_kpi_owned_main_intent_sub():
    assert '"movies_intent"' in ROUTES and '"series_intent"' in ROUTES
    assert '"episodes_intent"' in ROUTES and '"episodes_total"' in ROUTES
    assert 'w.asset_status == "owned"' in ROUTES
    for label in ("电影（已入库）", "剧集（已入库）", "总集数（已入库）",
                  "意向 ", "意向集数 "):
        assert label in INDEX


def test_totals_split_and_mode_filtered():
    for key in ('"works_owned"', '"works_intent"', '"movies_owned"',
                '"movies_intent"', '"series_owned"', '"series_intent"'):
        assert key in ROUTES
    # 集数/资源/失效资源都按模式作品集过滤，不再全库 count
    assert "id_in(Episode.work_id, mode_wids" in ROUTES  # v2.5.47 大 IN 改 ANY
    assert "id_in(ResourceVersion.work_id, mode_wids" in ROUTES
    assert "select(func.count(Episode.episode_id)))" not in ROUTES
    assert "select(func.count(ResourceVersion.resource_id)))" not in ROUTES


def test_personal_guard_aborts_huge_pull(monkeypatch):
    from app.services import progress_sync as ps

    assert ps._PERSONAL_WORK_GUARD == 3000
    assert "guard_aborted" in PS

    def fake_fetch(client, filter_name, item_types):
        if item_types == "Episode":
            return [], 0, False
        n = ps._PERSONAL_WORK_GUARD + 1
        items = [{"Id": str(i), "Type": "Movie", "Name": f"片{i}",
                  "UserData": {"Played": True}} for i in range(n)]
        return items, n, False

    monkeypatch.setattr(ps, "_fetch_filtered_items", fake_fetch)
    monkeypatch.setattr(ps, "_dead_work_ids", lambda session: set())
    src = SimpleNamespace(name="UHD", source_id=__import__("uuid").uuid4())
    counts = ps._pull_personal_source(None, src, SimpleNamespace(user_id="u"))
    assert counts["guard_aborted"] == 1
    assert counts["created_works"] == 0
    assert "超过守卫上限" in counts["guard_reason"]
