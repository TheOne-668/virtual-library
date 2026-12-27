"""数据库引擎、会话与初始化（保证 Emby ServerId 持久化不变）。"""
import contextvars
import copy
import logging
import uuid

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session as _OrmSession
from sqlalchemy.orm import sessionmaker, with_loader_criteria

from ..core import config
from ..models.schema import AppState, Base, Source, Work
from ..services.base_filter import base_filter_active, hidden_work_ids_subquery
from ..services.users import state_key as _personal_key  # 多用户：个人设置按用户命名空间，管理员沿用旧 key

logger = logging.getLogger(__name__)


def id_in(column, ids, session=None):
    """大 ID 集合过滤：PG 走 = ANY(数组参数)，免数千个绑定参数逐个
    序列化/规划（v2.5.47 实测 dashboard 集数/资源计数约快一倍）；
    SQLite（测试）保持 IN。语义与 IN 完全一致。"""
    ids = list(ids)
    bind = getattr(session, "bind", None) if session is not None else None
    if bind is not None and bind.dialect.name == "postgresql":
        from sqlalchemy import any_

        return column == any_(ids)
    return column.in_(ids)

# v2.5.15 连接池防耗尽：2026-12-19 23:51 磁盘 IO 饱和（checkpoint 写 57s）
# + 播放器并发刷新，慢查询占满 10+10 连接 30s 超时全站连不上。
# 扩池 20+20（app+worker 合计 80 < PG 100）、pool_timeout 15s 快速失败、
# statement/idle-in-transaction 60s 兜底杀长事务防占死；sqlite 豁免。
_is_sqlite = config.DATABASE_URL.startswith("sqlite")
_engine_pool_kwargs = (
    {} if _is_sqlite
    else {"pool_size": 20, "max_overflow": 20, "pool_timeout": 15, "pool_recycle": 1800}
)
_connect_args = (
    {} if _is_sqlite
    else {"options": "-c statement_timeout=60000 -c idle_in_transaction_session_timeout=60000"}
)
engine = create_engine(config.DATABASE_URL, future=True, pool_pre_ping=True,
                       connect_args=_connect_args, **_engine_pool_kwargs)
Session = sessionmaker(bind=engine, expire_on_commit=False)


@event.listens_for(_OrmSession, "do_orm_execute")
def _apply_base_source_filter(execute_state) -> None:
    """初始源隐藏/删除后，只属隐藏源的作品全站过滤（v2.3.106）。

    覆盖实体/计数/列查询/get/联表；同步导入备份路径 disable_base_filter 豁免。
    无隐藏源时直通，零开销、零行为变化。
    """
    if not execute_state.is_select:
        return
    if execute_state.is_column_load or execute_state.is_relationship_load:
        return
    if not base_filter_active():
        return
    execute_state.statement = execute_state.statement.options(
        with_loader_criteria(
            Work,
            lambda cls: ~cls.work_id.in_(hidden_work_ids_subquery()),
            include_aliases=True,
        )
    )

EMBY_USER_ID = "00000000000000000000000000000001"

# v2.3.68 三个固定模式 Emby 地址：/regular 常规、/full 全库、/midnight 午夜。
# 中间件按地址前缀写入请求级覆盖，播放器各加一个服即固定模式；旧地址无覆盖，
# 继续跟随映射设置 midnight_mode。覆盖只影响本次请求，绝不落库。
EMBY_MODE_SLUGS = {
    "living_room": "regular",
    "normal": "full",
    "midnight_only": "midnight",
    "av_only": "av",
}
EMBY_SLUG_MODES = {v: k for k, v in EMBY_MODE_SLUGS.items()}
# v2.5.56 中文地址后缀（哥哥定）：/常规 /全库 /午夜 /AV；英文 /regular /midnight /av 兼容保留。
EMBY_SLUG_MODES.update({"常规": "living_room", "全库": "normal", "午夜": "midnight_only", "AV": "av_only"})
# 三空间映射调整独立（保留 normal 仅用于旧数据兼容读写）
MAPPING_MODES = ("normal", "living_room", "midnight_only", "av_only")
ADULT_MODE_TO_MAPPING = {"all": "normal", "exclude": "living_room", "only": "midnight_only", "av": "av_only"}


def mapping_mode_for_adult(adult_mode):
    return ADULT_MODE_TO_MAPPING.get(str(adult_mode or "").strip().lower())


def _valid_mapping_mode(mode, default=None):
    mode = str(mode or "").strip().lower()
    return mode if mode in MAPPING_MODES else default
_emby_mode_override: contextvars.ContextVar = contextvars.ContextVar(
    "vl_emby_mode_override", default=None)


def set_emby_mode_override(mode):
    """设置本次请求的固定媒体库模式，返回 reset token；非法值不覆盖。"""
    mode = str(mode or "").strip().lower()
    if mode not in EMBY_MODE_SLUGS:
        mode = None
    return _emby_mode_override.set(mode)


def reset_emby_mode_override(token) -> None:
    _emby_mode_override.reset(token)


def get_emby_mode_override():
    """当前请求由三地址之一固定时返回模式，否则 None（旧地址）。"""
    return _emby_mode_override.get()


# v2.6.4 播放地址必须带模式前缀：无前缀协议请求被中间件 410（旧地址停用），
# PlaybackInfo/列表下发的 DirectStreamUrl 等相对地址不带前缀，Vidora 用绝对
# 地址点播必挂。对外统一拼中文后缀（指南显示地址），英文兼容入站不变。
EMBY_MODE_CN_SLUGS = {"living_room": "常规", "normal": "全库", "midnight_only": "午夜", "av_only": "AV"}
_EMBY_URL_ROOTS = ("/emby/", "/Videos/", "/Items/", "/Users/", "/System/",
                   "/Sessions/", "/Library/", "/Persons")
_EMBY_PREFIXED = tuple(
    f"/{slug}/" for slug in list(EMBY_MODE_CN_SLUGS.values()) + list(EMBY_MODE_SLUGS.values())
) + tuple(f"/emby/{slug}/" for slug in list(EMBY_MODE_CN_SLUGS.values())
          + list(EMBY_MODE_SLUGS.values()))


def emby_mode_url_prefix(mode=None) -> str:
    """模式对应的 URL 前缀（如 /全库）；无模式上下文返回空串。"""
    mode = _valid_mapping_mode(mode) or get_emby_mode_override()
    slug = EMBY_MODE_CN_SLUGS.get(mode or "")
    return f"/{slug}" if slug else ""


def prefix_emby_url(url, mode=None) -> str:
    """给虚拟服相对地址补模式前缀；已带前缀/非协议根/无模式上下文原样返回。"""
    url = str(url or "")
    if not url.startswith(_EMBY_URL_ROOTS) or url.startswith(_EMBY_PREFIXED):
        return url
    prefix = emby_mode_url_prefix(mode)
    return prefix + url if prefix else url


def get_server_id(session) -> str:
    row = session.get(AppState, "emby_server_id")
    if row and isinstance(row.value, dict) and row.value.get("id"):
        base = str(row.value["id"])
    else:
        base = uuid.uuid4().hex
        session.merge(AppState(key="emby_server_id", value={"id": base}))
        session.commit()
    mode = get_emby_mode_override()
    if mode:
        # 三地址各派生独立 ServerId，播放器把三档认成三个服、不串缓存/登录态；
        # 旧地址仍用原 ServerId，已挂载的服不受影响。
        return uuid.uuid5(uuid.NAMESPACE_URL, f"virtual-library:{base}:{mode}").hex
    return base


def get_virtual_media_source_enabled(session) -> bool:
    row = session.get(AppState, "virtual_media_source")
    if row and isinstance(row.value, dict) and "enabled" in row.value:
        return bool(row.value["enabled"])
    return config.VIRTUAL_MEDIA_SOURCE


def normalize_backup_destinations(raw) -> list:
    """备份目的地（v2.4.83）：本地目录 / WebDAV 网盘，可多处同时备份。
    密码只存密文 password_enc，对外只暴露 has_password。"""
    out = []
    for d in raw or []:
        if not isinstance(d, dict):
            continue
        dtype = str(d.get("type") or "local").lower()
        if dtype not in ("local", "webdav"):
            continue
        target = str(d.get("target") or "").strip()
        if not target:
            continue
        out.append({
            "id": str(d.get("id") or "")[:64],
            "name": str(d.get("name") or ("本地目录" if dtype == "local" else "WebDAV 网盘"))[:60],
            "type": dtype,
            "enabled": bool(d.get("enabled", True)),
            "target": target[:500],
            "username": str(d.get("username") or "")[:200],
            "password_enc": str(d.get("password_enc") or ""),
            "last_status": str(d.get("last_status") or "")[:300],
            "last_at": d.get("last_at"),
        })
    return out[:10]


def public_backup_destinations(raw) -> list:
    return [{**d, "password_enc": "", "has_password": bool(d.get("password_enc"))}
            for d in normalize_backup_destinations(raw)]


def get_backup_settings(session, public: bool = True) -> dict:
    row = session.get(AppState, "backup_settings")
    v = row.value if row and isinstance(row.value, dict) else {}
    dests = normalize_backup_destinations(v.get("destinations"))
    return {
        "enabled": bool(v.get("enabled", True)),
        "interval_hours": max(1, int(v.get("interval_hours", 24) or 24)),
        "max_keep": max(1, int(v.get("max_keep", 3) or 3)),
        "last_backup_at": v.get("last_backup_at"),
        "last_backup_file": v.get("last_backup_file", ""),
        "destinations": public_backup_destinations(dests) if public else dests,
        "last_results": v.get("last_results") or [],
        "probe_state": v.get("probe_state") or {"running": False, "results": []},
        "last_probe_results": v.get("last_probe_results") or [],
    }


DEFAULT_DISPLAY_MODES = {
    # v2.3.53 主映射默认只有左侧一级菜单 12 项；二级收在各自一级合集内，可升主
    "追看": "boxsets",
    "我的": "boxsets",
    "订阅中心": "boxsets",
    "自定义片单": "boxsets",
    "午夜剧场": "boxsets",
    "外语电影": "flat",
    "华语电影": "flat",
    # 大类双形态默认：电影/电视剧/午夜合集，其余平铺（老板可改）
    "电影": "boxsets",
    "电视剧": "boxsets",
    "动漫": "flat",
    "综艺": "flat",
    "纪录片": "flat",
    "演唱会": "flat",
    "儿童片": "flat",
}

# v2.3.85 主映射重命名：显示名覆盖 {rename_key: 显示名}，原名保留可恢复默认；
# 自定义片单默认映射为「我的片单」（老板 2026-12-15 定）
DEFAULT_DISPLAY_NAMES = {"自定义片单": "我的片单"}


def _normalize_display_names(raw) -> dict:
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k).strip()
            vs = v.strip() if isinstance(v, str) else ""
            if ks and vs:
                out[ks] = vs[:40]
    return out


def mapping_display_name(cfg, key: str, original: str) -> str:
    """主映射显示名：用户重命名 > 默认映射（自定义片单→我的片单）> 原名。"""
    names = (cfg or {}).get("display_names") or {}
    return str(names.get(key) or DEFAULT_DISPLAY_NAMES.get(key) or original)


VALID_SUBLIST_CONTAINERS = (
    "my", "track", "mine", "midnight", "subs", "calendar", "foreign_movies", "chinese_movies", "favorites",
    "top_movie", "top_tv", "top_anime", "top_variety", "top_doc", "top_concert", "top_kids",
)

# 自定义片单可另设归属的合集容器（老板 2026-12-14：我的片单只放自定义，
# 自定义片单可单独给一个归属、同时在其他片单合集里显示）
COLLECTION_ASSIGNMENT_LABELS = {
    "my": "我的片单",
    "midnight": "午夜剧场",
    "subs": "订阅中心",
    "calendar": "播出日历",
    "chinese_movies": "华语电影",
    "foreign_movies": "外语电影",
}


def get_collection_assignments(session) -> dict:
    """自定义片单归属：{boxset_id(col_/uspl_): container_key}，空/缺省=仅我的片单。"""
    row = session.get(AppState, _personal_key("collection_assignments"))
    out = {}
    if row and isinstance(row.value, dict) and isinstance(row.value.get("items"), dict):
        for k, v in row.value["items"].items():
            ks, vs = str(k).strip(), str(v).strip()
            if ks and vs in COLLECTION_ASSIGNMENT_LABELS:
                out[ks] = vs
    return out


def save_collection_assignment(session, boxset_id: str, container_key: str) -> dict:
    items = get_collection_assignments(session)
    if container_key:
        items[boxset_id] = container_key
    else:
        items.pop(boxset_id, None)
    session.merge(AppState(key=_personal_key("collection_assignments"), value={"items": items}))
    session.commit()
    return items



def _normalize_display_modes(raw) -> dict:
    out = dict(DEFAULT_DISPLAY_MODES)
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k).strip()
            vs = str(v).strip().lower()
            if ks in DEFAULT_DISPLAY_MODES and vs in ("flat", "boxsets"):
                out[ks] = vs
    return out


# v2.4.80：午夜地区默认序已改为大陆/港台/韩国/日本/欧美/东南亚/其他。
# 旧编排保存时会把当时的完整默认序落库，后续只改生成默认值会被旧 order 覆盖，
# 播放器仍显示东南亚在欧美前。仅迁移与历史默认序完全一致的地区子序列，
# 质感/自定义片单等非地区项原位保留；真正手动排过的其他地区顺序不擅自改。
_MIDNIGHT_REGION_ORDER = (
    "mid_region_cn", "mid_region_hktw", "mid_region_kr", "mid_region_jp",
    "mid_region_western", "mid_region_sea", "mid_region_other",
)
_MIDNIGHT_LEGACY_REGION_ORDERS = (
    # v2.4.75 及以前：韩国/日本/港台/大陆/东南亚/欧美/其他
    ("mid_region_kr", "mid_region_jp", "mid_region_hktw", "mid_region_cn",
     "mid_region_sea", "mid_region_western", "mid_region_other"),
    # v2.4.76 统一序：大陆/港台/欧美/韩国/日本/东南亚/其他
    ("mid_region_cn", "mid_region_hktw", "mid_region_western", "mid_region_kr",
     "mid_region_jp", "mid_region_sea", "mid_region_other"),
    # v2.4.78 误序：大陆/港台/东南亚/韩国/日本/欧美/其他
    ("mid_region_cn", "mid_region_hktw", "mid_region_sea", "mid_region_kr",
     "mid_region_jp", "mid_region_western", "mid_region_other"),
    # v2.3.54 前数字 ID：日本/韩国/香港/欧美/其他（香港已并入港台）
    ("mid_region_0", "mid_region_1", "mid_region_2", "mid_region_3", "mid_region_4"),
)


def _migrate_midnight_region_order(order: list) -> list:
    region_ids = set(_MIDNIGHT_REGION_ORDER) | {
        item for legacy in _MIDNIGHT_LEGACY_REGION_ORDERS for item in legacy
    }
    legacy_seq = tuple(item for item in order if item in region_ids)
    if legacy_seq not in _MIDNIGHT_LEGACY_REGION_ORDERS:
        return order
    # 逐槽替换：质感/自定义片单等非地区项位置完全保留；数字旧 ID 只有
    # 5 个槽，新增地区补在最后一个旧地区槽后。
    replacement = iter(_MIDNIGHT_REGION_ORDER)
    migrated = []
    for item in order:
        if item in region_ids:
            migrated.append(next(replacement))
        else:
            migrated.append(item)
    migrated.extend(replacement)
    return migrated


def _normalize_sublist_settings(raw) -> dict:
    out: dict = {}
    if isinstance(raw, dict):
        for k in VALID_SUBLIST_CONTAINERS:
            v = raw.get(k)
            if isinstance(v, dict):
                order = list(dict.fromkeys(str(x).strip() for x in (v.get("order") or []) if str(x).strip()))
                if k == "midnight":
                    order = _migrate_midnight_region_order(order)
                hidden = list(dict.fromkeys(str(x).strip() for x in (v.get("hidden") or []) if str(x).strip()))
                promoted_visible = list(dict.fromkeys(
                    str(x).strip() for x in (v.get("promoted_visible") or []) if str(x).strip()))
                out[k] = {"order": order, "hidden": hidden,
                          "promoted_visible": promoted_visible,
                          "order_manual": bool(v.get("order_manual"))}
    return out


def _normalize_mapping_fields(v: dict) -> dict:
    """规范化一份映射编排（顺序/显隐/粒度/平铺合集/升主/子片单/重命名）。"""
    if True:
        order = [str(x).strip() for x in (v.get("order") or []) if str(x).strip()]
        hidden = [str(x).strip() for x in (v.get("hidden") or []) if str(x).strip()]
        gran = str(v.get("granularity") or "fine").strip().lower()
        if gran not in ("fine", "coarse"):
            gran = "fine"
        display_modes = _normalize_display_modes(v.get("display_modes"))
        promoted = list(dict.fromkeys(str(x).strip() for x in (v.get("promoted_boxsets") or []) if str(x).strip()))
        sublist_settings = _normalize_sublist_settings(v.get("sublist_settings"))
        display_names = _normalize_display_names(v.get("display_names"))
        # v2.3.0 平滑迁移：精细主库模式下，若旧顺序只含「电影/电视剧/动漫」且尚未展开，原地展开保留用户其余位置
        if gran == "fine" and order and "华语电影" not in order and (
            "电影" in order or "电视剧" in order or "动漫" in order
        ):
            expanded = []
            expand_map = {
                "电影": ["华语电影", "外语电影", "动画电影"],
                "电视剧": ["国产剧", "日韩剧", "欧美剧"],
                "动漫": ["国漫", "日漫"],
            }
            for item in order:
                if item in expand_map:
                    for sub in expand_map[item]:
                        if sub not in expanded:
                            expanded.append(sub)
                elif item not in expanded:
                    expanded.append(item)
            order = expanded
        elif gran == "coarse" and order and "电影" not in order:
            # v2.3.25 精细顺序原地折叠为大类顺序（保留用户行动区位置与显隐口径）
            _fold = {
                "华语电影": "电影", "外语电影": "电影", "动画电影": "电影",
                "欧美电影": "电影", "日韩电影": "电影", "其他电影": "电影",
                "国产剧": "电视剧", "日韩剧": "电视剧", "欧美剧": "电视剧",
                "其他剧集": "电视剧", "电视剧与娱乐": "电视剧",
                "国漫": "动漫", "日漫": "动漫", "欧美动漫": "动漫",
            }
            _folded = []
            for _item in order:
                _mapped = _fold.get(_item, _item)
                if _mapped not in _folded:
                    _folded.append(_mapped)
            for _grp in ("电影", "电视剧", "动漫", "综艺", "纪录片", "演唱会", "儿童片"):
                if _grp not in _folded and _grp not in hidden:
                    _idx = _folded.index("午夜剧场") if "午夜剧场" in _folded else len(_folded)
                    _folded.insert(_idx, _grp)
            order = _folded
        # v2.3.53 一级主映射迁移：旧二级摊开顺序原地折叠为左侧一级
        # （待观看/观看中/观看历史→追看，我的收藏/百看不厌/评分中心→我的，
        #  今日更新/播出日历→订阅中心，我的片单→自定义片单），保留相对位置
        _level1_fold = {
            "待观看": "追看", "观看中": "追看", "观看历史": "追看",
            "我的收藏": "我的", "百看不厌": "我的", "评分中心": "我的",
            "今日更新": "订阅中心", "播出日历": "订阅中心",
            "我的片单": "自定义片单",
        }
        if order:
            # 已有升主项时顺序是现行编排：今日更新/播出日历等是升主本名，
            # 不能再按旧迁移折回一级（否则置顶保存后位置被吃掉、恢复原位）。
            _folded_order = []
            for _item in order:
                _mapped = _item if promoted else _level1_fold.get(_item, _item)
                if _mapped not in _folded_order:
                    _folded_order.append(_mapped)
            order = _folded_order
        hidden = list(dict.fromkeys(
            "自定义片单" if x == "我的片单" else x for x in hidden
        ))
        return {
            "order": order,
            "hidden": hidden,
            "granularity": gran,
            "display_modes": display_modes,
            "promoted_boxsets": promoted,
            "sublist_settings": sublist_settings,
            "display_names": display_names,
        }


def _default_mapping_fields() -> dict:
    return {
        "order": [],
        "hidden": [],
        "granularity": "coarse",
        "display_modes": dict(DEFAULT_DISPLAY_MODES),
        "promoted_boxsets": [],
        "sublist_settings": {},
        "display_names": {},
    }


def _get_emby_views_settings_raw(session) -> dict:
    """映射设置落库值：midnight_mode=当前模式，mode_mappings=三模式各一份编排。

    迁移（三份同源，老板 2026-12-15 定）：旧数据无 mode_mappings 时，
    原编排深拷贝复制到常规/全库/午夜三份，再独立调整，不默认初始化丢编排；
    mode_mappings 缺份时以当前模式（无则任一已有份）补齐。顶层字段镜像当前模式。
    """
    row = session.get(AppState, _personal_key("emby_views_settings"))
    if row and isinstance(row.value, dict):
        v = row.value
        mm = _valid_mapping_mode(v.get("midnight_mode"), "living_room")  # RULE-04 fail-closed
        raw_modes = v.get("mode_mappings")
        if isinstance(raw_modes, dict) and raw_modes:
            modes = {
                m: _normalize_mapping_fields(raw_modes[m])
                for m in MAPPING_MODES if isinstance(raw_modes.get(m), dict)
            }
            if modes:
                seed = modes.get(mm) or next(iter(modes.values()))
                for m in MAPPING_MODES:
                    modes.setdefault(m, copy.deepcopy(seed))
            else:
                seed = _normalize_mapping_fields(v)
                modes = {m: copy.deepcopy(seed) for m in MAPPING_MODES}
        else:
            seed = _normalize_mapping_fields(v)
            modes = {m: copy.deepcopy(seed) for m in MAPPING_MODES}
        return {**modes[mm], "midnight_mode": mm, "mode_mappings": modes}
    modes = {m: _default_mapping_fields() for m in MAPPING_MODES}
    return {**modes["living_room"], "midnight_mode": "living_room", "mode_mappings": modes}


def get_emby_views_settings(session, mode=None) -> dict:
    """映射设置：按生效模式取对应那份编排。

    生效模式优先级：显式 mode（Web 编辑器按当前三档传）> 三地址覆盖 > 落库当前模式（旧地址）。
    """
    cfg = _get_emby_views_settings_raw(session)
    effective = _valid_mapping_mode(mode) or get_emby_mode_override() or cfg["midnight_mode"]
    fields = cfg["mode_mappings"][effective]
    return {**fields, "midnight_mode": effective, "mapping_mode": effective,
            "mode_mappings": cfg["mode_mappings"]}


def save_emby_views_settings_dict(session, cfg: dict, mode=None) -> dict:
    """持久化映射配置：映射字段只写目标模式那份，midnight_mode 只切当前模式。

    目标模式：显式 mode > cfg.adult_mode（all/exclude/only）> 带映射字段时的
    cfg.midnight_mode > 落库当前模式。切模式本身不改任何模式的编排。
    """
    cfg = dict(cfg or {})
    raw = _get_emby_views_settings_raw(session)  # 保存永远读落库值，防地址覆盖写回
    modes = {m: dict(raw["mode_mappings"][m]) for m in MAPPING_MODES}
    stored_mm = raw["midnight_mode"]
    _mapping_keys = ("order", "hidden", "granularity", "display_modes",
                     "promoted_boxsets", "sublist_settings", "display_names")
    target = (_valid_mapping_mode(mode)
              or mapping_mode_for_adult(cfg.get("adult_mode"))
              or (_valid_mapping_mode(cfg.get("midnight_mode"))
                  if any(k in cfg for k in _mapping_keys) else None)
              or stored_mm)
    if cfg.get("_reset_mapping"):
        modes[target] = _default_mapping_fields()
    cur = modes[target]
    if "order" in cfg and cfg["order"] is not None:
        cur["order"] = list(dict.fromkeys(str(x).strip() for x in cfg["order"] if str(x).strip()))
    if "hidden" in cfg and cfg["hidden"] is not None:
        cur["hidden"] = list(dict.fromkeys(str(x).strip() for x in cfg["hidden"] if str(x).strip()))
    if cfg.get("granularity") in ("fine", "coarse"):
        cur["granularity"] = str(cfg["granularity"])
    if isinstance(cfg.get("display_modes"), dict):
        merged_dm = dict(cur.get("display_modes") or DEFAULT_DISPLAY_MODES)
        for k, v in cfg["display_modes"].items():
            ks = str(k).strip()
            vs = str(v).strip().lower()
            if ks in DEFAULT_DISPLAY_MODES and vs in ("flat", "boxsets"):
                merged_dm[ks] = vs
        cur["display_modes"] = merged_dm
    if "promoted_boxsets" in cfg and cfg["promoted_boxsets"] is not None:
        cur["promoted_boxsets"] = list(dict.fromkeys(str(x).strip() for x in cfg["promoted_boxsets"] if str(x).strip()))
    if isinstance(cfg.get("sublist_settings"), dict):
        merged_ss = dict(cur.get("sublist_settings") or {})
        for k, v in cfg["sublist_settings"].items():
            if k in VALID_SUBLIST_CONTAINERS and isinstance(v, dict):
                _prev = merged_ss.get(k) or {}
                merged_ss[k] = {
                    "order": list(dict.fromkeys(str(x).strip() for x in (v.get("order") or []) if str(x).strip())),
                    "hidden": list(dict.fromkeys(str(x).strip() for x in (v.get("hidden") or []) if str(x).strip())),
                    "promoted_visible": list(dict.fromkeys(
                        str(x).strip() for x in (v.get("promoted_visible", _prev.get("promoted_visible")) or [])
                        if str(x).strip())),
                    "order_manual": bool(v.get("order_manual", _prev.get("order_manual"))),
                }
        cur["sublist_settings"] = merged_ss
    if isinstance(cfg.get("display_names"), dict):
        # 合并语义：非空设置重命名，空串恢复默认（删覆盖），未传的键不动
        merged_dn = dict(cur.get("display_names") or {})
        for k, v in cfg["display_names"].items():
            ks, vs = str(k).strip(), str(v).strip()
            if not ks:
                continue
            if vs:
                merged_dn[ks] = vs[:40]
            else:
                merged_dn.pop(ks, None)
        cur["display_names"] = merged_dn
    modes[target] = cur
    new_mm = _valid_mapping_mode(cfg.get("midnight_mode"), stored_mm)
    value = {**modes[new_mm], "midnight_mode": new_mm, "mode_mappings": modes}
    session.merge(AppState(key=_personal_key("emby_views_settings"), value=value))
    session.commit()
    return {**modes[target], "midnight_mode": new_mm, "mapping_mode": target,
            "mode_mappings": modes}


def get_smart_playlists(session) -> list:
    """获取用户保存的动态智能规则片单（如：港台高分电影、90年代港片），实时计算并映射到播放器「我的片单」。"""
    row = session.get(AppState, _personal_key("smart_playlists"))
    if row and isinstance(row.value, dict) and isinstance(row.value.get("items"), list):
        return list(row.value["items"])
    return []


def save_smart_playlists(session, items: list) -> None:
    session.merge(AppState(key=_personal_key("smart_playlists"), value={"items": list(items)}))
    session.commit()


def _stored_midnight_mode(session) -> str:
    row = session.get(AppState, _personal_key("emby_views_settings"))
    if row and isinstance(row.value, dict):
        return _valid_mapping_mode(row.value.get("midnight_mode"), "normal")
    return "normal"


def _collections_effective_mode(session, mode=None) -> str:
    return (_valid_mapping_mode(mode) or mapping_mode_for_adult(mode)
            or get_emby_mode_override() or _stored_midnight_mode(session))


def _get_collections_mode_orders(session) -> dict:
    """「我的片单」子片单顺序/显隐三模式各一份；旧数据三份同源复制。"""
    row = session.get(AppState, _personal_key("collections_order"))
    modes = {m: {"order": [], "hidden": []} for m in MAPPING_MODES}
    if row and isinstance(row.value, dict):
        v = row.value
        raw_modes = v.get("mode_orders")
        if isinstance(raw_modes, dict) and raw_modes:
            present = {}
            for m in MAPPING_MODES:
                mv = raw_modes.get(m)
                if isinstance(mv, dict):
                    present[m] = {
                        "order": [str(x).strip() for x in (mv.get("order") or []) if str(x).strip()],
                        "hidden": [str(x).strip() for x in (mv.get("hidden") or []) if str(x).strip()],
                    }
            if present:
                seed = present.get(_stored_midnight_mode(session)) or next(iter(present.values()))
                modes = {m: copy.deepcopy(present.get(m, seed)) for m in MAPPING_MODES}
            else:
                seed = {
                    "order": [str(x).strip() for x in (v.get("order") or []) if str(x).strip()],
                    "hidden": [str(x).strip() for x in (v.get("hidden") or []) if str(x).strip()],
                }
                modes = {m: copy.deepcopy(seed) for m in MAPPING_MODES}
        else:
            seed = {
                "order": [str(x).strip() for x in (v.get("order") or []) if str(x).strip()],
                "hidden": [str(x).strip() for x in (v.get("hidden") or []) if str(x).strip()],
            }
            modes = {m: copy.deepcopy(seed) for m in MAPPING_MODES}
    return modes


def get_collections_order(session, mode=None) -> list:
    """获取生效模式下「我的片单」子片单自定义展示顺序。"""
    return list(_get_collections_mode_orders(session)[_collections_effective_mode(session, mode)]["order"])


def get_collections_hidden(session, mode=None) -> list:
    """获取生效模式下「我的片单」内部被隐藏的子片单 ID（数据零丢失）。"""
    return list(_get_collections_mode_orders(session)[_collections_effective_mode(session, mode)]["hidden"])


def save_collections_order(session, order, hidden, mode=None) -> dict:
    """保存目标模式的「我的片单」顺序/显隐，不影响其他模式。"""
    modes = _get_collections_mode_orders(session)
    target = _collections_effective_mode(session, mode)
    modes[target] = {
        "order": list(dict.fromkeys(str(x).strip() for x in (order or []) if str(x).strip())),
        "hidden": list(dict.fromkeys(str(x).strip() for x in (hidden or []) if str(x).strip())),
    }
    cur = modes[_stored_midnight_mode(session)]
    session.merge(AppState(key=_personal_key("collections_order"),
                           value={"order": cur["order"], "hidden": cur["hidden"],
                                  "mode_orders": modes}))
    session.commit()
    return modes[target]


def person_fav_scope(person) -> str:
    """人物收藏三空间隔离集：regular=常规 / midnight=午夜 / av=AV；存量无 scope 归常规。"""
    sc = str((person or {}).get("scope") or "").strip().lower()
    if sc == "av":
        return "av"
    if sc == "midnight":
        return "midnight"
    return "regular"


def filter_favorite_persons(items, adult_mode=None) -> list:
    """按三空间严格过滤人物收藏：av 只见 AV，exclude 只见常规，only 只见午夜，all 见常规+午夜（绝不混 AV）；None 返回全量（写入路径用）。"""
    if adult_mode is None:
        return list(items)
    mode = str(adult_mode or "all").strip().lower()
    if mode == "av":
        return [p for p in items if person_fav_scope(p) == "av"]
    if mode == "exclude":
        return [p for p in items if person_fav_scope(p) == "regular"]
    if mode == "only":
        return [p for p in items if person_fav_scope(p) == "midnight"]
    return [p for p in items if person_fav_scope(p) != "av"]


def get_favorite_persons(session, adult_mode=None) -> list:
    """获取收藏人物列表（演员 / 导演，供 Web 端与 Vidora /emby/Persons 共享）。

    adult_mode 三档隔离：常规/午夜各见各的，全库见全部；不传返回全量（写入路径用）。
    """
    row = session.get(AppState, _personal_key("favorite_persons"))
    if row and isinstance(row.value, dict) and isinstance(row.value.get("items"), list):
        return filter_favorite_persons(list(row.value["items"]), adult_mode)
    return []


def save_favorite_persons(session, items: list) -> None:
    session.merge(AppState(key=_personal_key("favorite_persons"), value={"items": list(items)}))
    session.commit()


# v2.3.60 优化默认链：规格>动态>分辨率>高码>码率>服兜底（可用性固定前置不入链）；
# 已保存自定义顺序不覆盖，新维度 hq 由 _normalize_sort_chain 追加到链尾。
DEFAULT_SORT_CHAIN = ["source_type", "hdr", "resolution", "hq", "bitrate", "server"]


def _normalize_sort_chain(raw) -> list:
    valid = set(DEFAULT_SORT_CHAIN)
    out = []
    for x in (raw or []):
        k = str(x).strip()
        if k in valid and k not in out:
            out.append(k)
    for k in DEFAULT_SORT_CHAIN:
        if k not in out:
            out.append(k)
    return out


DEFAULT_WATCH_SCOPES = ["watchlist", "watching", "subs_missing", "missing"]


def get_provider_settings(session) -> dict:
    """获取多 Emby 供源池全局配置（传输模式、排序、30 天持久化缓存、定时活跃盯源）。"""
    row = session.get(AppState, "provider_settings")
    if row and isinstance(row.value, dict):
        v = row.value
        strat = str(v.get("sort_strategy") or "hybrid")
        if strat not in ("server_first", "quality_first", "hybrid", "custom"):
            strat = "hybrid"
        chain = v.get("sort_chain")
        if not isinstance(chain, list) or not chain:
            chain = (
                list(DEFAULT_SORT_CHAIN)
                if strat in ("quality_first", "hybrid")
                else ["server", "source_type", "hdr", "resolution", "hq", "bitrate"]
            )
        raw_scopes = v.get("watch_scopes")
        scopes = [str(x) for x in raw_scopes if str(x) in ("watchlist", "watching", "subs_missing", "recent", "missing")] if isinstance(raw_scopes, list) else list(DEFAULT_WATCH_SCOPES)
        sm = str(v.get("stream_mode") or "smart")
        if sm not in ("proxy", "redirect_302", "smart"):
            sm = "smart"
        # v2.3.74 智能传输默认迁移：旧默认 proxy 一次性切 smart；之后手动选回 proxy 不再被覆盖。
        smart_applied = bool(v.get("smart_stream_default_applied", False))
        if not smart_applied and sm == "proxy":
            sm = "smart"
        stm = str(v.get("smart_tailscale_mode") or "auto")
        if stm not in ("auto", "proxy", "redirect_302"):
            stm = "auto"
        # v2.3.76 Tailscale 智能判定：旧默认 redirect_302 一次性切 auto
        # （按设备局域网在场分在家/外地）；之后手动固定不再被覆盖。
        ts_auto_applied = bool(v.get("smart_tailscale_auto_applied", False))
        if not ts_auto_applied and stm == "redirect_302":
            stm = "auto"
        return {
            "passthrough_302": bool(v.get("passthrough_302", True)),
            "stream_mode": sm,
            "smart_tailscale_mode": stm,
            "smart_tailscale_auto_applied": True,
            "smart_stream_default_applied": True,
            "sort_strategy": strat,
            "sort_chain": _normalize_sort_chain(chain),
            "cache_days": max(1, min(365, int(v.get("cache_days", 30) or 30))),
            "missing_cache_days": max(1, min(60, int(v.get("missing_cache_days", 7) or 7))),
            "watch_enabled": bool(v.get("watch_enabled", True)),
            "watch_interval_hours": max(0, min(720, int(v.get("watch_interval_hours", 168) if v.get("watch_interval_hours") is not None else 168))),
            "watch_scopes": scopes,
            "watch_collection_ids": [str(x) for x in (v.get("watch_collection_ids") or []) if str(x).strip()],
            "auto_mp_subscribe": bool(v.get("auto_mp_subscribe", False)),
            "auto_mp_subscribe_include_midnight": bool(v.get("auto_mp_subscribe_include_midnight", False)),
            "auto_mp_subscribe_max_per_run": max(1, min(20, int(v.get("auto_mp_subscribe_max_per_run", 3) or 3))),
            "last_watch_probe_at": v.get("last_watch_probe_at"),
            "last_watch_summary": v.get("last_watch_summary") if isinstance(v.get("last_watch_summary"), dict) else {},
        }
    return {
        "passthrough_302": True,
        "stream_mode": "smart",
        "smart_tailscale_mode": "auto",
        "smart_tailscale_auto_applied": True,
        "smart_stream_default_applied": True,
        "sort_strategy": "hybrid",
        "sort_chain": list(DEFAULT_SORT_CHAIN),
        "cache_days": 30,
        "missing_cache_days": 7,
        "watch_enabled": True,
        "watch_interval_hours": 168,
        "watch_scopes": list(DEFAULT_WATCH_SCOPES),
        "watch_collection_ids": [],
        "auto_mp_subscribe": False,
        "auto_mp_subscribe_include_midnight": False,
        "auto_mp_subscribe_max_per_run": 3,
        "last_watch_probe_at": None,
        "last_watch_summary": {},
    }


def save_provider_settings(session, cfg: dict) -> dict:
    cur = get_provider_settings(session)
    if "passthrough_302" in cfg and cfg["passthrough_302"] is not None:
        cur["passthrough_302"] = bool(cfg["passthrough_302"])
    if cfg.get("stream_mode") in ("proxy", "redirect_302", "smart"):
        cur["stream_mode"] = str(cfg["stream_mode"])
    if cfg.get("smart_tailscale_mode") in ("auto", "proxy", "redirect_302"):
        cur["smart_tailscale_mode"] = str(cfg["smart_tailscale_mode"])
    cur["smart_tailscale_auto_applied"] = True
    cur["smart_stream_default_applied"] = True
    if isinstance(cfg.get("sort_chain"), list) and cfg["sort_chain"]:
        cur["sort_chain"] = _normalize_sort_chain(cfg["sort_chain"])
        cur["sort_strategy"] = cfg["sort_strategy"] if cfg.get("sort_strategy") in ("server_first", "quality_first", "hybrid") else "custom"
    elif cfg.get("sort_strategy") in ("server_first", "quality_first", "hybrid"):
        cur["sort_strategy"] = str(cfg["sort_strategy"])
        cur["sort_chain"] = (
            list(DEFAULT_SORT_CHAIN)
            if cur["sort_strategy"] in ("quality_first", "hybrid")
            else ["server", "source_type", "hdr", "resolution", "hq", "bitrate"]
        )
    if cfg.get("cache_days") is not None:
        cur["cache_days"] = max(1, min(365, int(cfg["cache_days"])))
    if cfg.get("missing_cache_days") is not None:
        cur["missing_cache_days"] = max(1, min(60, int(cfg["missing_cache_days"])))
    if cfg.get("watch_enabled") is not None:
        cur["watch_enabled"] = bool(cfg["watch_enabled"])
    if cfg.get("watch_interval_hours") is not None:
        cur["watch_interval_hours"] = max(0, min(720, int(cfg["watch_interval_hours"])))
    if isinstance(cfg.get("watch_scopes"), list):
        cur["watch_scopes"] = [str(x) for x in cfg["watch_scopes"] if str(x) in ("watchlist", "watching", "subs_missing", "recent", "missing")]
    if isinstance(cfg.get("watch_collection_ids"), list):
        cur["watch_collection_ids"] = [str(x).strip() for x in cfg["watch_collection_ids"] if str(x).strip()]
    if cfg.get("auto_mp_subscribe") is not None:
        cur["auto_mp_subscribe"] = bool(cfg["auto_mp_subscribe"])
    if cfg.get("auto_mp_subscribe_include_midnight") is not None:
        cur["auto_mp_subscribe_include_midnight"] = bool(cfg["auto_mp_subscribe_include_midnight"])
    if cfg.get("auto_mp_subscribe_max_per_run") is not None:
        cur["auto_mp_subscribe_max_per_run"] = max(1, min(20, int(cfg["auto_mp_subscribe_max_per_run"])))
    if "last_watch_probe_at" in cfg:
        cur["last_watch_probe_at"] = cfg["last_watch_probe_at"]
    if isinstance(cfg.get("last_watch_summary"), dict):
        cur["last_watch_summary"] = cfg["last_watch_summary"]
    from ..services.app_state import merge_state
    merge_state(session, "provider_settings", cur)
    session.commit()
    return cur


# ---- 同步与请求策略（v2.4.56，哥哥定：巡检每周/今日播出每天/点开按需/事件+401重登开关）----
SYNC_POLICY_DEFAULTS = {
    "today_watch_interval_hours": 6,  # 今日播出优先巡检间隔（小时，默认6=一天4次，0=关闭）
    "event_notify_enabled": True,     # Emby library.new/deleted 事件通知增量同步
    "on_demand_query_enabled": True,  # 点开详情/播放单独询问各启用源（缺源缓存不挡）
    "auto_relogin_enabled": True,     # 401 用已存密码自动重新登录（关=直接熔断）
    "last_today_watch_probe_at": None,
    "last_today_watch_summary": {},
}


def get_sync_policy_settings(session) -> dict:
    row = session.get(AppState, "sync_policy_settings")
    v = row.value if row and isinstance(row.value, dict) else {}
    out = dict(SYNC_POLICY_DEFAULTS)
    try:
        out["today_watch_interval_hours"] = max(0, min(72, int(v.get("today_watch_interval_hours", 6))))
    except (TypeError, ValueError):
        out["today_watch_interval_hours"] = 6
    for k in ("event_notify_enabled", "on_demand_query_enabled", "auto_relogin_enabled"):
        out[k] = bool(v.get(k, True))
    out["last_today_watch_probe_at"] = v.get("last_today_watch_probe_at")
    out["last_today_watch_summary"] = v.get("last_today_watch_summary") if isinstance(v.get("last_today_watch_summary"), dict) else {}
    return out


def save_sync_policy_settings(session, cfg: dict) -> dict:
    cur = get_sync_policy_settings(session)
    if cfg.get("today_watch_interval_hours") is not None:
        cur["today_watch_interval_hours"] = max(0, min(72, int(cfg["today_watch_interval_hours"])))
    for k in ("event_notify_enabled", "on_demand_query_enabled", "auto_relogin_enabled"):
        if cfg.get(k) is not None:
            cur[k] = bool(cfg[k])
    if "last_today_watch_probe_at" in cfg:
        cur["last_today_watch_probe_at"] = cfg["last_today_watch_probe_at"]
    if isinstance(cfg.get("last_today_watch_summary"), dict):
        cur["last_today_watch_summary"] = cfg["last_today_watch_summary"]
    from ..services.app_state import merge_state
    merge_state(session, "sync_policy_settings", cur)
    session.commit()
    return cur


def sync_policy_enabled(key: str) -> bool:
    """开关门控（事件通知/按需查询/401自动重登共用）；读不到时默认开，不因设置故障停功能。"""
    try:
        with Session() as s:
            return bool(get_sync_policy_settings(s).get(key, True))
    except Exception:
        return True


def _ensure_columns() -> None:
    """幂等补齐增量列（兼容已有 PG18 数据卷，零丢数）。"""
    stmts = (
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS playback_position_ticks BIGINT DEFAULT 0",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS last_played_at TIMESTAMPTZ NULL",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS personal_rating INTEGER NULL",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS personal_rating_updated_at TIMESTAMPTZ NULL",
        "ALTER TABLE user_work_state ADD COLUMN IF NOT EXISTS personal_rating_updated_at TIMESTAMPTZ NULL",
        # v2.5.26 存量评分无时间戳：以升级时刻为基准，旧 Trakt 分不覆盖存量本地分
        "UPDATE works SET personal_rating_updated_at = NOW() WHERE personal_rating IS NOT NULL AND personal_rating_updated_at IS NULL",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS rewatch_worthy BOOLEAN DEFAULT FALSE",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS rewatch_count INTEGER DEFAULT 0",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS personal_tags JSONB DEFAULT '[]'::jsonb",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS personal_note TEXT DEFAULT ''",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS is_pinned BOOLEAN DEFAULT FALSE",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS pinned_at TIMESTAMPTZ NULL",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS sub_category VARCHAR(64) DEFAULT ''",
        "ALTER TABLE episodes ADD COLUMN IF NOT EXISTS playback_position_ticks BIGINT DEFAULT 0",
        "ALTER TABLE episodes ADD COLUMN IF NOT EXISTS last_played_at TIMESTAMPTZ NULL",
        "CREATE INDEX IF NOT EXISTS ix_works_is_played ON works (is_played)",
        "CREATE INDEX IF NOT EXISTS ix_works_last_played_at ON works (last_played_at)",
        "CREATE INDEX IF NOT EXISTS ix_works_personal_rating ON works (personal_rating)",
        "CREATE INDEX IF NOT EXISTS ix_works_rewatch_worthy ON works (rewatch_worthy)",
        "CREATE INDEX IF NOT EXISTS ix_works_is_pinned ON works (is_pinned)",
        "CREATE INDEX IF NOT EXISTS ix_works_merged_into ON works (merged_into_work_id)",
        "CREATE INDEX IF NOT EXISTS ix_episodes_played_at ON episodes (is_played, last_played_at)",
        "CREATE INDEX IF NOT EXISTS ix_sync_runs_started_at ON sync_runs (started_at DESC)",
        "ALTER TABLE collections ADD COLUMN IF NOT EXISTS owner_user_id UUID NULL",
        "ALTER TABLE watch_events ADD COLUMN IF NOT EXISTS user_id UUID NULL",
        # v2.5.22 P1：墓碑快照字段（ARCH-06）
        "ALTER TABLE tombstones ADD COLUMN IF NOT EXISTS media_type VARCHAR(16) DEFAULT ''",
        "ALTER TABLE tombstones ADD COLUMN IF NOT EXISTS title_snapshot VARCHAR(512) DEFAULT ''",
        "ALTER TABLE tombstones ADD COLUMN IF NOT EXISTS year_snapshot INTEGER NULL",
        # v2.5.77 两轴分类 + 时间出处 + 墓碑指纹
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS classification_state VARCHAR(16) DEFAULT 'normal'",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS review_status VARCHAR(16) DEFAULT 'confirmed'",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS classification_evidence JSONB DEFAULT '{}'::jsonb",
        "ALTER TABLE works ADD COLUMN IF NOT EXISTS last_played_source VARCHAR(32) DEFAULT ''",
        "ALTER TABLE episodes ADD COLUMN IF NOT EXISTS last_played_source VARCHAR(32) DEFAULT ''",
        "ALTER TABLE tombstones ADD COLUMN IF NOT EXISTS tmdb_snapshot VARCHAR(64) DEFAULT ''",
        "ALTER TABLE tombstones ADD COLUMN IF NOT EXISTS imdb_snapshot VARCHAR(64) DEFAULT ''",
        "ALTER TABLE tombstones ADD COLUMN IF NOT EXISTS identity_fingerprint VARCHAR(256) DEFAULT ''",
        "CREATE INDEX IF NOT EXISTS ix_works_classification_state ON works (classification_state)",
        "CREATE INDEX IF NOT EXISTS ix_works_review_status ON works (review_status)",
        "CREATE INDEX IF NOT EXISTS ix_tombstones_fingerprint ON tombstones (identity_fingerprint)",
    )
    if engine.dialect.name == "sqlite":
        return
    with engine.begin() as conn:
        for sql in stmts:
            conn.execute(text(sql))
        # v3.5.11：旧版数据卷直升时，create_all 只建新表、不给旧表补新列；
        # 按 ORM 元数据通用补齐所有缺失列（幂等），避免 sources.role 等列缺失启动即崩。
        from sqlalchemy import inspect as _inspect
        _insp = _inspect(conn)
        _existing_tables = set(_insp.get_table_names())
        for _table in Base.metadata.sorted_tables:
            if _table.name not in _existing_tables:
                continue
            _have = {c["name"] for c in _insp.get_columns(_table.name)}
            for _col in _table.columns:
                if _col.name in _have:
                    continue
                _type_sql = _col.type.compile(dialect=conn.dialect)
                _default_sql = ""
                _d = _col.default.arg if _col.default is not None else None
                if isinstance(_d, bool):
                    _default_sql = " DEFAULT " + ("TRUE" if _d else "FALSE")
                elif isinstance(_d, (int, float)):
                    _default_sql = f" DEFAULT {_d}"
                elif isinstance(_d, str):
                    _default_sql = " DEFAULT '" + _d.replace("'", "''") + "'"
                elif isinstance(_d, dict):
                    _default_sql = " DEFAULT '{}'::jsonb"
                elif isinstance(_d, list):
                    _default_sql = " DEFAULT '[]'::jsonb"
                conn.execute(text(
                    f'ALTER TABLE "{_table.name}" ADD COLUMN IF NOT EXISTS "{_col.name}" {_type_sql}{_default_sql}'))
                logger.info("[migrate] added column %s.%s", _table.name, _col.name)


def _ensure_identity_unique_index() -> None:
    """ARCH-04/SYNC-04：works(tmdb_id,media_type) 部分唯一索引。
    有重复时不建、不删数据，只留日志，重复明细走 /identity/duplicates 报告。"""
    if engine.dialect.name == "sqlite":
        return
    try:
        with engine.begin() as conn:
            dup = conn.execute(text(
                "SELECT count(*) FROM (SELECT 1 FROM works WHERE tmdb_id <> '' "
                "AND merged_into_work_id IS NULL GROUP BY tmdb_id, media_type "
                "HAVING count(*) > 1) t")).scalar()
            if dup:
                logger.warning("[identity] %s 组 TMDB 重复，跳过唯一索引（只报告不删）", dup)
                return
            conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_works_tmdb_type "
                "ON works (tmdb_id, media_type) "
                "WHERE tmdb_id <> '' AND merged_into_work_id IS NULL"))
    except Exception as exc:  # 建索引失败不阻断启动
        logger.warning("[identity] 唯一索引建立失败（不阻断）：%s", type(exc).__name__)


def _backfill_v2577() -> None:
    """v2.5.77 存量回填（幂等，AppState 标记只跑一次）：
    两轴分类按现 primary_category 落位不翻转存量；批量未核实锁定降级
    lock_trust=bulk_unverified（强信号可纠正，单部手动 override 绝对优先）；
    墓碑补身份指纹。"""
    from ..models.schema import Tombstone as _Tomb
    from ..services.classifier import assess_midnight, identity_fingerprint
    with Session() as s:
        if s.get(AppState, "v2577_backfill_done"):
            return
        stats = {"works": 0, "midnight": 0, "pending": 0, "bulk_lock": 0,
                 "corrected": 0, "tombstones": 0}
        for w in s.scalars(select(Work)).all():
            stats["works"] += 1
            meta = dict(w.meta_json or {})
            manual_single = bool(meta.get("manual_category_override"))
            bulk_lock = bool(w.category_locked and w.category_source == "manual"
                             and not manual_single)
            if bulk_lock:
                meta["lock_trust"] = "bulk_unverified"
                stats["bulk_lock"] += 1
            elif manual_single:
                meta["lock_trust"] = "single_manual"
            state = "midnight" if w.primary_category == "午夜剧场" else "normal"
            review = "confirmed"
            evidence = {"backfill": "v2577", "primary_category": w.primary_category,
                        "lock_trust": meta.get("lock_trust", "")}
            if bulk_lock and state == "normal":
                a = assess_midnight(
                    genres=w.genres or [], tags=list(meta.get("tags") or []),
                    official_rating=str(meta.get("official_rating") or ""),
                    curated_midnight=bool(meta.get("nude_curated") or meta.get("midnight_intake")),
                    source_midnight=bool(meta.get("source_midnight")))
                if a["classification_state"] == "midnight":
                    # 批量锁定不保护错误：强/中信号纠正进午夜
                    state, review = "midnight", a["review_status"]
                    w.primary_category = "午夜剧场"
                    w.category_source = "auto"
                    evidence = a
                    stats["corrected"] += 1
                elif a["review_status"] == "pending":
                    review = "pending"
                    evidence = a
            w.classification_state = state
            w.review_status = review
            w.classification_evidence = evidence
            w.meta_json = meta
            if state == "midnight":
                stats["midnight"] += 1
            if review == "pending":
                stats["pending"] += 1
        for tb in s.scalars(select(_Tomb)).all():
            w = s.get(Work, tb.work_id) if tb.work_id else None
            if w is not None:
                tb.tmdb_snapshot = tb.tmdb_snapshot or (w.tmdb_id or "")
                tb.imdb_snapshot = tb.imdb_snapshot or (w.imdb_id or "")
                tb.media_type = tb.media_type or w.media_type
                tb.title_snapshot = tb.title_snapshot or w.canonical_title
                tb.year_snapshot = tb.year_snapshot or w.year
            tb.identity_fingerprint = tb.identity_fingerprint or identity_fingerprint(
                tb.media_type, tb.title_snapshot, tb.year_snapshot,
                tb.tmdb_snapshot, tb.imdb_snapshot)
            stats["tombstones"] += 1
        s.merge(AppState(key="v2577_backfill_done", value=stats))
        s.commit()
        logger.info("[v2577] backfill %s", stats)


def _backfill_v2581() -> None:
    """v2.5.81 检查红黄存量修复（幂等 SQL）：
    1 两轴一致 primary=午夜剧场 => classification_state=midnight；
    2 last_played_source 空串 => unknown（822 部出处未落口径统一）；
    3 year<1900 异常年份置空（year=1 两部）；
    4 僵尸 sync_runs running 超 45 分钟标 failed。"""
    from sqlalchemy import text as _text
    with Session() as s:
        if s.get(AppState, "v2581_backfill_done"):
            return
        stats = {}
        stats["axis"] = s.execute(_text(
            "UPDATE works SET classification_state='midnight' "
            "WHERE primary_category='午夜剧场' AND classification_state<>'midnight'")).rowcount
        stats["source_unknown"] = s.execute(_text(
            "UPDATE works SET last_played_source='unknown' "
            "WHERE last_played_at IS NOT NULL AND coalesce(last_played_source,'')=''")).rowcount
        stats["year_null"] = s.execute(_text(
            "UPDATE works SET year=NULL WHERE year IS NOT NULL AND year<1900")).rowcount
        stats["zombie_runs"] = s.execute(_text(
            "UPDATE sync_runs SET status='failed', finished_at=now(), "
            "error=CASE WHEN coalesce(error,'')='' THEN '同步被进程重启打断（僵尸任务回收）' ELSE error END "
            "WHERE status='running' AND started_at < now() - interval '45 minutes'")).rowcount
        s.merge(AppState(key="v2581_backfill_done", value=stats))
        s.commit()
        logger.info("[v2581] backfill %s", stats)


def _backfill_v3529() -> None:
    """v3.5.29 存量修复（幂等，AppState 标记只跑一次）：带 av_work_meta
    却 classification_state!=av 的作品翻回 AV 两轴并清 TMDB 误配体裁。
    根因：AV 入账已有作品分支此前不翻状态、全量重分类又把 AV 翻回
    常规，41 部 AV 资源混进常规服（如初中出し解禁在纪录片）。
    单部手动改空间（manual_category_override）绝对优先，不动。"""
    from ..models.schema import AvWorkMeta as _AvMeta
    with Session() as s:
        if s.get(AppState, "v3529_av_axis_done"):
            return
        rows = s.scalars(
            select(Work).join(_AvMeta, _AvMeta.work_id == Work.work_id)
            .where(Work.classification_state != "av",
                   Work.merged_into_work_id.is_(None))).all()
        fixed = 0
        for w in rows:
            if bool((w.meta_json or {}).get("manual_category_override")):
                continue
            w.classification_state = "av"
            w.primary_category = "AV"
            w.genres = []
            fixed += 1
        s.merge(AppState(key="v3529_av_axis_done", value={"fixed": fixed}))
        s.commit()
        logger.info("[v3529] av axis backfill fixed=%s", fixed)


def _backfill_v3530() -> None:
    """v3.5.30 存量修复（幂等，AppState 标记只跑一次）：
    AV未分类（待复核）是分类器 needs_review 桶，review 应为 pending
    （不进 AV 主库/计数/首页大海报，只在待审核入口）。此前 38 部带
    TMDB 的作品先被影视分类确认、v3.5.29 又翻回 AV 两轴，review
    仍 confirmed，于是误入 AV 基本盘的常规片（如《你好世界》）
    混进 AV 首页大海报。翻回 pending 与既有 489 部同口径；
    单部手动改空间/手动锁定绝对优先，不动。"""
    from ..models.schema import AvWorkMeta as _AvMeta
    with Session() as s:
        if s.get(AppState, "v3530_av_pending_done"):
            return
        rows = s.scalars(
            select(Work).join(_AvMeta, _AvMeta.work_id == Work.work_id)
            .where(_AvMeta.primary_av_category == "AV未分类（待复核）",
                   Work.review_status != "pending",
                   Work.merged_into_work_id.is_(None))).all()
        fixed = 0
        for w in rows:
            if bool((w.meta_json or {}).get("manual_category_override")):
                continue
            if getattr(w, "category_locked", False) and \
                    getattr(w, "category_source", "") == "manual":
                continue
            w.review_status = "pending"
            fixed += 1
        s.merge(AppState(key="v3530_av_pending_done", value={"fixed": fixed}))
        s.commit()
        logger.info("[v3530] av pending backfill fixed=%s", fixed)


def _backfill_v3535() -> None:
    """v3.5.35 存量修复（幂等，AppState 标记只跑一次）：
    午夜人物作品点收藏想看入账的作品此前只靠 TMDB adult 标记判
    分类，港产三级片 adult=false 无信号判 normal/confirmed，混进
    常规收藏（如翁虹《外賣情人》《靈界誘惑》1992）。按入账标签
    人物名对照 favorite_persons 的 midnight scope，翻回午夜两轴；
    单部手动改空间（manual_category_override）绝对优先，不动。"""
    with Session() as s:
        if s.get(AppState, "v3535_person_want_midnight_done"):
            return
        fav_state = s.get(AppState, "favorite_persons")
        items = []
        if fav_state is not None:
            val = fav_state.value or {}
            items = val.get("items") if isinstance(val, dict) else []
        midnight_names = {
            str(p.get("name") or "").strip()
            for p in (items or [])
            if isinstance(p, dict) and str(p.get("scope") or "") == "midnight"
        }
        fixed = []
        if midnight_names:
            prefixes = ("人物作品收藏想看:", "播放器人物全集收藏想看:")
            for w in s.scalars(select(Work).where(
                    Work.classification_state == "normal",
                    Work.merged_into_work_id.is_(None))).all():
                tags = [str(t or "") for t in (w.intake_tags or [])]
                hit = any(t.startswith(prefixes)
                          and t.split(":", 1)[-1].strip() in midnight_names
                          for t in tags)
                if not hit:
                    continue
                if bool((w.meta_json or {}).get("manual_category_override")):
                    continue
                meta = dict(w.meta_json or {})
                meta["midnight_intake"] = True
                w.meta_json = meta
                w.classification_state = "midnight"
                w.review_status = "confirmed"
                w.primary_category = "午夜剧场"
                w.category_source = "auto"
                w.classification_evidence = {
                    "backfill": "v3535",
                    "reason": "midnight_person_want_intake",
                    "classification_state": "midnight",
                    "review_status": "confirmed",
                }
                fixed.append(w.canonical_title)
        s.merge(AppState(key="v3535_person_want_midnight_done",
                         value={"fixed": fixed}))
        s.commit()
        logger.info("[v3535] person want midnight backfill fixed=%s", fixed)


def init_db() -> None:
    config.POSTER_DIR.mkdir(parents=True, exist_ok=True)
    config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(engine)
    _ensure_columns()
    _ensure_identity_unique_index()
    try:
        _backfill_v2577()
    except Exception:
        logger.exception('[v2577] backfill failed (non-blocking)')
    try:
        _backfill_v2581()
    except Exception:
        logger.exception('[v2581] backfill failed (non-blocking)')
    try:
        _backfill_v3529()
    except Exception:
        logger.exception('[v3529] backfill failed (non-blocking)')
    try:
        _backfill_v3530()
    except Exception:
        logger.exception('[v3530] backfill failed (non-blocking)')
    try:
        _backfill_v3535()
    except Exception:
        logger.exception('[v3535] backfill failed (non-blocking)')
    with Session() as s:
        s.merge(AppState(key="schema_version", value={"version": config.SCHEMA_VERSION}))
        if not s.get(AppState, "emby_server_id"):
            s.add(AppState(key="emby_server_id", value={"id": uuid.uuid4().hex}))
        if not s.get(AppState, "virtual_media_source"):
            s.add(AppState(key="virtual_media_source", value={"enabled": config.VIRTUAL_MEDIA_SOURCE}))
        if not s.get(AppState, "backup_settings"):
            s.add(AppState(key="backup_settings", value={"enabled": True, "interval_hours": 24, "max_keep": 3, "last_backup_at": None, "last_backup_file": ""}))
        # 初始源叠加基本盘：首次启动登记当前库为初始源 + 默认基本盘源（纯登记不改显示）
        try:
            from ..services.base_sources import ensure_base_sources

            ensure_base_sources(s)
        except Exception:
            s.rollback()
        # 多用户（v2.4.15/2.4.17）：登记唯一超级管理员 TheOne，存量数据归超级管理员不迁移
        try:
            from ..services.users import ensure_admin

            ensure_admin(s)
        except Exception:
            s.rollback()
        src = s.scalar(select(Source).where(Source.name == config.SOURCE_NAME))
        if not src:
            s.add(
                Source(
                    kind="emby",
                    name=config.SOURCE_NAME,
                    base_url=config.EMBY_NEW_HOST,
                    secret_ref="env:EMBY_NEW_APIKEY",
                    enabled=True,
                )
            )
        s.commit()
