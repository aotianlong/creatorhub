"""Gemini (gemini.google.com) 网页图片 / 视频生成浏览器自动化引擎。

复用 CreatorHub 的 BrowserManager + 持久化 Profile 与代理配置：
- 有头窗口人工登录 Google 账号后复用会话（绝不自动登录/绕过验证，遇验证交由用户在窗口处理）；
- 图片：文生图 / 图生图（Nano Banana，Tools → Create images）；
- 视频：文生视频 / 图生视频（Veo，Tools → Create videos）；
- 支持通过 data/grok/gemini_selectors.json 热覆写选择器应对页面改版。

产物保存在 media/grok/job_<id>/，图片为 gemini_<id>_<ts>.png|jpg|webp，视频为 .mp4。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.browser.human_interaction import (
    DEFAULT_HUMAN_ENGINE,
    human_click_first,
    human_fill_first,
    human_wait,
)
from app.browser.manager import BrowserManager

from .browser_automation import (
    GrokGenerationResult,
    _MP4_URL_RE,
    _body_text_lower,
    _collect_dom_video_urls,
    _detect_human_verification,
    _download_video_to_file,
    _dump_debug,
    _extract_mp4_urls_from_obj,
    _goto_with_retry,
    _has_visible_any,
    _notify_stage,
    _probe_and_thumbnail,
    _wait_for_manual_verification,
    _wait_for_prompt_ready,
)
from .store import build_grok_identity, grok_data_dir, grok_media_dir, is_image_mode

GEMINI_HOME_URL = "https://gemini.google.com/app"

_log = logging.getLogger("creatorhub.gemini.browser")

_DEFAULT_GEMINI_SELECTORS: dict[str, tuple[str, ...]] = {
    "prompt_input": (
        'rich-textarea div.ql-editor[contenteditable="true"]',
        'div.ql-editor[contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"][aria-label*="prompt" i]',
        'textarea[aria-label*="prompt" i]',
        'div[contenteditable="true"]',
    ),
    "tools_button": (
        'button:has-text("Tools")',
        'button[aria-label*="Tools" i]',
        'button:has-text("工具")',
    ),
    "image_tool": (
        '[role="menuitem"]:has-text("Create images")',
        '[role="menuitem"]:has-text("Create image")',
        'button:has-text("Create images")',
        'button:has-text("Create image")',
        'button:has-text("Image")',
        '[role="menuitem"]:has-text("生成图片")',
        'button:has-text("生成图片")',
        'button:has-text("制作图片")',
    ),
    "video_tool": (
        '[role="menuitem"]:has-text("Create videos")',
        '[role="menuitem"]:has-text("Create video")',
        'button:has-text("Create videos")',
        'button:has-text("Create video")',
        'button:has-text("Veo")',
        'button:has-text("Video")',
        '[role="menuitem"]:has-text("生成视频")',
        'button:has-text("生成视频")',
        'button:has-text("制作视频")',
    ),
    "upload_menu": (
        'button[aria-label*="Open upload file menu" i]',
        'button[aria-label*="Upload" i]',
        'button[aria-label*="Add files" i]',
        'button[aria-label*="上传"]',
        'button[aria-label*="Add" i][aria-haspopup]',
    ),
    "upload_files_item": (
        '[role="menuitem"]:has-text("Upload files")',
        '[role="menuitem"]:has-text("Upload file")',
        'button:has-text("Upload files")',
        '[role="menuitem"]:has-text("上传文件")',
    ),
    "file_input": (
        'input[type="file"][accept*="image" i]',
        'input[type="file"]',
    ),
    "submit_button": (
        'button[aria-label*="Send message" i]',
        'button.send-button',
        'button[aria-label*="Submit" i]',
        'button[aria-label*="发送"]',
        'button:has-text("Send")',
    ),
    "generated_image": (
        'model-response img[src*="googleusercontent"]',
        'generated-image img',
        'single-image img',
        'img.image.loaded',
        'message-content img[src*="googleusercontent"]',
    ),
    "download_button": (
        'button[aria-label*="Download" i]',
        'a[aria-label*="Download" i]',
        'a[download]',
        'button:has-text("Download")',
        'button[aria-label*="下载"]',
    ),
}

_GEMINI_LOGIN_URL_PARTS = (
    "accounts.google.com",
    "/signin",
    "/ServiceLogin",
)
_GEMINI_LOGIN_PROMPT_KW = (
    "sign in to continue",
    "sign in with your google account",
    "登录以继续",
)
_GEMINI_ERROR_KW = (
    "can't generate",
    "cannot generate",
    "couldn't generate",
    "unable to generate",
    "i can't create",
    "i can’t create",
    "i can't help with that",
    "violates",
    "not available in your country",
    "isn't available in your country",
    "reached your limit",
    "daily limit",
    "try again later",
    "something went wrong",
    "无法生成",
    "已达到",
)
_MIN_IMAGE_BYTES = 8_000


def load_gemini_selectors(key: str) -> tuple[str, ...]:
    """合并 data/grok/gemini_selectors.json（可选用户覆写）与内置选择器。"""
    defaults = _DEFAULT_GEMINI_SELECTORS.get(key, ())
    override_file = grok_data_dir() / "gemini_selectors.json"
    if not override_file.is_file():
        return defaults
    try:
        raw = json.loads(override_file.read_text(encoding="utf-8"))
        custom = raw.get(key) if isinstance(raw, dict) else None
        if isinstance(custom, list) and custom:
            merged: list[str] = []
            seen: set[str] = set()
            for item in [*custom, *defaults]:
                s = str(item or "").strip()
                if s and s not in seen:
                    seen.add(s)
                    merged.append(s)
            return tuple(merged)
    except Exception as exc:
        _log.warning("读取 data/grok/gemini_selectors.json 失败（使用默认选择器）: %r", exc)
    return defaults


def _target_gemini_url(account: dict[str, Any]) -> str:
    custom = str(account.get("entry_url") or account.get("effective_entry_url") or "").strip()
    if custom.startswith(("http://", "https://")):
        return custom
    return GEMINI_HOME_URL


async def _conversation_text_lower(page) -> str:
    """只取主对话区域文本；避免侧边栏历史会话标题（如「无法生成视频」）误命中错误关键词。"""
    for sel in ("main", '[role="main"]', "model-response"):
        try:
            loc = page.locator(sel).last if sel == "model-response" else page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                text = await loc.inner_text()
                if text and text.strip():
                    return text.lower()
        except Exception:
            continue
    return await _body_text_lower(page)


async def _start_new_gemini_chat(page) -> bool:
    """点击「发起新对话」新开对话，隔离历史上下文。"""
    for sel in (
        'button:has-text("发起新对话")',
        'a:has-text("发起新对话")',
        'button[aria-label*="新对话"]',
        'button[aria-label*="New chat" i]',
        'a[aria-label*="New chat" i]',
        'button:has-text("New chat")',
        'a:has-text("New chat")',
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                await DEFAULT_HUMAN_ENGINE.click_locator(loc, page=page, timeout=3000)
                await human_wait(page, 1500)
                return True
        except Exception:
            continue
    return False


async def _is_gemini_logged_in(page, ctx) -> tuple[bool, str]:
    url_l = str(getattr(page, "url", "") or "").lower()
    if any(part.lower() in url_l for part in _GEMINI_LOGIN_URL_PARTS):
        return False, "当前处于 Google 登录页，请先完成登录"

    verify = await _detect_human_verification(page)
    if verify:
        return False, f"needs_verify:{verify}"

    body_l = await _body_text_lower(page)
    if any(k in body_l for k in ("isn't available in your country", "not available in your country")):
        return False, "当前代理出口地区暂不支持 Gemini，请将代理切换到支持地区"
    if any(k in body_l for k in _GEMINI_LOGIN_PROMPT_KW):
        return False, "页面要求登录 Google 账号，请先完成登录"

    has_prompt = await _has_visible_any(page, load_gemini_selectors("prompt_input"))
    try:
        sign_in = page.locator('a[href*="accounts.google.com/ServiceLogin"], a:has-text("Sign in")').first
        if await sign_in.count() and await sign_in.is_visible():
            return False, "页面显示「Sign in」按钮，请先登录 Google 账号"
    except Exception:
        pass

    has_cookie = False
    try:
        cookies = await ctx.cookies(["https://gemini.google.com", "https://accounts.google.com", "https://www.google.com"])
        has_cookie = any(
            str(c.get("name") or "") in {"SID", "__Secure-1PSID", "__Secure-3PSID", "SAPISID"} and c.get("value")
            for c in cookies
        )
    except Exception:
        pass

    if has_cookie and has_prompt:
        return True, "已登录 Gemini (gemini.google.com)"
    if has_cookie:
        return True, "已检测到 Google 登录态"
    if has_prompt and "gemini.google.com" in url_l:
        return True, "已进入 Gemini 对话界面"
    return False, "未检测到已登录的 Gemini 界面"


async def open_gemini_login_window(mgr: BrowserManager, account: dict[str, Any]) -> tuple[Any, Any]:
    identity = build_grok_identity(account)
    ctx = await mgr.open_headed(identity, foreground=True)
    pages = list(getattr(ctx, "pages", ()) or ())
    page = pages[0] if pages else await ctx.new_page()
    target_url = _target_gemini_url(account)
    try:
        await _goto_with_retry(page, target_url, wait_until="commit", timeout=25000)
    except Exception as exc:
        _log.warning("打开 %s 初始加载超时（窗口保持打开供手动操作）: %r", target_url, exc)
    return ctx, page


async def check_gemini_login_status(
    mgr: BrowserManager,
    account: dict[str, Any],
    *,
    existing_ctx: Any = None,
    close_after: bool = False,
) -> tuple[bool, str, str]:
    identity = build_grok_identity(account)
    ctx = existing_ctx
    opened_here = False
    if ctx is None:
        ctx = await mgr.open_headed(identity, foreground=False)
        opened_here = True
    try:
        pages = [p for p in (getattr(ctx, "pages", ()) or ()) if not p.is_closed()]
        page = next(
            (p for p in pages if any(h in str(getattr(p, "url", "") or "").lower() for h in ("gemini.google.com", "accounts.google.com"))),
            None,
        )
        if page is None:
            page = pages[0] if pages else await ctx.new_page()
            await _goto_with_retry(page, _target_gemini_url(account), wait_until="domcontentloaded", timeout=45000)
            await human_wait(page, 2500)
        ok, detail = await _is_gemini_logged_in(page, ctx)
        if ok:
            return True, "logged_in", detail
        if detail.startswith("needs_verify:"):
            return False, "needs_verify", detail.split(":", 1)[1]
        return False, "pending", detail
    finally:
        if close_after and opened_here:
            try:
                await ctx.close()
            except Exception:
                pass


async def _select_gemini_tool(page, key: str) -> bool:
    """Tools 菜单 → 选择 Create images / Create videos（找不到时返回 False，由提示词前缀兜底）。"""
    # 部分界面工具直接以芯片形式展示
    if await human_click_first(page, load_gemini_selectors(key), timeout=1500):
        await human_wait(page, 600)
        return True
    if await human_click_first(page, load_gemini_selectors("tools_button"), timeout=2500):
        await human_wait(page, 700)
        if await human_click_first(page, load_gemini_selectors(key), timeout=2500):
            await human_wait(page, 600)
            return True
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
    return False


async def _upload_gemini_reference_image(page, image_path: str) -> bool:
    resolved = str(Path(image_path).resolve())

    async def _try_inputs() -> bool:
        for sel in load_gemini_selectors("file_input"):
            try:
                loc = page.locator(sel)
                for idx in range(min(await loc.count(), 5)):
                    cand = loc.nth(idx)
                    acc = str(await cand.get_attribute("accept") or "").lower()
                    if "video" in acc and "image" not in acc:
                        continue
                    await cand.set_input_files(resolved, timeout=10000)
                    await human_wait(page, 2000)
                    return True
            except Exception:
                continue
        return False

    if await _try_inputs():
        return True
    try:
        async with page.expect_file_chooser(timeout=7000) as fc_info:
            if not await human_click_first(page, load_gemini_selectors("upload_menu"), timeout=3000):
                raise RuntimeError("未找到 Gemini 上传按钮")
            await human_wait(page, 500)
            await human_click_first(page, load_gemini_selectors("upload_files_item"), timeout=3000)
        chooser = await fc_info.value
        await chooser.set_files(resolved)
        await human_wait(page, 2000)
        return True
    except Exception as exc:
        _log.warning("Gemini 参考图上传未命中: %r", exc)
        return await _try_inputs()


async def _fill_gemini_prompt_and_submit(page, prompt: str) -> bool:
    prompt_sels = load_gemini_selectors("prompt_input")
    filled = bool(await human_fill_first(page, prompt_sels, prompt, clear=True, timeout=5000))
    if not filled:
        for sel in prompt_sels:
            try:
                loc = page.locator(sel).first
                if await loc.count() and await loc.is_visible():
                    await loc.click(timeout=3000)
                    await page.keyboard.insert_text(prompt)
                    filled = True
                    break
            except Exception:
                continue
    if not filled:
        return False
    await human_wait(page, 800)

    for sel in load_gemini_selectors("submit_button"):
        try:
            loc = page.locator(sel)
            for idx in range(await loc.count() - 1, -1, -1):
                cand = loc.nth(idx)
                if not await cand.is_visible():
                    continue
                if str(await cand.get_attribute("aria-disabled") or "").lower() == "true":
                    continue
                await DEFAULT_HUMAN_ENGINE.click_locator(cand, page=page, timeout=3000)
                return True
        except Exception:
            continue
    try:
        await page.keyboard.press("Enter")
        return True
    except Exception:
        return False


async def _collect_generated_image_urls(page) -> list[str]:
    """收集页面上已渲染的生成图（过滤头像/图标等小图），按出现顺序返回 src。"""
    try:
        return list(
            await page.evaluate(
                """(selectors) => {
                    const out = [];
                    const seen = new Set();
                    for (const sel of selectors) {
                        let nodes = [];
                        try { nodes = document.querySelectorAll(sel); } catch (e) { continue; }
                        for (const img of nodes) {
                            const src = img.currentSrc || img.src || '';
                            if (!src || seen.has(src) || src.startsWith('data:image/svg')) continue;
                            if (!img.complete || (img.naturalWidth || 0) < 256) continue;
                            seen.add(src);
                            out.push(src);
                        }
                    }
                    return out;
                }""",
                list(load_gemini_selectors("generated_image")),
            )
            or []
        )
    except Exception:
        return []


def _full_size_variants(src: str) -> list[str]:
    """googleusercontent 图片尾部 =sNNN 控制尺寸，优先尝试原图 =s0。"""
    variants: list[str] = []
    if "googleusercontent.com" in src:
        m = re.search(r"=[sw]\d+[^/?#]*$", src)
        if m:
            variants.append(src[: m.start()] + "=s0")
        elif "=" not in src.rsplit("/", 1)[-1]:
            variants.append(src + "=s0")
    variants.append(src)
    return variants


def _ext_from(ctype: str, data: bytes) -> str:
    ctype = (ctype or "").lower()
    if data[:8] == b"\x89PNG\r\n\x1a\n" or "png" in ctype:
        return ".png"
    if data[:3] == b"\xff\xd8\xff" or "jpeg" in ctype or "jpg" in ctype:
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" or "webp" in ctype:
        return ".webp"
    return ".png"


async def _download_image_bytes(page, ctx, src: str) -> tuple[bytes, str]:
    for url in _full_size_variants(src):
        if url.startswith(("http://", "https://")):
            try:
                resp = await ctx.request.get(url, headers={"Referer": "https://gemini.google.com/"}, timeout=60000)
                if resp.ok:
                    data = await resp.body()
                    if len(data) >= _MIN_IMAGE_BYTES:
                        return data, str(resp.headers.get("content-type") or "")
            except Exception as exc:
                _log.warning("Gemini 图片 ctx.request 下载失败: %r", exc)
        try:  # blob: / 需页面上下文的地址
            result = await page.evaluate(
                """async (url) => {
                    const res = await fetch(url, { credentials: 'include' });
                    if (!res.ok) return null;
                    const blob = await res.blob();
                    const b64 = await new Promise((resolve) => {
                        const fr = new FileReader();
                        fr.onloadend = () => resolve(String(fr.result).split(',')[1] || '');
                        fr.readAsDataURL(blob);
                    });
                    return { b64, type: blob.type };
                }""",
                url,
            )
            if result and result.get("b64"):
                import base64

                data = base64.b64decode(result["b64"])
                if len(data) >= _MIN_IMAGE_BYTES:
                    return data, str(result.get("type") or "")
        except Exception as exc:
            _log.warning("Gemini 图片页面内 fetch 失败: %r", exc)
    return b"", ""


async def generate_gemini_media(
    mgr: BrowserManager,
    account: dict[str, Any],
    *,
    job_id: int,
    mode: str = "text_to_image",
    prompt: str = "",
    image_path: str = "",
    aspect_ratio: str = "",
    duration_seconds: int = 0,
    resolution: str = "",
    video_preset: str = "",
    timeout_seconds: int = 300,
    on_stage: Callable[[str], object | Awaitable[object]] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> GrokGenerationResult:
    """在 gemini.google.com 生成图片或视频并保存到本地。"""
    want_image = is_image_mode(mode)
    kind_zh = "图片" if want_image else "视频"
    identity = build_grok_identity(account)
    await _notify_stage(on_stage, "正在打开 Gemini 持久化浏览器…")
    ctx = await mgr.open_headed(identity, foreground=True)
    page = await ctx.new_page()

    captured_video_urls: list[str] = []
    existing_video_urls: set[str] = set()
    listening = {"enabled": False}

    async def _on_response(response):
        if want_image or not listening["enabled"]:
            return
        try:
            url = str(getattr(response, "url", "") or "")
            if not url or url in existing_video_urls:
                return
            if int(getattr(response, "status", 200) or 200) >= 400:
                return
            headers = {str(k).lower(): str(v).lower() for k, v in (getattr(response, "headers", {}) or {}).items()}
            ctype = headers.get("content-type", "")
            if ctype.startswith("video/") or _MP4_URL_RE.match(url):
                clen = int(headers["content-length"]) if str(headers.get("content-length") or "").isdigit() else 0
                if (clen == 0 or clen >= 20_000) and url not in captured_video_urls:
                    captured_video_urls.append(url)
                return
            if "json" in ctype and "google" in url:
                try:
                    found: list[str] = []
                    _extract_mp4_urls_from_obj(await response.json(), found)
                    for u in found:
                        if u not in existing_video_urls and u not in captured_video_urls:
                            captured_video_urls.append(u)
                except Exception:
                    pass
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        target_url = _target_gemini_url(account)
        await _notify_stage(on_stage, f"正在打开 {target_url} …")
        await _goto_with_retry(page, target_url, wait_until="domcontentloaded", timeout=45000)
        await human_wait(page, 3000)

        verify_err = await _wait_for_manual_verification(
            page, on_stage=on_stage, cancel_event=cancel_event, max_wait_seconds=90
        )
        if verify_err:
            snap = await _dump_debug(page, f"gemini_verify_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error=verify_err,
                debug_snapshot=snap,
                account_status="needs_verify" if verify_err.startswith("needs_verify:") else "",
            )

        logged_in, login_detail = await _is_gemini_logged_in(page, ctx)
        if not logged_in:
            snap = await _dump_debug(page, f"gemini_loggedout_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error=f"logged_out:Gemini 账号未登录（{login_detail}），请先点击「打开浏览器登录」完成登录",
                debug_snapshot=snap,
                account_status="expired",
            )

        await _notify_stage(on_stage, "正在等待 Gemini 对话界面渲染完成…")
        if not await _wait_for_prompt_ready(
            page, load_gemini_selectors("prompt_input"), timeout_seconds=35, cancel_event=cancel_event
        ):
            snap = await _dump_debug(page, f"gemini_no_prompt_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error="Gemini 页面加载超时，未渲染出提示词输入框（已保存诊断快照）",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        await _notify_stage(on_stage, "正在新开一个 Gemini 对话，隔离历史上下文…")
        if await _start_new_gemini_chat(page):
            await _notify_stage(on_stage, "已新开对话，历史会话内容不会串入本次生成")
        else:
            _log.warning("未找到 Gemini 新建对话按钮（job #%s），沿用当前对话", job_id)

        existing_images = set(await _collect_generated_image_urls(page))
        for u in await _collect_dom_video_urls(page):
            existing_video_urls.add(u)

        if image_path:
            await _notify_stage(on_stage, "正在上传参考图到 Gemini…")
            if not await _upload_gemini_reference_image(page, image_path):
                snap = await _dump_debug(page, f"gemini_upload_{job_id}")
                return GrokGenerationResult(
                    ok=False,
                    error="未找到 Gemini 参考图上传控件，请检查页面是否改版（已保存诊断快照）",
                    debug_snapshot=snap,
                    account_status="logged_in",
                )

        await _notify_stage(on_stage, f"正在选择 Gemini「{'Create images' if want_image else 'Create videos'}」工具…")
        tool_ok = await _select_gemini_tool(page, "image_tool" if want_image else "video_tool")

        final_prompt = str(prompt or "").strip()
        if not final_prompt:
            final_prompt = "Edit this image with a subtle creative enhancement." if want_image else "Animate this image with natural, gentle motion."
        if aspect_ratio:
            final_prompt += f" Aspect ratio {aspect_ratio}."
        if not want_image and duration_seconds > 0:
            final_prompt += f" Duration about {duration_seconds} seconds."
        if not tool_ok:
            final_prompt = ("Generate an image: " if want_image else "Generate a video: ") + final_prompt

        listening["enabled"] = True
        await _notify_stage(on_stage, f"正在提交 Gemini {kind_zh}生成请求…")
        if not await _fill_gemini_prompt_and_submit(page, final_prompt):
            snap = await _dump_debug(page, f"gemini_submit_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error="未找到 Gemini 提示词输入框或发送按钮（已保存诊断快照）",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        await _notify_stage(on_stage, f"已提交，正在等待 Gemini 生成{kind_zh}…")
        default_timeout = 240 if want_image else 600
        deadline = asyncio.get_running_loop().time() + max(60, int(timeout_seconds or default_timeout))
        chosen = ""
        poll = 0
        while asyncio.get_running_loop().time() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return GrokGenerationResult(ok=False, error="任务已取消", account_status="logged_in")

            if await _detect_human_verification(page):
                verify_err = await _wait_for_manual_verification(
                    page, on_stage=on_stage, cancel_event=cancel_event, max_wait_seconds=90
                )
                if verify_err:
                    snap = await _dump_debug(page, f"gemini_verify_mid_{job_id}")
                    return GrokGenerationResult(
                        ok=False, error=verify_err, debug_snapshot=snap, account_status="needs_verify"
                    )

            if want_image:
                fresh = [u for u in await _collect_generated_image_urls(page) if u not in existing_images]
                if fresh:
                    await human_wait(page, 2500)  # 等待渐进式渲染完成后取最新一张
                    fresh = [u for u in await _collect_generated_image_urls(page) if u not in existing_images]
                    chosen = fresh[-1] if fresh else ""
                    if chosen:
                        break
            else:
                if captured_video_urls:
                    chosen = captured_video_urls[-1]
                    break
                for u in await _collect_dom_video_urls(page):
                    if u not in existing_video_urls:
                        chosen = u
                        break
                if chosen:
                    break

            if poll >= 3:
                body_l = await _conversation_text_lower(page)
                progressing = any(
                    k in body_l for k in ("正在生成视频", "正在创建", "generating video", "creating your video")
                )
                if progressing:
                    if poll % 6 == 0:
                        await _notify_stage(on_stage, "Gemini (Veo) 正在生成视频，请稍候…")
                else:
                    for kw in _GEMINI_ERROR_KW:
                        if kw in body_l:
                            snap = await _dump_debug(page, f"gemini_rejected_{job_id}")
                            return GrokGenerationResult(
                                ok=False,
                                error=f"Gemini 页面提示生成受限或不可用（命中：{kw}），请检查地区代理、账号额度或提示词",
                                debug_snapshot=snap,
                                account_status="logged_in",
                            )
            poll += 1
            await human_wait(page, 2500)

        if not chosen:
            snap = await _dump_debug(page, f"gemini_timeout_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error=f"等待 Gemini 生成{kind_zh}超时（已等待 {timeout_seconds} 秒），已保存诊断快照",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        await human_wait(page, 1500)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        job_dir = grok_media_dir() / f"job_{job_id}"
        job_dir.mkdir(parents=True, exist_ok=True)

        if want_image:
            await _notify_stage(on_stage, "Gemini 图片已生成，正在下载原图…")
            data, ctype = await _download_image_bytes(page, ctx, chosen)
            if not data:
                snap = await _dump_debug(page, f"gemini_img_download_{job_id}")
                return GrokGenerationResult(
                    ok=False,
                    source_video_url=chosen,
                    error="已检测到 Gemini 生成图片，但下载到本地失败",
                    debug_snapshot=snap,
                    account_status="logged_in",
                )
            dest = (job_dir / f"gemini_{job_id}_{stamp}{_ext_from(ctype, data)}").resolve()
            dest.write_bytes(data)
            width = height = 0
            try:
                from PIL import Image  # 可选依赖

                with Image.open(dest) as im:
                    width, height = im.size
            except Exception:
                pass
            await _notify_stage(on_stage, f"Gemini 图片已保存（{len(data) / 1024:.0f} KB）")
            return GrokGenerationResult(
                ok=True,
                output_path=str(dest),
                thumb_path=str(dest),
                source_video_url=chosen,
                file_size=len(data),
                video_width=width,
                video_height=height,
                account_status="logged_in",
            )

        await _notify_stage(on_stage, "Gemini 视频已生成，正在下载 MP4 到本地…")
        dest_mp4 = (job_dir / f"gemini_{job_id}_{stamp}.mp4").resolve()
        thumb_jpg = (job_dir / f"gemini_{job_id}_{stamp}.jpg").resolve()
        dl_ok, dl_method = await _download_video_to_file(
            page,
            ctx,
            chosen,
            dest_mp4,
            referer="https://gemini.google.com/",
            download_selectors=load_gemini_selectors("download_button"),
        )
        if not dl_ok or not dest_mp4.is_file():
            snap = await _dump_debug(page, f"gemini_download_{job_id}")
            return GrokGenerationResult(
                ok=False,
                source_video_url=chosen,
                error=f"已检测到 Gemini 生成视频，但下载到本地失败（{dl_method}）",
                debug_snapshot=snap,
                account_status="logged_in",
            )
        file_size = dest_mp4.stat().st_size
        duration, width, height, saved_thumb = await asyncio.to_thread(_probe_and_thumbnail, dest_mp4, thumb_jpg)
        await _notify_stage(on_stage, f"Gemini 视频已保存（{file_size / (1024 * 1024):.1f} MB，方式：{dl_method}）")
        return GrokGenerationResult(
            ok=True,
            output_path=str(dest_mp4),
            thumb_path=saved_thumb,
            source_video_url=chosen,
            file_size=file_size,
            video_duration=duration,
            video_width=width,
            video_height=height,
            account_status="logged_in",
        )
    except asyncio.CancelledError:
        return GrokGenerationResult(ok=False, error="任务已取消", account_status="logged_in")
    except Exception as exc:
        snap = await _dump_debug(page, f"gemini_exception_{job_id}")
        return GrokGenerationResult(ok=False, error=f"Gemini 生成{kind_zh}异常: {exc!r}", debug_snapshot=snap)
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass
        try:
            await page.close()
        except Exception:
            pass
