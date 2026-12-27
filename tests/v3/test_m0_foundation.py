# -*- coding: utf-8 -*-
"""V3 M0 工程底座与架构边界门禁测试。"""
from __future__ import annotations

import ast
import os
import pathlib
import subprocess
import sys

import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.v3

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
DOMAIN_DIR = BACKEND_DIR / "app" / "domain"

_FORBIDDEN_DOMAIN_PREFIXES = (
    "fastapi",
    "starlette",
    "app.gateway",
    "app.api",
    "app.adapters",
    "app.emby_server",
    "app.main",
)


def _iter_imports(py_file: pathlib.Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    mods: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.append(node.module)
    return mods


def test_domain_has_zero_web_or_adapter_imports():
    """架构铁律：domain/ 禁止依赖 FastAPI、网关、API 路由或外部适配器。"""
    py_files = sorted(DOMAIN_DIR.rglob("*.py"))
    assert py_files, "domain/ 目录不应为空"
    violations: list[tuple[str, str]] = []
    for path in py_files:
        for mod in _iter_imports(path):
            if any(mod == p or mod.startswith(p + ".") for p in _FORBIDDEN_DOMAIN_PREFIXES):
                violations.append((str(path.relative_to(REPO_ROOT)), mod))
    assert not violations, f"发现 domain 反向依赖违规: {violations}"


def test_v3_domain_types_invariants():
    """核心业务不变量：仅三空间（无 full）、极简两轴（资产/订阅）、来源三角色、凭据分型明确。"""
    from app.domain.types import (
        TRAKT_ALLOWED_SPACES,
        AssetState,
        CensorEdition,
        CredentialType,
        FavoriteState,
        SourceRole,
        Space,
        SubscriptionState,
        SyncDomain,
        TimeProvenance,
        ZhSubType,
    )

    assert [s.value for s in Space] == ["regular", "midnight", "av"]
    assert "full" not in {s.value for s in Space}
    assert Space.AV not in TRAKT_ALLOWED_SPACES
    assert TRAKT_ALLOWED_SPACES == frozenset({Space.REGULAR, Space.MIDNIGHT})
    assert {d.value for d in SyncDomain} == {"film", "av", "ignore"}
    assert {e.value for e in CensorEdition} >= {"censored", "uncensored_cracked", "uncensored_leaked", "uncensored_native"}
    assert {z.value for z in ZhSubType} >= {"hardsub_zh", "softsub_zh", "ai_zh", "none"}
    assert [st.value for st in AssetState] == [
        "untracked",
        "ledger_only",
        "owned_playable",
        "stale_suspected",
        "tombstoned",
    ]
    assert [sub.value for sub in SubscriptionState] == [
        "none",
        "active",
        "paused",
        "completed",
        "source_error",
    ]
    assert {r.value for r in SourceRole} == {"owned_media", "ledger_index", "provider_stream", "integration"}
    assert {c.value for c in CredentialType} == {"client_session", "api_token", "admin_token"}
    assert [f.value for f in FavoriteState] == ["none", "want", "loved"]
    assert "sync" not in {t.value for t in TimeProvenance}


def test_adapter_protocols_importable():
    """四类标准扩展协议均可导入并支持 runtime_checkable。"""
    from app.adapters.protocols import (
        ClassificationRule,
        IdentityResolver,
        SourceAdapter,
        VirtualLibraryView,
    )

    for proto in (SourceAdapter, IdentityResolver, ClassificationRule, VirtualLibraryView):
        assert getattr(proto, "_is_protocol", False) is True


def test_alembic_upgrade_head_and_downgrade_idempotent(tmp_path):
    """Alembic 单轨迁移可从零升到 head(0003)、对齐 3 处 ORM 漂移并可安全回退重升。"""
    db_file = tmp_path / "alembic_m0.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file}"
    env["PYTHONPATH"] = str(BACKEND_DIR)

    alembic_bin = pathlib.Path(sys.executable).with_name("alembic")
    cmd_base = [str(alembic_bin), "-c", str(BACKEND_DIR / "alembic.ini")]

    r1 = subprocess.run(cmd_base + ["upgrade", "head"], cwd=str(BACKEND_DIR), env=env, capture_output=True, text=True)
    assert r1.returncode == 0, r1.stderr

    r_cur = subprocess.run(cmd_base + ["current"], cwd=str(BACKEND_DIR), env=env, capture_output=True, text=True)
    assert r_cur.returncode == 0 and "(head)" in r_cur.stdout, r_cur.stdout + r_cur.stderr

    eng = sa.create_engine(env["DATABASE_URL"])
    insp = sa.inspect(eng)
    tables = set(insp.get_table_names())
    assert {"works", "episodes", "tombstones", "collections", "user_work_state", "user_episode_state", "vl_sessions"} <= tables

    work_cols = {c["name"] for c in insp.get_columns("works")}
    assert {"personal_review", "classification_state", "review_status", "last_played_source"} <= work_cols

    coll_cols = {c["name"] for c in insp.get_columns("collections")}
    assert {"kind", "rule_json"} <= coll_cols
    eng.dispose()

    # 验证 0003 可安全回退至 0002 再重升 0003（幂等）
    r_down = subprocess.run(cmd_base + ["downgrade", "0002"], cwd=str(BACKEND_DIR), env=env, capture_output=True, text=True)
    assert r_down.returncode == 0, r_down.stderr
    r_up2 = subprocess.run(cmd_base + ["upgrade", "head"], cwd=str(BACKEND_DIR), env=env, capture_output=True, text=True)
    assert r_up2.returncode == 0, r_up2.stderr


def test_frontend_integrity_and_single_dockerfile_gate():
    """单一 Dockerfile 包含 Alembic 且前端完整性校验通过。"""
    dockerfile = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY alembic.ini ./alembic.ini" in dockerfile
    assert "COPY alembic ./alembic" in dockerfile
    reqs = (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "alembic==" in reqs

    r = subprocess.run(
        [sys.executable, str(BACKEND_DIR / "check_frontend.py"), str(BACKEND_DIR / "app/static/index.html")],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
