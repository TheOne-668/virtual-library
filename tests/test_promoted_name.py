"""v2.3.78 二级升主只显二级本名。"""
import sys
sys.path.insert(0, "backend")
from app.emby_server.router import _promoted_disp_name

def test_no_prefix():
    assert _promoted_disp_name("订阅中心", "今日更新", {"订阅中心"}) == ("今日更新", "订阅中心 · 今日更新")
    assert _promoted_disp_name("订阅中心", "播出日历", set())[0] == "播出日历"
    assert _promoted_disp_name("午夜剧场", "韩国", set())[0] == "韩国"
    assert _promoted_disp_name("自定义片单", "我的单", set())[0] == "我的单"

def test_collision_keeps_prefix():
    assert _promoted_disp_name("电视剧", "大陆", {"大陆"})[0] == "电视剧 · 大陆"

if __name__ == "__main__":
    test_no_prefix(); test_collision_keeps_prefix(); print("ok")
