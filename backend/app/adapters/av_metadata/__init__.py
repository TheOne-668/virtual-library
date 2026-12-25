"""V3.5 可插拔 AV 独立元数据与图片适配器包（AvMetadataProvider / AvImageProvider）。"""
from .provider import (
    fetch_av_poster_bytes,
    lookup_av_metadata,
    search_av_external,
    search_av_actor_avatar_bytes,
)

__all__ = [
    "fetch_av_poster_bytes",
    "lookup_av_metadata",
    "search_av_external",
    "search_av_actor_avatar_bytes",
]
