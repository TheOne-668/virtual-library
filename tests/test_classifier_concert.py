"""演唱会分类回归（2026-12-17）：TMDB「音乐」类型是音乐题材电影，不等同演唱会。

真演唱会只认强信号：标题含演唱会/巡回等、源库名含演唱会、纯音乐体裁。
动画+音乐优先动画电影。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services.classifier import classify_work


def _cat(**kw):
    return classify_work(media_type="movie", **kw)[0]


def test_music_drama_is_movie_not_concert():
    # 波西米亚狂想曲 / 健听女孩 / 爆裂鼓手一类：音乐+剧情回电影大类
    assert _cat(title="波西米亚狂想曲", genres=["音乐", "剧情"], origin_country=["US"]) == "欧美电影"
    assert _cat(title="健听女孩", genres=["剧情", "音乐", "爱情"], origin_country=["FR", "US"]) == "欧美电影"
    assert _cat(title="奇怪的她", genres=["剧情", "喜剧", "音乐"], origin_country=["South Korea"]) == "日韩电影"


def test_animation_music_is_animation_movie():
    # 寻梦环游记 / 心灵奇旅一类：动画优先，不被演唱会截走
    assert _cat(title="寻梦环游记", genres=["家庭", "动画", "音乐", "冒险"], origin_country=["US"]) == "动画电影"
    assert _cat(title="幻想曲2000", genres=["动画", "家庭", "音乐"], origin_country=["US"]) == "动画电影"


def test_true_concert_strong_signals():
    # 标题强信号
    assert _cat(title="周杰伦：魔天伦世界巡回演唱会", genres=["音乐"], origin_country=["CN"]) == "演唱会"
    assert _cat(title="某歌手 Live Concert", genres=["音乐", "剧情"]) == "演唱会"
    # 纯音乐体裁兜底（标题没标演唱会）
    assert _cat(title="王者荣耀 2025·共创之夜", genres=["音乐"]) == "演唱会"
    assert _cat(title="电视先锋群星会", genres=["音乐", "电视电影"]) == "演唱会"
    # 源库名强信号
    assert _cat(title="无标题现场", genres=["音乐", "剧情"], library_name="演唱会-115") == "演唱会"


def test_live_word_alone_not_concert():
    # Live 单独出现不作信号，避免误判普通电影
    assert _cat(title="Live Free or Die Hard", genres=["动作", "音乐"], origin_country=["US"]) == "欧美电影"
