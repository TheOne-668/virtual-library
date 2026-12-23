"""阶段3渐进拆分回归：persons/backup/trakt 路由迁独立模块，行为不变。

守三件事：①迁出端点仍以原路径/方法注册在 api router 上；
②端点函数确来自新模块且 routes 回导同一对象（外部 import 不受影响）；
③check_frontend 门禁仍在且通过（index.html 本次未动）。
"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent

MOVED = {
    # path -> (methods, module)
    "/api/v1/persons/avatar": ({"GET"}, "app.api.v1.persons_routes"),
    "/api/v1/persons/search": ({"GET"}, "app.api.v1.persons_routes"),
    "/api/v1/persons/favorites": ({"GET", "POST"}, "app.api.v1.persons_routes"),
    "/api/v1/persons/favorites/{name}": ({"DELETE"}, "app.api.v1.persons_routes"),
    "/api/v1/backups": ({"GET"}, "app.api.v1.backup_routes"),
    "/api/v1/backups/{filename}/download": ({"GET"}, "app.api.v1.backup_routes"),
    "/api/v1/backups/{filename}/restore": ({"POST"}, "app.api.v1.backup_routes"),
    "/api/v1/backups/{filename}/verify": ({"POST"}, "app.api.v1.backup_routes"),
    "/api/v1/backups/import": ({"POST"}, "app.api.v1.backup_routes"),
    "/api/v1/identity/duplicates": ({"GET"}, "app.api.v1.backup_routes"),
    "/api/v1/trakt/status": ({"GET"}, "app.api.v1.trakt_routes"),
    "/api/v1/trakt/config": ({"POST"}, "app.api.v1.trakt_routes"),
    "/api/v1/trakt/device/start": ({"POST"}, "app.api.v1.trakt_routes"),
    "/api/v1/trakt/device/poll": ({"POST"}, "app.api.v1.trakt_routes"),
    "/api/v1/trakt/sync": ({"POST"}, "app.api.v1.trakt_routes"),
    "/api/v1/trakt/disconnect": ({"POST"}, "app.api.v1.trakt_routes"),
}


def test_moved_routes_registered_from_new_modules():
    from app.api.v1.routes import router

    found = {}
    for r in router.routes:
        if r.path in MOVED:
            found.setdefault(r.path, []).append(r)
    assert set(found) == set(MOVED), f"缺路由: {set(MOVED) - set(found)}"
    for path, (methods, module) in MOVED.items():
        got = set()
        for r in found[path]:
            got |= set(r.methods or [])
            assert r.endpoint.__module__ == module, (path, r.endpoint.__module__)
        assert methods <= got, (path, got)


def test_routes_reexports_moved_names():
    from app.api.v1 import backup_routes, persons_routes, routes, trakt_routes

    assert routes.search_persons is persons_routes.search_persons
    assert routes.FavoritePersonReq is persons_routes.FavoritePersonReq
    assert routes.import_backup is backup_routes.import_backup
    assert routes.list_backups is backup_routes.list_backups
    assert routes.trakt_status is trakt_routes.trakt_status
    assert routes.TraktConfigReq is trakt_routes.TraktConfigReq
    # 共享小工具回导，旧引用方式不变
    assert routes._filter_works_adult_mode([], "all") == []
    assert routes._filter_works_adult_mode([], "only") == []


def test_no_duplicate_paths_after_split():
    from app.api.v1.routes import router

    seen = [(tuple(sorted(r.methods or [])), r.path) for r in router.routes]
    assert len(seen) == len(set(seen)), "拆分后出现重复路由注册"


def test_check_frontend_gate_still_passes():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "check_frontend", ROOT / "backend/check_frontend.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.check(ROOT / "backend/app/static/index.html") == []
    dockerfile = (ROOT / "backend/Dockerfile").read_text(encoding="utf-8")
    assert "check_frontend.py" in dockerfile  # 构建门禁保留
