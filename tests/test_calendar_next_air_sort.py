# -*- coding: utf-8 -*-
"""v2.4.35 播出日历按下一集播出日期先后排（哥哥 2026-12-16 定）。"""
import sys, uuid
sys.path.insert(0, "backend")
from app.emby_server import router as R

def _row(title, next_date="", is_today=False):
    return {"work_id": uuid.uuid4().hex, "title": title,
            "next_date": next_date, "is_today": is_today}

def test_calendar_flat_sorted_by_next_air_date(monkeypatch):
    # 今天周三：周五(12-18) 应排在下周一(12-21) 前，周四(12-17) 最前
    fri = _row("周五剧", "2026-12-18")
    mon = _row("下周一剧", "2026-12-21")
    thu = _row("周四剧", "2026-12-17")
    today = _row("今日剧", "", is_today=True)
    nodate = _row("无日期剧", "")
    days = [[mon], [], [today], [thu], [fri], [], [nodate]]
    monkeypatch.setattr(R, "_calendar_data",
                        lambda: {"date": "2026-12-16", "today": [today], "days": days})
    ids = R._parent_work_ids(None, set(), R.CAL_ROOT_ID)
    expect = [today, thu, fri, mon, nodate]
    assert [i.hex for i in ids] == [r["work_id"] for r in expect]

def test_frontend_week_sort_by_next_date():
    html = open("backend/app/static/index.html", encoding="utf-8").read()
    assert "按下一集播出日排" in html
    assert "按周一到周日排序" not in html
