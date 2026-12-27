"""演职员头像照片回归（v3.5.20）：AV 详情/收藏头像只有首字兜底图。

根因：av_people 入账只有 name/role，源 AV Emby 人物 ImageTags 为空，
TMDB 查无 AV 女优，Web av-avatar 走 AVDB Gfriends 代理但 AVDB 登录
503；播放器头像链路从未接 Gfriends。修复：直连 Gfriends 官方仓库
（jsdelivr）+ 简体变体匹配，绕过首字图负缓存试一次真图，tag 随
真人照有无变化让播放器重拉。
"""
import uuid

import pytest

from app.db.session import Session, engine
from app.emby_server import router as R
from app.models.schema import Base, Work

JPEG = b"\xff\xd8\xff" + b"x" * 2000


@pytest.fixture(scope="module", autouse=True)
def _tables():
    Base.metadata.create_all(engine)


@pytest.fixture()
def av_work(tmp_path, monkeypatch):
    monkeypatch.setattr(R.config, "POSTER_DIR", tmp_path)
    row = Work(work_id=uuid.uuid4(), media_type="movie",
               canonical_title="AV片", primary_category="AV",
               classification_state="av", review_status="confirmed",
               meta_json={"av_people": [{"name": "测试女优", "role": "女优"}]})
    with Session() as s:
        s.add(row)
        s.commit()
    R._PERSON_INDEX["map"] = {}
    R._PERSON_INDEX["at"] = 0.0
    yield row
    with Session() as s:
        w = s.get(Work, row.work_id)
        if w:
            s.delete(w)
            s.commit()
    R._PERSON_INDEX["map"] = {}
    R._PERSON_INDEX["at"] = 0.0


def test_gf_name_variants():
    # 简体译名 -> 日文汉字 / 繁体变体，原名排第一
    v = R._gf_name_variants("松下纱荣子")
    assert v[0] == "松下纱荣子"
    assert "松下紗栄子" in v
    assert "松下紗榮子" in v
    assert R._gf_name_variants("五日市芽依") == ["五日市芽依"]


def test_person_image_tag_flips_with_photo(tmp_path, monkeypatch):
    monkeypatch.setattr(R.config, "POSTER_DIR", tmp_path)
    pid = R._det_id("person", "测试女优")
    assert R._person_image_tag(pid).endswith("0")
    pdir = tmp_path / "persons"
    pdir.mkdir(parents=True)
    (pdir / f"{pid}.jpg").write_bytes(JPEG)
    # v3.5.25 tag 带照片指纹（大小+mtime），不再是 0/1 两档
    tag = R._person_image_tag(pid)
    assert tag != pid[:11] + "0" and len(tag) == 12


def test_av_avatar_gfriends_bypasses_gen_negative_cache(av_work, tmp_path,
                                                        monkeypatch):
    pid = R._det_id("person", "测试女优")
    pdir = tmp_path / "persons"
    pdir.mkdir(parents=True, exist_ok=True)
    # 存量首字兜底图新鲜（24h 负缓存内），旧链路会直接返回它
    (pdir / f"{pid}_gen.jpg").write_bytes(b"\xff\xd8\xff" + b"g" * 2000)
    calls = []

    def fake_gf(name):
        calls.append(name)
        return JPEG, "hit"

    monkeypatch.setattr(R, "_gfriends_avatar_bytes", fake_gf)
    with Session() as s:
        ent = R._person_index(s)[pid]
        assert ent["is_av"] is True
        data = R._person_avatar_bytes(s, pid)
    assert data == JPEG
    assert calls == ["测试女优"]
    assert (pdir / f"{pid}.jpg").read_bytes() == JPEG


def test_av_avatar_miss_marker_negative_cache(av_work, tmp_path, monkeypatch):
    pid = R._det_id("person", "测试女优")
    calls = []

    def fake_gf(name):
        calls.append(name)
        return None, "miss"

    monkeypatch.setattr(R, "_gfriends_avatar_bytes", fake_gf)
    # AVDB 代理兜底也无图（登录失效等），不打外网
    import app.adapters.av_metadata as avm
    monkeypatch.setattr(avm, "search_av_actor_avatar_bytes",
                        lambda s, n: None)
    with Session() as s:
        first = R._person_avatar_bytes(s, pid)
        second = R._person_avatar_bytes(s, pid)
    assert first and first[:3] == b"\xff\xd8\xff"  # 首字兜底图
    assert second == first
    assert calls == ["测试女优"]  # 未命中标记挡住第二次外网尝试
    marker = tmp_path / "persons" / f"{pid}_gf.txt"
    assert marker.read_text(encoding="utf-8") == "miss"
