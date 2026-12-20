"""P1 v2.5.22 行为化测试：真全量备份/原子恢复/演练、secret 加密、
多用户 fail-closed、批量墓碑字段、身份重复扫描。"""
import sys
import uuid

sys.path.insert(0, "backend")

from app.core import config
from app.db.session import Session, init_db
from app.models.schema import AppState, Tombstone, UserWorkState, VlUser, Work
from app.services import users as _users
from app.services.full_backup import (export_full_backup, restore_full_backup,
                                      verify_full_backup)
from app.services.identity_scan import scan_identity_duplicates
from app.services.secret_vault import decrypt_value, encrypt_value, is_encrypted

init_db()


def _mk_work(title, tmdb=""):
    with Session() as s:
        w = Work(media_type="movie", canonical_title=title, year=2020, tmdb_id=tmdb)
        s.add(w)
        s.commit()
        return w.work_id


def test_secret_vault_roundtrip_and_legacy_plaintext():
    enc = encrypt_value("s3cret-token")
    assert is_encrypted(enc) and "s3cret-token" not in enc
    assert decrypt_value(enc) == "s3cret-token"
    assert decrypt_value("legacy-plain") == "legacy-plain"
    assert decrypt_value("enc:v1:not-a-token") == ""  # fail-closed


def test_runtime_config_secret_encrypted_at_rest():
    from app.services.runtime_config import apply_runtime_config, save_runtime_config

    save_runtime_config({"mp_api_token": "mp-secret-123"}, [])
    with Session() as s:
        raw = s.get(AppState, "runtime_config").value
    assert is_encrypted(raw["mp_api_token"])
    assert "mp-secret-123" not in str(raw)
    apply_runtime_config()
    assert config.MP_API_TOKEN == "mp-secret-123"
    save_runtime_config({}, ["mp_api_token"])


def test_full_backup_verify_and_atomic_restore():
    wid = _mk_work("P1全量测试片", tmdb="990001")
    with Session() as s:
        u = VlUser(username=f"p1user-{uuid.uuid4().hex[:6]}", role="user")
        s.add(u)
        s.flush()
        s.add(UserWorkState(user_id=u.user_id, work_id=wid, is_favorite=True,
                            personal_rating=9))
        s.commit()
        uid = u.user_id
    fp = export_full_backup(encrypt=True)
    name = fp.rsplit("/", 1)[-1]
    assert name.startswith("vl-full-") and name.endswith(".enc")
    drill = verify_full_backup(name)
    assert drill["ok"] and drill["tables"]["user_work_state"] >= 1
    assert drill["tables"]["works"] >= 1 and "vl_sessions" not in drill["tables"]
    # 篡改本地状态后原子恢复应把评分改回备份值
    with Session() as s:
        st = s.get(UserWorkState, (uid, wid))
        st.personal_rating = 1
        s.commit()
    res = restore_full_backup(name)
    assert res["ok"] and res["atomic"]
    with Session() as s:
        assert s.get(UserWorkState, (uid, wid)).personal_rating == 9


def test_full_backup_corrupt_zero_write():
    fp = export_full_backup(encrypt=False)
    name = fp.rsplit("/", 1)[-1]
    p = config.BACKUP_DIR / name
    text = p.read_text(encoding="utf-8")
    p.write_text(text.replace("P1全量测试片", "被篡改标题"), encoding="utf-8")
    assert verify_full_backup(name)["ok"] is False
    assert restore_full_backup(name)["ok"] is False


def test_unauthenticated_fail_closed_namespaces():
    token = _users.set_current_user(None)  # 请求上下文未登录
    try:
        assert _users.is_super() is False
        assert _users.state_key("collections_order") == "collections_order:anonymous"
        assert _users.cover_scope("regular") == "uanon_regular"
        assert _users.user_cache_prefix() == "u:anon:"
    finally:
        _users.reset_current_user(token)


def test_batch_tombstone_fields_exist():
    wid = _mk_work("墓碑字段片")
    with Session() as s:
        s.add(Tombstone(scope="work", work_id=wid, media_type="movie",
                        title_snapshot="墓碑字段片", year_snapshot=2020,
                        reason="批量删除", active=True))
        s.commit()
        tb = s.query(Tombstone).filter_by(work_id=wid).one()
        assert (tb.media_type, tb.title_snapshot, tb.year_snapshot) == (
            "movie", "墓碑字段片", 2020)


def test_identity_scan_reports_without_deleting():
    _mk_work("重复甲", tmdb="990002")
    _mk_work("重复乙", tmdb="990002")
    with Session() as s:
        before = s.query(Work).filter_by(tmdb_id="990002").count()
        rep = scan_identity_duplicates(s)
        after = s.query(Work).filter_by(tmdb_id="990002").count()
    assert before == after == 2
    assert rep["tmdb_duplicate_groups"] >= 1
    assert any(x["tmdb_id"] == "990002" for x in rep["tmdb_samples"])
