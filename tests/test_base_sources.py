"""初始源叠加基本盘单测（sqlite 内存）：登记/并集/隐藏过滤/删除孤儿。"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session as OrmSession, sessionmaker, with_loader_criteria
from sqlalchemy import event

from app.models.schema import Base, Favorite, ResourceVersion, Source, Work
from app.services import base_sources as bs
from app.services.base_filter import base_filter_active, disable_base_filter, hidden_work_ids_subquery


def _engine():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)

    @event.listens_for(OrmSession, "do_orm_execute")
    def _apply(state):
        if not state.is_select or state.is_column_load or state.is_relationship_load:
            return
        if not base_filter_active():
            return
        state.statement = state.statement.options(
            with_loader_criteria(Work, lambda cls: ~cls.work_id.in_(hidden_work_ids_subquery()), include_aliases=True)
        )

    return sessionmaker(bind=e, expire_on_commit=False)


def test_initial_overlay_hide_delete():
    Session = _engine()
    with Session() as s:
        emby = Source(kind="emby", name="HomeEmby（New）", base_url="http://x", enabled=True)
        s.add(emby); s.flush()
        w1 = Work(media_type="movie", canonical_title="Emby片")
        w2 = Work(media_type="movie", canonical_title="初始独有")
        w3 = Work(media_type="movie", canonical_title="初始收藏")
        s.add_all([w1, w2, w3]); s.flush()
        s.add(ResourceVersion(source_id=emby.source_id, emby_item_id="1", work_id=w1.work_id))
        s.add(Favorite(work_id=w3.work_id))
        s.commit()

        ov = bs.overview(s)
        assert ov["initial"]["count"] == 3, ov
        assert ov["base"]["count"] == 1 and ov["base"]["kind"] == "emby", ov
        assert ov["overlap"] == 1 and ov["union_visible"] == 3, ov

        bs.set_initial_visible(s, False)
        assert s.scalar(select(func.count(Work.work_id))) == 1
        assert [w.canonical_title for w in s.scalars(select(Work)).all()] == ["Emby片"]
        with disable_base_filter():
            assert s.scalar(select(func.count(Work.work_id))) == 3

        bs.set_initial_visible(s, True)
        assert s.scalar(select(func.count(Work.work_id))) == 3

        result = bs.delete_initial(s)
        assert result["delete_report"] == {"only_initial": 2, "soft_deleted": 1, "orphans_kept_hidden": 1}, result
        assert s.scalar(select(func.count(Work.work_id))) == 1
        # 换 Trakt 基本盘：无 Trakt 收藏轨迹时成员 0，初始已删仍隐藏
        ov2 = bs.set_base_source(s, "trakt_collection")
        assert ov2["base"]["kind"] == "trakt_collection" and ov2["base"]["count"] == 0, ov2


def test_display_source_name_shows_real_server_name():
    generic = Source(kind="emby", name="基本盘 Emby", config_json={"server_name": "HomeEmby（New）"})
    assert bs.display_source_name(generic) == "基本盘 Emby（HomeEmby（New））"
    remote = Source(kind="emby", name="基本盘 Emby", config_json={"remote_server_name": "HomeEmby（影视）"})
    assert bs.display_source_name(remote) == "基本盘 Emby（HomeEmby（影视））"
    unknown = Source(kind="emby", name="基本盘 Emby", config_json={})
    assert bs.display_source_name(unknown) == "基本盘 Emby"
    named = Source(kind="emby", name="HomeEmby（New）", config_json={"server_name": "HomeEmby（New）"})
    assert bs.display_source_name(named) == "HomeEmby（New）"
