"""多用户系统单测（sqlite 内存）：管理员种子、密码、会话、overlay 隔离、命名空间。"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.models.schema import Base, VlUser, Work
from app.services import users


def _session():
    e = create_engine("sqlite://")
    Base.metadata.create_all(e)
    return sessionmaker(bind=e, expire_on_commit=False)()


def test_admin_seed_and_password_session():
    s = _session()
    admin = users.ensure_admin(s)
    s.commit()
    assert admin.role == "super_admin" and admin.username
    # 管理员无密码时空密码仅可信网段可登录（v2.5.21 SEC-02），错密码不行
    if not admin.password_hash:
        assert users.authenticate(s, admin.username, "") is None
        assert users.authenticate(s, admin.username, "", allow_empty_password=True) is not None
        assert users.authenticate(s, admin.username, "wrong") is None
    u = VlUser(username="alice", display_name="Alice",
               password_hash=users.hash_password("secret1"), role="user", enabled=True)
    s.add(u); s.commit()
    assert users.authenticate(s, "ALICE", "secret1") is not None
    assert users.authenticate(s, "alice", "bad") is None
    assert "secret1" not in u.password_hash
    token = users.create_session(s, u, kind="web")
    s.commit()
    pub = users.resolve_token(s, token)
    assert pub["username"] == "alice" and pub["role"] == "user"
    users.revoke_token(s, token); s.commit()
    assert users.resolve_token(s, token) is None


def test_overlay_isolation_and_namespace():
    s = _session()
    admin = users.ensure_admin(s)
    alice = VlUser(username="alice", password_hash=users.hash_password("secret1"),
                   role="user", enabled=True)
    w = Work(media_type="movie", canonical_title="测试片", is_favorite=True,
             personal_rating=9, is_played=True)
    s.add_all([alice, w]); s.commit()

    # 管理员看存量个人字段
    users.set_current_user(users.user_public(admin))
    rows = users.personalize_works(s, [w])
    assert rows[0].is_favorite is True and rows[0].personal_rating == 9
    assert users.state_key("emby_views_settings") == "emby_views_settings"
    assert users.cover_scope("shared") == "shared"

    # 普通用户默认空白，写 overlay 不污染共享作品
    users.set_current_user(users.user_public(alice))
    rows = users.personalize_works(s, [w])
    assert rows[0].is_favorite is False and rows[0].personal_rating is None
    assert rows[0].is_played is False
    st = users.get_work_state(s, w.work_id)
    st.is_favorite = True
    st.personal_rating = 7
    s.commit()
    rows = users.personalize_works(s, [w])
    assert rows[0].is_favorite is True and rows[0].personal_rating == 7
    assert w.personal_rating == 9  # 管理员数据未被污染
    assert users.state_key("emby_views_settings") == f"emby_views_settings:{alice.user_id}"
    assert users.cover_scope("shared").endswith("_shared")
    assert users.cover_scope("shared") != "shared"
    users.set_current_user(None)


def test_rate_limit():
    key = "test:alice"
    users.clear_login_failures(key)
    assert not users.login_rate_limited(key)
    for _ in range(10):
        users.note_login_failure(key)
    assert users.login_rate_limited(key)
    users.clear_login_failures(key)
    assert not users.login_rate_limited(key)


def test_three_tier_roles():
    s = _session()
    legacy = VlUser(username="TheOne", password_hash="", role="admin", enabled=True)
    s.add(legacy); s.commit()
    sup = users.ensure_admin(s); s.commit()
    assert sup.role == "super_admin" and sup.username == "TheOne"
    assert users.ensure_admin(s).user_id == sup.user_id
    adm = VlUser(username="bob", password_hash=users.hash_password("secret1"), role="admin", enabled=True)
    usr = VlUser(username="carol", password_hash=users.hash_password("secret1"), role="user", enabled=True)
    s.add_all([adm, usr]); s.commit()
    users.set_current_user(users.user_public(sup))
    assert users.is_super() and users.is_privileged() and users.is_admin()
    users.set_current_user(users.user_public(adm))
    assert not users.is_super() and users.is_privileged() and not users.is_admin()
    assert users.state_key("k") == f"k:{adm.user_id}"
    users.set_current_user(users.user_public(usr))
    assert not users.is_super() and not users.is_privileged() and not users.is_admin()
    users.set_current_user(None)


def test_super_rename_password_keeps_identity():
    s = _session()
    sup = users.ensure_admin(s); s.commit()
    uid = sup.user_id
    users.sync_super_identity(s, username="Boss668", password="secret9"); s.commit()
    assert sup.user_id == uid and sup.username == "Boss668" and sup.display_name == "Boss668"
    assert users.authenticate(s, "boss668", "secret9") is not None
    assert users.authenticate(s, "TheOne", "secret9") is None
    other = VlUser(username="alice2", password_hash=users.hash_password("secret1"), role="user", enabled=True)
    s.add(other); s.commit()
    try:
        users.sync_super_identity(s, username="ALICE2")
        raise AssertionError("duplicate username accepted")
    except ValueError:
        s.rollback()
    users.sync_super_identity(s, password=""); s.commit()
    assert not sup.password_hash
    assert users.authenticate(s, "Boss668", "", allow_empty_password=True) is not None

def test_smart_playlist_only_favorite_is_per_user():
    """智能片单 only_favorite 判个人化后的 is_favorite：普通用户只命中自己
    收藏的，不命中超级管理员收藏的（旧实现读共享 Favorite 表会串）。"""
    from app.models.schema import Favorite
    from app.services.smart_playlists import (
        eval_smart_playlist_works, eval_smart_playlist_works_batch)

    s = _session()
    admin = users.ensure_admin(s)
    alice = VlUser(username="alice_fav", password_hash=users.hash_password("secret1"),
                   role="user", enabled=True)
    # 超管收藏甲（存量字段 + 共享 Favorite 表行，模拟旧数据），乙无人收藏，丙 alice 收藏
    wa = Work(media_type="movie", canonical_title="超管收藏片", primary_category="华语电影",
              is_favorite=True)
    wb = Work(media_type="movie", canonical_title="无人收藏片", primary_category="华语电影",
              is_favorite=False)
    wc = Work(media_type="movie", canonical_title="alice收藏片", primary_category="华语电影",
              is_favorite=False)
    s.add_all([alice, wa, wb, wc]); s.commit()
    s.add(Favorite(work_id=wa.work_id)); s.commit()
    for w in (wa, wb, wc):
        s.refresh(w)  # 加载全部列默认值，personalize 副本才有 rating/year 等字段
    users.set_current_user(users.user_public(alice))
    st = users.get_work_state(s, wc.work_id)
    st.is_favorite = True
    s.commit()

    rule = {"only_favorite": True}
    # 普通用户：只命中自己收藏的丙，不命中超管的甲
    rows = users.personalize_works(s, [wa, wb, wc])
    matched = eval_smart_playlist_works(s, rows, rule)
    assert [w.canonical_title for w in matched] == ["alice收藏片"]
    batch = eval_smart_playlist_works_batch(s, rows, [rule])
    assert [w.canonical_title for w in batch[0]] == ["alice收藏片"]

    # 超级管理员：命中存量收藏甲，不命中 alice 的丙
    users.set_current_user(users.user_public(admin))
    rows = users.personalize_works(s, [wa, wb, wc])
    matched = eval_smart_playlist_works(s, rows, rule)
    assert [w.canonical_title for w in matched] == ["超管收藏片"]
    users.set_current_user(None)
