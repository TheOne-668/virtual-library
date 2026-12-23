"""备份文件列表/下载/恢复/校验/导入路由（阶段3拆分：自 routes.py 原样迁出，行为不变）。

router 无前缀，由 routes.py 在原位置 include_router，路径/顺序/依赖与拆分前一致。
备份设置（/settings/backup 等）仍在 routes.py，未随本次拆分移动。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse

from ...core import config
from ...core.security import require_admin
from ...db.session import Session
from ...services.perf_cache import invalidate_all_read_caches
from ...worker import list_backup_files, restore_portable_backup

router = APIRouter()


@router.get("/backups", dependencies=[Depends(require_admin)])
def list_backups():
    return list_backup_files()


def _resolve_backup_path(filename: str):
    """备份文件路径 resolve 校验：解析符号链接后必须仍在备份目录内，
    防目录里被放进指向外部的软链借下载/恢复读任意 .jsonl。"""
    base = config.BACKUP_DIR.resolve()
    fp = (base / filename).resolve()
    if fp.parent != base:
        raise HTTPException(status_code=400, detail="invalid filename")
    return fp


@router.get("/backups/{filename}/download", dependencies=[Depends(require_admin)])
def download_backup(filename: str):
    if not filename or "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".jsonl"):
        raise HTTPException(status_code=400, detail="invalid filename")
    fp = _resolve_backup_path(filename)
    if not fp.is_file():
        raise HTTPException(status_code=404, detail="backup not found")
    return FileResponse(path=str(fp), filename=filename, media_type="application/x-ndjson")


@router.post("/backups/{filename}/restore", dependencies=[Depends(require_admin)])
def restore_backup(filename: str):
    if filename.startswith("vl-full-"):
        from ...services.full_backup import restore_full_backup

        res = restore_full_backup(filename)  # ARCH-02：校验后单事务原子恢复
    else:
        res = restore_portable_backup(filename)
    invalidate_all_read_caches(history=True)  # 恢复含观看事件，历史一并失效
    return res


@router.post("/backups/{filename}/verify", dependencies=[Depends(require_admin)])
def verify_backup(filename: str):
    """恢复演练（ARCH-02）：只校验不写入，报告各表行数。"""
    if filename.startswith("vl-full-"):
        from ...services.full_backup import verify_full_backup

        return verify_full_backup(filename)
    return {"ok": False, "error": "便携快照无 manifest 校验，请用真全量备份演练"}


@router.get("/identity/duplicates", dependencies=[Depends(require_admin)])
def identity_duplicates():
    """ARCH-04/SYNC-04：身份重复只报告，不删不自动合并。"""
    from ...services.identity_scan import scan_identity_duplicates

    with Session() as s:
        return scan_identity_duplicates(s)


@router.post("/backups/import", dependencies=[Depends(require_admin)])
async def import_backup(file: UploadFile = File(...), restore: bool = True):
    """导入备份恢复：上传 vl-assets-*.jsonl 便携快照或 vl-full-*.jsonl 明文全量，
    校验后存入备份目录并恢复（全量无需密钥，重装后从 WebDAV 取回导入即可）。

    v2.5.11 审计高2：分块落盘（边读边限 200MB，不全量进内存），
    校验/恢复同步重活进线程池，恢复期间不阻塞事件循环。
    """
    import json as _json
    import secrets as _secrets
    name = (file.filename or "").split("/")[-1].split("\\")[-1]
    if not name.lower().endswith(".jsonl"):
        raise HTTPException(status_code=400, detail="只支持 .jsonl 备份文件（便携快照或明文全量）")
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    # 明文全量保留原名落盘，列表/恢复口径一致；其余导入加前缀防覆盖
    dest_name = safe if (safe.startswith("vl-full-") and safe.endswith(".jsonl")) else f"vl-import-{ts}-{_secrets.token_hex(3)}-{safe}"
    dest = config.BACKUP_DIR / dest_name
    # 同名不直接覆盖：先落临时名，校验通过才 os.replace 到正式名；
    # 校验失败只删临时文件，已有的好备份原样保留（此前直写 dest，
    # 坏文件会先冲掉好备份、校验失败再 unlink 把它彻底删掉）。
    tmp = config.BACKUP_DIR / f".vl-import-{_secrets.token_hex(6)}.tmp.jsonl"
    size = 0
    try:
        with tmp.open("wb") as fh:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > 200 * 1024 * 1024:
                    raise HTTPException(status_code=400, detail="文件超过 200MB 上限")
                fh.write(chunk)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if size == 0:
        tmp.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="文件为空")

    def _validate_and_restore():
        kinds = 0
        is_full = False
        try:
            with tmp.open("r", encoding="utf-8") as fh:
                for _i, line in enumerate(fh):
                    if _i >= 50:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = _json.loads(line)
                    except Exception:
                        raise HTTPException(status_code=400, detail="不是有效的 JSONL 备份")
                    if _i == 0 and isinstance(obj, dict) and obj.get("kind") == "full_manifest":
                        is_full = True
                        break
                    if isinstance(obj, dict) and obj.get("kind") in ("work", "collection", "tombstone", "app_state"):
                        kinds += 1
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="不是有效的 JSONL 备份（编码须 UTF-8）")
        if not is_full and not kinds:
            raise HTTPException(status_code=400, detail="未识别为 Virtual Library 备份（便携快照或明文全量）")
        if is_full:
            # 全量再做完整 manifest/行数校验后才许替换同名好备份
            from ...services.full_backup import verify_full_backup
            _v = verify_full_backup(tmp.name)
            if not _v.get("ok"):
                raise HTTPException(
                    status_code=400,
                    detail=f"全量备份校验失败，未覆盖已有备份：{_v.get('error') or ''}")
        import os as _os
        _os.replace(tmp, dest)
        out = {"ok": True, "file": dest_name, "size_bytes": size,
               "kind": "full" if is_full else "portable"}
        if restore:
            if is_full:
                from ...services.full_backup import restore_full_backup
                res = restore_full_backup(dest_name)  # 校验后单事务原子恢复，无需密钥
            else:
                res = restore_portable_backup(dest_name)
            invalidate_all_read_caches(history=True)
            out["restore"] = res
            out["ok"] = bool(res.get("ok"))
        return out

    try:
        return await run_in_threadpool(_validate_and_restore)
    except BaseException:
        # 只清临时文件；校验未过时 dest（已有好备份）绝不动
        tmp.unlink(missing_ok=True)
        raise

