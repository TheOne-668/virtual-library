"""AV 百看不厌计数1列表0回归（v3.5.45）。

根因：Web 作品列表 category=百看不厌/影视收藏 分支空间判定只分
all/only/else，adult_mode=av 落 else 走 is_regular_visible，AV 作品
恒 False 被滤光；侧边栏计数 dashboard 按 is_av_visible 数，故计数
1、列表 0。修：两分支补 av 档 is_av_visible，四档与计数同口径。
"""
import pathlib
from types import SimpleNamespace

from app.services.classifier import (
    is_av_visible, is_midnight_visible, is_regular_visible)


def _w(state="normal", cat="华语电影", review="confirmed"):
    return SimpleNamespace(classification_state=state, primary_category=cat,
                           review_status=review)


def test_av_work_only_visible_in_av_bucket():
    av = _w(state="av", cat="AV")
    assert is_av_visible(av)
    assert not is_regular_visible(av)
    assert not is_midnight_visible(av)


def test_rewatch_and_favorite_branches_have_av_bucket():
    src = pathlib.Path("backend/app/api/v1/routes.py").read_text()
    for marker in ('elif category == "百看不厌":', 'elif category == "影视收藏":'):
        seg = src.split(marker, 1)[1].split("elif adult_mode", 1)[0]
        assert 'is_av_visible(w) if adult_mode == "av"' in seg, marker
        assert "is_midnight_visible(w)" in seg, marker
        assert "is_regular_visible(w)" in seg, marker
