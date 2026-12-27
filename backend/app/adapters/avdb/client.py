"""AVDB (leolitaly/avdb:latest) HTTP API 适配器。

架构铁律：
- 严格通过 HTTP API + OAuth2 Bearer Token 对接飞牛 AVDB（默认端口 8020），绝不直连其 PostgreSQL；
- 仅负责：登录鉴权（401 自动重登一次）、拉取订阅/已完成订阅、查询上游 JavDB 账号健康状态、提交新订阅、触发同步；
- 绝不插手外部下载器或 mdc-ng 整理中间态。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx


class AvdbApiError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(slots=True)
class AvdbClient:
    base_url: str
    username: str
    password: str
    timeout: float = 12.0
    _access_token: str = ""

    def _root(self) -> str:
        return str(self.base_url or "").strip().rstrip("/")

    def login(self) -> str:
        root = self._root()
        if not root or not self.username:
            raise AvdbApiError("AVDB 地址或用户名未配置")
        try:
            with httpx.Client(timeout=self.timeout, trust_env=False) as cli:
                resp = cli.post(
                    f"{root}/api/v1/users/login",
                    data={"username": self.username, "password": self.password},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
        except httpx.HTTPError as exc:
            raise AvdbApiError(f"连接 AVDB 失败：{exc}") from exc

        if resp.status_code >= 400:
            raise AvdbApiError(f"AVDB 登录失败 (HTTP {resp.status_code})", status_code=resp.status_code)
        try:
            payload = resp.json()
        except Exception as exc:
            raise AvdbApiError(f"AVDB 登录响应解析失败：{exc}") from exc

        tok = (
            payload.get("access_token")
            or (payload.get("data") or {}).get("access_token")
            or ""
        )
        if not tok:
            msg = payload.get("message") or payload.get("detail") or "未返回 access_token"
            raise AvdbApiError(f"AVDB 登录失败：{msg}", status_code=resp.status_code)
        self._access_token = str(tok)
        return self._access_token

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry_auth: bool = True,
    ) -> dict[str, Any]:
        if not self._access_token:
            self.login()
        root = self._root()
        url = f"{root}{path}"
        try:
            with httpx.Client(timeout=self.timeout, trust_env=False) as cli:
                resp = cli.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers={"Authorization": f"Bearer {self._access_token}"},
                )
        except httpx.HTTPError as exc:
            raise AvdbApiError(f"请求 AVDB {path} 失败：{exc}") from exc

        if resp.status_code == 401 and retry_auth:
            self._access_token = ""
            self.login()
            return self._request(method, path, params=params, json_body=json_body, retry_auth=False)

        if resp.status_code >= 400:
            err_detail = ""
            try:
                ej = resp.json()
                if isinstance(ej, dict):
                    err_detail = str(ej.get("detail") or ej.get("message") or ej.get("error") or "").strip()
            except Exception:
                pass
            suffix = f"：{err_detail}" if err_detail else ""
            raise AvdbApiError(f"AVDB {path} 返回 HTTP {resp.status_code}{suffix}", status_code=resp.status_code)
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {"data": data}
        except Exception as exc:
            raise AvdbApiError(f"AVDB {path} 响应非 JSON：{exc}") from exc

    def get_javdb_account_status(self) -> dict[str, Any]:
        """读取 AVDB 上游 JavDB 账号登录状态（兼容 AVDB 外层 code/message='操作成功'/data 结构，绝不把「操作成功」错判成告警）。"""
        _BENIGN_MSGS = {"操作成功", "成功", "ok", "success", "done", ""}
        try:
            res = self._request("GET", "/api/v1/javdb/account")
            raw = res.get("data") if isinstance(res.get("data"), dict) else res
            username = str(
                raw.get("username")
                or raw.get("email")
                or raw.get("account")
                or raw.get("nickname")
                or ""
            ).strip()
            explicit_false = any(
                raw.get(k) is False for k in ("logged_in", "is_logged_in", "authenticated", "is_authenticated", "valid")
            )
            status_val = str(raw.get("status") or "").strip().lower()
            logged_in = bool(
                raw.get("logged_in")
                or raw.get("is_logged_in")
                or raw.get("authenticated")
                or raw.get("is_authenticated")
                or raw.get("valid")
                or raw.get("has_cookie")
                or raw.get("cookie_valid")
                or status_val in ("ok", "valid", "logged_in", "active", "connected", "ready")
                or (bool(username) and not explicit_false and status_val not in ("expired", "invalid", "error", "logged_out", "disabled"))
            )
            raw_msg = str(raw.get("error") or raw.get("warning") or raw.get("message") or "").strip()
            if raw_msg.lower() in _BENIGN_MSGS:
                raw_msg = ""
            top_msg = str(res.get("message") or "").strip()
            if top_msg.lower() in _BENIGN_MSGS:
                top_msg = ""
            message = raw_msg or top_msg
            return {
                "reachable": True,
                "javdb_logged_in": logged_in,
                "javdb_username": username,
                "warning": "" if logged_in else (message or "上游 JavDB 登录可能已失效或订阅同步已暂停，请前往 AVDB 刷新登录"),
                "raw": raw,
            }
        except AvdbApiError as exc:
            return {
                "reachable": exc.status_code > 0 and exc.status_code < 500,
                "javdb_logged_in": False,
                "javdb_username": "",
                "warning": str(exc),
                "raw": {},
            }

    def list_subscriptions(self, *, max_pages: int = 10, page_size: int = 100) -> dict[str, Any]:
        """分页拉取 AVDB 活跃订阅与已完成订阅（只读）。"""
        active_items: list[dict[str, Any]] = []
        active_total = 0
        for page in range(1, max_pages + 1):
            res = self._request(
                "GET",
                "/api/v1/javdb/subscriptions",
                params={"page": page, "page_size": page_size, "sort_by": "create_time", "sort_order": "desc"},
            )
            data = res.get("data") if isinstance(res.get("data"), dict) else res
            items = data.get("items") or []
            active_total = int(data.get("total") or len(items))
            for it in items:
                if isinstance(it, dict):
                    active_items.append(it)
            if not data.get("has_next") or not items:
                break

        completed_items: list[dict[str, Any]] = []
        completed_total = 0
        try:
            res_c = self._request(
                "GET",
                "/api/v1/javdb/subscriptions/completed",
                params={"page": 1, "page_size": min(page_size, 100)},
            )
            data_c = res_c.get("data") if isinstance(res_c.get("data"), dict) else res_c
            completed_items = [x for x in (data_c.get("items") or []) if isinstance(x, dict)]
            completed_total = int(data_c.get("total") or len(completed_items))
        except AvdbApiError:
            pass

        return {
            "active_total": active_total,
            "completed_total": completed_total,
            "active_items": active_items,
            "completed_items": completed_items,
        }

    def create_subscription(
        self,
        *,
        number: str,
        movie_id: str = "",
        title: str = "",
        cover_url: str = "",
        release_date: str = "",
        require_cnsub: bool = True,
        uncensored_mode: str | None = "allow",
        mode: str = "priority",
        quality: str = "hd",
    ) -> dict[str, Any]:
        """向 AVDB 提交单条番号订阅（缺少真实 JavDB movie_id 时自动反查补全，绝不拿番号冒充）。"""
        code = str(number or "").strip().upper()
        if not code:
            raise AvdbApiError("番号不能为空")
        eff_mid = str(movie_id or "").strip()
        eff_title = str(title or "").strip()
        eff_cover = str(cover_url or "").strip()
        eff_date = str(release_date or "").strip()[:10]
        if not eff_mid or eff_mid.upper() == code:
            try:
                hits = self.search_javdb(code, limit=6)
                best = None
                for h in hits:
                    h_num = str(h.get("number") or h.get("code") or h.get("uid") or "").strip().upper()
                    if h_num == code:
                        best = h
                        break
                if best is None and hits:
                    best = hits[0]
                if isinstance(best, dict):
                    found_id = str(best.get("id") or best.get("movie_id") or best.get("javdb_id") or "").strip()
                    if found_id:
                        eff_mid = found_id
                    if not eff_title:
                        eff_title = str(best.get("title") or "").strip()
                    if not eff_cover:
                        eff_cover = str(best.get("cover_url") or best.get("thumb_url") or best.get("poster_url") or "").strip()
                    if not eff_date:
                        eff_date = str(best.get("release_date") or best.get("publish_date") or "").strip()[:10]
            except Exception:
                pass
        payload: dict[str, Any] = {
            "movie_id": eff_mid or code,
            "number": code,
            "title": (eff_title or code)[:500],
            "mode": mode,
            "quality": quality,
            "require_cnsub": bool(require_cnsub),
            "active": True,
        }
        if eff_cover:
            payload["cover_url"] = eff_cover[:2048]
        if eff_date and len(eff_date) == 10 and eff_date[4] == "-" and eff_date[7] == "-":
            payload["release_date"] = eff_date
        if uncensored_mode in ("force", "allow", "forbid", "ltx_only"):
            payload["uncensored_mode"] = uncensored_mode
        return self._request("POST", "/api/v1/javdb/subscriptions", json_body=payload)

    def delete_subscription(self, subscription_id: int | str) -> dict[str, Any]:
        """删除 AVDB 中的单条番号订阅。"""
        sid = str(subscription_id or "").strip()
        if not sid:
            raise AvdbApiError("订阅 ID 不能为空")
        return self._request("DELETE", f"/api/v1/javdb/subscriptions/{sid}")

    def list_actor_subscriptions(self, *, max_pages: int = 10, page_size: int = 100) -> dict[str, Any]:
        """分页拉取 AVDB 人物（女优）订阅列表。"""
        items: list[dict[str, Any]] = []
        total = 0
        for page in range(1, max_pages + 1):
            res = self._request(
                "GET",
                "/api/v1/javdb/actor-subscriptions",
                params={"page": page, "page_size": page_size},
            )
            data = res.get("data") if isinstance(res.get("data"), dict) else res
            arr = data.get("items") or (res.get("data") if isinstance(res.get("data"), list) else []) or []
            total = int(data.get("total") or len(arr))
            for it in arr:
                if isinstance(it, dict):
                    items.append(it)
            if not data.get("has_next") or not arr or len(items) >= total:
                break
        return {"total": max(total, len(items)), "items": items}

    def create_actor_subscription(
        self,
        *,
        actor_name: str,
        actor_id: str = "",
        avatar_url: str = "",
        mode: str = "priority",
        quality: str = "hd",
        require_cnsub: bool = True,
        uncensored_mode: str | None = "allow",
    ) -> dict[str, Any]:
        """向 AVDB 提交女优（人物）订阅；未传 actor_id 时自动检索 JavDB 补全，默认自动优先级+优先无码。"""
        nm = str(actor_name or "").strip()
        eff_aid = str(actor_id or "").strip()
        eff_avatar = str(avatar_url or "").strip()
        if not nm and not eff_aid:
            raise AvdbApiError("女优姓名或 actor_id 不能为空")
        if not eff_aid and nm:
            hits = self.search_javdb_actors(nm, limit=12)
            best = None
            nm_low = nm.lower()
            for h in hits:
                h_name = str(h.get("name") or h.get("actor_name") or "").strip()
                if h_name.lower() == nm_low:
                    best = h
                    break
            if best is None and hits:
                best = hits[0]
            if isinstance(best, dict):
                eff_aid = str(best.get("id") or best.get("actor_id") or best.get("javdb_id") or "").strip()
                if not nm:
                    nm = str(best.get("name") or best.get("actor_name") or "").strip()
                if not eff_avatar:
                    eff_avatar = str(best.get("avatar_url") or best.get("avatar") or best.get("image_url") or "").strip()
        if not eff_aid:
            raise AvdbApiError(f"AVDB 未检索到女优「{nm}」对应的 JavDB ID，请确认姓名拼写（支持日文原名）")
        payload: dict[str, Any] = {
            "actor_id": eff_aid,
            "actor_name": (nm or eff_aid)[:200],
            "mode": mode or "priority",
            "quality": quality or "hd",
            "require_cnsub": bool(require_cnsub),
            "active": True,
        }
        if eff_avatar:
            payload["avatar_url"] = eff_avatar[:2048]
        if uncensored_mode in ("force", "allow", "forbid", "ltx_only"):
            payload["uncensored_mode"] = uncensored_mode
        return self._request("POST", "/api/v1/javdb/actor-subscriptions", json_body=payload)

    def delete_actor_subscription(self, subscription_id: int | str) -> dict[str, Any]:
        """删除 AVDB 中的单条女优（人物）订阅。"""
        sid = str(subscription_id or "").strip()
        if not sid:
            raise AvdbApiError("人物订阅 ID 不能为空")
        return self._request("DELETE", f"/api/v1/javdb/actor-subscriptions/{sid}")

    def trigger_sync(self) -> dict[str, Any]:
        return self._request("POST", "/api/v1/javdb/subscriptions/sync")

    # ------------------------------------------------------------------
    # V3.5 只读元数据、站外搜片、高清海报（R18 / JavDB）与女优头像（Gfriends）
    # ------------------------------------------------------------------
    def fetch_binary(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        retry_auth: bool = True,
        max_bytes: int = 12 * 1024 * 1024,
    ) -> tuple[bytes, str] | None:
        """通过 AVDB 鉴权代理拉取图片二进制（带 401 重登一次与体积上限保护）。"""
        if not self._access_token:
            self.login()
        root = self._root()
        url = path if path.startswith(("http://", "https://")) else f"{root}{path}"
        headers = {"Authorization": f"Bearer {self._access_token}"} if url.startswith(root) else {}
        try:
            with httpx.Client(timeout=self.timeout, follow_redirects=True, trust_env=False) as cli:
                resp = cli.get(url, params=params, headers=headers)
        except httpx.HTTPError:
            return None
        if resp.status_code == 401 and retry_auth and url.startswith(root):
            self._access_token = ""
            try:
                self.login()
            except AvdbApiError:
                return None
            return self.fetch_binary(path, params=params, retry_auth=False, max_bytes=max_bytes)
        if resp.status_code != 200:
            return None
        content = resp.content or b""
        if len(content) < 500 or len(content) > max_bytes:
            return None
        ctype = str(resp.headers.get("content-type") or "image/jpeg").split(";")[0].strip().lower()
        if ctype and not ctype.startswith("image/"):
            return None
        return content, ctype or "image/jpeg"

    def search_javdb(self, q: str, *, limit: int = 20, page: int = 1) -> list[dict[str, Any]]:
        """通过本机 AVDB 搜索 JavDB 影片（供 AV 站外联合搜索与元数据补全）。"""
        kw = str(q or "").strip()
        if not kw:
            return []
        res = self._request("GET", "/api/v1/javdb/search", params={"q": kw, "page": page, "limit": min(max(limit, 1), 40)})
        data = res.get("data") if isinstance(res.get("data"), dict) else res
        for key in ("items", "movies", "results", "list"):
            arr = data.get(key)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        if isinstance(res.get("data"), list):
            return [x for x in res["data"] if isinstance(x, dict)]
        return []

    def get_javdb_movie(self, movie_id: str) -> dict[str, Any]:
        mid = str(movie_id or "").strip()
        if not mid:
            return {}
        res = self._request("GET", f"/api/v1/javdb/movies/{mid}")
        return res.get("data") if isinstance(res.get("data"), dict) else res

    def get_r18_gallery(
        self,
        number: str,
        *,
        include_primary: bool = True,
        high_resolution: bool = True,
    ) -> dict[str, Any]:
        """拉取 R18/DMM 高清主海报与横版封面清单（AVDB 自带本地图片缓存）。"""
        code = str(number or "").strip().upper()
        if not code:
            return {}
        res = self._request(
            "GET",
            "/api/v1/articles/r18-gallery",
            params={
                "number": code,
                "include_primary": str(bool(include_primary)).lower(),
                "high_resolution": str(bool(high_resolution)).lower(),
            },
        )
        return res.get("data") if isinstance(res.get("data"), dict) else res

    def get_javdb_gallery(self, number: str) -> dict[str, Any]:
        code = str(number or "").strip().upper()
        if not code:
            return {}
        res = self._request("GET", "/api/v1/articles/javdb-gallery", params={"number": code})
        return res.get("data") if isinstance(res.get("data"), dict) else res

    def get_javdb_rating(self, number: str) -> dict[str, Any]:
        code = str(number or "").strip().upper()
        if not code:
            return {}
        res = self._request("GET", "/api/v1/articles/javdb-rating", params={"number": code})
        return res.get("data") if isinstance(res.get("data"), dict) else res

    def search_javdb_actors(self, name: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """通过本机 AVDB 按女优姓名查 JavDB actor_id（优先本地女优表，缺失再搜 JavDB）。"""
        nm = str(name or "").strip()
        if not nm:
            return []
        for path, params in (
            ("/api/v1/javdb/search/actors/local", {"q": nm, "page": 1, "limit": limit}),
            ("/api/v1/javdb/search", {"q": nm, "type": "actor", "page": 1, "limit": limit}),
        ):
            try:
                res = self._request("GET", path, params=params)
                data = res.get("data") if isinstance(res.get("data"), dict) else res
                if isinstance(res.get("data"), list) and res["data"]:
                    return [x for x in res["data"] if isinstance(x, dict)]
                for key in ("items", "actors", "results", "list"):
                    arr = data.get(key)
                    if isinstance(arr, list) and arr:
                        return [x for x in arr if isinstance(x, dict)]
            except AvdbApiError:
                continue
        return []

    def get_javdb_actor_movies(self, actor_id: str, *, max_pages: int = 3, limit: int = 40) -> list[dict[str, Any]]:
        """分页拉取指定 JavDB 女优的全部作品列表。"""
        aid = str(actor_id or "").strip()
        if not aid:
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(1, max_pages + 1):
            try:
                res = self._request(
                    "GET",
                    "/api/v1/javdb/movies/tags",
                    params={"actor_id": aid, "page": page, "limit": min(max(limit, 1), 60)},
                )
            except AvdbApiError:
                break
            data = res.get("data") if isinstance(res.get("data"), dict) else res
            arr = None
            if isinstance(res.get("data"), list):
                arr = res["data"]
            else:
                for key in ("items", "movies", "results", "list"):
                    if isinstance(data.get(key), list):
                        arr = data[key]
                        break
            if not arr:
                break
            added = 0
            for it in arr:
                if not isinstance(it, dict):
                    continue
                k = str(it.get("id") or it.get("movie_id") or it.get("number") or "").strip().upper()
                if k and k in seen:
                    continue
                if k:
                    seen.add(k)
                out.append(it)
                added += 1
            if added < min(limit, 20) or not data.get("has_next", added >= limit):
                break
        if not out:
            try:
                res_a = self._request("GET", f"/api/v1/javdb/actors/{aid}")
                da = res_a.get("data") if isinstance(res_a.get("data"), dict) else res_a
                for key in ("movies", "items", "works"):
                    if isinstance(da.get(key), list) and da[key]:
                        out = [x for x in da[key] if isinstance(x, dict)]
                        break
            except AvdbApiError:
                pass
        return out

    def search_gfriends_avatar(self, name: str) -> list[dict[str, Any]]:
        nm = str(name or "").strip()
        if not nm:
            return []
        res = self._request("GET", "/api/v1/actors/gfriends/images", params={"name": nm})
        data = res.get("data") if isinstance(res.get("data"), dict) else res
        for key in ("items", "images", "results"):
            arr = data.get(key)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        if isinstance(res.get("data"), list):
            return [x for x in res["data"] if isinstance(x, dict)]
        return []
