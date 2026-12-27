"""Gemini REST API 轻量客户端（纯 httpx，零额外依赖）。

设计要点：
- 仅使用 VL 已有依赖 httpx，通过 x-goog-api-key 请求头传密钥（绝不拼进 URL，防日志泄漏）；
- trust_env=True 复用 VL 全局 HTTP_PROXY / HTTPS_PROXY 配置；
- 支持可选自定义 Base URL（兼容官方直连、自建反代或兼容网关）；
- 内置 45s 熔断器（对齐 C23），连续传输/服务端失败时快速熔断不阻塞线程；
- 提供结构化 JSON 输出与容错解析，便于选片/语义筛选/画像/元数据草稿稳定消费。
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Dict, List, Optional

import httpx

DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
PRESET_GEMINI_MODELS: List[Dict[str, str]] = [
    {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite（推荐 · 极速/结构化 JSON）"},
    {"id": "gemini-3.6-flash", "label": "Gemini 3.6 Flash（主力均衡）"},
    {"id": "gemini-3.5-flash", "label": "Gemini 3.5 Flash（稳定备选）"},
    {"id": "gemini-3.5-pro", "label": "Gemini 3.5 Pro（深度推理）"},
]

_CIRCUIT_LOCK = threading.Lock()
_CIRCUIT_FAILS = 0
_CIRCUIT_OPEN_UNTIL = 0.0
_CIRCUIT_THRESHOLD = 3
_CIRCUIT_COOLDOWN_SEC = 45.0


class GeminiApiError(RuntimeError):
    """Gemini 上游请求或响应解析异常（带友好中文描述）。"""

    def __init__(self, message: str, *, status_code: int = 502, code: str = "gemini_error"):
        super().__init__(message)
        self.message = message
        self.status_code = int(status_code)
        self.code = code


def reset_gemini_circuit() -> None:
    """重置熔断器（配置变更、连通性测试成功或单测隔离时调用）。"""
    global _CIRCUIT_FAILS, _CIRCUIT_OPEN_UNTIL
    with _CIRCUIT_LOCK:
        _CIRCUIT_FAILS = 0
        _CIRCUIT_OPEN_UNTIL = 0.0


def _check_circuit() -> None:
    now = time.monotonic()
    with _CIRCUIT_LOCK:
        if _CIRCUIT_OPEN_UNTIL > now:
            remain = max(1, int(_CIRCUIT_OPEN_UNTIL - now))
            raise GeminiApiError(
                f"Gemini 上游连续异常已触发保护熔断，请约 {remain} 秒后重试",
                status_code=503,
                code="circuit_open",
            )


def _record_success() -> None:
    reset_gemini_circuit()


def _record_transport_failure() -> None:
    global _CIRCUIT_FAILS, _CIRCUIT_OPEN_UNTIL
    with _CIRCUIT_LOCK:
        _CIRCUIT_FAILS += 1
        if _CIRCUIT_FAILS >= _CIRCUIT_THRESHOLD:
            _CIRCUIT_OPEN_UNTIL = time.monotonic() + _CIRCUIT_COOLDOWN_SEC


def normalize_base_url(base_url: str) -> str:
    raw = str(base_url or "").strip().rstrip("/")
    if not raw:
        return DEFAULT_GEMINI_BASE_URL
    if not (raw.startswith("http://") or raw.startswith("https://")):
        raw = "https://" + raw
    return raw


def normalize_model_name(model: str) -> str:
    m = str(model or "").strip()
    if m.startswith("models/"):
        m = m[len("models/"):]
    return m or DEFAULT_GEMINI_MODEL


def build_generate_url(base_url: str, model: str) -> str:
    base = normalize_base_url(base_url)
    m = normalize_model_name(model)
    if base.endswith("/v1beta") or base.endswith("/v1"):
        return f"{base}/models/{m}:generateContent"
    return f"{base}/v1beta/models/{m}:generateContent"


def extract_text_from_response(data: Dict[str, Any]) -> str:
    if not isinstance(data, dict):
        return ""
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        fb = data.get("promptFeedback") or {}
        reason = fb.get("blockReason") if isinstance(fb, dict) else ""
        if reason:
            raise GeminiApiError(f"请求被 Gemini 安全策略拦截（{reason}）", status_code=400, code="blocked")
        return ""
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    texts: List[str] = []
    for p in parts:
        if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought"):
            texts.append(p["text"])
    if not texts:
        # 兜底：若模型返回了 text 字段但均带其他标记，尝试读取
        for p in parts:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                texts.append(p["text"])
    return "\n".join(texts).strip()


def parse_json_payload(raw_text: str) -> Dict[str, Any]:
    """容错解析 Gemini 返回的 JSON（自动剥离 Markdown 代码围栏与前后杂文）。"""
    txt = str(raw_text or "").strip()
    if not txt:
        raise GeminiApiError("Gemini 返回为空，请稍后重试", status_code=502, code="empty_response")

    # 1. 剥离 ```json ... ``` 围栏
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", txt, re.IGNORECASE)
    if fence:
        txt = fence.group(1).strip()

    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 2. 提取最外层 {...}
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(txt[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    raise GeminiApiError("Gemini 返回内容不是有效的 JSON 结构，请重试或更换模型", status_code=502, code="bad_json")


def _friendly_http_error(status: int, body_text: str) -> GeminiApiError:
    detail = ""
    try:
        parsed = json.loads(body_text or "{}")
        err = parsed.get("error") if isinstance(parsed, dict) else None
        if isinstance(err, dict):
            detail = str(err.get("message") or "").strip()
    except Exception:
        detail = (body_text or "").strip()[:180]

    low = detail.lower()
    if status in (401, 403) or "api key not valid" in low or "api_key_invalid" in low:
        if "location is not supported" in low or "user location" in low:
            return GeminiApiError(
                "当前出口地区不支持 Gemini API，请将 VL 代理切换至美/日/新/台等支持地区",
                status_code=403,
                code="region_unsupported",
            )
        return GeminiApiError(
            f"Gemini API Key 无效或无权限（HTTP {status}）{f'：{detail[:120]}' if detail else ''}",
            status_code=401,
            code="auth_error",
        )
    if status == 400 and ("location is not supported" in low or "user location" in low):
        return GeminiApiError(
            "当前出口地区不支持 Gemini API，请将 VL 代理切换至美/日/新/台等支持地区",
            status_code=403,
            code="region_unsupported",
        )
    if status == 404:
        return GeminiApiError(
            f"模型不存在或接口地址错误（HTTP 404）{f'：{detail[:120]}' if detail else ''}",
            status_code=404,
            code="model_not_found",
        )
    if status == 429:
        return GeminiApiError(
            "Gemini API 请求频率或免费配额已达上限（HTTP 429），请稍后再试",
            status_code=429,
            code="rate_limited",
        )
    return GeminiApiError(
        f"Gemini 接口返回异常（HTTP {status}）{f'：{detail[:140]}' if detail else ''}",
        status_code=502 if status >= 500 else 400,
        code="upstream_error",
    )


class GeminiClient:
    """面向 VL 的轻量 Gemini REST 客户端。"""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_GEMINI_MODEL,
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        timeout: float = 35.0,
    ):
        self.api_key = str(api_key or "").strip()
        self.model = normalize_model_name(model)
        self.base_url = normalize_base_url(base_url)
        self.timeout = float(timeout)

    def _post_generate(
        self,
        payload: Dict[str, Any],
        *,
        bypass_circuit: bool = False,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self.api_key:
            raise GeminiApiError("尚未配置 Gemini API Key", status_code=400, code="unconfigured")
        if not bypass_circuit:
            _check_circuit()

        url = build_generate_url(self.base_url, self.model)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        try:
            with httpx.Client(timeout=timeout or self.timeout, trust_env=True, follow_redirects=True) as client:
                resp = client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            _record_transport_failure()
            raise GeminiApiError(
                "连接 Gemini 超时，请检查 VL 网络代理是否通畅",
                status_code=504,
                code="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            _record_transport_failure()
            raise GeminiApiError(
                f"无法连接 Gemini 接口，请检查网络与代理设置（{type(exc).__name__}）",
                status_code=502,
                code="network_error",
            ) from exc

        if resp.status_code >= 500:
            _record_transport_failure()
            raise _friendly_http_error(resp.status_code, resp.text)
        if resp.status_code >= 400:
            raise _friendly_http_error(resp.status_code, resp.text)

        _record_success()
        try:
            return resp.json()
        except Exception as exc:
            raise GeminiApiError("Gemini 响应体不是有效 JSON", status_code=502, code="bad_response") from exc

    def generate_json(
        self,
        *,
        system_instruction: str,
        user_prompt: str,
        history: Optional[List[Dict[str, str]]] = None,
        temperature: Optional[float] = None,
        max_output_tokens: int = 2048,
    ) -> Dict[str, Any]:
        # Gemini 3.5 Flash-Lite / 3.6 Flash 起废弃 temperature/top_p/top_k，
        # 默认不传 sampling 参数，避免新版模型返回 HTTP 400。
        del temperature
        contents: List[Dict[str, Any]] = []
        for turn in history or []:
            if not isinstance(turn, dict):
                continue
            txt = str(turn.get("content") or "").strip()
            if not txt:
                continue
            role = "model" if str(turn.get("role") or "").strip().lower() in ("assistant", "model") else "user"
            # Gemini 要求相邻同角色合并，且最后一条必须是 user（通过下方追加 user_prompt 保证）
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].append({"text": txt})
            else:
                contents.append({"role": role, "parts": [{"text": txt}]})
        if contents and contents[-1]["role"] == "user":
            contents[-1]["parts"].append({"text": user_prompt})
        else:
            contents.append({"role": "user", "parts": [{"text": user_prompt}]})

        payload: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_instruction}]},
            "contents": contents,
            "generationConfig": {
                "maxOutputTokens": int(max_output_tokens),
                "responseMimeType": "application/json",
            },
        }
        raw = self._post_generate(payload)
        text = extract_text_from_response(raw)
        return parse_json_payload(text)

    def test_connection(self) -> Dict[str, Any]:
        t0 = time.monotonic()
        payload: Dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": "请仅回复 JSON：{\"ok\": true}"}]}],
            "generationConfig": {
                "maxOutputTokens": 64,
                "responseMimeType": "application/json",
            },
        }
        raw = self._post_generate(payload, bypass_circuit=True, timeout=15.0)
        text = extract_text_from_response(raw)
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": True,
            "model": self.model,
            "base_url": self.base_url,
            "latency_ms": latency_ms,
            "reply_preview": text[:80],
        }
