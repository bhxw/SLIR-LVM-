"""纯 ``urllib.request`` 的 JSON/HTTP 客户端（零第三方依赖，含 429/5xx 指数退避重试）。

所有错误消息在抛出前都会经过 :func:`cloud.env_utils.redact`，绝不泄漏 Authorization 头内容。
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from typing import Any

from cloud.env_utils import redact

DEFAULT_TIMEOUT_S = 60.0
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF_S = (1.0, 2.0, 4.0)


class LlmHttpError(RuntimeError):
    """HTTP 层错误（消息已脱敏）。"""

    def __init__(self, message: str, *, status: int | None = None, body: str = "", url: str = ""):
        self.status = status
        self.body = redact(body)[:4000]
        self.url = redact(url)
        detail = f"HTTP {status}: " if status else ""
        super().__init__(redact(f"{message} {detail}{self.body}".strip()))


class LlmOutputError(RuntimeError):
    """LLM 输出不可用（空内容、非 JSON、无法解析成 SLIR 等）——绝不把空串当合法代码。"""


class LlmTimeoutError(LlmHttpError):
    """请求超时（独立类型便于调用方区分是否可重试）。"""


def _headers(auth: str | None, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {auth}"
    if extra:
        headers.update(extra)
    return headers


def _should_retry(status: int) -> bool:
    return status in (408, 409, 425, 429, 500, 502, 503, 504)


def request_json(
    method: str,
    url: str,
    *,
    payload: dict | None = None,
    auth: str | None = None,
    headers: dict[str, str] | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    retries: int = DEFAULT_RETRIES,
    backoff_s: tuple[float, ...] = DEFAULT_BACKOFF_S,
) -> dict:
    """发一次 JSON 请求并返回解析后的 dict；429/5xx/网络错误按 1s/2s/4s 退避重试。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    attempts = max(1, int(retries) + 1)
    last_error: Exception | None = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, method=method.upper(), headers=_headers(auth, headers))
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read()
                if not raw:
                    raise LlmOutputError(f"服务返回空响应体（{method} {url}）")
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise LlmOutputError(
                        redact(f"服务返回非 JSON 响应（{method} {url}）：{raw[:500]!r}")
                    ) from exc
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:  # pragma: no cover - 读取失败不影响错误上报
                body = ""
            last_error = LlmHttpError("HTTP 错误", status=exc.code, body=body, url=url)
            if _should_retry(exc.code) and attempt < attempts - 1:
                time.sleep(backoff_s[min(attempt, len(backoff_s) - 1)])
                continue
            raise last_error from exc
        except (socket.timeout, TimeoutError) as exc:
            last_error = LlmTimeoutError(f"请求超时（{timeout_s}s）：{method} {url}", url=url)
            if attempt < attempts - 1:
                time.sleep(backoff_s[min(attempt, len(backoff_s) - 1)])
                continue
            raise last_error from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                last_error = LlmTimeoutError(f"请求超时（{timeout_s}s）：{method} {url}", url=url)
            else:
                last_error = LlmHttpError(f"网络错误：{reason}（{method} {url}）", url=url)
            if attempt < attempts - 1:
                time.sleep(backoff_s[min(attempt, len(backoff_s) - 1)])
                continue
            raise last_error from exc
    raise last_error if last_error else LlmHttpError(f"请求失败：{method} {url}", url=url)


def get_json(url: str, *, auth: str | None = None, timeout_s: float = DEFAULT_TIMEOUT_S,
             retries: int = DEFAULT_RETRIES, headers: dict[str, str] | None = None) -> dict:
    return request_json("GET", url, auth=auth, timeout_s=timeout_s, retries=retries, headers=headers)


def post_json(url: str, payload: dict, *, auth: str | None = None, timeout_s: float = DEFAULT_TIMEOUT_S,
              retries: int = DEFAULT_RETRIES, headers: dict[str, str] | None = None) -> dict:
    return request_json("POST", url, payload=payload, auth=auth, timeout_s=timeout_s,
                        retries=retries, headers=headers)


def encode_multipart(fields: dict[str, str],
                     files: dict[str, tuple[str, bytes, str]]) -> tuple[bytes, str]:
    """手工构造 ``multipart/form-data`` 请求体（不依赖 requests/httpx）。

    ``files`` 值格式 ``(filename, content_bytes, content_type)``。返回 ``(body, content_type)``。
    """
    boundary = "----TrustLogicBoundary" + str(int(time.time() * 1000) & 0xFFFFFFFF)
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    for name, (filename, content, ctype) in files.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(content)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def post_multipart(
    url: str,
    fields: dict[str, str],
    files: dict[str, tuple[str, bytes, str]],
    *,
    auth: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    retries: int = DEFAULT_RETRIES,
    headers: dict[str, str] | None = None,
) -> tuple[dict, bytes, str]:
    """上传 multipart。返回 ``(json_or_empty, raw_bytes, content_type)``。"""
    body, content_type = encode_multipart(fields, files)
    hdrs = {"Content-Type": content_type, "Accept": "application/json, audio/*, */*"}
    if auth:
        hdrs["Authorization"] = f"Bearer {auth}"
    if headers:
        hdrs.update(headers)

    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=body, method="POST", headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw = resp.read()
                rtype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", "replace")
            except Exception:  # pragma: no cover
                err_body = ""
            if _should_retry(exc.code) and attempt < attempts - 1:
                time.sleep(DEFAULT_BACKOFF_S[min(attempt, len(DEFAULT_BACKOFF_S) - 1)])
                continue
            raise LlmHttpError("multipart 上传失败", status=exc.code, body=err_body, url=url) from exc
        except (socket.timeout, TimeoutError) as exc:
            if attempt < attempts - 1:
                time.sleep(DEFAULT_BACKOFF_S[min(attempt, len(DEFAULT_BACKOFF_S) - 1)])
                continue
            raise LlmTimeoutError(f"multipart 上传超时（{timeout_s}s）：{url}", url=url) from exc
        except urllib.error.URLError as exc:
            if attempt < attempts - 1:
                time.sleep(DEFAULT_BACKOFF_S[min(attempt, len(DEFAULT_BACKOFF_S) - 1)])
                continue
            raise LlmHttpError(f"multipart 上传网络错误：{getattr(exc, 'reason', exc)}", url=url) from exc
        parsed: Any = {}
        if "json" in rtype.lower() or raw[:1] in (b"{", b"["):
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = {}
        return (parsed if isinstance(parsed, dict) else {}), raw, rtype
    raise LlmHttpError(f"multipart 上传失败：{url}", url=url)


def download_binary(url: str, *, timeout_s: float = 120.0, retries: int = 2) -> bytes:
    """下载二进制（音频等）。"""
    attempts = max(1, int(retries) + 1)
    for attempt in range(attempts):
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return resp.read()
        except (urllib.error.URLError, urllib.error.HTTPError, socket.timeout, TimeoutError) as exc:
            if attempt < attempts - 1:
                time.sleep(DEFAULT_BACKOFF_S[min(attempt, len(DEFAULT_BACKOFF_S) - 1)])
                continue
            raise LlmHttpError(f"下载失败：{getattr(exc, 'reason', exc)}", url=url) from exc
    raise LlmHttpError(f"下载失败：{url}", url=url)
