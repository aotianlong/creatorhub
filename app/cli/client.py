"""CreatorHub 本地服务 HTTP 客户端（统一 CLI 共用）。

沿用 app/grok/cli.py 与 app/toutiao/cli.py 的约定：
- 服务地址优先读取环境变量 CREATORHUB_URL，其次 config.yaml 的 server.host / server.port；
- 仅访问本机服务，trust_env=False 避免系统代理拦截 127.0.0.1；
- 服务端若设置了 CREATORHUB_ADMIN_TOKEN，CLI 会自动带上同名管理口令头。
"""
from __future__ import annotations

import json as _json
import os
from pathlib import Path
from typing import Any

import httpx

from . import __version__

DEFAULT_TIMEOUT = 60.0
REPO_ROOT = Path(__file__).resolve().parents[2]


def parse_server_config(text: str) -> tuple[str, int]:
    """从 config.yaml 文本中轻量解析 server.host / server.port（不依赖 PyYAML）。"""
    host, port = "127.0.0.1", 8000
    in_server = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")):
            in_server = line.strip() == "server:"
            continue
        if not in_server or ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        value = value.strip("'\" ")
        if key == "host" and value:
            host = value
        elif key == "port" and value.isdigit():
            port = int(value)
    return host, port


def _config_path() -> Path | None:
    for candidate in (REPO_ROOT / "config.yaml", Path.cwd() / "config.yaml"):
        if candidate.is_file():
            return candidate
    return None


def resolve_base_url(explicit: str = "") -> str:
    """确定服务地址：--base > CREATORHUB_URL > config.yaml > http://127.0.0.1:8000。"""
    if explicit:
        return explicit.rstrip("/")
    env_url = os.environ.get("CREATORHUB_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    host, port = "127.0.0.1", 8000
    cfg_path = _config_path()
    if cfg_path is not None:
        try:
            host, port = parse_server_config(cfg_path.read_text(encoding="utf-8"))
        except OSError:
            pass
    if host in {"0.0.0.0", "::", "[::]", ""}:
        host = "127.0.0.1"
    return f"http://{host}:{port}"


class CreatorHubError(RuntimeError):
    """CLI 可读错误：HTTP 失败、服务未启动或业务校验不通过。"""

    def __init__(self, message: str, *, status_code: int = 0, detail: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


def format_detail(data: Any) -> str:
    """把 FastAPI 的 detail（str / list / dict）压成一行可读消息。"""
    detail = data.get("detail", data) if isinstance(data, dict) else data
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        parts: list[str] = []
        for item in detail:
            if isinstance(item, dict):
                loc = ".".join(str(p) for p in item.get("loc", ()) if p != "body")
                msg = str(item.get("msg") or "")
                parts.append(f"{loc}: {msg}" if loc else msg)
            else:
                parts.append(str(item))
        return "；".join(part for part in parts if part)
    if isinstance(detail, dict):
        return _json.dumps(detail, ensure_ascii=False)
    return str(detail)


class CreatorHubClient:
    """薄封装 httpx.Client，统一错误处理并支持测试注入 MockTransport。"""

    def __init__(
        self,
        base_url: str = "",
        *,
        timeout: float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = resolve_base_url(base_url)
        headers = {
            "Accept": "application/json",
            "User-Agent": f"creatorhub-cli/{__version__}",
            "X-CreatorHub-Actor": "creatorhub-cli",
        }
        admin_token = os.environ.get("CREATORHUB_ADMIN_TOKEN", "").strip()
        if admin_token:
            headers["X-CreatorHub-Admin-Token"] = admin_token
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            trust_env=False,
            headers=headers,
            transport=transport,
        )

    # ── 生命周期 ──────────────────────────────────────────────
    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "CreatorHubClient":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ── 请求 ──────────────────────────────────────────────────
    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        files: Any = None,
        timeout: float | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {}
        if params:
            kwargs["params"] = {k: v for k, v in params.items() if v is not None and v != ""}
        if json is not None:
            kwargs["json"] = json
        if files is not None:
            kwargs["files"] = files
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            resp = self._http.request(method, path, **kwargs)
        except httpx.ConnectError as exc:
            raise CreatorHubError(
                f"无法连接 CreatorHub 服务（{self.base_url}）。请先运行 python creatorhub.py 启动服务，"
                "或用 --base / CREATORHUB_URL 指定地址"
            ) from exc
        except httpx.TimeoutException as exc:
            raise CreatorHubError(f"请求超时：{method} {path}") from exc
        content_type = resp.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                data: Any = resp.json()
            except ValueError:
                data = resp.text
        else:
            data = resp.text
        if resp.status_code >= 400:
            raise CreatorHubError(
                format_detail(data) or f"HTTP {resp.status_code}", status_code=resp.status_code, detail=data
            )
        return data

    def get(self, path: str, *, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        return self.request("GET", path, params=params, timeout=timeout)

    def post(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        files: Any = None,
        timeout: float | None = None,
    ) -> Any:
        return self.request("POST", path, params=params, json=json, files=files, timeout=timeout)

    def put(self, path: str, *, json: Any = None) -> Any:
        return self.request("PUT", path, json=json)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    def request_bytes(self, path: str, *, params: dict[str, Any] | None = None) -> bytes:
        """下载二进制内容（如诊断包 zip）。"""
        try:
            resp = self._http.get(path, params=params or {})
        except httpx.ConnectError as exc:
            raise CreatorHubError(f"无法连接 CreatorHub 服务（{self.base_url}）") from exc
        except httpx.TimeoutException as exc:
            raise CreatorHubError(f"请求超时：GET {path}") from exc
        if resp.status_code >= 400:
            raise CreatorHubError(f"HTTP {resp.status_code}: {resp.text[:300]}", status_code=resp.status_code)
        return resp.content

    # ── 文件上传 ──────────────────────────────────────────────
    def upload_files(self, paths: list[Path], endpoint: str = "/api/publish/upload") -> list[str]:
        """上传本地文件到指定 multipart 接口，返回服务端落盘路径列表。"""
        handles = []
        files = []
        try:
            for path in paths:
                handle = path.open("rb")
                handles.append(handle)
                files.append(("files", (path.name, handle)))
            res = self.post(endpoint, files=files, timeout=300.0)
        finally:
            for handle in handles:
                handle.close()
        return [str(item.get("path") or "") for item in res.get("files") or [] if item.get("path")]
