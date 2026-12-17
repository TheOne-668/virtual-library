"""Virtual Library 全局配置（密钥仅从环境变量读取，绝不硬编码/打印）。"""
import os
from pathlib import Path

# 版本号进位口径（2026-12-15 老板定）：末位不再无限增长，2.3.107 起进位 2.4.0；
# 后续小版本 2.4.1、2.4.2 递增，末位满 99 进位中位（2.4.99 -> 2.5.0），中位满 9 进位大位。
VERSION = "2.4.52"
SCHEMA_VERSION = 2

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./virtual_library.db")
API_TOKEN = os.environ.get("VL_API_TOKEN", os.environ.get("VIDORA_API_TOKEN", ""))

# Emby Server 协议伪装层配置（供 Vidora 播放器直接挂载）
EMBY_SERVER_NAME = os.environ.get("VL_EMBY_SERVER_NAME", "Virtual Library")
EMBY_USERNAME = os.environ.get("VL_EMBY_USERNAME", "owner")
EMBY_PASSWORD = os.environ.get("VL_EMBY_PASSWORD", "")
VIRTUAL_MEDIA_SOURCE = os.environ.get("VL_VIRTUAL_MEDIA_SOURCE", "true").lower() in ("1", "true", "yes", "on")
# 挂载指南地址数据源（配置总览「Vidora 挂载」组可改，指南只读联动；老板 2026-12-15 定）
MOUNT_LAN_HOST = os.environ.get("VL_MOUNT_LAN_HOST", "").strip()
MOUNT_TAILSCALE_HOST = os.environ.get("VL_MOUNT_TAILSCALE_HOST", "").strip()

# 基本盘 Emby 只读采集源的内部名称（可用 VL_SOURCE_NAME 覆盖）
SOURCE_NAME = os.environ.get("VL_SOURCE_NAME", "基本盘 Emby").strip() or "基本盘 Emby"
EMBY_NEW_HOST = os.environ.get("EMBY_NEW_HOST", "http://host.docker.internal:8096").rstrip("/")
EMBY_NEW_APIKEY = os.environ.get("EMBY_NEW_APIKEY", "")

# 可选 TMDB API Key（用于补全纯收藏条目的海报/季集/分类元数据）
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")

# 本地持久化目录（海报离线缓存 + 自动备份快照，外服挂了海报与数据也不丢）
POSTER_DIR = Path(os.environ.get("VL_POSTER_DIR", "/tmp/vl_posters"))
BACKUP_DIR = Path(os.environ.get("VL_BACKUP_DIR", "/tmp/vl_backups"))
LEGACY_BACKUP_PATH = Path(os.environ.get("VL_LEGACY_BACKUP", "/data/backups/legacy-backup.jsonl"))

SYNC_INTERVAL_HOURS = max(1, int(os.environ.get("VL_SYNC_INTERVAL_HOURS", "6") or "6"))

# MoviePilot 订阅中心只读接入（每小时同步 + 事件触发及时同步）
MP_BASE_URL = os.environ.get("MP_BASE_URL", "http://host.docker.internal:3001").rstrip("/")
MP_API_TOKEN = os.environ.get("MP_API_TOKEN", "")
MP_SYNC_INTERVAL_MINUTES = max(5, int(os.environ.get("VL_MP_SYNC_INTERVAL_MINUTES", "60") or "60"))

# Trakt 项目内置应用凭据（一键授权）：由部署环境注入，绝不硬编码/打印/回显。
# 用户在页面高级选项自填的 Client ID/Secret 优先于内置。
TRAKT_CLIENT_ID = (os.environ.get("VL_TRAKT_CLIENT_ID") or os.environ.get("TRAKT_CLIENT_ID") or "").strip()
TRAKT_CLIENT_SECRET = (os.environ.get("VL_TRAKT_CLIENT_SECRET") or os.environ.get("TRAKT_CLIENT_SECRET") or "").strip()
