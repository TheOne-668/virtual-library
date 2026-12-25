"""V3.1 115 网盘 / 本地目录清单「仅记账」AV 导入适配器（adapters/av_pipeline/ledger_importer.py）。

硬约束：
1. 导入来源固定绑定 role='ledger_index'、default_sync_domain='av'、playback_enabled=False；
2. 写入的所有 ResourceVersion 恒为 availability='ledger_only'，绝不伪装成可播放（is_playable=False）；
3. 支持三种输入格式：JSON 数组、CSV 文本、纯文本路径/文件名行（每行一条，支持 / 目录提取 folder_name）。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.types import SourceRole, SyncDomain
from app.infra.av_store import AvIngestPayload, ingest_av_item
from app.models.schema import Source


def ensure_av_ledger_source(session: Session, name: str = "115 AV 记账索引") -> Source:
    """获取或创建只记账、不可播放的 AV 索引源。"""
    src = session.scalar(select(Source).where(Source.name == name))
    if src is None:
        src = Source(
            kind="ledger_115",
            role=SourceRole.LEDGER_INDEX.value,
            default_sync_domain=SyncDomain.AV.value,
            name=name,
            base_url="",
            secret_ref="",
            enabled=True,
            scan_enabled=True,
            playback_enabled=False,
            is_default_base=False,
            config_json={"ledger_only": True},
        )
        session.add(src)
        session.flush()
    else:
        src.role = SourceRole.LEDGER_INDEX.value
        src.default_sync_domain = SyncDomain.AV.value
        src.playback_enabled = False
        src.is_default_base = False
    return src


def parse_manifest_records(raw_text: str, fmt: str = "auto") -> list[dict[str, Any]]:
    """解析 115 导出清单（json / csv / lines）为标准条目列表。"""
    text = (raw_text or "").strip()
    if not text:
        return []

    resolved = fmt.strip().lower()
    if resolved == "auto":
        if text.startswith("[") or text.startswith("{"):
            resolved = "json"
        elif "," in text.splitlines()[0] and any(
            h in text.splitlines()[0].lower() for h in ("name", "file", "path", "gcid", "size")
        ):
            resolved = "csv"
        else:
            resolved = "lines"

    records: list[dict[str, Any]] = []
    if resolved == "json":
        obj = json.loads(text)
        arr = obj if isinstance(obj, list) else (obj.get("items") or obj.get("files") or [])
        for row in arr:
            if isinstance(row, str):
                records.append({"path": row})
            elif isinstance(row, dict):
                records.append(dict(row))
    elif resolved == "csv":
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            records.append({str(k or "").strip().lower(): v for k, v in row.items()})
    else:
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            records.append({"path": s})
    return records


def import_av_ledger_manifest(
    session: Session,
    raw_text: str,
    *,
    fmt: str = "auto",
    source_name: str = "115 AV 记账索引",
    library_name: str = "115索引",
    dry_run: bool = False,
) -> dict[str, Any]:
    """将 115 / 本地清单批量导入 AV 独立账本（仅记账标橙，绝不标可播）。"""
    records = parse_manifest_records(raw_text, fmt=fmt)
    if dry_run:
        return {
            "dry_run": True,
            "source_name": source_name,
            "parsed_count": len(records),
            "sample": records[:10],
        }

    src = ensure_av_ledger_source(session, name=source_name)
    created_or_updated = 0
    unique_works: set[str] = set()
    needs_review_count = 0
    errors: list[str] = []

    for idx, rec in enumerate(records):
        raw_path = str(
            rec.get("path") or rec.get("file_name") or rec.get("filename") or rec.get("name") or ""
        ).strip()
        if not raw_path:
            continue
        norm_p = raw_path.replace("\\", "/")
        pp = PurePosixPath(norm_p)
        fname = pp.name or raw_path
        folder = str(rec.get("folder_name") or rec.get("folder") or (pp.parent.name if str(pp.parent) not in ("", ".") else "")).strip()
        gcid = str(rec.get("gcid") or rec.get("sha1") or "").strip()
        try:
            size_bytes = int(rec.get("size_bytes") or rec.get("size") or 0)
        except (TypeError, ValueError):
            size_bytes = 0
        try:
            duration = int(rec.get("duration_seconds") or rec.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0
        item_id = str(rec.get("item_id") or gcid or hashlib.sha256(norm_p.encode("utf-8")).hexdigest()[:24])
        tags_raw = rec.get("tags") or ()
        if isinstance(tags_raw, str):
            tags = tuple(t.strip() for t in tags_raw.split(",") if t.strip())
        else:
            tags = tuple(str(t).strip() for t in tags_raw if str(t).strip())

        try:
            work, meta = ingest_av_item(
                session,
                AvIngestPayload(
                    source_id=src.source_id,
                    emby_item_id=item_id,
                    raw_name=fname,
                    title=str(rec.get("title") or "").strip(),
                    folder_name=folder,
                    library_name=str(rec.get("library_name") or library_name),
                    library_sync_domain=SyncDomain.AV.value,
                    gcid=gcid,
                    size_bytes=size_bytes,
                    duration_seconds=duration,
                    tags=tags,
                ),
            )
            created_or_updated += 1
            unique_works.add(str(work.work_id))
            if work.review_status == "pending":
                needs_review_count += 1
        except Exception as exc:
            errors.append(f"row#{idx + 1}: {exc}")

    session.flush()
    return {
        "dry_run": False,
        "source_id": str(src.source_id),
        "source_name": src.name,
        "role": src.role,
        "playback_enabled": src.playback_enabled,
        "parsed_count": len(records),
        "ingested_rows": created_or_updated,
        "unique_works": len(unique_works),
        "needs_review_count": needs_review_count,
        "errors": errors[:20],
    }
