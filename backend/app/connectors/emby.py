"""Emby 只读连接器：稳定排序分页、总数校验、礼貌模式播放检测、收藏夹只读拉取。绝不写 Emby。"""
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..core import config


class EmbyAuthError(RuntimeError):
    """登录被拒/登录接口异常，带 HTTP 状态码供上层区分账号问题与线路问题。"""

    def __init__(self, message: str, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class EmbyConnector:
    def __init__(self, host: Optional[str] = None, apikey: Optional[str] = None, timeout: float = 60.0,
                 route_mode: str = "direct", route_key: str = ""):
        self.host = (host or config.EMBY_NEW_HOST).rstrip("/")
        self.base = self.host + "/emby"
        self.apikey = apikey if apikey is not None else config.EMBY_NEW_APIKEY
        self.timeout = timeout
        # 每线代理规则（v2.4.69）：默认直连，私网强制直连，不吃 env 全局代理
        self.route_mode = route_mode or "direct"
        self.route_key = route_key or ""

    def close(self) -> None:
        pass

    def _request(self, path: str, params: Any = None, timeout: Optional[float] = None):
        from ..core import http_routing as _route

        resp, _used = _route.routed_request(
            "GET", self.base + path, route_mode=self.route_mode,
            route_key=self.route_key, timeout=timeout or self.timeout,
            headers={"X-Emby-Token": self.apikey, "Accept": "application/json"},
            params=params, follow_redirects=True)
        return resp

    @staticmethod
    def authenticate_by_name(host: str, username: str, password: str = "", timeout: float = 20.0,
                             route_mode: str = "direct", route_key: str = "") -> Tuple[str, str, str]:
        """使用普通 Emby 账号密码登录外部 Emby 服，返回 (access_token, user_id, server_name)。无需管理员 API Key。
        按该线 route_mode 走直连/代理（v2.4.69，默认直连）；transport 失败按规则切路。"""
        from ..core import http_routing as _route

        base = host.rstrip("/") + "/emby"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-Emby-Authorization": 'MediaBrowser Client="VirtualLibrary", Device="NAS", DeviceId="vl-sync-client", Version="1.3.0"',
        }
        r, _used = _route.routed_request(
            "POST", f"{base}/Users/AuthenticateByName",
            route_mode=route_mode, route_key=route_key,
            timeout=timeout, headers=headers,
            json={"Username": username, "Pw": password})
        if r.status_code >= 400:
            raise EmbyAuthError(f"HTTP {r.status_code}", status_code=int(r.status_code))
        data = r.json()
        tok = str(data.get("AccessToken") or "")
        uid = str((data.get("User") or {}).get("Id") or "")
        if not tok or not uid:
            raise RuntimeError("Emby 登录未返回 AccessToken 或 UserId")
        sname = ""
        try:
            info_resp, _used = _route.routed_request(
                "GET", f"{base}/System/Info/Public",
                route_mode=route_mode, route_key=route_key,
                timeout=timeout, headers=headers)
            sname = str(info_resp.json().get("ServerName") or "")
        except Exception:
            pass
        return tok, uid, sname

    def fetch_user_favorites(self, user_id: str, fields: str = "") -> List[Dict[str, Any]]:
        """仅拉取指定用户的收藏列表（Movie & Series），1 秒完成、绝不扫描外服全库。"""
        params: Dict[str, Any] = {
            "Recursive": "true",
            "Filters": "IsFavorite",
            "IncludeItemTypes": "Movie,Series",
            "EnableUserData": "true",
            "Limit": 500,
        }
        if fields:
            params["Fields"] = fields
        data = self.get(f"/Users/{user_id}/Items", **params)
        return list(data.get("Items") or [])

    def get(self, path: str, **params: Any) -> Any:
        r = self._request(path, params=params)
        r.raise_for_status()
        return r.json()

    def system_info(self) -> Dict[str, Any]:
        return self.get("/System/Info/Public")

    def libraries(self) -> List[Dict[str, Any]]:
        data = self.get("/Library/VirtualFolders")
        return data if isinstance(data, list) else []

    def count(self, library_id: str, item_type: str) -> int:
        data = self.get("/Items", ParentId=library_id, Recursive="true", IncludeItemTypes=item_type, Limit=0)
        return int(data.get("TotalRecordCount") or 0)

    def users(self) -> List[Dict[str, Any]]:
        try:
            data = self.get("/Users")
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def primary_user_id(self) -> str:
        """自动选取管理员/首个 Emby 用户 ID，用于拉取历史收藏与已观看状态。"""
        us = self.users()
        for u in us:
            if isinstance(u, dict) and (u.get("Policy") or {}).get("IsAdministrator") and u.get("Id"):
                return str(u["Id"])
        for u in us:
            if isinstance(u, dict) and u.get("Id"):
                return str(u["Id"])
        return ""

    def page(
        self, library_id: str, item_type: str, start: int, limit: int, fields: str = "", user_id: str = ""
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "ParentId": library_id,
            "Recursive": "true",
            "IncludeItemTypes": item_type,
            "StartIndex": start,
            "Limit": limit,
            "SortBy": "SortName,ProductionYear",
            "SortOrder": "Ascending",
            "EnableUserData": "true",
        }
        if fields:
            params["Fields"] = fields
        path = f"/Users/{user_id}/Items" if user_id else "/Items"
        return self.get(path, **params)

    def iter_library_items(
        self, library_id: str, item_type: str, fields: str, page_size: int = 200, user_id: str = ""
    ) -> Tuple[List[Dict[str, Any]], int, bool]:
        """稳定排序分页拉取某库全部指定类型条目，并返回 (items, expected_total, complete)。"""
        out: List[Dict[str, Any]] = []
        start = 0
        expected = -1
        while True:
            data = self.page(library_id, item_type, start, page_size, fields=fields, user_id=user_id)
            total = int(data.get("TotalRecordCount") or 0)
            if expected < 0:
                expected = total
            batch = data.get("Items") or []
            if not batch:
                break
            out.extend(batch)
            start += len(batch)
            if start >= total:
                break
        complete = expected >= 0 and len(out) >= expected
        return out, max(expected, 0), complete

    def active_playback_count(self) -> int:
        """礼貌模式检查：当前是否有人正在播放。"""
        try:
            sessions = self.get("/Sessions")
            if not isinstance(sessions, list):
                return 0
            return sum(1 for s in sessions if isinstance(s, dict) and s.get("NowPlayingItem"))
        except Exception:
            return 0

    def fetch_image(
        self,
        item_id: str,
        image_type: str = "Primary",
        max_width: int = 900,
        quality: int = 92,
    ) -> Optional[Tuple[bytes, str]]:
        r = self._request(
            f"/Items/{item_id}/Images/{image_type}",
            params={"maxWidth": max_width, "quality": quality},
            timeout=30.0,
        )
        if r.status_code != 200 or not r.content:
            return None
        return r.content, r.headers.get("content-type", "image/jpeg")
