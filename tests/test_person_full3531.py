"""播放器人物全集普通未入库合成条目回归（v3.5.31）。

哥哥定播放器点演员也显全集：outside 合成条目确定性 ID、
三空间隔离、DTO 标记未入库、注册表落盘可反查详情。
"""
from app.core import config
from app.emby_server import router as R


def test_outside_id_deterministic_and_space_isolated():
    item = {"media_type": "movie", "tmdb_id": "12345"}
    a = R._outside_item_id("regular", item)
    assert a == R._outside_item_id("regular", dict(item))
    assert a != R._outside_item_id("midnight", item)
    av = {"number": "jul-275"}
    assert R._outside_item_id("av", av) == R._outside_item_id(
        "av", {"number": "JUL-275"})


def test_outside_dto_marks_not_in_library():
    item = {"_outside_id": "a" * 32, "_space": "regular",
            "_person_name": "沈腾", "_person_id": "b" * 32,
            "title": "库外片", "media_type": "movie", "tmdb_id": "999",
            "year": 2020, "rating": 7.5, "overview": "简介",
            "roles": ["主角"]}
    dto = R._outside_dto(item, "srv")
    assert dto["Type"] == "Movie"
    assert dto["Tags"][0] == "普通未入库"
    assert dto["ProviderIds"] == {"Tmdb": "999"}
    assert dto["MediaSources"] == []
    assert dto["UserData"]["IsFavorite"] is False
    assert dto["People"][0]["Name"] == "沈腾"


def test_outside_registry_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "POSTER_DIR", tmp_path)
    oid = "c" * 32
    R._outside_register({oid: {"_outside_id": oid, "_space": "av",
                               "title": "JUL-275", "number": "JUL-275"}})
    ent = R._outside_lookup(oid)
    assert ent and ent["_space"] == "av"
    assert R._outside_lookup("d" * 32) is None
