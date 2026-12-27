"""V3.5 专项回归测试：AV 跨服统一 ID、八步分类漏斗、角色排位、空壳过滤与三空间海报物理隔离。"""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.domain.av.classifier import AvVersionInput, classify_av_work
from app.domain.av.identity import (
    clean_and_rank_av_people,
    is_emby_empty_shell,
    parse_av_identity,
)
from app.domain.types import CensorEdition, SourceRole, SyncDomain, ZhSubType
from app.infra.av_store import AvIngestPayload, ingest_av_item, merge_av_works
from app.models.schema import Base, Source, Work
from app.services.poster_cache import poster_file_for_space, work_poster_space


def test_v35_eight_step_funnel_real_world_cases():
    # 1. SIRO-5731 不得误入探花约拍或有码
    id_siro = parse_av_identity("SIRO-5731.strm", title="SIRO-5731 エマ 23歳 素人应征A片", studio="シロウトTV", library_name="有码")
    assert id_siro.is_jp_amateur is True
    cls_siro = classify_av_work(id_siro, [AvVersionInput("r1", id_siro.censor_edition, id_siro.zh_sub_type, True)], library_hint="有码")
    assert cls_siro.primary_category == "日系素人"
    assert "探花约拍" not in cls_siro.version_categories
    assert "有码" not in cls_siro.version_categories

    # 2. Blacked.26.03.14 Ellie Nova / Lana Sharapova 不得被 'ova' 误杀进里番，且支持两位年份
    id_w1 = parse_av_identity("Blacked.26.03.14-C.strm", title="Blacked.26.03.14 Ellie Nova Irresistible Cutie", studio="Vixen Media Group")
    assert id_w1.is_episodic is False and id_w1.identity_track == "western_scene" and "2026-03-14" in id_w1.canonical_code
    cls_w1 = classify_av_work(id_w1, [AvVersionInput("r1", id_w1.censor_edition, id_w1.zh_sub_type, True)])
    assert cls_w1.primary_category == "欧美厂牌"
    assert "有码" not in cls_w1.version_categories and "原生无码" not in cls_w1.version_categories

    # 3. 国产传媒 SATM-062 / CZ0006 不得漏入有码
    id_cn = parse_av_identity("SATM-062.strm", title="SATM-062 麻豆傳媒映畫", studio="麻豆傳媒映畫")
    cls_cn = classify_av_work(id_cn, [AvVersionInput("r1", id_cn.censor_edition, id_cn.zh_sub_type, True)])
    assert cls_cn.primary_category == "国产传媒"
    assert "有码" not in cls_cn.version_categories

    id_cz = parse_av_identity("CZ0006.mp4", title="CZ0006 长治传媒")
    assert id_cz.canonical_code == "CZ-0006" and id_cz.is_cn_studio is True

    # 4. 里番 WBR-112 (PoROre) 不得漏入有码；3D 动漫进 3D 动漫
    id_h2 = parse_av_identity("WBR-112.strm", title="WBR-112 暑假结束后的她 前编", studio="PoROre：")
    cls_h2 = classify_av_work(id_h2, [AvVersionInput("r1", id_h2.censor_edition, id_h2.zh_sub_type, True)])
    assert cls_h2.primary_category == "2D 里番" and "有码" not in cls_h2.version_categories

    id_h3 = parse_av_identity("[3D同人] 蒂法 4K.mp4", title="[3D同人] 蒂法 4K")
    cls_h3 = classify_av_work(id_h3, [])
    assert cls_h3.primary_category == "3D 动漫"

    # 5. 特殊日系番号：T38-067 / 052626_01 (10musume) / k1363 (TOKYO-HOT)
    assert parse_av_identity("T38-067.strm", title="T38-067 TMA").canonical_code == "T38-067"
    id_10m = parse_av_identity("052626_01.strm", title="052626_01 神谷みく", studio="天然むすめ( 10musume )")
    assert id_10m.is_jp_native is True and id_10m.canonical_code == "052626-01"
    id_th = parse_av_identity("k1363.strm", title="k1363 加藤萌衣", studio="TOKYO-HOT")
    assert id_th.is_jp_native is True and id_th.canonical_code == "TOKYO-HOT-K1363"

    # 6. 国产网红博主与韩国 BJ
    id_inf = parse_av_identity("玩偶姐姐 HongKongDoll 森林.mp4")
    assert classify_av_work(id_inf, []).primary_category == "网红博主"
    id_bj = parse_av_identity("韩国BJ AfreecaTV 大秀录屏.mp4")
    assert classify_av_work(id_bj, []).primary_category == "韩国 BJ"


def test_v35_people_role_ranking_and_empty_shell_filter():
    # 川尻是导演，彩月七緒是女优，且脏词应被彻底清除
    structured, acts = clean_and_rank_av_people(
        [
            {"Name": "画像を拡大する", "Type": "Actor"},
            {"Name": "<img", "Type": "Actor"},
            {"Name": "川尻", "Type": "Director"},
            {"Name": "配角甲", "Type": "Actor"},
            {"Name": "彩月七緒", "Type": "Actor"},
        ],
        title="HSODA-124 彩月七緒 【淫语ASMR】 彩月七绪",
    )
    assert acts[0] == "彩月七緒"
    assert "川尻" not in acts
    assert "画像を拡大する" not in acts
    roles = {p["name"]: p["role"] for p in structured}
    assert roles["彩月七緒"] == "女优"
    assert roles["川尻"] == "导演"

    # Emby 合集空壳过滤
    assert is_emby_empty_shell("ロケ帰り相部屋NTR", media_sources_count=0, duration_seconds=0) is True
    assert is_emby_empty_shell("SSIS-001.strm", media_sources_count=1, duration_seconds=7200) is False


def test_v35_cross_server_unified_id_and_poster_isolation(tmp_path: Path):
    eng = create_engine(f"sqlite:///{tmp_path / 'v35.db'}", future=True)
    Base.metadata.create_all(eng)
    LocalSession = sessionmaker(bind=eng, future=True)

    with LocalSession() as s:
        s1 = Source(name="AV基本盘A", kind="emby", role=SourceRole.OWNED_MEDIA.value, default_sync_domain=SyncDomain.AV.value)
        s2 = Source(name="外部Porn供源B", kind="emby", role=SourceRole.PROVIDER_STREAM.value, default_sync_domain=SyncDomain.AV.value)
        s.add_all([s1, s2])
        s.flush()

        # A 服：259LUXU-1234；B 服（provider_stream）：LUXU-1234 -> 必须归并到同一 work_id 且 B 服标可播
        w1, m1 = ingest_av_item(
            s,
            AvIngestPayload(
                source_id=s1.source_id,
                emby_item_id="a-1",
                raw_name="259LUXU-1234.strm",
                title="259LUXU-1234 测试",
                release_date="2025-11-08",
            ),
        )
        w2, m2 = ingest_av_item(
            s,
            AvIngestPayload(
                source_id=s2.source_id,
                emby_item_id="b-1",
                raw_name="LUXU-1234-UC.mp4",
                title="LUXU-1234 测试 无码破解",
            ),
        )
        assert w1.work_id == w2.work_id
        assert w1.year == 2025
        assert m2.is_playable is True

        # A 服：SSIS001 (无横杠) 与 B 服：SSIS-00001 (5位补零) -> 归并到同一 work_id
        wa, _ = ingest_av_item(s, AvIngestPayload(source_id=s1.source_id, emby_item_id="a-2", raw_name="SSIS001.mp4"))
        wb, _ = ingest_av_item(s, AvIngestPayload(source_id=s2.source_id, emby_item_id="b-2", raw_name="SSIS-00001-C.mkv"))
        assert wa.work_id == wb.work_id

        # 后置无损合并
        wx, _ = ingest_av_item(s, AvIngestPayload(source_id=s1.source_id, emby_item_id="x-1", raw_name="IPX-900.mp4"))
        wy, _ = ingest_av_item(s, AvIngestPayload(source_id=s2.source_id, emby_item_id="y-1", raw_name="IPX-901.mp4"))
        res_m = merge_av_works(s, wx.work_id, wy.work_id)
        assert res_m["merged"] is True and wy.merged_into_work_id == wx.work_id

        # 三空间海报物理隔离路径校验
        assert work_poster_space(wa) == "av"
        assert "/av/" in str(poster_file_for_space("av", str(wa.work_id), "Primary")).replace("\\", "/")
        w_reg = Work(media_type="movie", canonical_title="测试常规", primary_category="电影", classification_state="normal")
        w_mid = Work(media_type="movie", canonical_title="测试午夜", primary_category="午夜剧场", classification_state="midnight")
        assert work_poster_space(w_reg) == "regular"
        assert work_poster_space(w_mid) == "midnight"


class TestRewatchThresholdPlanC:
    def test_smart_playlist_rewatch_threshold_9(self):
        """方案 C：智能片单仅百看不厌口径为 ≥9 分或手动标值得重刷。"""
        from types import SimpleNamespace
        from app.services.smart_playlists import eval_smart_playlist_works

        w10 = SimpleNamespace(
            work_id="1", media_type="movie", primary_category="欧美电影",
            origin_country=["US"], genres=["科幻"], year=2020, rating=8.5,
            personal_rating=10, rewatch_worthy=False, rewatch_count=0,
            is_played=True, is_favorite=True, favorite_intent="loved",
            asset_status="owned", in_library=True, personal_tags=[],
            last_played_at=None, last_seen_at=None, created_at=None,
            canonical_title="A10", original_title="A10", people=[], studios=[],
            best_quality="4K", meta_json={}, playback_position_ticks=0,
            is_pinned=False, pinned_at=None,
        )
        w9 = SimpleNamespace(**{**w10.__dict__, "work_id": "2", "personal_rating": 9, "canonical_title": "A9"})
        w8 = SimpleNamespace(**{**w10.__dict__, "work_id": "3", "personal_rating": 8, "canonical_title": "A8"})
        w8_rw = SimpleNamespace(**{**w10.__dict__, "work_id": "4", "personal_rating": 8, "rewatch_worthy": True, "canonical_title": "A8RW"})

        matched = eval_smart_playlist_works(None, [w10, w9, w8, w8_rw], {"only_rewatch": True})
        ids = {w.work_id for w in matched}
        assert "1" in ids and "2" in ids and "4" in ids
        assert "3" not in ids


class TestPosterHdPlanA:
    def test_upgrade_lowres_skips_manual_locked_and_upgrades_small(self, tmp_path, monkeypatch):
        """方案 A：存量低分海报静默升级应保护人工锁定海报，仅替换宽 < 650px 且新图更清晰的缓存。"""
        import io
        import uuid
        from PIL import Image
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from app.core import config as cfg
        from app.models.schema import Base, PosterCache, Work
        from app.services import poster_cache as pc

        monkeypatch.setattr(cfg, "POSTER_DIR", tmp_path)
        eng = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(eng)
        Sess = sessionmaker(bind=eng)

        def make_jpg(w: int, h: int) -> bytes:
            buf = io.BytesIO()
            Image.new("RGB", (w, h), (30, 60, 90)).save(buf, format="JPEG")
            return buf.getvalue()

        small_bytes = make_jpg(450, 675)
        hd_bytes = make_jpg(900, 1350)

        w_auto = Work(work_id=uuid.uuid4(), media_type="movie", canonical_title="AutoFilm", classification_state="normal")
        w_manual = Work(work_id=uuid.uuid4(), media_type="movie", canonical_title="ManualFilm", classification_state="normal")
        with Sess() as s:
            s.add_all([w_auto, w_manual])
            s.commit()
            for w_obj, src in [(w_auto, "emby"), (w_manual, "manual")]:
                fp = pc.poster_file_for_space("regular", str(w_obj.work_id), "Primary")
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(small_bytes)
                s.add(PosterCache(work_id=w_obj.work_id, source=src, path=str(fp), status="cached"))
            s.commit()

            monkeypatch.setattr(pc, "_fetch_fresh_poster", lambda sess, w, img_type="Primary": ((hd_bytes, "image/jpeg"), "emby"))
            st = pc.upgrade_lowres_posters(s, space="regular", min_width=650, delay_sec=0.0)

            assert st["upgraded"] == 1
            assert st["skipped_manual"] == 1
            fp_auto = pc.poster_file_for_space("regular", str(w_auto.work_id), "Primary")
            fp_man = pc.poster_file_for_space("regular", str(w_manual.work_id), "Primary")
            assert pc.image_pixel_width(fp_auto.read_bytes()) == 900
            assert pc.image_pixel_width(fp_man.read_bytes()) == 450


class TestV352Fixes:
    def test_progress_sync_decoupled_from_line_disabled(self):
        """V3.5.2：停用线路（enabled=False）不影响「进度:开」的进度/收藏/历史同步。"""
        from types import SimpleNamespace
        from app.services.progress_sync import progress_sync_enabled

        src_disabled_but_sync = SimpleNamespace(
            kind="emby_provider", enabled=False, name="MDL（直连）",
            config_json={"progress_sync": True},
        )
        src_disabled_and_off = SimpleNamespace(
            kind="emby_provider", enabled=False, name="UHD",
            config_json={"progress_sync": False},
        )
        assert progress_sync_enabled(src_disabled_but_sync) is True
        assert progress_sync_enabled(src_disabled_and_off) is False

    def test_av_famous_directors_demoted_behind_actress(self):
        """V3.5.2：Emby 混入 Actor 的知名 AV 导演强制降权为导演，女优稳排首位。"""
        from app.domain.av.identity import clean_and_rank_av_people

        raw = [
            {"Name": "タイガー小堺", "Type": "Actor"},
            {"Name": "K.C.武田", "Type": "Actor"},
            {"Name": "瀬戸環奈", "Type": "Actor"},
        ]
        ppl, acts = clean_and_rank_av_people(raw, title="SNOS-209")
        assert acts == ["瀬戸環奈"]
        assert ppl[0] == {"name": "瀬戸環奈", "role": "女优"}
        assert {p["role"] for p in ppl[1:]} == {"导演"}

    def test_avdb_account_status_ignores_benign_success_msg(self, monkeypatch):
        """V3.5.2：AVDB 外层 message='操作成功' 绝不误判为 warning/error。"""
        from app.adapters.avdb.client import AvdbClient

        cli = AvdbClient(base_url="http://127.0.0.1:8020", username="admin", password="x")
        monkeypatch.setattr(
            AvdbClient,
            "_request",
            lambda self, method, path, **kw: {
                "code": 200,
                "message": "操作成功",
                "data": {"username": "tester", "is_authenticated": True},
            },
        )
        st = cli.get_javdb_account_status()
        assert st["javdb_logged_in"] is True
        assert st["warning"] == ""

    def test_avdb_actor_subscription_auto_resolve_and_defaults(self, monkeypatch):
        """V3.5.5：AVDB 人物订阅自动反查 JavDB actor_id，默认自动优先级+优先无码，头像走本地安全代理。"""
        from app.adapters.avdb.client import AvdbClient
        from app.services.avdb_sync import _format_avdb_avatar_url

        cli = AvdbClient(base_url="http://127.0.0.1:8020", username="admin", password="x")
        captured = {}

        def _fake_req(self, method, path, **kw):
            if method == "GET" and "actors" in path:
                return {"data": [{"id": "a777", "name": "瀬戸環奈", "avatar_url": "https://img.javdb.com/a777.jpg"}]}
            if method == "POST" and path == "/api/v1/javdb/actor-subscriptions":
                captured.update(kw.get("json_body") or {})
                return {"code": 200, "data": {"id": 99, **captured}}
            return {"data": {"items": [], "total": 0}}

        monkeypatch.setattr(AvdbClient, "_request", _fake_req)
        res = cli.create_actor_subscription(actor_name="瀬戸環奈")
        assert res["data"]["id"] == 99
        assert captured["actor_id"] == "a777"
        assert captured["mode"] == "priority"
        assert captured["uncensored_mode"] == "allow"
        proxied = _format_avdb_avatar_url("https://img.javdb.com/a777.jpg", actor_name="瀬戸環奈")
        assert proxied.startswith("/api/v1/persons/avdb-image?url=")

    def test_enabled_progress_sources_matches_ui_order(self):
        """V3.5.5：全服进度同步严格按前端列表顺序（影视域优先 → AV 域，组内按 provider_sort_key）。"""
        from types import SimpleNamespace
        from app.services.progress_sync import enabled_progress_sources

        rows = [
            SimpleNamespace(kind="emby", role="owned_media", default_sync_domain="av", is_default_base=True, enabled=True, name="Porn", config_json={"progress_sync": True, "provider_priority": 1}),
            SimpleNamespace(kind="emby_provider", role="provider_stream", default_sync_domain="film", is_default_base=False, enabled=False, name="MDL", config_json={"progress_sync": True, "provider_priority": 3}),
            SimpleNamespace(kind="emby", role="owned_media", default_sync_domain="film", is_default_base=True, enabled=True, name="TheOne", config_json={"progress_sync": True, "provider_priority": 1}),
            SimpleNamespace(kind="emby_provider", role="provider_stream", default_sync_domain="film", is_default_base=False, enabled=True, name="TheOne影视", config_json={"progress_sync": True, "provider_priority": 2}),
        ]

        class _FakeSession:
            def scalars(self, _stmt):
                return SimpleNamespace(all=lambda: list(rows))

        ordered = [r.name for r in enabled_progress_sources(_FakeSession())]
        assert ordered == ["TheOne", "TheOne影视", "MDL", "Porn"]

    def test_av_stream_code_match_plan_a_sort_and_pure_filter(self):
        """V3.5.49：AV 精确番号校验 + 方案 A 排序 + 无码纯净单向过滤 + 兜底。"""
        from app.services.stream_resolver import (
            _apply_av_pure_filter,
            _av_item_matches_codes,
            _classify_av_stream_attrs,
            sort_streams,
        )

        # 1. 严格番号匹配（含无横杠兼容，绝不子串误撞）
        assert _av_item_matches_codes({"Name": "瀬戸環奈 SNOS-131-破解-C", "Path": "/rclone/porn4/破解/LTX模型/SNOS-131-破解-C.mp4"}, ["SNOS-131"]) is True
        assert _av_item_matches_codes({"Name": "SNOS131 4K版"}, ["SNOS-131"]) is True
        assert _av_item_matches_codes({"Name": "SNOS-1310 其它片"}, ["SNOS-131"]) is False
        assert _av_item_matches_codes({"Name": "SNOS-13 其它片"}, ["SNOS-131"]) is False

        # 2. 方案 A 排序：基本盘优先 -> 无码破解·LTX > 无码破解 > 无码流出 > 原生无码 > 有码 -> 中字 -> 分辨率
        c_base_cens = {
            "stream_key": "k_base_c", "source_id": "s1", "source_kind": "emby", "provider_priority": 90,
            "remote_item_id": "1", "remote_media_source_id": "m1", "line_host": "h1", "height": 2160, "size_bytes": 30_000_000_000,
            **_classify_av_stream_attrs("SNOS-131.strm", censor_hint="censored", height=2160),
        }
        c_base_cracked = {
            "stream_key": "k_base_u", "source_id": "s1", "source_kind": "emby", "provider_priority": 90,
            "remote_item_id": "2", "remote_media_source_id": "m2", "line_host": "h1", "height": 1080, "size_bytes": 5_000_000_000,
            **_classify_av_stream_attrs("SNOS-131-U-无码破解.strm", censor_hint="uncensored_leaked", height=1080),
        }
        c_prov_ltx = {
            "stream_key": "k_prov_ltx", "source_id": "s2", "source_kind": "emby_provider", "provider_priority": 100,
            "remote_item_id": "3", "remote_media_source_id": "m3", "line_host": "h2", "height": 1080, "size_bytes": 5_300_000_000,
            **_classify_av_stream_attrs("/rclone/porn4/破解/LTX模型/SNOS-131-破解-C.mp4", height=1080),
        }
        c_prov_4k = {
            "stream_key": "k_prov_4k", "source_id": "s2", "source_kind": "emby_provider", "provider_priority": 100,
            "remote_item_id": "4", "remote_media_source_id": "m4", "line_host": "h2", "height": 2160, "size_bytes": 29_000_000_000,
            **_classify_av_stream_attrs("/rclone/porn1/SNOS-131-4K.mp4", height=2160),
        }
        assert "无码破解·LTX" in c_prov_ltx["av_tags"]
        assert "中字" in c_prov_ltx["av_tags"]

        sorted_all = sort_streams([c_prov_4k, c_base_cens, c_prov_ltx, c_base_cracked], "server_first", [], "", is_av=True)
        assert [x["stream_key"] for x in sorted_all] == ["k_base_u", "k_base_c", "k_prov_ltx", "k_prov_4k"]

        # 3. 无码纯净单向过滤 + 显示全部切换 + 0 无码时兜底
        pure, hidden, fb = _apply_av_pure_filter(sorted_all, is_uncensored_work=True, include_all=False)
        assert [x["stream_key"] for x in pure] == ["k_base_u", "k_prov_ltx"]
        assert hidden == 2
        assert fb is False

        all_shown, hidden2, fb2 = _apply_av_pure_filter(sorted_all, is_uncensored_work=True, include_all=True)
        assert len(all_shown) == 4 and hidden2 == 2 and fb2 is False

        only_cens_fb, hidden3, fb3 = _apply_av_pure_filter([c_base_cens, c_prov_4k], is_uncensored_work=True, include_all=False)
        assert len(only_cens_fb) == 2 and hidden3 == 0 and fb3 is True

    def test_empty_shell_rejects_folder_scraped_with_metadata(self):
        """V3.5.49：0 字节无后缀目录即使被 Emby 误刮出简介/厂牌/女优也判定为空壳。"""
        from app.domain.av.identity import is_emby_empty_shell

        assert is_emby_empty_shell(
            "托里和洛奇塔",
            path="/av/FC2/ネトリ",
            media_sources_count=0,
            duration_seconds=0,
            has_actresses=True,
            has_studio=True,
            has_overview=True,
        ) is True
        assert is_emby_empty_shell(
            "SNOS-131.strm",
            path="/av/SNOS-131/SNOS-131.strm",
            media_sources_count=1,
            duration_seconds=0,
        ) is False

    def test_v3550_swr_bg_preserves_user_context(self):
        """V3.5.50：SWR 后台刷新线程必须继承请求线程的 current_user，不得回退成匿名态。"""
        import time
        from app.services import perf_cache, users

        tok = users.set_current_user({"user_id": "238a8ff1-86d0-4f42-a1cc-0430accf128f", "username": "TheOne", "role": "super_admin"})
        try:
            perf_cache.invalidate_response_cache()
            calls = []

            def _builder():
                u = users.current_user()
                calls.append(u.get("role") if u else "ANON")
                return {"role": u.get("role") if u else "ANON"}

            r1 = perf_cache.get_cached_response("test_swr_ctx", _builder, ttl=0.05)
            assert r1["role"] == "super_admin"
            time.sleep(0.08)
            perf_cache.get_cached_response("test_swr_ctx", _builder, ttl=0.05)
            for _ in range(30):
                if len(calls) >= 2:
                    break
                time.sleep(0.02)
            assert calls == ["super_admin", "super_admin"], f"后台刷新丢失用户上下文: {calls}"
        finally:
            perf_cache.invalidate_response_cache()
            users.reset_current_user(tok)

    def test_v3550_av_code_extract_and_source_detection(self):
        """V3.5.50：AV 同步来源识别与远程标题番号提取。"""
        from types import SimpleNamespace
        from app.services.progress_sync import _extract_av_code_from_item, _is_av_source, _is_av_work

        assert _is_av_source(SimpleNamespace(default_sync_domain="av", name="Porn服（直连）")) is True
        assert _is_av_source(SimpleNamespace(default_sync_domain="film", name="TheOne（影视）")) is False
        assert _is_av_work(SimpleNamespace(classification_state="av", primary_category="AV")) is True
        assert _is_av_work(SimpleNamespace(classification_state="normal", primary_category="电影")) is False
        assert _extract_av_code_from_item({"Name": "水户香奈 JUL-275 完美的贤内助"}) == "JUL-275"
        assert _extract_av_code_from_item({"Name": "普通电影", "OriginalTitle": "", "Path": "/rclone/SNOS-131-C.mp4"}) == "SNOS-131"

