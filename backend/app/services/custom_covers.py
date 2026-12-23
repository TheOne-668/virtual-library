"""自定义封面存储：动态封面工坊等外部工具上传的媒体库封面。

三模式隔离：经 /regular、/full、/midnight 地址上传只存对应模式；
经旧地址上传存 shared（三模式共用兜底），模式专属封面优先于 shared。
删除对应 scope 的封面即恢复 Virtual Library 自生成封面。
方向口径：一级位置恒横版 1600×900，二级位置恒竖版 900×1350；层级跟
当前位置走（升主横版、退回二级竖版），同一条目一级/二级上传图分文件
存放、互不影响。旧版无层级上传图作两级共用兜底，任一级新上传/删除时
先把旧图迁移保留给另一级。上传原图保留，取图时按当前层级居中裁切
归一化，预览、看板与播放器一致。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import threading
import uuid
import time
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image, ImageOps

from ..core import config
from ..core.ttl_cache import TtlCache
from .cover_levels import (cover_level_for_key, cover_orientation_for_key,
                           cover_size_for_key, cover_tag_with_level,
                           normalize_cover_level)

SCOPES = ("shared", "living_room", "normal", "midnight_only")
MAX_BYTES = 20 * 1024 * 1024
_FORMATS = {"JPEG": ("jpg", "image/jpeg"), "PNG": ("png", "image/png"),
            "GIF": ("gif", "image/gif"), "WEBP": ("webp", "image/webp")}
_lock = threading.Lock()
_tag_cache = {}
_oriented_cache = {}
# v2.5.47 性能：封面查找结果（含未命中）10 秒缓存。旧实现每个 DTO
# 都对 scope×类型×层级×扩展名逐个 stat（海报墙 60 张近两千次），
# 是 Views/海报墙热路径大头。上传/删除走 save/delete 时同步失效，
# 外部直接落盘最迟 10 秒可见。
_find_cache = TtlCache(ttl=10, maxsize=4096)
_FIND_MISS = object()
_ORIENTED_IMAGE_TYPES = {"primary", "backdrop", "thumb"}


def _safe(item_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(item_id or ""))[:120]


def _stem(scope: str, item_id: str, image_type: str, level: str = "") -> Path:
    # 多用户 scope：u<uid8>_<scope>（普通用户封面隔离），管理员沿用旧 scope
    if scope not in SCOPES and not re.match(r"^u[0-9a-f]{8}_(shared|living_room|normal|midnight_only)$", scope or ""):
        scope = "shared"
    lv = normalize_cover_level(level)
    suffix = "_lvl1" if lv == "primary" else ("_lvl2" if lv == "secondary" else "")
    return config.POSTER_DIR / "custom_covers" / scope / f"{_safe(item_id)}_{str(image_type).lower()}{suffix}"


def _find(scope: str, item_id: str, image_type: str, level: str = "") -> Optional[Path]:
    """精确查一个文件：level 给定查该层级文件，未给查旧版无层级文件。"""
    stem = _stem(scope, item_id, image_type, level)
    for ext in ("jpg", "png", "gif", "webp"):
        fp = stem.with_suffix("." + ext)
        if fp.is_file() and fp.stat().st_size > 0:
            return fp
    return None


def _find_level_or_legacy(scope: str, item_id: str, image_type: str,
                          level: str = "") -> Optional[Path]:
    """当前层级文件优先，旧版无层级文件作两级共用兜底。"""
    lv = normalize_cover_level(level)
    if lv:
        fp = _find(scope, item_id, image_type, lv)
        if fp:
            return fp
    return _find(scope, item_id, image_type)


def custom_cover_exists(scope: str, item_id: str, image_type: str = "Primary",
                        level: str = "") -> bool:
    """指定 scope 本身（不含 shared 兜底）是否有该层级上传图（含旧图兜底）。"""
    return _find_level_or_legacy(scope, item_id, image_type, level) is not None


def _migrate_legacy_to_other_level(scope: str, item_id: str, image_type: str,
                                   level: str) -> None:
    """一级/二级任一级新上传或删除前，把旧版共用图保留给另一级。

    另一级已有自己的图则直接删旧图；没有则复制旧图（含 meta）到另一级
    文件再删旧图，避免改一级连带丢二级（反之亦然）。调用方须持 _lock。
    """
    lv = normalize_cover_level(level)
    if not lv:
        return
    legacy = _find(scope, item_id, image_type)
    if not legacy:
        return
    other = "secondary" if lv == "primary" else "primary"
    if not _find(scope, item_id, image_type, other):
        dst = _stem(scope, item_id, image_type, other).with_suffix(legacy.suffix)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + f".tmp{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:12]}")
        tmp.write_bytes(legacy.read_bytes())
        os.replace(tmp, dst)
        meta_src = _stem(scope, item_id, image_type).with_suffix(".meta.json")
        if meta_src.is_file():
            meta_dst = _stem(scope, item_id, image_type, other).with_suffix(".meta.json")
            meta_tmp = meta_dst.with_suffix(
                f".meta.json.tmp{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:12]}")
            meta_tmp.write_bytes(meta_src.read_bytes())
            os.replace(meta_tmp, meta_dst)
    legacy.unlink(missing_ok=True)
    _stem(scope, item_id, image_type).with_suffix(".meta.json").unlink(missing_ok=True)


def save_custom_cover(scope: str, item_id: str, image_type: str, data: bytes, level: str = "") -> str:
    if not data or len(data) > MAX_BYTES:
        raise ValueError("image size invalid")
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            img.verify()
    except Exception as exc:
        raise ValueError("invalid image") from exc
    if fmt not in _FORMATS or width <= 0 or height <= 0 or width > 8000 or height > 8000:
        raise ValueError("unsupported image")
    ext, content_type = _FORMATS[fmt]
    tag = "cust" + hashlib.sha256(data).hexdigest()[:16]
    lv = normalize_cover_level(level)
    stem = _stem(scope, item_id, image_type, lv or "")
    stem.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        if lv:
            _migrate_legacy_to_other_level(scope, item_id, image_type, lv)
        tmp = stem.with_suffix(f".{ext}.tmp{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:12]}")
        tmp.write_bytes(data)
        os.replace(tmp, stem.with_suffix("." + ext))
        tmp.unlink(missing_ok=True)
        for old_ext in ("jpg", "png", "gif", "webp"):
            if old_ext != ext:
                stem.with_suffix("." + old_ext).unlink(missing_ok=True)
        meta_tmp = stem.with_suffix(f".meta.json.tmp{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:12]}")
        meta_tmp.write_text(json.dumps(
            {"tag": tag, "content_type": content_type, "ext": ext,
             "updated_at": int(time.time())}), encoding="utf-8")
        os.replace(meta_tmp, stem.with_suffix(".meta.json"))
        meta_tmp.unlink(missing_ok=True)
        _tag_cache.clear()
        _oriented_cache.clear()
        _find_cache.clear()
    return custom_cover_tag(scope, item_id, image_type, level=lv or "") or tag


def _meta(scope: str, item_id: str, image_type: str, level: str = "") -> dict:
    fp = _stem(scope, item_id, image_type, level).with_suffix(".meta.json")
    if level and not fp.is_file():
        fp = _stem(scope, item_id, image_type).with_suffix(".meta.json")
    try:
        return json.loads(fp.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _find_custom(mode: str, item_id: str, image_type: str, level: str = ""):
    """按模式专属 > shared 查找；每档内当前层级文件 > 旧版共用图；
    宽幅 Backdrop 无上传图时兜底手动上传的 Primary。"""
    _ckey = (mode, item_id, str(image_type).lower(), level)
    _hit = _find_cache.get(_ckey, _FIND_MISS)
    if _hit is not _FIND_MISS:
        return _hit
    found = _find_custom_uncached(mode, item_id, image_type, level)
    _find_cache.set(_ckey, found)
    return found


def _find_custom_uncached(mode: str, item_id: str, image_type: str, level: str = ""):
    types = (image_type, "Primary") if str(image_type).lower() == "backdrop" else (image_type,)
    # 多用户：用户模式专属 > 用户共用 > 管理员模式专属 > 管理员共用
    m = re.match(r"^(u[0-9a-f]{8})_(shared|living_room|normal|midnight_only)$", mode or "")
    if m:
        scopes = (mode, f"{m.group(1)}_shared", m.group(2), "shared")
    else:
        scopes = (mode, "shared")
    for scope in dict.fromkeys(scopes):
        for actual_type in types:
            fp = _find_level_or_legacy(scope, item_id, actual_type, level)
            if fp:
                return scope, actual_type, fp
    return None


def custom_cover_tag(mode: str, item_id: str, image_type: str = "Primary",
                     level: str = "") -> str:
    found = _find_custom(mode, item_id, image_type, level)
    if not found:
        return ""
    scope, actual_type, fp = found
    key = (str(fp), fp.stat().st_mtime_ns, fp.stat().st_size)
    if key not in _tag_cache:
        _tag_cache[key] = str(_meta(scope, item_id, actual_type, level).get("tag")
                              or "cust" + hashlib.sha256(fp.read_bytes()).hexdigest()[:16])
    tag = _tag_cache[key]
    if str(image_type).lower() in _ORIENTED_IMAGE_TYPES:
        # 层级与方向进标签，旧方向缓存失效；一级位置横版、二级位置竖版
        lv = cover_level_for_key(item_id, level)
        tag = cover_tag_with_level(
            f"{tag}-{cover_orientation_for_key(item_id, level=lv)}2433", lv)
    return tag


def _oriented_cover_bytes(fp: Path, item_id: str, image_type: str,
                          level: str = "") -> Optional[bytes]:
    """上传封面按当前层级归一化：一级位置 1600×900 横版，二级位置 900×1350 竖版。"""
    if str(image_type).lower() not in _ORIENTED_IMAGE_TYPES:
        return None
    size = cover_size_for_key(item_id, level=level)
    key = (str(fp), fp.stat().st_mtime_ns, fp.stat().st_size, size)
    if key in _oriented_cache:
        return _oriented_cache[key]
    try:
        with Image.open(fp) as img:
            img.seek(0)
            oriented = ImageOps.exif_transpose(img)
            fitted = ImageOps.fit(oriented, size, method=Image.Resampling.LANCZOS)
            if fitted.mode in ("RGBA", "LA", "P"):
                rgba = fitted.convert("RGBA")
                base = Image.new("RGB", size, (10, 12, 18))
                base.paste(rgba, mask=rgba.getchannel("A"))
                fitted = base
            else:
                fitted = fitted.convert("RGB")
            buf = io.BytesIO()
            fitted.save(buf, format="JPEG", quality=92, optimize=True)
            data = buf.getvalue()
    except Exception:
        return None
    if len(_oriented_cache) >= 128:
        _oriented_cache.clear()
    _oriented_cache[key] = data
    return data


def load_custom_cover(mode: str, item_id: str,
                      image_type: str = "Primary",
                      level: str = "") -> Optional[Tuple[bytes, str, str]]:
    found = _find_custom(mode, item_id, image_type, level)
    if not found:
        return None
    scope, actual_type, fp = found
    if not fp.is_file():
        _find_cache.invalidate((mode, item_id, str(image_type).lower(), level))
        return None
    oriented = _oriented_cover_bytes(fp, item_id, image_type, level)
    if oriented is not None:
        return oriented, "image/jpeg", custom_cover_tag(mode, item_id, image_type, level=level)
    meta = _meta(scope, item_id, actual_type, level)
    ext = fp.suffix.lstrip(".")
    content_type = meta.get("content_type") or {
        "jpg": "image/jpeg", "png": "image/png",
        "gif": "image/gif", "webp": "image/webp"}.get(ext, "image/jpeg")
    return fp.read_bytes(), content_type, custom_cover_tag(mode, item_id, image_type, level=level)


def delete_custom_cover(scope: str, item_id: str, image_type: str = "Primary",
                        level: str = "") -> bool:
    """删当前层级上传图恢复自生成；另一级上传图保留（旧共用图先迁移）。"""
    lv = normalize_cover_level(level)
    stem = _stem(scope, item_id, image_type, lv or "")
    removed = False
    with _lock:
        if lv and _find(scope, item_id, image_type):
            # 只有旧共用图时，删除本级等于把旧图留给另一级、本级恢复自生成
            _migrate_legacy_to_other_level(scope, item_id, image_type, lv)
            removed = True
        for ext in ("jpg", "png", "gif", "webp"):
            fp = stem.with_suffix("." + ext)
            if fp.exists():
                fp.unlink()
                removed = True
        stem.with_suffix(".meta.json").unlink(missing_ok=True)
        _tag_cache.clear()
        _oriented_cache.clear()
        _find_cache.clear()
    return removed
