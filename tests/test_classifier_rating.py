"""分级误判回归：CA-18+ 等普通电视剧分级不归午夜，真成人分级仍归午夜。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services.classifier import classify_work


def _cat(rating, **kw):
    return classify_work(
        media_type=kw.get("media_type", "tv"),
        genres=kw.get("genres", ["剧情", "喜剧"]),
        origin_country=kw.get("origin_country", ["CN"]),
        original_title="赘婿",
        official_rating=rating,
        library_name=kw.get("library_name", ""),
    )[0]


def test_country_prefix_bare_18_not_midnight():
    # 《赘婿》2021 真人版 Emby 分级 CA-18+，应归国产剧而非午夜剧场
    assert _cat("CA-18+") == "国产剧"
    assert _cat("GB-18") == "国产剧"
    assert _cat("KR-19") != "午夜剧场"
    assert _cat("TV-PG") == "国产剧"
    assert _cat("TV-MA") == "国产剧"


def test_true_adult_ratings_still_midnight():
    for rating in ("NC-17", "R18+", "AU-R18+", "SAM18", "CAT III", "HK-III", "三级", "18", "18+", "XXX"):
        assert _cat(rating, media_type="movie") == "午夜剧场", rating


def test_midnight_library_name_still_midnight():
    assert _cat("CA-18+", library_name="午夜剧场-115") == "午夜剧场"
    assert _cat("", genres=["动画", "喜剧"], library_name="国漫") == "国漫"
