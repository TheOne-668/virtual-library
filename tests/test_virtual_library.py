# -*- coding: utf-8 -*-
"""Virtual Library v1.0.0-p1 全量单元测试。

覆盖：
1. 自动智能二级分类（库名 + 纯元数据地区/体裁）
2. 只增不减 stale 状态机（永不自动删除）
3. 64 位 BigInteger 大文件体积（> 50GB 原盘不溢出）
4. 多源批量收录（AI/Muse/片单统一入口）+ 自动建片单 + 墓碑严格拦截防回流 + 一键恢复
5. 标准 Emby Server 协议伪装层（System Info、登录鉴权、自动分类 Views、Items 分页、Seasons/Episodes 季集树、ProviderIds 输出、Vidora 收藏回调永久沉淀）
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

TMP_DIR = tempfile.mkdtemp(prefix="vl_test_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP_DIR}/test.db"
os.environ["VL_API_TOKEN"] = "test-secret-token"
os.environ["VL_POSTER_DIR"] = f"{TMP_DIR}/posters"
os.environ["VL_BACKUP_DIR"] = f"{TMP_DIR}/backups"

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app.db.session import EMBY_USER_ID, Session, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.schema import Episode, ResourceVersion, Source, Work  # noqa: E402
from app.services.classifier import classify_work, stale_transition  # noqa: E402
from app.services.sync_engine import batch_intake_items  # noqa: E402


class VirtualLibraryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        # v2.5.21 空密码仅可信网段：模拟局域网客户端来源
        async def _lan_app(scope, receive, send):
            scope = dict(scope); scope["client"] = ("192.168.1.10", 50000)
            await app(scope, receive, send)
        cls.client = TestClient(_lan_app)

    def test_01_auto_classifier(self):
        self.assertEqual(classify_work("tv", genres=["Animation"], origin_country=["CN"]), ("国漫", "auto"))
        self.assertEqual(classify_work("tv", genres=["Animation"], origin_country=["JP"]), ("日漫", "auto"))
        self.assertEqual(classify_work("tv", genres=["Drama"], original_title="나의 해방일지", official_rating="KR-15"), ("日韩剧", "auto"))
        self.assertEqual(classify_work("tv", genres=["Sci-Fi"], origin_country=["US"]), ("欧美剧", "auto"))
        self.assertEqual(classify_work("movie", genres=["Action"], origin_country=["HK"]), ("华语电影", "auto"))
        self.assertEqual(classify_work("movie", genres=["Drama"], original_title="万引き家族"), ("日韩电影", "auto"))
        self.assertEqual(classify_work("movie", genres=["Animation"], origin_country=["US"]), ("动画电影", "auto"))
        self.assertEqual(classify_work("movie", official_rating="NC-17"), ("午夜剧场", "auto"))
        self.assertEqual(classify_work("movie", official_rating="III"), ("午夜剧场", "auto"))
        self.assertEqual(classify_work("movie", official_rating="18"), ("午夜剧场", "auto"))
        self.assertEqual(classify_work("movie", genres=["情色", "剧情"]), ("午夜剧场", "auto"))
        self.assertEqual(classify_work("movie", genres=["伦理"]), ("午夜剧场", "auto"))

    def test_02_stale_never_deletes(self):
        now = datetime.now(timezone.utc)
        self.assertEqual(stale_transition("current", 0, now, now, seen=False, complete_scan=False), ("current", 0))
        self.assertEqual(stale_transition("current", 0, now, now, seen=False, complete_scan=True), ("missing_once", 1))
        self.assertEqual(
            stale_transition("missing_once", 1, now - timedelta(days=1), now, seen=False, complete_scan=True),
            ("suspected_missing", 2),
        )
        self.assertEqual(
            stale_transition("suspected_missing", 2, now - timedelta(days=35), now, seen=False, complete_scan=True),
            ("long_missing", 3),
        )
        self.assertEqual(stale_transition("long_missing", 5, now, now, seen=True, complete_scan=True), ("current", 0))

    def test_03_batch_intake_collections_and_biginteger_size(self):
        res = batch_intake_items(
            [
                {
                    "media_type": "movie",
                    "title": "银翼杀手2049",
                    "year": 2017,
                    "tmdb_id": "335984",
                    "imdb_id": "tt1856101",
                    "genres": ["Sci-Fi"],
                    "origin_country": ["US"],
                },
                {
                    "media_type": "tv",
                    "title": "凡人修仙传",
                    "year": 2020,
                    "tmdb_id": "106449",
                    "genres": ["Animation"],
                    "origin_country": ["CN"],
                },
            ],
            intake_kind="gemini_ai",
            intake_label="Gemini 片单推荐",
            collection_name="高分必看片单",
        )
        self.assertEqual(res["created"], 2)
        self.assertEqual(res["collection"], "高分必看片单")

        # 验证 BigInteger 支持 65 GB 原盘体积不溢出 + 给剧集写入季集
        with Session() as s:
            src = s.query(Source).first()
            movie = s.query(Work).filter_by(tmdb_id="335984").first()
            tv = s.query(Work).filter_by(tmdb_id="106449").first()
            self.assertEqual(movie.primary_category, "欧美电影")
            self.assertEqual(tv.primary_category, "国漫")
            rv = ResourceVersion(
                source_id=src.source_id,
                emby_item_id="m_65gb",
                media_source_id="ms_1",
                work_id=movie.work_id,
                size_bytes=65 * 1024 ** 3,
                bitrate=85_000_000,
                width=3840,
                height=2160,
            )
            s.add(rv)
            s.add(Episode(work_id=tv.work_id, season_number=1, episode_number=1, title="第1集", best_quality="2160p WEB-DL"))
            s.add(Episode(work_id=tv.work_id, season_number=1, episode_number=2, title="第2集", best_quality="2160p WEB-DL"))
            tv.season_count = 1
            tv.episode_count = 2
            s.commit()

    def test_04_emby_server_protocol_for_vidora_mount(self):
        # 1. 服务器发现 & 登录
        r_info = self.client.get("/emby/System/Info/Public")
        self.assertEqual(r_info.status_code, 200)
        self.assertEqual(r_info.json()["ServerName"], "TheOne")  # conftest VL_EMBY_SERVER_NAME

        # 错误用户名必须 401 拒绝
        r_bad = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "wrong_user", "Pw": ""})
        self.assertEqual(r_bad.status_code, 401)
        r_auth = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": ""})
        self.assertEqual(r_auth.status_code, 200)
        tok = r_auth.json()["AccessToken"]
        hdrs = {"X-Emby-Token": tok}

        # 2. 自动分类虚拟媒体库 Views（零手动建库）
        r_views = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Views", headers=hdrs)
        self.assertEqual(r_views.status_code, 200)
        view_names = [v["Name"] for v in r_views.json()["Items"]]
        # 现行结构：一级大类容器（追看/我的/订阅中心/我的片单/电影/动漫…），
        # 细分类在容器二级子片单里
        self.assertIn("追看", view_names)
        self.assertIn("电影", view_names)
        self.assertIn("动漫", view_names)
        movie_view = next(v for v in r_views.json()["Items"] if v["Name"] == "电影")
        movie_subs = [x["Name"] for x in self.client.get(
            f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={movie_view['Id']}", headers=hdrs).json()["Items"]]
        self.assertIn("欧美", movie_subs)  # 电影二级为地区子片单

        # 3. 列表与 ProviderIds（供 Vidora 跨服聚合）
        r_items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items", headers=hdrs)
        items = r_items.json()["Items"]
        movie_dto = next(i for i in items if i["ProviderIds"].get("Tmdb") == "335984")
        tv_dto = next(i for i in items if i["ProviderIds"].get("Tmdb") == "106449")
        self.assertEqual(movie_dto["ProviderIds"]["Tmdb"], "335984")
        self.assertEqual(movie_dto["ProviderIds"]["Imdb"], "tt1856101")
        self.assertTrue(len(movie_dto.get("MediaSources") or []) >= 1)

        # 4. 剧集季集树（带剧集 TMDB ProviderIds）
        r_seasons = self.client.get(f"/emby/Shows/{tv_dto['Id']}/Seasons", headers=hdrs)
        self.assertEqual(r_seasons.json()["TotalRecordCount"], 1)
        r_eps = self.client.get(f"/emby/Shows/{tv_dto['Id']}/Episodes", headers=hdrs)
        eps = r_eps.json()["Items"]
        self.assertEqual(len(eps), 2)
        self.assertEqual(eps[0]["SeriesId"], tv_dto["Id"])  # 集 ProviderIds 只放集自身 TMDB，无则空

        # 5. Vidora 点收藏回调 -> 永久沉淀
        r_fav = self.client.post(f"/emby/Users/{EMBY_USER_ID}/FavoriteItems/{movie_dto['Id']}", headers=hdrs)
        self.assertTrue(r_fav.json()["IsFavorite"])

    def test_05_tombstone_blocks_reimport_and_restores(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        works = self.client.get("/api/v1/works", headers=hdrs).json()["items"]
        target = next(w for w in works if w["tmdb_id"] == "335984")
        tb = self.client.post(f"/api/v1/works/{target['work_id']}/tombstone", json={"reason": "测试删除"}, headers=hdrs).json()
        self.assertTrue(tb["ok"])

        # 再次同步/收录同一部片 -> 必须被墓碑严格拦截
        again = batch_intake_items(
            [{"media_type": "movie", "title": "银翼杀手2049", "year": 2017, "tmdb_id": "335984"}],
            intake_kind="trakt",
        )
        self.assertEqual(again["skipped_tombstone"], 1)
        self.assertEqual(again["created"], 0)

        # 恢复后立即可见
        self.client.post(f"/api/v1/tombstones/{tb['tombstone_id']}/restore", headers=hdrs)
        works_after = self.client.get("/api/v1/works", headers=hdrs).json()["items"]
        self.assertTrue(any(w["tmdb_id"] == "335984" for w in works_after))

    def test_06_emby_resume_nextup_and_progress(self):
        tok = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": ""}).json()["AccessToken"]
        hdrs = {"X-Emby-Token": tok}

        # 给电影和剧集补齐 runtime_ticks 以便计算播放百分比
        with Session() as s:
            movie = s.query(Work).filter_by(tmdb_id="335984").first()
            movie.meta_json = {**(movie.meta_json or {}), "runtime_ticks": 10_000_000_000}
            tv = s.query(Work).filter_by(tmdb_id="106449").first()
            eps = s.query(Episode).filter_by(work_id=tv.work_id).order_by(Episode.episode_number).all()
            for ep in eps:
                ep.meta_json = {**(ep.meta_json or {}), "runtime_ticks": 1_000_000_000}
            s.commit()
            movie_id = movie.work_id.hex
            tv_id = tv.work_id.hex
            ep1_id = f"ep_{eps[0].episode_id.hex}"

        # 1. 上报电影看到 30% -> 应出现在 Resume
        self.assertEqual(
            self.client.post(
                "/emby/Sessions/Playing/Progress",
                json={"ItemId": movie_id, "PositionTicks": 3_000_000_000},
                headers=hdrs,
            ).status_code,
            204,
        )
        resume = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items/Resume", headers=hdrs).json()["Items"]
        mine = [x for x in resume if x["Id"] == movie_id]
        self.assertEqual(len(mine), 1)
        self.assertAlmostEqual(mine[0]["UserData"]["PlayedPercentage"], 30.0, delta=1.0)

        # 2. 上报电影看到 95% -> 自动标为已看并移出 Resume
        self.client.post(
            "/emby/Sessions/Playing/Stopped",
            json={"ItemId": movie_id, "PositionTicks": 9_500_000_000},
            headers=hdrs,
        )
        m_detail = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items/{movie_id}", headers=hdrs).json()
        self.assertTrue(m_detail["UserData"]["Played"])
        resume_after = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items/Resume", headers=hdrs).json()["Items"]
        self.assertFalse(any(x["Id"] == movie_id for x in resume_after))

        # 3. 剧集第 1 集看到 95% -> NextUp 应推荐第 2 集，且 UnplayedItemCount 从 2 变为 1
        self.client.post(
            "/emby/Sessions/Playing/Progress",
            json={"ItemId": ep1_id, "PositionTicks": 950_000_000},
            headers=hdrs,
        )
        tv_detail = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items/{tv_id}", headers=hdrs).json()
        self.assertEqual(tv_detail["UserData"]["UnplayedItemCount"], 1)
        nextup = self.client.get(f"/emby/Shows/NextUp?UserId={EMBY_USER_ID}", headers=hdrs).json()["Items"]
        mine_up = [x for x in nextup if x.get("SeriesId") == tv_id or x["Id"].startswith("ep_")]
        self.assertTrue(any(x["IndexNumber"] == 2 for x in nextup))

    def test_07_emby_boxset_and_filters(self):
        tok = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": ""}).json()["AccessToken"]
        hdrs = {"X-Emby-Token": tok}

        # 1. Views 应包含「我的片单」(boxsets)
        views = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Views", headers=hdrs).json()["Items"]
        col_view = next((v for v in views if v["Name"] == "我的片单"), None)
        self.assertIsNotNone(col_view)
        self.assertEqual(col_view["CollectionType"], "boxsets")

        # 2. 进入「我的片单」可见 BoxSet，再点进去可见片单作品
        boxsets = self.client.get(
            f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={col_view['Id']}", headers=hdrs
        ).json()["Items"]
        target_bs = next(b for b in boxsets if b["Name"] == "高分必看片单")
        self.assertEqual(target_bs["Type"], "BoxSet")
        bs_items = self.client.get(
            f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={target_bs['Id']}", headers=hdrs
        ).json()["Items"]
        self.assertEqual(len(bs_items), 2)

        # 3. Genres / Years / Filters 及按条件筛选
        genres = self.client.get("/emby/Genres", headers=hdrs).json()["Items"]
        self.assertTrue(any(g["Name"] == "Sci-Fi" for g in genres))
        years = self.client.get("/emby/Years", headers=hdrs).json()["Items"]
        self.assertTrue(any(y["Name"] == "2017" for y in years))
        filtered = self.client.get(
            f"/emby/Users/{EMBY_USER_ID}/Items?Genres=Sci-Fi&Years=2017", headers=hdrs
        ).json()["Items"]
        self.assertTrue(any(x["ProviderIds"].get("Tmdb") == "335984" for x in filtered))

    def test_08_text_import_and_collection_management(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        r = self.client.post(
            "/api/v1/intake/import-text",
            json={
                "text": "1. 沙丘2 (2024) tmdb:693134 tt15239678\n2. 星际穿越 2014",
                "default_media_type": "movie",
                "collection_name": "太空史诗",
            },
            headers=hdrs,
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["created"], 2)

        cols = self.client.get("/api/v1/collections", headers=hdrs).json()
        space_col = next(c for c in cols if c["name"] == "太空史诗")
        self.assertEqual(space_col["count"], 2)

        # 删除片单外壳，作品必须保留在虚拟库中
        self.assertEqual(self.client.delete(f"/api/v1/collections/{space_col['collection_id']}", headers=hdrs).status_code, 200)
        all_works = self.client.get("/api/v1/works", headers=hdrs).json()["items"]
        self.assertTrue(any(w["tmdb_id"] == "693134" for w in all_works))

    def test_09_backup_max_keep_pruning(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        # 设置最多保留 2 份
        r = self.client.post(
            "/api/v1/settings/backup",
            json={"enabled": True, "interval_hours": 24, "max_keep": 2},
            headers=hdrs,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["max_keep"], 2)
        from app.core import config as _cfg
        bdir = Path(_cfg.BACKUP_DIR)  # 以 config 实际生效目录为准（全量跑时 conftest 先定）
        bdir.mkdir(parents=True, exist_ok=True)
        # 放一个历史冷备文件，验证清理绝不误删它
        legacy = bdir / "vlib-plugindata-20261213-172001.jsonl"
        legacy.write_text('{"legacy":true}\n', encoding="utf-8")
        # 模拟 4 份历史自动快照
        for i in range(4):
            f = bdir / f"vl-assets-2026120{i}-000000.jsonl"
            f.write_text("{}\n", encoding="utf-8")
            os.utime(f, (1700000000 + i * 10, 1700000000 + i * 10))
        self.client.post("/api/v1/backups/run", headers=hdrs)
        kept = list(bdir.glob("vl-assets-*.jsonl"))
        self.assertEqual(len(kept), 2)
        self.assertTrue(legacy.exists())

    def test_10_watchlist_mode_a_and_emby_variants(self):
        tok = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": ""}).json()["AccessToken"]
        hdrs = {"X-Emby-Token": tok}
        # 先找《银翼杀手2049》(欧美电影)，重置为未看+未收藏
        items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items", headers=hdrs).json()["Items"]
        blade = next(i for i in items if i["ProviderIds"].get("Tmdb") == "335984")
        bid = blade["Id"]
        self.client.post(f"/emby/Users/{EMBY_USER_ID}/PlayedItems/{bid}/Delete", headers=hdrs)
        self.client.post(f"/emby/Users/{EMBY_USER_ID}/FavoriteItems/{bid}/Delete", headers=hdrs)

        # 1. 收藏且未看 -> 进入「待观看」媒体库，且不再出现在「欧美电影」媒体库（模式 A 严格流转）
        r_fav = self.client.post(f"/emby/Users/{EMBY_USER_ID}/FavoriteItems/{bid}", headers=hdrs)
        self.assertTrue(r_fav.json()["IsFavorite"])
        views = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Views", headers=hdrs).json()["Items"]
        self.assertEqual(views[0]["Name"], "追看")
        track_subs = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={views[0]['Id']}", headers=hdrs).json()["Items"]
        wl_view = next(v for v in track_subs if v["Name"] == "待观看")
        wl_items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={wl_view['Id']}", headers=hdrs).json()["Items"]
        self.assertTrue(any(x["Id"] == bid for x in wl_items))
        movie_view = next((v for v in views if v["Name"] == "电影"), None)
        if movie_view:
            movie_subs = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={movie_view['Id']}", headers=hdrs).json()["Items"]
            eu_view = next((v for v in movie_subs if v["Name"] == "欧美"), None)
            if eu_view:
                eu_items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={eu_view['Id']}", headers=hdrs).json()["Items"]
                # v2.3.75 老板定：待观看在大类/地区子片单全部显示，不再严格流转隐藏
                self.assertTrue(any(x["Id"] == bid for x in eu_items))

        # 2. 通过 Emby 4.x UserData 接口标为已看 -> 自动移出「待观看」，自动归入「欧美电影」
        r_ud = self.client.post(f"/emby/Users/{EMBY_USER_ID}/Items/{bid}/UserData", json={"Played": True}, headers=hdrs)
        self.assertTrue(r_ud.json()["Played"])
        wl_after = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={wl_view['Id']}", headers=hdrs).json()["Items"]
        self.assertFalse(any(x["Id"] == bid for x in wl_after))
        views_after = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Views", headers=hdrs).json()["Items"]
        movie_after = next(v for v in views_after if v["Name"] == "电影")
        subs_after = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={movie_after['Id']}", headers=hdrs).json()["Items"]
        eu_after = next(v for v in subs_after if v["Name"] == "欧美")
        eu_items_after = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={eu_after['Id']}", headers=hdrs).json()["Items"]
        self.assertTrue(any(x["Id"] == bid for x in eu_items_after))

        # 3. Vidora 关键查询参数：Ids=精确单条刷新、AnyProviderIdEquals=tmdb.xxx 跨服聚合、/emby/Persons 不 404
        by_id = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?Ids={bid}", headers=hdrs).json()["Items"]
        self.assertEqual(len(by_id), 1)
        self.assertEqual(by_id[0]["Id"], bid)
        self.assertTrue(by_id[0]["UserData"]["Played"])
        by_tmdb = self.client.get(
            f"/emby/Users/{EMBY_USER_ID}/Items?AnyProviderIdEquals=tmdb.335984&IncludeItemTypes=Movie", headers=hdrs
        ).json()["Items"]
        self.assertEqual(len(by_tmdb), 1)
        self.assertEqual(by_tmdb[0]["Id"], bid)
        by_tmdb_miss = self.client.get(
            f"/emby/Users/{EMBY_USER_ID}/Items?AnyProviderIdEquals=tmdb.99999999", headers=hdrs
        ).json()["Items"]
        self.assertEqual(len(by_tmdb_miss), 0)
        self.assertEqual(self.client.get("/emby/Persons?Filters=IsFavorite", headers=hdrs).status_code, 200)

    def test_11_batch_works_sorting_and_privacy_filter(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        # 新增一部午夜剧场作品测试隐私隔离
        batch_intake_items(
            [{"media_type": "movie", "title": "午夜测试片", "year": 2022, "tmdb_id": "998877", "genres": ["情色"]}],
            intake_kind="manual",
        )
        all_vis = self.client.get("/api/v1/works?hide_adult=false&adult_mode=all", headers=hdrs).json()["items"]
        self.assertTrue(any(w["tmdb_id"] == "998877" for w in all_vis))
        hide_vis = self.client.get("/api/v1/works?hide_adult=true", headers=hdrs).json()["items"]
        self.assertFalse(any(w["tmdb_id"] == "998877" for w in hide_vis))
        adult_only = self.client.get("/api/v1/works?category=午夜剧场&adult_mode=only", headers=hdrs).json()["items"]
        self.assertTrue(any(w["tmdb_id"] == "998877" for w in adult_only))

        # 排序与批量改分类锁定
        sorted_yr = self.client.get("/api/v1/works?sort_by=year", headers=hdrs).json()["items"]
        self.assertGreaterEqual(len(sorted_yr), 2)
        target_id = next(w["work_id"] for w in all_vis if w["tmdb_id"] == "998877")
        rb = self.client.post(
            "/api/v1/works/batch",
            json={"work_ids": [target_id], "action": "category", "category": "华语电影"},
            headers=hdrs,
        )
        self.assertEqual(rb.status_code, 200)
        self.assertEqual(rb.json()["affected"], 1)

    def test_12_backup_download_restore_and_tmdb_setting(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        self.client.post("/api/v1/backups/run", headers=hdrs)
        files = self.client.get("/api/v1/backups", headers=hdrs).json()
        auto_file = next(f["name"] for f in files if f["name"].startswith("vl-assets-"))
        dl = self.client.get(f"/api/v1/backups/{auto_file}/download", headers=hdrs)
        self.assertEqual(dl.status_code, 200)
        self.assertIn("银翼杀手2049", dl.text)
        # 路径穿越必须拒绝（路由层 404 或接口层 400）
        self.assertIn(self.client.get("/api/v1/backups/..%2Fetc%2Fpasswd/download", headers=hdrs).status_code, (400, 404))
        self.assertEqual(self.client.get("/api/v1/backups/..bad.jsonl/download", headers=hdrs).status_code, 400)
        rst = self.client.post(f"/api/v1/backups/{auto_file}/restore", headers=hdrs).json()
        self.assertTrue(rst["ok"])

        # TMDB Key 配置仅返回布尔状态，绝不回显明文
        self.client.post("/api/v1/settings/tmdb", json={"api_key": "dummy-tmdb-key-xyz"}, headers=hdrs)
        dash = self.client.get("/api/v1/dashboard", headers=hdrs).json()
        self.assertTrue(dash["tmdb_configured"])
        self.assertNotIn("dummy-tmdb-key-xyz", str(dash))
        self.assertIn("running", self.client.get("/api/v1/sync/status", headers=hdrs).json())

    def test_13_trakt_full_import_and_episode_watched(self):
        from app.services.trakt_sync import import_trakt_snapshot

        hdrs = {"Authorization": "Bearer test-secret-token"}
        # 1. 保存配置后绝不泄露 client_secret 明文
        r_cfg = self.client.post(
            "/api/v1/trakt/config",
            json={"client_id": "cid-123", "client_secret": "super-secret-xyz", "username": "theone", "auto_sync": True},
            headers=hdrs,
        )
        self.assertEqual(r_cfg.status_code, 200)
        self.assertTrue(r_cfg.json()["configured"])
        self.assertTrue(r_cfg.json()["has_secret"])
        self.assertNotIn("super-secret-xyz", r_cfg.text)

        # 2. 导入 Trakt 全量数据：电影已看 + 剧集逐集已看 + Watchlist 进待观看 + 自定义片单变 BoxSet
        res = import_trakt_snapshot(
            watched_movies=[
                {"last_watched_at": "2026-10-01T12:00:00Z", "movie": {"title": "盗梦空间", "year": 2010, "ids": {"tmdb": 27205, "imdb": "tt1375666"}}}
            ],
            watched_shows=[
                {
                    "last_watched_at": "2026-11-01T12:00:00Z",
                    "show": {"title": "绝命毒师", "year": 2008, "ids": {"tmdb": 1396, "imdb": "tt0903747"}},
                    "seasons": [{"number": 1, "episodes": [{"number": 1, "last_watched_at": "2026-11-01T10:00:00Z"}, {"number": 2}]}],
                }
            ],
            watchlist_movies=[
                {"movie": {"title": "奥本海默", "year": 2023, "ids": {"tmdb": 872585, "imdb": "tt15398776"}}}
            ],
            custom_lists=[
                {
                    "name": "Trakt 诺兰精选",
                    "description": "from trakt",
                    "items": [{"type": "movie", "movie": {"title": "盗梦空间", "year": 2010, "ids": {"tmdb": 27205}}}],
                }
            ],
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["movies_played_synced"], 1)
        self.assertEqual(res["episodes_played_synced"], 2)
        self.assertEqual(res["watchlist_synced"], 1)
        self.assertEqual(res["lists_synced"], 1)

        # 验证《奥本海默》自动进入「待观看」媒体库，《盗梦空间》已看，《绝命毒师》2 集已看
        wl = self.client.get("/api/v1/works?category=待观看", headers=hdrs).json()["items"]
        self.assertTrue(any(w["tmdb_id"] == "872585" for w in wl))
        with Session() as s:
            bb = s.query(Work).filter_by(tmdb_id="1396").first()
            played_eps = s.query(Episode).filter_by(work_id=bb.work_id, is_played=True).count()
            self.assertEqual(played_eps, 2)
        cols = self.client.get("/api/v1/collections", headers=hdrs).json()
        self.assertTrue(any(c["name"] == "Trakt 诺兰精选" for c in cols))

        # 3. 文本片单导入勾选 add_to_watchlist=True -> 自动直达「待观看」
        r_wl = self.client.post(
            "/api/v1/intake/import-text",
            json={"text": "1. 降临 (2016) tmdb:329865", "default_media_type": "movie", "add_to_watchlist": True},
            headers=hdrs,
        )
        self.assertEqual(r_wl.status_code, 200)
        wl_after = self.client.get("/api/v1/works?category=待观看", headers=hdrs).json()["items"]
        self.assertTrue(any(w["tmdb_id"] == "329865" for w in wl_after))

    def test_14_personal_rating_and_rewatch_channel(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        tok = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": ""}).json()["AccessToken"]
        ehdrs = {"X-Emby-Token": tok}

        works = self.client.get("/api/v1/works?page_size=50", headers=hdrs).json()["items"]
        target = next(w for w in works if w["tmdb_id"] == "335984")
        wid = target["work_id"]

        # 1. 打 10 分 + 标值得重刷 + 已刷 3 次 + 情景短签 + 短评
        r = self.client.patch(
            f"/api/v1/works/{wid}/review",
            json={
                "personal_rating": 10,
                "rewatch_worthy": True,
                "rewatch_count": 3,
                "personal_tags": ["音画试机", "解压爽片"],
                "personal_note": "赛博朋克美学天花板",
            },
            headers=hdrs,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["personal_rating"], 10)
        self.assertEqual(r.json()["rewatch_count"], 3)

        # 2. Emby 视图第 2 位应自动出现「百看不厌」动态频道，且作品同时保留在原分类库「欧美电影」中
        views = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Views", headers=ehdrs).json()["Items"]
        self.assertEqual(views[0]["Name"], "追看")
        self.assertEqual(views[1]["Name"], "我的")
        mine_subs = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={views[1]['Id']}", headers=ehdrs).json()["Items"]
        rw_view = next(v for v in mine_subs if v["Name"] == "百看不厌")
        rw_items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={rw_view['Id']}", headers=ehdrs).json()["Items"]
        self.assertTrue(any(x["ProviderIds"].get("Tmdb") == "335984" for x in rw_items))
        movie_view = next(v for v in views if v["Name"] == "电影")
        movie_subs = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={movie_view['Id']}", headers=ehdrs).json()["Items"]
        eu_view = next(v for v in movie_subs if v["Name"] == "欧美")
        eu_items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId={eu_view['Id']}", headers=ehdrs).json()["Items"]
        self.assertTrue(any(x["ProviderIds"].get("Tmdb") == "335984" for x in eu_items))

        # 3. 管理台「我的评分最高」排序首位应为刚打 10 分的作品
        top = self.client.get("/api/v1/works?sort_by=my_rating&page_size=5", headers=hdrs).json()["items"]
        self.assertEqual(top[0]["work_id"], wid)
        self.assertEqual(top[0]["personal_rating"], 10)

    def test_15_rewatch_pyramid_smart_boxsets_and_nostalgia(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        tok = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": ""}).json()["AccessToken"]
        ehdrs = {"X-Emby-Token": tok}

        # 1. 方案 C 准入：9 分及以上自动进「百看不厌」；8 分未标重刷 -> 不进；午夜剧场打 10 分 -> 不串入常规「百看不厌」
        batch_intake_items(
            [
                {"media_type": "movie", "title": "九分佳作", "year": 2019, "tmdb_id": "556601", "origin_country": ["US"]},
                {"media_type": "movie", "title": "八分好片", "year": 2020, "tmdb_id": "556603", "origin_country": ["US"]},
                {"media_type": "movie", "title": "午夜十分片", "year": 2021, "tmdb_id": "556602", "genres": ["情色"]},
            ],
            intake_kind="manual",
        )
        all_w = self.client.get("/api/v1/works?page_size=100&adult_mode=all", headers=hdrs).json()["items"]
        w9 = next(w for w in all_w if w["tmdb_id"] == "556601")
        w8 = next(w for w in all_w if w["tmdb_id"] == "556603")
        w_ad = next(w for w in all_w if w["tmdb_id"] == "556602")
        self.client.patch(f"/api/v1/works/{w9['work_id']}/review", json={"personal_rating": 9, "rewatch_worthy": False}, headers=hdrs)
        self.client.patch(f"/api/v1/works/{w8['work_id']}/review", json={"personal_rating": 8, "rewatch_worthy": False}, headers=hdrs)
        self.client.patch(f"/api/v1/works/{w_ad['work_id']}/review", json={"personal_rating": 10, "rewatch_worthy": True}, headers=hdrs)

        rw_list = self.client.get("/api/v1/works?category=百看不厌", headers=hdrs).json()["items"]
        rw_tmdbs = {w["tmdb_id"] for w in rw_list}
        self.assertIn("335984", rw_tmdbs)      # 10分欧美电影
        self.assertIn("556601", rw_tmdbs)      # 9分自动进百看不厌（方案 C）
        self.assertNotIn("556603", rw_tmdbs)   # 8分未标重刷不入
        self.assertNotIn("556602", rw_tmdbs)   # 午夜剧场彻底隔离

        # 2. 内部双维切片（电影 + 音画试机 / 10分殿堂）与久违重温排序
        sliced = self.client.get("/api/v1/works?category=百看不厌&sub_group=movie&personal_tag=音画试机", headers=hdrs).json()["items"]
        self.assertEqual(len(sliced), 1)
        self.assertEqual(sliced[0]["tmdb_id"], "335984")
        nost = self.client.get("/api/v1/works?category=百看不厌&sort_by=nostalgia", headers=hdrs)
        self.assertEqual(nost.status_code, 200)

        # 3. 智能场景合集现行口径：不再列进「我的片单」（老板 2026-12-14 定），
        #    但 scol_* 直达 ID 仍可解析成员，不丢旧入口
        boxsets = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId=col_root", headers=ehdrs).json()["Items"]
        bs_names = [b["Name"] for b in boxsets]
        self.assertNotIn("10分殿堂", bs_names)
        ten_items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId=scol_ten", headers=ehdrs).json()["Items"]
        self.assertTrue(any(x["ProviderIds"].get("Tmdb") == "335984" for x in ten_items))
        scene_items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId=scol_音画试机", headers=ehdrs).json()["Items"]
        self.assertTrue(any(x["ProviderIds"].get("Tmdb") == "335984" for x in scene_items))

    def test_16_pin_to_top_and_midnight_frequency_sort(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        tok = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": ""}).json()["AccessToken"]
        ehdrs = {"X-Emby-Token": tok}

        # 再建一部更晚年份的午夜片，验证给旧年份午夜片置顶后，Web 和 Emby 午夜剧场都排首位！
        batch_intake_items(
            [{"media_type": "movie", "title": "午夜2026新片", "year": 2026, "tmdb_id": "556603", "genres": ["情色"]}],
            intake_kind="manual",
        )
        mids = self.client.get("/api/v1/works?category=午夜剧场&sort_by=featured&adult_mode=only", headers=hdrs).json()["items"]
        old_mid = next(w for w in mids if w["tmdb_id"] == "556602")
        # 置顶 + 观看 2 次（通过 Emby PlayedItems 验证自动累计频次）
        self.client.patch(f"/api/v1/works/{old_mid['work_id']}/review", json={"is_pinned": True, "rewatch_count": 3}, headers=hdrs)
        self.client.post(f"/full/emby/Users/{EMBY_USER_ID}/PlayedItems/{old_mid['emby_id']}", headers=ehdrs)

        # Web 午夜剧场首位必须是置顶的那部，且观看频次已自动累加为 4
        mids_after = self.client.get("/api/v1/works?category=午夜剧场&sort_by=featured&adult_mode=only", headers=hdrs).json()["items"]
        self.assertEqual(mids_after[0]["tmdb_id"], "556602")
        self.assertTrue(mids_after[0]["is_pinned"])
        self.assertEqual(mids_after[0]["rewatch_count"], 4)

        # 仅看置顶筛选
        pinned_only = self.client.get("/api/v1/works?category=午夜剧场&pinned_only=true&adult_mode=only", headers=hdrs).json()["items"]
        self.assertEqual(len(pinned_only), 1)
        self.assertEqual(pinned_only[0]["tmdb_id"], "556602")

        # Emby 午夜剧场现行结构：二级为质感/地区子片单，逐个子片单找置顶片，
        # 其所在子片单内首位必须是置顶的那部，且 PlayCount=4
        views = self.client.get(f"/full/emby/Users/{EMBY_USER_ID}/Views", headers=ehdrs).json()["Items"]
        mid_view = next(v for v in views if v["Name"] == "午夜剧场")
        mid_subs = self.client.get(f"/full/emby/Users/{EMBY_USER_ID}/Items?ParentId={mid_view['Id']}", headers=ehdrs).json()["Items"]
        found_first = None
        for sub in mid_subs:
            sub_items = self.client.get(f"/full/emby/Users/{EMBY_USER_ID}/Items?ParentId={sub['Id']}", headers=ehdrs).json()["Items"]
            if any(x.get("ProviderIds", {}).get("Tmdb") == "556602" for x in sub_items):
                found_first = sub_items[0]
                break
        self.assertIsNotNone(found_first)
        self.assertEqual(found_first["ProviderIds"].get("Tmdb"), "556602")
        self.assertEqual(found_first["UserData"]["PlayCount"], 4)

    def test_17_watch_history_timeline_and_trakt_events(self):
        from app.services.trakt_sync import import_trakt_snapshot

        hdrs = {"Authorization": "Bearer test-secret-token"}
        evs = [
            {
                "id": 900001,
                "watched_at": "2026-12-10T21:30:00Z",
                "type": "movie",
                "movie": {"title": "盗梦空间", "year": 2010, "ids": {"tmdb": 27205, "imdb": "tt1375666"}},
            },
            {
                "id": 900002,
                "watched_at": "2026-12-11T22:15:00Z",
                "type": "episode",
                "show": {"title": "绝命毒师", "year": 2008, "ids": {"tmdb": 1396}},
                "episode": {"season": 1, "number": 3, "title": "Ep 3"},
            },
        ]
        r1 = import_trakt_snapshot(history_events=evs)
        self.assertEqual(r1["history_events_synced"], 2)
        # 再次导入相同 Trakt history id -> 幂等防重，不重复写入
        r2 = import_trakt_snapshot(history_events=evs)
        self.assertEqual(r2["history_events_synced"], 0)

        # 历史缓存 SWR：WatchEvent 写入后先回旧条目后台重建，轮询等新条目出现
        import time as _time
        tl = {"total": 0, "items": []}
        for _ in range(50):
            tl = self.client.get("/api/v1/history?page_size=100&q=绝命毒师", headers=hdrs).json()
            if any(x["title"] == "绝命毒师" and x["season"] == 1 and x["episode"] == 3
                   and "Trakt" in str(x["source"]) for x in tl["items"]):
                break
            _time.sleep(0.2)
        tl_all = self.client.get("/api/v1/history?page_size=100", headers=hdrs).json()
        self.assertGreaterEqual(tl_all["total"], 2)
        tl = {"total": tl_all["total"], "items": tl["items"] + tl_all["items"]}
        self.assertTrue(any(x["title"] == "绝命毒师" and x["season"] == 1 and x["episode"] == 3 and "Trakt" in str(x["source"]) for x in tl["items"]))
        self.assertTrue(any(x["title"] == "盗梦空间" and "Trakt" in str(x["source"]) for x in tl["items"]))

    def test_18_emby_views_custom_order_hide_and_personal_taglines(self):
        hdrs = {"Authorization": "Bearer test-secret-token"}
        tok = self.client.post("/emby/Users/AuthenticateByName", json={"Username": "TheOne", "Pw": ""}).json()["AccessToken"]
        ehdrs = {"X-Emby-Token": tok}

        # 1. 给《银翼杀手2049》加自定义场景标签「周末必看」并校验详情页 Taglines/Overview 个人印记映射
        all_w = self.client.get("/api/v1/works?page_size=100&adult_mode=all", headers=hdrs).json()["items"]
        blade = next(w for w in all_w if w["tmdb_id"] == "335984")
        self.client.patch(
            f"/api/v1/works/{blade['work_id']}/review",
            json={"personal_tags": ["音画试机", "周末必看"], "personal_note": "赛博美学天花板"},
            headers=hdrs,
        )
        dto = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items/{blade['emby_id']}", headers=ehdrs).json()
        self.assertTrue(any("我的评分 10/10" in t for t in dto.get("Taglines") or []))
        self.assertIn("【我的短评】赛博美学天花板", dto.get("Overview") or "")

        # 2. 自定义标签智能合集现行口径：不列进我的片单/Playlist，
        #    scol_<标签> 直达 ID 仍可解析成员
        pl_items = self.client.get(f"/emby/Users/{EMBY_USER_ID}/Items?ParentId=scol_周末必看", headers=ehdrs).json()["Items"]
        self.assertTrue(any(x["ProviderIds"].get("Tmdb") == "335984" for x in pl_items))

        # 3. 自定义 Vidora 映射媒体库排序与隐藏（把「我的片单」置顶、隐藏「午夜剧场」）
        r_set = self.client.post(
            "/api/v1/settings/emby-views",
            json={"order": ["我的片单", "追看", "我的"], "hidden": ["午夜剧场"], "adult_mode": "all"},
            headers=hdrs,
        )
        self.assertEqual(r_set.status_code, 200)
        views = self.client.get(f"/full/emby/Users/{EMBY_USER_ID}/Views", headers=ehdrs).json()["Items"]
        vnames = [v["Name"] for v in views]
        self.assertEqual(vnames[0], "我的片单")
        self.assertNotIn("午夜剧场", vnames)
        # 恢复默认后「午夜剧场」回归
        self.client.post("/api/v1/settings/emby-views", json={"order": [], "hidden": [], "adult_mode": "all"}, headers=hdrs)
        views_restored = self.client.get(f"/full/emby/Users/{EMBY_USER_ID}/Views", headers=ehdrs).json()["Items"]
        self.assertIn("午夜剧场", [v["Name"] for v in views_restored])

    def test_19_complete_episodes_and_resource_display_name(self):
        """整部剧完整显示：缺号占位 + 未播集保留；资源名带服名/画质，Path 不再是 ep_<hash>.mkv。"""
        from app.models.schema import ResourceEpisodeLink
        with Session() as sess:
            src = Source(name="TheOne（New）-test19", kind="emby", base_url="http://x")
            w = Work(media_type="tv", canonical_title="完整集表测试剧", year=2026, tmdb_id="999001",
                     primary_category="国产剧", episode_count=3, season_count=1)
            sess.add_all([src, w]); sess.flush()
            eps = []
            for n, prem in [(1, "2026-01-01T00:00:00.0000000Z"), (3, "2026-01-15T00:00:00.0000000Z"),
                            (4, "2099-01-01T00:00:00.0000000Z")]:
                ep = Episode(work_id=w.work_id, season_number=1, episode_number=n,
                             title=f"第{n}集", meta_json={"premiere_date": prem}, best_quality="2160p")
                sess.add(ep); eps.append(ep)
            sess.flush()
            rv = ResourceVersion(source_id=src.source_id, emby_item_id="e1", work_id=w.work_id,
                                 file_name="Test.Show.S01E01.2160p.WEB-DL.DV.mkv", container="mkv",
                                 size_bytes=8_000_000_000, bitrate=20_000_000, width=3840, height=2160,
                                 video_codec="hevc", dynamic_range="DV", availability="current")
            sess.add(rv); sess.flush()
            sess.add(ResourceEpisodeLink(resource_id=rv.resource_id, episode_id=eps[0].episode_id))
            sess.commit()
            wid, whex = str(w.work_id), w.work_id.hex
        hdrs = {"Authorization": "Bearer test-secret-token"}
        detail = self.client.get(f"/api/v1/works/{wid}", headers=hdrs).json()
        self.assertEqual([e["episode"] for e in detail["episodes"]], [1, 2, 3, 4])
        self.assertTrue(detail["episodes"][1]["is_placeholder"])
        self.assertEqual(detail["episodes"][3]["air_status"], "unaired")
        self.assertIn("TheOne（New）-test19", detail["episodes"][0]["resources"][0]["display_name"])
        self.assertIn("2160p", detail["episodes"][0]["resources"][0]["display_name"])
        ehdrs = {"X-Emby-Token": "test-secret-token"}
        items = self.client.get(f"/emby/Shows/{whex}/Episodes", headers=ehdrs).json()["Items"]
        self.assertEqual([i["IndexNumber"] for i in items], [1, 2, 3, 4])
        ms = items[0]["MediaSources"][0]
        self.assertIn("TheOne（New）-test19", ms["Name"])
        self.assertIn("2160p", ms["Path"])
        self.assertNotIn("ep_", ms["Path"])
        self.assertEqual(items[3].get("Tags"), ["未播"])
        self.assertIn("未播", items[3]["MediaSources"][0]["Path"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
