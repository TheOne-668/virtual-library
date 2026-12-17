"""片单稳定身份（老板 2026-12-15 定）：片单以 collection_id 为稳定 ID，
改名只改显示名；按名入片单时现名与原名都认同一 ID，绝不因改名重建重复片单。"""
from __future__ import annotations
import uuid
from typing import Dict, Optional
from sqlalchemy import select
from ..models.schema import AppState, Collection

def collection_original_names(session) -> Dict[str, str]:
    row = session.get(AppState, "collection_original_names")
    if row and isinstance(row.value, dict) and isinstance(row.value.get("items"), dict):
        return {str(k): str(v) for k, v in row.value["items"].items() if str(v).strip()}
    return {}

def parse_collection_id(raw) -> Optional[uuid.UUID]:
    s = str(raw or "").strip()
    if s.startswith("col_"):
        s = s[4:]
    try:
        return uuid.UUID(s)
    except Exception:
        return None

def resolve_collection(session, collection_id=None, name=None, name_prefix=None):
    """按稳定 ID > 现名 > 原名 解析片单；改名后用原名入片单仍进同一 ID。"""
    cid = parse_collection_id(collection_id)
    if cid is not None:
        col = session.get(Collection, cid)
        if col is not None:
            return col
    cols = list(session.scalars(select(Collection)).all())
    originals = collection_original_names(session)
    if name:
        want = str(name).strip().casefold()
        for c in cols:
            if str(c.name or "").strip().casefold() == want:
                return c
        for c in cols:
            if str(originals.get(c.collection_id.hex) or "").strip().casefold() == want:
                return c
    if name_prefix:
        pref = str(name_prefix)
        for c in cols:
            if str(c.name or "").startswith(pref):
                return c
        for c in cols:
            if str(originals.get(c.collection_id.hex) or "").startswith(pref):
                return c
    return None
