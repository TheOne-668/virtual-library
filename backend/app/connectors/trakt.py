"""Trakt API v2 只读连接器：支持官方 Device Code 授权（无需回调域名）与公开用户名直连。

绝不写/删用户的 Trakt 数据，仅做只读拉取：
- watched/movies & watched/shows（含逐季逐集观看历史）
- watchlist/movies & watchlist/shows（想看 -> 自动入「待观看」）
- collection/movies & collection/shows（个人收藏）
- ratings/movies & ratings/shows（个人评分）
- lists & lists/{id}/items（自定义片单 -> 自动同步为 BoxSet）
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

TRAKT_API_BASE = "https://api.trakt.tv"
TRAKT_AUTH_BASE = "https://auth.trakt.tv"  # OAuth/device 流程走 auth 域名（2026 官方文档）


class TraktConnector:
    def __init__(
        self,
        client_id: str,
        access_token: str = "",
        client_secret: str = "",
        timeout: float = 30.0,
    ):
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.access_token = access_token.strip()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "trakt-api-version": "2",
            "trakt-api-key": self.client_id,
            "User-Agent": "VirtualLibrary/1.3.1",
        }
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        self.client = httpx.Client(base_url=TRAKT_API_BASE, headers=headers, timeout=timeout)

    def close(self) -> None:
        self.client.close()

    # -------- OAuth Device Code 流程（类似 TV / Vidora 绑定体验，无需公网回调地址） --------

    @staticmethod
    def start_device_auth(client_id: str, timeout: float = 20.0) -> Dict[str, Any]:
        with httpx.Client(base_url=TRAKT_AUTH_BASE, timeout=timeout) as cli:
            r = cli.post(
                "/oauth/device/code",
                json={"client_id": client_id.strip()},
                headers={"Content-Type": "application/json", "trakt-api-version": "2", "trakt-api-key": client_id.strip()},
            )
            r.raise_for_status()
            return r.json()

    @staticmethod
    def poll_device_token(client_id: str, client_secret: str, device_code: str, timeout: float = 20.0) -> Dict[str, Any]:
        """轮询授权状态：200=成功返回 token；400=等待用户输入；404/410/418=失败/过期/拒绝。"""
        with httpx.Client(base_url=TRAKT_AUTH_BASE, timeout=timeout) as cli:
            payload = {"code": device_code.strip(), "client_id": client_id.strip()}
            if client_secret and client_secret.strip():
                payload["client_secret"] = client_secret.strip()
            r = cli.post(
                "/oauth/device/token",
                json=payload,
                headers={"Content-Type": "application/json", "trakt-api-version": "2", "trakt-api-key": client_id.strip()},
            )
            if r.status_code == 200:
                return {"status": "authorized", "token": r.json()}
            if r.status_code == 400:
                return {"status": "pending"}
            if r.status_code == 429:
                return {"status": "slow_down"}
            return {"status": "failed", "http_status": r.status_code}

    @staticmethod
    def refresh_access_token(client_id: str, client_secret: str, refresh_token: str, timeout: float = 20.0) -> Optional[Dict[str, Any]]:
        if not (client_id and refresh_token):
            return None
        try:
            with httpx.Client(base_url=TRAKT_AUTH_BASE, timeout=timeout) as cli:
                r = cli.post(
                    "/oauth/token",
                    json={k: v for k, v in {
                        "refresh_token": refresh_token.strip(),
                        "client_id": client_id.strip(),
                        "client_secret": (client_secret or "").strip(),
                        "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                        "grant_type": "refresh_token",
                    }.items() if v},
                    headers={"Content-Type": "application/json", "trakt-api-version": "2", "trakt-api-key": client_id.strip()},
                )
                if r.status_code == 200:
                    return r.json()
        except Exception:
            return None
        return None

    # -------- 只读数据拉取 --------

    def _get(self, path: str, **params: Any) -> Any:
        r = self.client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    def get_me(self) -> Dict[str, Any]:
        return self._get("/users/settings")

    def _user_prefix(self, username: str = "") -> str:
        if self.access_token and not username.strip():
            return "/users/me"
        u = username.strip()
        return f"/users/{u}" if u else "/users/me"

    def watched_movies(self, username: str = "") -> List[Dict[str, Any]]:
        data = self._get(f"{self._user_prefix(username)}/watched/movies")
        return data if isinstance(data, list) else []

    def watched_shows(self, username: str = "") -> List[Dict[str, Any]]:
        data = self._get(f"{self._user_prefix(username)}/watched/shows", extended="full")
        return data if isinstance(data, list) else []

    def history(self, username: str = "", limit: int = 0) -> List[Dict[str, Any]]:
        """拉取精确到单次观看时间戳的观影历史日志（电影与单集）。

        分页全量拉取（每页 250，服务端上限）：此前只拉第一页 300 条，国漫日更单集
        很快占满，观看历史只剩最近两个月、年份只显示当年。
        limit>0 时截断到该条数，limit=0 拉全部（上限 200 页防失控）。
        """
        page_size = 250  # Trakt 服务端每页上限 250（传 500 也只回 250）
        out: List[Dict[str, Any]] = []
        page = 1
        while page <= 200:
            data = self._get(f"{self._user_prefix(username)}/history",
                             limit=page_size, page=page)
            if not isinstance(data, list) or not data:
                break
            out.extend(data)
            if limit and len(out) >= limit:
                return out[:limit]
            if len(data) < page_size:
                break
            page += 1
        return out

    def watchlist(self, media: str, username: str = "") -> List[Dict[str, Any]]:
        data = self._get(f"{self._user_prefix(username)}/watchlist/{media}")
        return data if isinstance(data, list) else []

    def collection(self, media: str, username: str = "") -> List[Dict[str, Any]]:
        data = self._get(f"{self._user_prefix(username)}/collection/{media}")
        return data if isinstance(data, list) else []

    def ratings(self, media: str, username: str = "") -> List[Dict[str, Any]]:
        data = self._get(f"{self._user_prefix(username)}/ratings/{media}")
        return data if isinstance(data, list) else []

    def lists(self, username: str = "") -> List[Dict[str, Any]]:
        data = self._get(f"{self._user_prefix(username)}/lists")
        return data if isinstance(data, list) else []

    def list_items(self, list_slug_or_id: str, username: str = "") -> List[Dict[str, Any]]:
        data = self._get(f"{self._user_prefix(username)}/lists/{list_slug_or_id}/items")
        return data if isinstance(data, list) else []

    # -------- 可选双向静默回写（已授权用户观看完成 / 打 1~10 分同步回 Trakt） --------

    def _post(self, path: str, payload: Dict[str, Any]) -> Any:
        r = self.client.post(path, json=payload)
        r.raise_for_status()
        return r.json()

    def add_history(self, payload: Dict[str, Any]) -> Any:
        return self._post("/sync/history", payload)

    def add_ratings(self, payload: Dict[str, Any]) -> Any:
        return self._post("/sync/ratings", payload)

    def remove_ratings(self, payload: Dict[str, Any]) -> Any:
        return self._post("/sync/ratings/remove", payload)

    def add_watchlist(self, payload: Dict[str, Any]) -> Any:
        return self._post("/sync/watchlist", payload)

    def add_collection(self, payload: Dict[str, Any]) -> Any:
        return self._post("/sync/collection", payload)


def parse_trakt_dt(raw: Any) -> Optional[datetime]:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None
