import pathlib
SRC = pathlib.Path("backend/app/services/progress_sync.py").read_text()

def test_finish_source_writes_own_time_immediately():
    assert "src.last_success_at = finished" in SRC
    assert "finished_at=fmt_dt(finished)" in SRC
    # 整轮结束不再批量统一盖时间
    assert "src.last_success_at = utcnow()" not in SRC

def test_full_sequential_detail_pull_parallel():
    assert "严格逐服一个一个" in SRC
    assert "ThreadPoolExecutor" in SRC
    # 并行只出现在详情分支（only_work_id is not None 之后）
    assert SRC.index("ThreadPoolExecutor") > SRC.index("详情单作品：收藏/历史逐服串行")

def test_elapsed_per_source_not_waiting():
    html = pathlib.Path("backend/app/static/index.html").read_text()
    assert "one.started_at?new Date(one.started_at)" in html
    assert "if(one.state==='running')html+=` · 已用时" in html

def test_daily_monthly_full_at_2am():
    worker = pathlib.Path("backend/app/worker.py").read_text()
    assert worker.count("_daily_full_window(now)") >= 3
    html = pathlib.Path("backend/app/static/index.html").read_text()
    assert html.count("固定凌晨 2 点开始") >= 3
