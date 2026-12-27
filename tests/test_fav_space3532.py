"""收藏空间隔离残留回归（v3.5.32）。

播放器常规收藏（_dyn_works/_query_works）v3.5.23 后已干净；
残留是 Web 作品查询影视收藏/百看不厌/终局过滤只看大类单轴，
state=midnight 但大类非午夜、pending 收藏会漏进 Web 常规收藏，
与播放器/计数两轴口径不一致。本测试钉两轴判定与源码口径。
"""
import pathlib
from types import SimpleNamespace

from app.services.classifier import is_midnight_visible, is_regular_visible


def _w(state="normal", cat="华语电影", review="confirmed"):
    return SimpleNamespace(classification_state=state, primary_category=cat,
                           review_status=review)


def test_two_axis_favorite_buckets():
    assert is_regular_visible(_w())
    assert not is_regular_visible(_w(state="midnight", cat="华语电影"))
    assert is_midnight_visible(_w(state="midnight", cat="华语电影"))
    assert not is_regular_visible(_w(review="pending"))
    assert is_midnight_visible(_w(cat="午夜剧场", review="pending"))
    assert not is_regular_visible(_w(state="av", cat="AV"))


def test_web_works_query_uses_two_axis_for_favorites():
    src = pathlib.Path("backend/app/api/v1/routes.py").read_text()
    fav = src.split('elif category == "影视收藏":', 1)[1].split("elif adult_mode", 1)[0]
    assert "is_regular_visible(w)" in fav
    assert "is_midnight_visible(w)" in fav
    assert 'primary_category != "午夜剧场"' not in fav
