"""Grok 扩展插件挂载器（幂等挂载路由、生命周期与主面板侧边栏入口）。

保持上游 app/main.py、app/services/lifecycle.py、app/api/pages.py 与 frontend/ 零改动，
仅由 app/api/__init__.py 末尾 1 行调用 install_grok_plugin(app) 即可完成全部集成。
"""
from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .api import router as grok_router
from .store import init_store, recover_interrupted_jobs
from .worker import grok_worker

_log = logging.getLogger("creatorhub.grok.plugin")

_NAV_ANCHOR_RE = re.compile(
    r'(<button\b[^>]*data-tab="remix-studio"[^>]*>.*?</button>)',
    re.DOTALL,
)
_NAV_INJECT_HTML = (
    '\n    <a class="navitem" href="/ai-video" data-grok-nav="1" '
    'style="text-decoration:none">'
    '<svg><use href="#i-film"/></svg>'
    '<span class="nav-label">AI 视频生成</span></a>'
)


def inject_grok_nav_link(html: str) -> str:
    """在主工作台侧边栏「视频二创」按钮后注入「AI 视频生成」入口（幂等，未命中锚点时原样返回）。"""
    if not html or 'data-grok-nav="1"' in html or 'href="/ai-video"' in html:
        return html
    patched, count = _NAV_ANCHOR_RE.subn(r"\1" + _NAV_INJECT_HTML, html, count=1)
    if count == 0:
        _log.warning("Grok 侧边栏入口未命中 data-tab=\"remix-studio\" 锚点，保留原首页 HTML（可直访 /grok）")
        return html
    return patched


class _GrokNavAsgiMiddleware:
    """纯 ASGI 零开销中间件：仅拦截 GET / 的 text/html 响应以注入侧边栏入口，
    其余所有请求（含 SSE、视频流、WebSocket）零拷贝直通，避免 BaseHTTPMiddleware 副作用。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") != "http"
            or scope.get("method") != "GET"
            or scope.get("path") != "/"
        ):
            await self.app(scope, receive, send)
            return

        start_message: dict | None = None
        is_html = False
        body_parts: list[bytes] = []

        async def _send_wrapper(message):
            nonlocal start_message, is_html
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                headers = list(message.get("headers") or [])
                ctype = ""
                for k, v in headers:
                    if k.lower() == b"content-type":
                        ctype = v.decode("latin-1", errors="ignore").lower()
                        break
                if "text/html" in ctype:
                    start_message = message
                    is_html = True
                    return
                await send(message)
                return

            if msg_type == "http.response.body" and is_html:
                body_parts.append(bytes(message.get("body") or b""))
                if message.get("more_body"):
                    return
                raw = b"".join(body_parts)
                try:
                    patched_bytes = inject_grok_nav_link(raw.decode("utf-8")).encode("utf-8")
                except Exception as exc:
                    _log.warning("Grok 侧边栏注入失败（已回退原始响应）: %r", exc)
                    patched_bytes = raw
                assert start_message is not None
                new_headers = [
                    (k, v)
                    for k, v in (start_message.get("headers") or [])
                    if k.lower() != b"content-length"
                ]
                new_headers.append((b"content-length", str(len(patched_bytes)).encode("ascii")))
                await send({**start_message, "headers": new_headers})
                await send({"type": "http.response.body", "body": patched_bytes, "more_body": False})
                return

            await send(message)

        await self.app(scope, receive, _send_wrapper)


def install_grok_plugin(app: FastAPI) -> None:
    """幂等地将 Grok 视频生成扩展挂载到 CreatorHub FastAPI 实例。"""
    if getattr(app.state, "_grok_plugin_installed", False):
        return

    init_store()
    app.include_router(grok_router)

    # 1. 包装现有 lifespan：在浏览器管理器就绪后拉起队列调度器，关闭时优雅释放
    orig_lifespan = getattr(app.router, "lifespan_context", None)
    if callable(orig_lifespan):
        @asynccontextmanager
        async def _grok_lifespan(target_app: FastAPI):
            init_store()
            try:
                recovered = recover_interrupted_jobs()
                if recovered:
                    _log.info("Grok 扩展已恢复中断任务: %d", recovered)
            except Exception as exc:
                _log.warning("Grok 中断任务恢复跳过: %r", exc)
            async with orig_lifespan(target_app) as state:
                grok_worker.ensure_started()
                try:
                    yield state
                finally:
                    await grok_worker.shutdown()

        app.router.lifespan_context = _grok_lifespan

    # 2. 纯 ASGI 中间件：仅在 GET / 返回 HTML 时注入侧边栏入口，无需修改上游 frontend/ 或 app/web/
    app.add_middleware(_GrokNavAsgiMiddleware)

    app.state._grok_plugin_installed = True
