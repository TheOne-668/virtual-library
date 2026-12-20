"""身份重复扫描（ARCH-04/SYNC-04，P1 v2.5.22）。

口径：只报告、不删数据、不自动合并（哥哥定：重复只报告/安全合并需证据）。
唯一约束由 init_db 在无重复时才建部分唯一索引（works tmdb+类型）；
有重复时跳过建索引并在此报告，等人工确认后再处理。
"""
from __future__ import annotations

from sqlalchemy import func, select

from ..models.schema import ExternalId, Work


def scan_identity_duplicates(session, limit: int = 50) -> dict:
    def _work_groups(col, extra=None):
        q = (select(col, func.count(Work.work_id))
             .where(col != "", Work.merged_into_work_id.is_(None))
             .group_by(col).having(func.count(Work.work_id) > 1))
        if extra is not None:
            q = (select(col, extra, func.count(Work.work_id))
                 .where(col != "", Work.merged_into_work_id.is_(None))
                 .group_by(col, extra).having(func.count(Work.work_id) > 1))
        return session.execute(q).all()

    tmdb_groups = _work_groups(Work.tmdb_id, Work.media_type)
    imdb_groups = _work_groups(Work.imdb_id)
    ext_groups = session.execute(
        select(ExternalId.provider, ExternalId.provider_scope, ExternalId.external_id,
               func.count(func.distinct(ExternalId.work_id)))
        .where(ExternalId.external_id != "")
        .group_by(ExternalId.provider, ExternalId.provider_scope, ExternalId.external_id)
        .having(func.count(func.distinct(ExternalId.work_id)) > 1)).all()

    def _sample_tmdb(tmdb_id, media_type):
        rows = session.scalars(select(Work).where(
            Work.tmdb_id == tmdb_id, Work.media_type == media_type,
            Work.merged_into_work_id.is_(None))).all()
        return [{"work_id": str(w.work_id), "title": w.canonical_title,
                 "year": w.year, "asset_status": w.asset_status} for w in rows]

    return {
        "ok": True,
        "policy": "只报告不删不自动合并；唯一索引仅在无重复时建立",
        "tmdb_duplicate_groups": len(tmdb_groups),
        "imdb_duplicate_groups": len(imdb_groups),
        "external_id_cross_work_groups": len(ext_groups),
        "tmdb_samples": [
            {"tmdb_id": t, "media_type": m, "count": int(c),
             "works": _sample_tmdb(t, m)}
            for t, m, c in tmdb_groups[:limit]],
        "imdb_samples": [
            {"imdb_id": i, "count": int(c)} for i, c in imdb_groups[:limit]],
        "external_id_samples": [
            {"provider": p, "scope": sc, "external_id": e, "works": int(c)}
            for p, sc, e, c in ext_groups[:limit]],
    }
