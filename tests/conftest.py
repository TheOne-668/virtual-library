# -*- coding: utf-8 -*-
"""全量测试隔离护栏：必须在任何 app 模块导入前把数据库指向临时 sqlite。

教训（2026-12-16）：同进程全量跑时先导入 app 的用例已绑定线上
DATABASE_URL，后设环境变量的用例（test_virtual_library）会写线上库。
conftest 由 pytest 最先加载，在此统一隔离，杜绝再犯。"""
import os
import tempfile

# 测试隔离：清掉宿主代理环境，防 httpx 把本地/假地址走代理或解析失败
for _k in list(os.environ):
    if _k.lower().endswith("_proxy"):
        del os.environ[_k]
os.environ["NO_PROXY"] = "*"

_TMP = tempfile.mkdtemp(prefix="vl_pytest_")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/vl_test.db"
os.environ["VL_API_TOKEN"] = "test-secret-token"
os.environ["VL_POSTER_DIR"] = f"{_TMP}/posters"
os.environ["VL_BACKUP_DIR"] = f"{_TMP}/backups"
os.environ["VL_SECRET_DIR"] = f"{_TMP}/secrets"
os.environ["VL_EMBY_USERNAME"] = "TheOne"
os.environ["VL_EMBY_SERVER_NAME"] = "TheOne"

# v2.4.34：测试库不导入分发内置初始源快照（2026 部会污染存量用例计数）；
# 初始源专项用例用 monkeypatch 指向自制小快照。
os.environ["VL_INITIAL_SNAPSHOT"] = "/nonexistent/initial_snapshot.json.gz"
