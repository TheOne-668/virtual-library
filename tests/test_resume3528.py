"""v3.5.28 回归：已看+断点进 Resume、远程在看清已看、排序真实时间优先。"""
import uuid
from datetime import datetime, timedelta, timezone
import pytest
from app.db.session import Session, engine, set_emby_mode_override, reset_emby_mode_override
from app.emby_server import router as R
from app.models.schema import Base, Episode, Work
from app.services.progress_sync import apply_progress_candidate

TAG="3528resume"; NOW=datetime(2026,12,26,tzinfo=timezone.utc)

def test_remote_inprogress_clears_played():
    w=Work(work_id=uuid.uuid4(),media_type="tv",canonical_title=TAG,is_played=True,
           playback_position_ticks=100,last_played_at=NOW-timedelta(days=1),
           last_played_source="emby",meta_json={})
    assert apply_progress_candidate(w,200,NOW,remote_played=False)=="updated"
    assert w.is_played is False and w.playback_position_ticks==200
    # 同断点远程在看也清存量已看
    w.is_played=True
    assert apply_progress_candidate(w,200,NOW,remote_played=False)=="updated"
    assert w.is_played is False
    # 远程已看不误清
    w.is_played=True
    apply_progress_candidate(w,300,NOW+timedelta(hours=1),remote_played=True)
    assert w.is_played is True

@pytest.fixture()
def seeded():
    Base.metadata.create_all(engine)
    series=Work(work_id=uuid.uuid4(),media_type="tv",canonical_title=f"{TAG}剧",
        original_title=f"{TAG}剧",sort_title=f"{TAG}剧",primary_category="国产剧",
        classification_state="normal",review_status="confirmed",asset_status="owned",
        year=2024,genres=[],meta_json={"runtime_ticks":3600*10_000_000},
        is_played=True,season_count=1,episode_count=1,
        first_seen_at=NOW,created_at=NOW,last_seen_at=NOW)
    ep=Episode(episode_id=uuid.uuid4(),work_id=series.work_id,season_number=1,
        episode_number=206,title="慕兰之战30",is_played=True,
        playback_position_ticks=7929310000,last_played_at=NOW,
        last_played_source="emby",
        meta_json={"runtime_ticks":12612910000},first_seen_at=NOW,last_seen_at=NOW)
    with Session() as s:
        s.add(series);s.commit();s.add(ep);s.commit()
    yield series,ep
    with Session() as s:
        for row in [s.get(Episode,ep.episode_id),s.get(Work,series.work_id)]:
            if row: s.delete(row)
        s.commit()

def test_played_episode_with_position_in_resume(seeded):
    series,ep=seeded
    tok=set_emby_mode_override("living_room")
    try:
        out=R.resume_items(R.EMBY_USER_ID,Limit=200,StartIndex=0)
        mine=[x for x in out["Items"] if x["Id"]==f"ep_{ep.episode_id.hex}"]
        assert len(mine)==1  # 一剧一条、父剧已看不挡
        assert mine[0]["UserData"]["PlaybackPositionTicks"]==7929310000
        assert mine[0]["UserData"]["PlayedPercentage"]==pytest.approx(62.9,abs=0.2)
    finally:
        reset_emby_mode_override(tok)
