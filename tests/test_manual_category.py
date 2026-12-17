from types import SimpleNamespace
from backend.app.services.classifier import work_region_code, midnight_subcategory
def w(**kw):
    d=dict(origin_country=["Hong Kong"],original_title="阳光灿烂的日子",overview="",tmdb_id="161285",imdb_id="",sub_category="",category_locked=False,category_source="auto")
    d.update(kw); return SimpleNamespace(**d)
def test_manual_region_locked_wins():
    x=w(sub_category="大陆",category_locked=True,category_source="manual")
    assert work_region_code(x,midnight=True)=="cn"
    assert midnight_subcategory(work=x)=="大陆"
def test_unlocked_sub_ignored():
    assert work_region_code(w(sub_category="大陆"),midnight=True)=="hktw"

def test_sub_category_is_real_column_with_migration():
    # v2.4.43 曾把 sub_category 当临时属性赋值、库里无此列，手动锁定后详情接口 500
    from backend.app.models.schema import Work
    assert "sub_category" in Work.__table__.columns
    import inspect
    from backend.app.db import session as db_session
    assert "ADD COLUMN IF NOT EXISTS sub_category" in inspect.getsource(db_session._ensure_columns)
