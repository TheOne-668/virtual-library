"""MoviePilot 订阅中心只读连接器（官方 API，token 仅从环境变量读取）。"""
from typing import Any, Dict, List, Optional

import httpx

from ..core import config


class MoviePilotConnector:
    def __init__(self, base_url: str = "", api_token: str = ""):
        self.base_url = (base_url or config.MP_BASE_URL).rstrip("/")
        self.api_token = api_token or config.MP_API_TOKEN
        self._client = httpx.Client(timeout=20.0)

    def close(self) -> None:
        self._client.close()

    def list_subscriptions(self) -> List[Dict[str, Any]]:
        if not self.api_token:
            raise RuntimeError("MP_API_TOKEN 未配置")
        resp = self._client.get(
            f"{self.base_url}/api/v1/subscribe/",
            headers={"X-API-KEY": self.api_token},
        )
        resp.raise_for_status()
        data = resp.json()
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise RuntimeError("MP 订阅接口返回格式异常")
        return [it for it in items if isinstance(it, dict)]

    def add_subscription(
        self,
        name: str,
        media_type: str = "movie",
        year: str = "",
        tmdb_id: Optional[int] = None,
        douban_id: str = "",
        season: Optional[int] = None,
    ) -> Dict[str, Any]:
        """调用 MoviePilot 官方 POST /api/v1/subscribe/ 添加单条订阅（仅在用户手动触发或主动开启自动开关时调用）。"""
        if not self.api_token:
            raise RuntimeError("MP_API_TOKEN 未配置")
        mtype_cn = "电视剧" if str(media_type or "").lower() in ("tv", "series", "电视剧") else "电影"
        payload: Dict[str, Any] = {
            "name": str(name or "").strip(),
            "type": mtype_cn,
            "year": str(year or "").strip(),
        }
        # MP v3 订阅身份字段为 media_source/media_id；旧 tmdbid/doubanid 会被忽略，
        # 只剩片名识别，冷门/情色片名匹配不到 TMDB 时报「未识别到媒体信息」。
        if tmdb_id and str(tmdb_id).isdigit():
            payload["media_source"] = "themoviedb"
            payload["media_id"] = str(int(tmdb_id))
        elif douban_id and str(douban_id).strip():
            payload["media_source"] = "douban"
            payload["media_id"] = str(douban_id).strip()
        if mtype_cn == "电视剧" and season and int(season) >= 1:
            payload["season"] = int(season)
        resp = self._client.post(
            f"{self.base_url}/api/v1/subscribe/",
            headers={"X-API-KEY": self.api_token, "Content-Type": "application/json"},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        if isinstance(data, dict):
            return {
                "success": bool(data.get("success", True)),
                "message": str(data.get("message") or ""),
                "data": data.get("data"),
            }
        return {"success": True, "message": "", "data": data}

    def delete_subscription(self, subscribe_id) -> Dict[str, Any]:
        """DELETE /api/v1/subscribe/{id} 取消单条订阅。"""
        if not self.api_token:
            raise RuntimeError("MP_API_TOKEN 未配置")
        resp = self._client.delete(
            f"{self.base_url}/api/v1/subscribe/{int(subscribe_id)}",
            headers={"X-API-KEY": self.api_token},
        )
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        if isinstance(data, dict):
            return {"success": bool(data.get("success", True)),
                    "message": str(data.get("message") or ""), "data": data.get("data")}
        return {"success": True, "message": "", "data": data}
