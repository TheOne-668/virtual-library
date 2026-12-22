"""WebDAV 目录选择（v2.5.30，哥哥 2026-12-22 定）。

连上 WebDAV 后可选保存目录、可新建文件夹；只列目录与新建，
绝不删除/移动/改名已有文件（旧备份不动）。选定目录只回填
目的地 target，保存仍走原「保存目的地」流程。
"""
from __future__ import annotations

import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional

import httpx

from .outbound import validate_user_service_url

_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop>'
    "<d:displayname/><d:resourcetype/><d:getcontentlength/>"
    "</d:prop></d:propfind>"
)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _norm_dir_url(url: str) -> str:
    base = validate_user_service_url(str(url or "").strip())
    return base.rstrip("/") + "/"


def parent_dir_url(url: str) -> Optional[str]:
    """上一级目录 URL；已到站点根返回 None。"""
    u = urllib.parse.urlparse(_norm_dir_url(url))
    path = u.path.rstrip("/")
    if not path:
        return None
    parent = path.rsplit("/", 1)[0] + "/"
    return urllib.parse.urlunparse((u.scheme, u.netloc, parent, "", "", ""))


def parse_propfind(xml_text: str, current_url: str) -> List[Dict[str, Any]]:
    """解析 PROPFIND multistatus：返回子项（不含当前目录自身）。

    href 可能是绝对路径或完整 URL、百分号编码；只接受同源项，
    防服务端把浏览引到别的站点。目录在前、名称排序。
    """
    cur = _norm_dir_url(current_url)
    cur_parts = urllib.parse.urlparse(cur)
    root = ET.fromstring(xml_text)
    out: List[Dict[str, Any]] = []
    seen = set()
    for resp in root.iter():
        if _local(resp.tag) != "response":
            continue
        href = ""
        display = ""
        is_dir = False
        size = None
        for el in resp.iter():
            name = _local(el.tag)
            if name == "href" and not href:
                href = (el.text or "").strip()
            elif name == "displayname" and not display:
                display = (el.text or "").strip()
            elif name == "collection":
                is_dir = True
            elif name == "getcontentlength" and size is None:
                try:
                    size = int((el.text or "").strip())
                except ValueError:
                    size = None
        if not href:
            continue
        abs_url = urllib.parse.urljoin(cur, href)
        parts = urllib.parse.urlparse(abs_url)
        if (parts.scheme, parts.netloc) != (cur_parts.scheme, cur_parts.netloc):
            continue
        # 当前目录自身（href 与请求目录等价）跳过
        if abs_url.rstrip("/") == cur.rstrip("/"):
            continue
        if is_dir and not abs_url.endswith("/"):
            abs_url += "/"
        if abs_url in seen:
            continue
        seen.add(abs_url)
        name = display or urllib.parse.unquote(
            parts.path.rstrip("/").rsplit("/", 1)[-1])
        if not name:
            continue
        out.append({"name": name, "url": abs_url, "is_dir": bool(is_dir),
                    "size_bytes": size})
    out.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
    return out


def _auth(username: str, password: str):
    return (username, password) if username else None


def _raise_for_status(status: int, action: str) -> None:
    if status == 401:
        raise ValueError("账号或密码不对（HTTP 401）")
    if status == 403:
        raise ValueError("无权限访问该目录（HTTP 403）")
    if status == 404:
        raise ValueError("目录不存在（HTTP 404）：检查地址路径，或先新建文件夹")
    raise ValueError(f"{action}失败 HTTP {status}")


def list_webdav_dir(url: str, username: str = "", password: str = "",
                    *, transport=None) -> Dict[str, Any]:
    """列 WebDAV 目录（PROPFIND Depth:1）。只读，不动任何文件。"""
    cur = _norm_dir_url(url)
    try:
        with httpx.Client(transport=transport, timeout=20,
                          follow_redirects=False) as client:
            r = client.request(
                "PROPFIND", cur, auth=_auth(username, password),
                headers={"Depth": "1", "Content-Type": "application/xml"},
                content=_PROPFIND_BODY)
    except httpx.ConnectTimeout:
        raise ValueError("连接超时：地址/端口不通，或 WebDAV 服务未开启")
    except httpx.ConnectError as e:
        if "SSL" in str(e) or "certificate" in str(e).lower():
            raise ValueError("SSL 证书错误：多半是自签名证书，改用 http 地址或换有效证书")
        raise ValueError("连不上：地址/端口不通，或 WebDAV 服务未开启")
    except httpx.TimeoutException:
        raise ValueError("请求超时：服务无响应")
    if r.status_code in (301, 302, 307, 308):
        loc = r.headers.get("location") or ""
        if loc:
            nxt = urllib.parse.urljoin(cur, loc)
            a, b = urllib.parse.urlparse(cur), urllib.parse.urlparse(nxt)
            if (a.scheme, a.netloc) == (b.scheme, b.netloc):
                return list_webdav_dir(nxt, username, password,
                                       transport=transport)
        raise ValueError("WebDAV 目录重定向到站外，已拒绝")
    if r.status_code not in (200, 207):
        _raise_for_status(r.status_code, "列目录")
    try:
        entries = parse_propfind(r.text, cur)
    except ET.ParseError:
        raise ValueError("WebDAV 返回内容无法解析：确认地址是 WebDAV 入口")
    return {"url": cur, "parent_url": parent_dir_url(cur), "entries": entries}


def validate_new_folder_name(name: str) -> str:
    n = str(name or "").strip()
    if not n or n in (".", "..") or "/" in n or "\\" in n or "\x00" in n:
        raise ValueError("文件夹名不能为空，且不能含 / 或 \\")
    if len(n) > 100:
        raise ValueError("文件夹名太长（最多 100 字）")
    return n


def create_webdav_dir(url: str, username: str, password: str, name: str,
                      *, transport=None) -> Dict[str, Any]:
    """在当前目录下新建文件夹（MKCOL）。已存在视为成功并返回其 URL。"""
    cur = _norm_dir_url(url)
    folder = validate_new_folder_name(name)
    target = cur + urllib.parse.quote(folder) + "/"
    try:
        with httpx.Client(transport=transport, timeout=20,
                          follow_redirects=False) as client:
            r = client.request("MKCOL", target, auth=_auth(username, password))
    except httpx.TimeoutException:
        raise ValueError("请求超时：服务无响应")
    except httpx.ConnectError:
        raise ValueError("连不上：地址/端口不通，或 WebDAV 服务未开启")
    if r.status_code in (200, 201, 204):
        return {"ok": True, "url": target, "name": folder, "created": True}
    if r.status_code == 405:  # 多数 WebDAV 对已存在目录回 405
        return {"ok": True, "url": target, "name": folder, "created": False}
    _raise_for_status(r.status_code, "新建文件夹")
    raise ValueError("新建文件夹失败")  # pragma: no cover
