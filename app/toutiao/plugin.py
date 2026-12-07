"""今日头条（微头条 / 头条文章）发布扩展插件挂载器。

严格遵循上游零冲突规范：
- 保持上游 app/main.py、app/models.py、app/api/publishing.py、app/engine/publish_jobs.py 与 frontend/ 零改动。
- 仅由 app/api/__init__.py 末尾追加 2 行调用 install_toutiao_plugin(app) 即可完成全部集成：
  1. 幂等初始化 SQLite 存储与挂载 /toutiao 及 /api/toutiao/* 路由；
  2. 包装应用 lifespan 自动恢复中断任务并在关闭时优雅释放队列；
  3. 纯 ASGI 中间件在主工作台侧边栏「内容发布」按钮后注入「今日头条发布」入口。
"""
from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .api import router as toutiao_router
from .store import init_store, recover_interrupted_jobs
from .worker import toutiao_worker

_log = logging.getLogger("creatorhub.toutiao.plugin")

_NAV_ANCHOR_RE = re.compile(
    r'(<button\b[^>]*data-tab="publish"[^>]*>.*?</button>)',
    re.DOTALL,
)
_NAV_INJECT_HTML = (
    '\n    <a class="navitem" href="/toutiao" data-toutiao-nav="1" '
    'style="text-decoration:none">'
    '<svg><use href="#i-edit"/></svg>'
    '<span class="nav-label">今日头条发布</span></a>'
)


def inject_toutiao_nav_link(html: str) -> str:
    """在主工作台侧边栏「内容发布」按钮后注入「今日头条发布」入口（幂等，未命中锚点时原样返回）。"""
    if not html or 'data-toutiao-nav="1"' in html or 'href="/toutiao"' in html:
        return html
    patched, count = _NAV_ANCHOR_RE.subn(r"\1" + _NAV_INJECT_HTML, html, count=1)
    if count == 0:
        _log.warning("今日头条侧边栏入口未命中 data-tab=\"publish\" 锚点，保留原首页 HTML（可直访 /toutiao）")
        return html
    return patched


class _ToutiaoNavAsgiMiddleware:
    """纯 ASGI 零开销中间件：仅拦截 GET / 的 text/html 响应以注入侧边栏入口。"""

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
                    patched_bytes = inject_toutiao_nav_link(raw.decode("utf-8")).encode("utf-8")
                except Exception as exc:
                    _log.warning("今日头条侧边栏注入失败（已回退原始响应）: %r", exc)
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


def install_toutiao_plugin(app: FastAPI) -> None:
    """幂等地将今日头条发布扩展挂载到 CreatorHub FastAPI 实例。"""
    if getattr(app.state, "_toutiao_plugin_installed", False):
        return

    init_store()
    app.include_router(toutiao_router)

    orig_lifespan = getattr(app.router, "lifespan_context", None)
    if callable(orig_lifespan):
        @asynccontextmanager
        async def _toutiao_lifespan(target_app: FastAPI):
            init_store()
            try:
                recovered = recover_interrupted_jobs()
                if recovered:
                    _log.info("今日头条扩展已恢复中断任务: %d", recovered)
            except Exception as exc:
                _log.warning("今日头条中断任务恢复跳过: %r", exc)
            async with orig_lifespan(target_app) as state:
                toutiao_worker.ensure_started()
                try:
                    yield state
                finally:
                    await toutiao_worker.shutdown()

        app.router.lifespan_context = _toutiao_lifespan

    app.add_middleware(_ToutiaoNavAsgiMiddleware)
    app.state._toutiao_plugin_installed = True
