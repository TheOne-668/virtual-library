"""真全量备份（ARCH-01/02，P1 v2.5.22）。

定位（哥哥 2026-12-20 定：真全量为主、保留便携快照）：
- 便携快照 vl-assets-*.jsonl：人类可读、只增不减增量恢复、无密钥（保留不变）；
- 真全量 vl-full-*.jsonl：全部数据表逐行导出（含多用户 user_work_state、
  watch_events、vl_users、app_state 全量、供源/资源/集等便携快照没有的表），
  明文、无需密钥（哥哥 2026-12-22 定：完全重装后从 WebDAV 导入即可恢复）；
  旧 .jsonl.enc 仍兼容解密恢复；仅排除 vl_sessions
  （登录会话恢复无意义且是凭据材料）。
- 首行 manifest：版本/schema/各表行数/正文 sha256；恢复前先全量校验
  （解密、逐行 JSON、表名白名单、行数与校验和对账），校验不过零写入；
  校验通过后单事务 upsert（按主键），任一行失败整笔回滚（原子）。
- verify_full_backup() 为恢复演练：只校验不对库写入，报告各表行数。
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from ..core import config
from ..db.session import Session
from ..models.schema import Base

EXCLUDE_TABLES = {"vl_sessions", "api_tokens", "admin_tokens"}
FULL_PREFIX = "vl-full-"
FULL_SUFFIX = ".jsonl"
FULL_ENC_SUFFIX = ".jsonl.enc"  # 旧加密备份兼容


def _serialize(value):
    if isinstance(value, uuid.UUID):
        return {"__uuid__": str(value)}
    if isinstance(value, datetime):
        return {"__dt__": value.isoformat()}
    return value


def _deserialize(value):
    if isinstance(value, dict) and set(value) == {"__uuid__"}:
        return uuid.UUID(value["__uuid__"])
    if isinstance(value, dict) and set(value) == {"__dt__"}:
        return datetime.fromisoformat(value["__dt__"])
    return value


def _tables():
    return [t for t in Base.metadata.sorted_tables if t.name not in EXCLUDE_TABLES]


def export_full_backup(encrypt: bool = False, *, exclude_av: bool = False) -> str:
    """导出真全量备份，返回文件路径。原子落盘（tmp+replace）。

    M4 安全红线：
    - 始终排除 vl_sessions / api_tokens / admin_tokens（凭据材料绝不落明文备份，
      保留 vl_users.permission_version 与 user_mode_grants.space_permission_version，
      确保恢复后已撤销凭据永不复活）；
    - exclude_av=True 时跳过 AV 空间记录（用于上传云端 WebDAV 隐私分区）。
    """
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    av_tag = "-noav" if exclude_av else ""
    name = f"{FULL_PREFIX}{ts}{av_tag}.jsonl" + (".enc" if encrypt else "")
    fp = config.BACKUP_DIR / name
    tmp = config.BACKUP_DIR / f".{name}.tmp"
    body_lines: list[str] = []
    counts: dict[str, int] = {}
    with Session() as s:
        av_work_ids: set[uuid.UUID] = set()
        if exclude_av:
            from ..models.schema import Work

            for wid in s.scalars(
                select(Work.work_id).where(
                    (Work.classification_state == "av") | (Work.primary_category == "AV")
                )
            ).all():
                av_work_ids.add(wid)

        for table in _tables():
            if exclude_av and table.name in ("av_work_meta", "file_fingerprints"):
                counts[table.name] = 0
                continue
            rows = s.execute(select(table)).mappings().all()
            kept_rows = []
            for row in rows:
                d = dict(row)
                if exclude_av and av_work_ids and d.get("work_id") in av_work_ids:
                    continue
                if exclude_av and d.get("space") == "av":
                    continue
                kept_rows.append(d)
            counts[table.name] = len(kept_rows)
            for d in kept_rows:
                body_lines.append(json.dumps(
                    {"kind": "row", "table": table.name,
                     "data": {k: _serialize(v) for k, v in d.items()}},
                    ensure_ascii=False, default=str))
    body = "\n".join(body_lines)
    manifest = {
        "kind": "full_manifest", "format": 1, "app_version": config.VERSION,
        "schema_version": config.SCHEMA_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tables": counts, "total_rows": sum(counts.values()),
        "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "excluded_tables": sorted(EXCLUDE_TABLES), "encrypted": bool(encrypt),
        "exclude_av": bool(exclude_av),
    }
    payload = json.dumps(manifest, ensure_ascii=False) + "\n" + body + ("\n" if body else "")
    try:
        if encrypt:
            from .provider_credentials import _fernet

            tmp.write_bytes(_fernet().encrypt(payload.encode("utf-8")))
        else:
            tmp.write_text(payload, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)  # 明文全量含全部数据，权限收紧
        except Exception:
            pass
        os.replace(tmp, fp)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return str(fp)


def _read_payload(filename: str) -> str:
    if (not filename or "/" in filename or "\\" in filename or ".." in filename):
        raise ValueError("备份文件不存在")
    fp = (config.BACKUP_DIR / filename).resolve()
    if fp.parent != config.BACKUP_DIR.resolve() or not fp.is_file():
        raise ValueError("备份文件不存在")
    raw = fp.read_bytes()
    if filename.endswith(".enc"):
        from .provider_credentials import _fernet

        try:
            raw = _fernet().decrypt(raw)
        except Exception as exc:
            raise ValueError("全量备份解密失败（密钥文件可能丢失或被更换）") from exc
    return raw.decode("utf-8")


def _parse_and_validate(filename: str):
    """全量校验：manifest/校验和/逐行/表名/行数，任一不过抛 ValueError（零写入）。"""
    text = _read_payload(filename)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError("备份为空")
    try:
        manifest = json.loads(lines[0])
    except Exception as exc:
        raise ValueError("备份 manifest 损坏") from exc
    if manifest.get("kind") != "full_manifest":
        raise ValueError("不是真全量备份（无 full_manifest）")
    body = "\n".join(lines[1:])
    if hashlib.sha256(body.encode("utf-8")).hexdigest() != manifest.get("body_sha256"):
        raise ValueError("备份校验和不符，文件可能损坏或被篡改")
    valid = {t.name: t for t in _tables()}
    rows_by_table: dict[str, list[dict]] = {}
    for ln in lines[1:]:
        obj = json.loads(ln)
        table = obj.get("table")
        if obj.get("kind") != "row" or table not in valid:
            raise ValueError(f"备份含未知表/行类型：{table}")
        data = obj.get("data") or {}
        unknown = set(data) - {c.name for c in valid[table].columns}
        if unknown:
            raise ValueError(f"表 {table} 含未知字段 {sorted(unknown)}")
        rows_by_table.setdefault(table, []).append(
            {k: _deserialize(v) for k, v in data.items()})
    for table, expected in (manifest.get("tables") or {}).items():
        if len(rows_by_table.get(table, [])) != int(expected):
            raise ValueError(f"表 {table} 行数与 manifest 不符")
    return manifest, rows_by_table


def verify_full_backup(filename: str) -> dict:
    """恢复演练：只校验不写入。"""
    try:
        manifest, rows = _parse_and_validate(filename)
    except Exception as exc:
        return {"ok": False, "file": filename, "error": str(exc)}
    return {"ok": True, "file": filename, "drill": True,
            "app_version": manifest.get("app_version"),
            "schema_version": manifest.get("schema_version"),
            "created_at": manifest.get("created_at"),
            "tables": {k: int(v) for k, v in sorted((manifest.get("tables") or {}).items())},
            "total_rows": manifest.get("total_rows")}


def restore_full_backup(filename: str, *, reset_space_passwords: bool = True) -> dict:
    """原子恢复：先全量校验，再单事务按主键 upsert；恢复后执行 V3.1 安全重置与 Porn 禁用守护。"""
    try:
        manifest, rows_by_table = _parse_and_validate(filename)
    except Exception as exc:
        return {"ok": False, "file": filename, "error": str(exc)}
    tables = {t.name: t for t in _tables()}
    applied: dict[str, int] = {}
    security_reset: dict = {}
    porn_guarded = 0
    with Session() as s:
        try:
            for table in _tables():  # sorted_tables 已按外键依赖排序
                rows = rows_by_table.get(table.name) or []
                if not rows:
                    continue
                pk = [c.name for c in table.primary_key.columns]

                def _upsert(data):
                    existing = None
                    if pk:
                        where = [table.c[k] == data.get(k) for k in pk]
                        existing = s.execute(
                            select(table).where(*where)).mappings().first()
                    if existing is None:
                        s.execute(table.insert().values(**data))
                    else:
                        s.execute(table.update()
                                  .where(*[table.c[k] == data.get(k) for k in pk])
                                  .values(**{k: v for k, v in data.items()
                                             if k not in pk}))

                if table.name == "works" and "merged_into_work_id" in table.c:
                    # P0-4 自引用外键两遍恢复：第一遍 merged_into 先置空
                    # upsert 全部作品（子行排在目标行前也不撞 FK），第二遍
                    # 再回填 merged_into_work_id。仍在同一事务内，原子不变。
                    for data in rows:
                        _upsert({**data, "merged_into_work_id": None})
                    for data in rows:
                        if data.get("merged_into_work_id") is not None and pk:
                            s.execute(table.update()
                                      .where(*[table.c[k] == data.get(k) for k in pk])
                                      .values(merged_into_work_id=data["merged_into_work_id"]))
                else:
                    for data in rows:
                        _upsert(data)
                applied[table.name] = len(rows)

            # V3.1 (P0-3 / P1-11)：强制重置 user_mode_grants 权限版本与旧空间锁密，杜绝旧授权复活
            from ..infra.auth_store import reset_grants_after_backup_restore
            from ..infra.source_calibrator import enforce_phase1_porn_disabled

            security_reset = reset_grants_after_backup_restore(
                s, reset_space_passwords=reset_space_passwords
            )
            porn_guarded = enforce_phase1_porn_disabled(s)
            s.commit()
        except Exception as exc:
            s.rollback()
            return {"ok": False, "file": filename,
                    "error": f"恢复失败已整笔回滚：{type(exc).__name__}: {exc}"[:300]}
    return {"ok": True, "file": filename, "atomic": True,
            "tables": applied, "total_rows": sum(applied.values()),
            "security_reset": security_reset,
            "porn_sources_enforced_disabled": porn_guarded,
            "app_version": manifest.get("app_version")}


def prune_full_backups(max_keep: int = 3) -> int:
    keep = max(1, int(max_keep or 3))
    if not config.BACKUP_DIR.exists():
        return 0
    # 明文与旧加密同属全量、共享保留名额，不互相挤占便携快照
    files = sorted(
        list(config.BACKUP_DIR.glob(f"{FULL_PREFIX}*{FULL_SUFFIX}"))
        + list(config.BACKUP_DIR.glob(f"{FULL_PREFIX}*{FULL_ENC_SUFFIX}")),
        key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for old in files[keep:]:
        try:
            old.unlink()
            removed += 1
        except Exception:
            pass
    return removed
