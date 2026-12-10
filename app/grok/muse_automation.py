"""Muse (muse.ai) 网页视频生成浏览器自动化引擎。

复用 CreatorHub 的 BrowserManager + 持久化 Profile 与代理配置：
- 有头窗口人工登录 Muse (Meta) 账号后复用会话；
- 遇到安全检查或人机验证时绝不自动绕过，交由用户在可见浏览器窗口人工处理；
- 支持文生视频、图生视频与 3 层 MP4 下载兜底；
- 支持通过 data/grok/muse_selectors.json 热覆写选择器应对 muse.ai 页面改版。
"""
from __future__ import annotations

import asyncio
import hashlib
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
    _aspect_ratio_aliases,
    _body_text_lower,
    _collect_dom_video_urls,
    _detect_human_verification,
    _download_video_to_file,
    _dump_debug,
    _extract_mp4_urls_from_obj,
    _goto_with_retry,
    _has_visible_any,
    _notify_stage,
    _orientation_kind,
    _probe_and_thumbnail,
    _verify_video_orientation,
    _wait_for_manual_verification,
    _wait_for_prompt_ready,
)
from .store import build_grok_identity, grok_data_dir, grok_media_dir

MUSE_HOME_URL = "https://muse.ai/"
MUSE_MEDIA_URL = "https://muse.ai/"

_log = logging.getLogger("creatorhub.muse.browser")

_DEFAULT_MUSE_SELECTORS: dict[str, tuple[str, ...]] = {
    "create_nav": (
        'a[href*="/media"]',
        'a[href*="/create"]',
        'a[href*="/imagine"]',
        'a[href*="/vibes"]',
        'button:has-text("Create")',
        'button:has-text("Media")',
        'button:has-text("Vibes")',
        'button:has-text("Imagine")',
        'a:has-text("Create")',
        'a:has-text("Media")',
        'a:has-text("Vibes")',
        'a:has-text("Imagine")',
    ),
    "prompt_input": (
        'div[contenteditable="true"][aria-label*="Describe" i]',
        'div[contenteditable="true"][aria-label*="Create" i]',
        'div[contenteditable="true"][aria-label*="Imagine" i]',
        'div[contenteditable="true"][aria-label*="Ask Meta AI" i]',
        'div[contenteditable="true"][aria-label*="video" i]',
        'div[contenteditable="true"][role="textbox"]',
        'textarea[placeholder*="Describe" i]',
        'textarea[placeholder*="Imagine" i]',
        'textarea[placeholder*="video" i]',
        'textarea[placeholder*="Ask Meta AI" i]',
        'textarea[placeholder*="描述"]',
        'div[contenteditable="true"]',
        'textarea',
    ),
    "video_mode_trigger": (
        'button[role="tab"]:has-text("Video")',
        'button[role="tab"]:has-text("Muse Video")',
        'button[role="tab"]:has-text("Animate")',
        'button[role="tab"]:has-text("视频")',
        'button:has-text("Video")',
        'button:has-text("Muse Video")',
        'button:has-text("Create video")',
        'button:has-text("Generate video")',
        'button:has-text("视频")',
        '[role="menuitem"]:has-text("Video")',
        '[role="option"]:has-text("Video")',
        '[aria-label*="Video" i]',
    ),
    "settings_trigger": (
        'button[aria-label*="Aspect" i]',
        'button[aria-label*="Ratio" i]',
        'button[aria-label*="Settings" i]',
        'button[aria-label*="Options" i]',
        'button[aria-label*="Duration" i]',
        'button[aria-label*="Resolution" i]',
        'button:has-text("16:9")',
        'button:has-text("9:16")',
        'button:has-text("1:1")',
    ),
    "file_input": (
        'input[type="file"][accept*="image" i]',
        'input[type="file"]',
    ),
    "attach_button": (
        'button[aria-label*="Add image" i]',
        'button[aria-label*="Upload" i]',
        'button[aria-label*="Attach" i]',
        'button[aria-label*="Media" i]',
        'button[aria-label*="Photo" i]',
        'button[aria-label*="上传"]',
        'button:has-text("Upload")',
        'button:has-text("Add image")',
    ),
    "submit_button": (
        'button[aria-label*="Generate" i]',
        'button[aria-label*="Create" i]',
        'button[aria-label*="Animate" i]',
        'button[aria-label*="Send" i]',
        'button[aria-label*="Submit" i]',
        'button:has-text("Generate")',
        'button:has-text("Create")',
        'button:has-text("Animate")',
        'button:has-text("生成")',
        'button[type="submit"]',
    ),
    "animate_from_image": (
        'button:has-text("Animate")',
        'button:has-text("Make video")',
        'button:has-text("Turn into video")',
        'button:has-text("生成视频")',
        'button[aria-label*="Animate" i]',
    ),
    "download_button": (
        'button[aria-label*="Download" i]',
        'a[aria-label*="Download" i]',
        'a[download]',
        'button:has-text("Download")',
        'button:has-text("下载")',
    ),
}

_MUSE_LOGIN_URL_PARTS = (
    "/login",
    "/signin",
    "auth.meta.com",
    "facebook.com/login",
    "instagram.com/accounts/login",
    "/checkpoint",
)
_MUSE_LOGIN_PROMPT_KW = (
    "log in or create an account",
    "mobile number or email",
    "log in with facebook",
    "log in with instagram",
    "continue with facebook",
    "continue with instagram",
    "log in to meta ai",
    "sign in to meta ai",
    "create a meta account",
)
_MUSE_ERROR_KW = (
    "isn't available yet in your country",
    "not available yet in your country",
    "not available in your country",
    "not available in your region",
    "cannot generate",
    "can't generate",
    "couldn't generate",
    "violates our",
    "against our community",
    "rate limit",
    "too many requests",
    "try again later",
    "reached your limit",
)


def load_muse_selectors(key: str) -> tuple[str, ...]:
    """合并 data/grok/muse_selectors.json（可选用户覆写）与内置 Meta AI 选择器。"""
    defaults = _DEFAULT_MUSE_SELECTORS.get(key, ())
    override_file = grok_data_dir() / "muse_selectors.json"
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
        _log.warning("读取 data/grok/muse_selectors.json 失败（使用默认选择器）: %r", exc)
    return defaults


def _target_muse_url(account: dict[str, Any]) -> str:
    custom = str(account.get("entry_url") or account.get("effective_entry_url") or "").strip()
    if custom.startswith(("http://", "https://")):
        return custom
    return MUSE_MEDIA_URL


async def _is_muse_logged_in(page, ctx) -> tuple[bool, str]:
    url_l = str(getattr(page, "url", "") or "").lower()
    if any(part in url_l for part in _MUSE_LOGIN_URL_PARTS):
        return False, "当前处于 Meta 登录/验证页"

    verify = await _detect_human_verification(page)
    if verify:
        return False, f"needs_verify:{verify}"

    body_l = await _body_text_lower(page)
    if any(
        k in body_l
        for k in (
            "isn't available yet in your country",
            "not available yet in your country",
            "not available in your country",
            "not available in your region",
        )
    ):
        return False, "当前代理出口地区暂不支持 Meta AI（页面提示 Meta AI isn't available yet in your country），请将代理切换到美国等支持地区"

    has_auth_cookie = False
    try:
        cookies = await ctx.cookies(
            ["https://muse.ai", "https://www.muse.ai", "https://auth.meta.com", "https://www.meta.ai"]
        )
        for c in cookies:
            name = str(c.get("name") or "").lower()
            val = str(c.get("value") or "")
            if val and (name in {"abra_sess", "c_user", "xs", "ds_user_id", "muse_sess"} or "sess" in name or "auth" in name):
                has_auth_cookie = True
                break
    except Exception:
        pass

    if any(kw in body_l for kw in _MUSE_LOGIN_PROMPT_KW):
        return False, "页面显示 Muse 登录表单（Log in or create an account），请先完成登录"

    has_prompt = await _has_visible_any(page, load_muse_selectors("prompt_input"))
    if has_auth_cookie and has_prompt:
        return True, "已登录 Muse (muse.ai)"
    if has_auth_cookie:
        return True, "已检测到 Muse (muse.ai) 登录态"
    try:
        login_btn = page.locator('button:has-text("Log in"), a:has-text("Log in"), button:has-text("Sign in")').first
        if await login_btn.count() and await login_btn.is_visible() and not has_auth_cookie:
            return False, "页面显示「Log in」按钮，请先完成登录"
    except Exception:
        pass
    if has_prompt:
        return True, "已进入 Muse (muse.ai) 创作界面"
    return False, "未检测到已登录的 Muse (muse.ai) 创作界面"


async def open_muse_login_window(mgr: BrowserManager, account: dict[str, Any]) -> tuple[Any, Any]:
    """打开有头浏览器窗口跳转到 muse.ai，供用户手动登录。"""
    identity = build_grok_identity(account)
    ctx = await mgr.open_headed(identity, foreground=True)
    pages = list(getattr(ctx, "pages", ()) or ())
    page = pages[0] if pages else await ctx.new_page()
    target_url = _target_muse_url(account)
    try:
        await _goto_with_retry(page, target_url, wait_until="commit", timeout=25000)
    except Exception as exc:
        _log.warning("打开 %s 初始加载超时（窗口保持打开供手动操作）: %r", target_url, exc)
    return ctx, page


async def check_muse_login_status(
    mgr: BrowserManager,
    account: dict[str, Any],
    *,
    existing_ctx: Any = None,
    close_after: bool = False,
) -> tuple[bool, str, str]:
    """检测账号在 meta.ai 的登录状态，返回 (logged_in, status, detail)。"""
    identity = build_grok_identity(account)
    ctx = existing_ctx
    opened_here = False
    if ctx is None:
        ctx = await mgr.open_headed(identity, foreground=False)
        opened_here = True
    try:
        pages = [p for p in (getattr(ctx, "pages", ()) or ()) if not p.is_closed()]
        page = next(
            (
                p
                for p in pages
                if any(h in str(getattr(p, "url", "") or "").lower() for h in ("muse.ai", "meta.ai"))
            ),
            None,
        )
        if page is None:
            page = pages[0] if pages else await ctx.new_page()
            try:
                await _goto_with_retry(page, _target_muse_url(account), wait_until="commit", timeout=30000)
            except Exception as exc:
                _log.warning("登录检测导航超时（继续检查登录态）: %r", exc)
            await human_wait(page, 2500)
        ok, detail = await _is_muse_logged_in(page, ctx)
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


async def _ensure_muse_create_view(page) -> None:
    """若当前页面未看到创作输入框，尝试点击 Create / Media / Vibes 入口。"""
    if await _has_visible_any(page, load_muse_selectors("prompt_input")):
        return
    if await human_click_first(page, load_muse_selectors("create_nav"), timeout=2500):
        await human_wait(page, 1800)


def _inject_muse_aspect_prompt(prompt: str, aspect_ratio: str, *, strict: bool = False) -> str:
    """Muse 无画幅参数，只能在提示词中写 `in exactly 16:9 aspect ratio` 这类精确措辞才会被遵循。"""
    clean = str(prompt or "").strip()
    kind = _orientation_kind(aspect_ratio)
    if not kind or not clean:
        return clean
    ar = str(aspect_ratio or "").strip() or {"landscape": "16:9", "portrait": "9:16", "square": "1:1"}[kind]
    label = {
        "landscape": "landscape orientation, width greater than height",
        "portrait": "portrait orientation, height greater than width",
        "square": "square, equal width and height",
    }[kind]
    zh = {
        "landscape": f"画面比例必须是 {ar} 横屏（宽大于高），不要输出竖屏",
        "portrait": f"画面比例必须是 {ar} 竖屏（高大于宽），不要输出横屏",
        "square": "画面比例必须是 1:1 正方形（宽高相等）",
    }[kind]
    if strict:
        never = {
            "landscape": "This is a STRICT requirement: never vertical 9:16.",
            "portrait": "This is a STRICT requirement: never horizontal 16:9.",
            "square": "This is a STRICT requirement: not wide, not tall.",
        }[kind]
        return (
            f"Generate this video in exactly {ar} aspect ratio ({label}). {never}\n\n"
            f"{clean}\n\n{zh}。"
        )
    return f"{clean}\n\n视频画幅：in exactly {ar} aspect ratio ({label})，{zh}。"


async def _start_new_muse_chat(page) -> bool:
    """点击「New side chat」新开一个会话，避免历史会话懒加载的旧视频串入本次结果。"""
    for sel in (
        'button[data-testid="hatch-chat-compose"]',
        'button[aria-label="New side chat"]',
        'button[aria-label*="New side chat" i]',
        'button[aria-label*="New chat" i]',
        'button[aria-label*="New conversation" i]',
        'button:has-text("New side chat")',
        'button:has-text("新对话")',
        'button:has-text("新建对话")',
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                await DEFAULT_HUMAN_ENGINE.click_locator(loc, page=page, timeout=3000)
                await human_wait(page, 2000)
                return True
        except Exception:
            continue
    return False


async def _try_select_muse_video_mode(page) -> bool:
    for sel in load_muse_selectors("video_mode_trigger"):
        try:
            loc = page.locator(sel)
            for idx in range(min(await loc.count(), 6)):
                cand = loc.nth(idx)
                if not await cand.is_visible():
                    continue
                aria_sel = str(await cand.get_attribute("aria-selected") or "").lower()
                data_state = str(await cand.get_attribute("data-state") or "").lower()
                if aria_sel == "true" or data_state in {"active", "on", "checked"}:
                    return True
                await DEFAULT_HUMAN_ENGINE.click_locator(cand, page=page, timeout=2500)
                await human_wait(page, 700)
                return True
        except Exception:
            continue
    return False


async def _try_apply_muse_options(
    page,
    *,
    aspect_ratio: str = "",
    duration_seconds: int = 0,
    resolution: str = "",
    video_preset: str = "",
) -> bool:
    """尽力设置画幅/时长/分辨率/预设；返回画幅是否成功点选。

    Muse 图生视频默认沿用参考图画幅，必须显式选择 16:9 才能出横屏；
    点选失败不阻断提交，由提示词强化与结果画幅校验兜底。
    """
    async def _click_tok(tok: str) -> bool:
        for sel in (
            f'main button:text-is("{tok}")',
            f'[role="menu"] button:text-is("{tok}")',
            f'[role="listbox"] button:text-is("{tok}")',
            f'[role="dialog"] button:text-is("{tok}")',
            f'[role="menuitem"]:has-text("{tok}")',
            f'[role="option"]:has-text("{tok}")',
            f'main button[aria-label*="{tok}" i]',
            f'[role="menu"] button[aria-label*="{tok}" i]',
            f'[role="dialog"] button[aria-label*="{tok}" i]',
            f'[role="menu"] button:has-text("{tok}")',
            f'[role="dialog"] button:has-text("{tok}")',
            f'main button:has-text("{tok}")',
            f'button:has-text("{tok}")',
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() and await loc.is_visible():
                    await DEFAULT_HUMAN_ENGINE.click_locator(loc, page=page, timeout=2000)
                    await human_wait(page, 350)
                    return True
            except Exception:
                continue
        return False

    async def _click_any_alias(aliases: tuple[str, ...]) -> bool:
        for tok in aliases:
            if tok and await _click_tok(tok):
                return True
        return False

    aspect_aliases = _aspect_ratio_aliases(aspect_ratio)
    aspect_applied = False
    other_tokens: list[str] = []
    if duration_seconds > 0:
        other_tokens.append(f"{duration_seconds}s")
    if resolution:
        other_tokens.append(resolution)
    if video_preset:
        other_tokens.append(video_preset.capitalize())

    if aspect_aliases:
        aspect_applied = await _click_any_alias(aspect_aliases)

    remaining = [tok for tok in other_tokens if not await _click_tok(tok)]
    if (aspect_aliases and not aspect_applied) or remaining:
        if await human_click_first(page, load_muse_selectors("settings_trigger"), timeout=2000):
            await human_wait(page, 500)
            if aspect_aliases and not aspect_applied:
                aspect_applied = await _click_any_alias(aspect_aliases)
            for tok in remaining:
                await _click_tok(tok)
            try:
                open_pop = page.locator('[role="menu"]:visible, [role="listbox"]:visible, [role="dialog"]:visible')
                if await open_pop.count():
                    await page.keyboard.press("Escape")
                    await human_wait(page, 250)
            except Exception:
                pass
    return aspect_applied


async def _upload_muse_reference_image(page, image_path: str) -> bool:
    resolved = str(Path(image_path).resolve())
    for sel in load_muse_selectors("file_input"):
        try:
            loc = page.locator(sel)
            for idx in range(min(await loc.count(), 5)):
                cand = loc.nth(idx)
                acc = str(await cand.get_attribute("accept") or "").lower()
                if "video" in acc and "image" not in acc:
                    continue
                await cand.set_input_files(resolved, timeout=10000)
                await human_wait(page, 1600)
                return True
        except Exception:
            continue

    try:
        async with page.expect_file_chooser(timeout=6000) as fc_info:
            if not await human_click_first(page, load_muse_selectors("attach_button"), timeout=3000):
                raise RuntimeError("未找到 Meta AI 参考图上传按钮")
        chooser = await fc_info.value
        await chooser.set_files(resolved)
        await human_wait(page, 1600)
        return True
    except Exception as exc:
        _log.warning("Meta AI 参考图 file chooser 上传未命中: %r", exc)
        return False


async def _fill_muse_prompt_and_submit(page, prompt: str) -> bool:
    prompt_sels = load_muse_selectors("prompt_input")
    if prompt:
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
        await human_wait(page, 600)

    for sel in load_muse_selectors("submit_button"):
        try:
            loc = page.locator(sel)
            for idx in range(await loc.count() - 1, -1, -1):
                cand = loc.nth(idx)
                if not await cand.is_visible():
                    continue
                if str(await cand.get_attribute("aria-disabled") or "").lower() == "true":
                    continue
                try:
                    if not await cand.is_enabled():
                        continue
                except Exception:
                    pass
                await DEFAULT_HUMAN_ENGINE.click_locator(cand, page=page, timeout=3000)
                return True
        except Exception:
            continue

    try:
        await page.keyboard.press("Enter")
        return True
    except Exception:
        return False


async def _run_muse_video_attempt(
    mgr: BrowserManager,
    account: dict[str, Any],
    *,
    job_id: int,
    mode: str = "text_to_video",
    prompt: str = "",
    image_path: str = "",
    aspect_ratio: str = "",
    duration_seconds: int = 0,
    resolution: str = "",
    video_preset: str = "",
    timeout_seconds: int = 300,
    on_stage: Callable[[str], object | Awaitable[object]] | None = None,
    cancel_event: asyncio.Event | None = None,
    strict_orientation: bool = False,
) -> GrokGenerationResult:
    """单次尝试：在有头持久化浏览器中操作 Meta Muse 生成视频并下载 MP4 到本地。"""
    identity = build_grok_identity(account)
    await _notify_stage(on_stage, "正在打开 Meta AI (Muse) 持久化浏览器…")
    ctx = await mgr.open_headed(identity, foreground=True)
    page = await ctx.new_page()

    captured_video_urls: list[str] = []
    existing_video_urls: set[str] = set()
    listening_active = {"enabled": False}

    async def _on_response(response):
        if not listening_active["enabled"]:
            return
        try:
            url = str(getattr(response, "url", "") or "")
            if not url or url in existing_video_urls:
                return
            status = int(getattr(response, "status", 200) or 200)
            if status >= 400:
                return
            headers = {str(k).lower(): str(v).lower() for k, v in (getattr(response, "headers", {}) or {}).items()}
            ctype = headers.get("content-type", "")
            clen = int(headers.get("content-length") or 0) if str(headers.get("content-length") or "").isdigit() else 0
            if ctype.startswith("video/") or _MP4_URL_RE.match(url):
                if clen == 0 or clen >= 20_000:
                    if url not in captured_video_urls:
                        captured_video_urls.append(url)
                return
            if "json" in ctype and ("muse.ai" in url or "meta.ai" in url or "facebook.com" in url or "fbcdn.net" in url):
                if any(k in url.lower() for k in ("graphql", "media", "imagine", "video", "vibes", "muse", "create")):
                    try:
                        payload = await response.json()
                        found: list[str] = []
                        _extract_mp4_urls_from_obj(payload, found)
                        for u in found:
                            if u not in existing_video_urls and u not in captured_video_urls:
                                captured_video_urls.append(u)
                    except Exception:
                        pass
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        target_url = _target_muse_url(account)
        await _notify_stage(on_stage, f"正在打开 {target_url} …")
        try:
            await _goto_with_retry(page, target_url, wait_until="commit", timeout=30000)
        except Exception as exc:
            # muse.ai 为 SPA，commit 后页面元素仍可能陆续渲染；超时交由下方提示词就绪检测判定
            _log.warning("打开 %s 导航超时（继续等待页面渲染）: %r", target_url, exc)
        await human_wait(page, 3000)

        verify_err = await _wait_for_manual_verification(
            page, on_stage=on_stage, cancel_event=cancel_event, max_wait_seconds=90
        )
        if verify_err:
            snap = await _dump_debug(page, f"muse_verify_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error=verify_err,
                debug_snapshot=snap,
                account_status="needs_verify" if verify_err.startswith("needs_verify:") else "",
            )

        logged_in, login_detail = await _is_muse_logged_in(page, ctx)
        if not logged_in:
            snap = await _dump_debug(page, f"muse_loggedout_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error=f"logged_out:Meta AI 账号未登录（{login_detail}），请先点击「打开浏览器登录」完成登录",
                debug_snapshot=snap,
                account_status="expired",
            )

        await _ensure_muse_create_view(page)
        await _notify_stage(on_stage, "正在新开一个 Muse 会话，隔离历史上下文…")
        if await _start_new_muse_chat(page):
            await _notify_stage(on_stage, "已新开会话，历史缓存片不会串入本次生成")
        else:
            _log.warning("未找到 Muse 新开会话按钮（job #%s），沿用当前会话", job_id)
        await _notify_stage(on_stage, "正在等待 Meta AI (Muse) 创作界面渲染完成…")
        if not await _wait_for_prompt_ready(
            page, load_muse_selectors("prompt_input"), timeout_seconds=35, cancel_event=cancel_event
        ):
            snap = await _dump_debug(page, f"muse_no_prompt_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error="Meta AI 创作页面加载超时，未渲染出提示词输入框（已保存诊断快照）",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        for u in await _collect_dom_video_urls(page):
            existing_video_urls.add(u)

        await _notify_stage(on_stage, "正在切换到 Muse 视频模式并配置参数…")
        await _try_select_muse_video_mode(page)
        aspect_applied = await _try_apply_muse_options(
            page,
            aspect_ratio=aspect_ratio,
            duration_seconds=duration_seconds,
            resolution=resolution,
            video_preset=video_preset,
        )
        if aspect_ratio and not aspect_applied:
            _log.warning(
                "Muse 画幅 UI 未点选 %s（job #%s），依赖强化提示词与结果校验",
                aspect_ratio,
                job_id,
            )
            await _notify_stage(on_stage, f"未能点选 {aspect_ratio} 画幅按钮，将用强化提示词约束画幅…")
            await _dump_debug(page, f"muse_aspect_fail_{job_id}")

        if image_path:
            await _notify_stage(on_stage, "正在上传参考图到 Meta AI…")
            if not await _upload_muse_reference_image(page, image_path):
                snap = await _dump_debug(page, f"muse_upload_img_{job_id}")
                return GrokGenerationResult(
                    ok=False,
                    error="未找到 Meta AI 参考图上传控件，请检查页面是否改版（已保存诊断快照）",
                    debug_snapshot=snap,
                    account_status="logged_in",
                )

        listening_active["enabled"] = True
        effective_prompt = _inject_muse_aspect_prompt(
            prompt, aspect_ratio, strict=strict_orientation
        )
        await _notify_stage(on_stage, "正在填写提示词并提交 Muse 视频生成…")
        if not await _fill_muse_prompt_and_submit(page, effective_prompt):
            snap = await _dump_debug(page, f"muse_submit_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error="未找到 Meta AI 提示词输入框或提交按钮（已保存诊断快照）",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        await _notify_stage(on_stage, "已提交生成请求，正在等待 Meta Muse 渲染视频…")
        deadline = asyncio.get_running_loop().time() + max(60, int(timeout_seconds or 300))
        clicked_animate = False
        poll_round = 0
        attempted_urls: set[str] = set()
        dup_hit: dict[str, str] = {}
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        job_dir = grok_media_dir() / f"job_{job_id}"

        while asyncio.get_running_loop().time() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return GrokGenerationResult(ok=False, error="任务已取消", account_status="logged_in")

            verify = await _detect_human_verification(page)
            if verify:
                verify_err = await _wait_for_manual_verification(
                    page, on_stage=on_stage, cancel_event=cancel_event, max_wait_seconds=90
                )
                if verify_err:
                    snap = await _dump_debug(page, f"muse_verify_mid_{job_id}")
                    return GrokGenerationResult(
                        ok=False,
                        error=verify_err,
                        debug_snapshot=snap,
                        account_status="needs_verify",
                    )

            # 候选 URL = 提交后新出现的捕获/DOM 视频地址；逐个直链下载并做内容级去重，
            # 旧聊天记录懒加载产生的缓存片会被 md5 命中丢弃，只有真正的新产物才返回
            candidates = [
                u
                for u in captured_video_urls
                if u not in existing_video_urls and u not in attempted_urls
            ]
            for u in await _collect_dom_video_urls(page):
                if u not in existing_video_urls and u not in attempted_urls and u not in candidates:
                    candidates.append(u)

            for url in reversed(candidates):
                attempted_urls.add(url)
                seq = len(attempted_urls)
                dest_mp4 = (job_dir / f"muse_{job_id}_{stamp}_{seq}.mp4").resolve()
                thumb_jpg = (job_dir / f"muse_{job_id}_{stamp}_{seq}.jpg").resolve()
                dl_ok, dl_method = await _download_video_to_file(
                    page,
                    ctx,
                    url,
                    dest_mp4,
                    referer=MUSE_HOME_URL,
                    download_selectors=(),
                )
                if not dl_ok or not dest_mp4.is_file():
                    continue
                digest = await asyncio.to_thread(_file_md5, dest_mp4)
                hit = _load_muse_recent_hashes().get(digest) if digest else None
                if hit:
                    dup_hit = {"md5": digest, "job": str(hit.get("job_id", "?"))}
                    try:
                        dest_mp4.unlink(missing_ok=True)
                    except Exception:
                        pass
                    await _notify_stage(
                        on_stage,
                        f"下载到与历史 job #{hit.get('job_id')} 相同的缓存旧片，已丢弃，继续等待 Muse 新产物…",
                    )
                    continue
                file_size = dest_mp4.stat().st_size
                duration, width, height, saved_thumb = await asyncio.to_thread(
                    _probe_and_thumbnail, dest_mp4, thumb_jpg
                )
                await _notify_stage(
                    on_stage, f"Muse 视频已保存（{file_size / (1024 * 1024):.1f} MB，方式：{dl_method}）"
                )
                return GrokGenerationResult(
                    ok=True,
                    output_path=str(dest_mp4),
                    thumb_path=saved_thumb,
                    source_video_url=url,
                    file_size=file_size,
                    video_duration=duration,
                    video_width=width,
                    video_height=height,
                    account_status="logged_in",
                )

            if not clicked_animate and poll_round >= 3:
                if await human_click_first(page, load_muse_selectors("animate_from_image"), timeout=1000):
                    clicked_animate = True
                    await _notify_stage(on_stage, "已点击「Animate / 生成视频」触发 Muse 动效渲染…")

            body_l = await _body_text_lower(page)
            for kw in _MUSE_ERROR_KW:
                if kw in body_l:
                    snap = await _dump_debug(page, f"muse_rejected_{job_id}")
                    return GrokGenerationResult(
                        ok=False,
                        error=f"Meta AI 页面提示生成受限或不可用（命中：{kw}），请检查地区代理、账号额度或提示词",
                        debug_snapshot=snap,
                        account_status="logged_in",
                    )

            m_pct = re.search(r"\b(\d{1,2}|100)%", body_l)
            if m_pct and poll_round % 2 == 0:
                await _notify_stage(on_stage, f"Meta Muse 正在生成视频（约 {m_pct.group(1)}%）…")

            poll_round += 1
            await human_wait(page, 2500)

        snap = await _dump_debug(page, f"muse_timeout_{job_id}")
        if dup_hit:
            return GrokGenerationResult(
                ok=False,
                error=(
                    f"生成结果与历史产物 job #{dup_hit['job']} 完全相同"
                    f"（md5={dup_hit['md5'][:12]}，疑似 Muse 缓存旧片），已拒绝返回"
                ),
                debug_snapshot=snap,
                account_status="logged_in",
            )
        return GrokGenerationResult(
            ok=False,
            error=f"等待 Meta Muse 生成视频超时（已等待 {timeout_seconds} 秒），已保存 data/debug 诊断快照",
            debug_snapshot=snap,
            account_status="logged_in",
        )
    except asyncio.CancelledError:
        return GrokGenerationResult(ok=False, error="任务已取消", account_status="logged_in")
    except Exception as exc:
        snap = await _dump_debug(page, f"muse_exception_{job_id}")
        return GrokGenerationResult(
            ok=False,
            error=f"Meta Muse 生成视频异常: {exc!r}",
            debug_snapshot=snap,
        )
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass
        try:
            await page.close()
        except Exception:
            pass



def _file_md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _cleanup_muse_result_files(result: GrokGenerationResult) -> None:
    for bad in (result.output_path, result.thumb_path):
        if bad:
            try:
                Path(bad).unlink(missing_ok=True)
            except Exception:
                pass


def _muse_hashes_path() -> Path:
    return grok_data_dir() / "muse_recent_hashes.json"


def _load_muse_recent_hashes() -> dict[str, dict]:
    p = _muse_hashes_path()
    try:
        if p.is_file():
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception as exc:
        _log.warning("读取 muse_recent_hashes.json 失败: %r", exc)
    return {}


def _save_muse_recent_hashes(hashes: dict[str, dict]) -> None:
    p = _muse_hashes_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(hashes, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as exc:
        _log.warning("写入 muse_recent_hashes.json 失败: %r", exc)


def _guard_muse_duplicate_result(
    account: dict[str, Any],
    job_id: int,
    result: GrokGenerationResult,
) -> GrokGenerationResult:
    """产物 md5 与历史记录比对；命中则拒绝返回，防止 Muse 反复下载同一条缓存片。"""
    path = str(result.output_path or "")
    if not result.ok or not path:
        return result
    mp4 = Path(path)
    if not mp4.is_file():
        return result
    digest = _file_md5(mp4)
    hashes = _load_muse_recent_hashes()
    hit = hashes.get(digest)
    if hit:
        _log.warning(
            "Muse 产物与历史 job #%s 完全重复（md5=%s），拒绝返回",
            hit.get("job_id"),
            digest[:12],
        )
        return GrokGenerationResult(
            ok=False,
            source_video_url=result.source_video_url,
            error=(
                f"生成结果与历史产物 job #{hit.get('job_id')} 完全相同"
                f"（md5={digest[:12]}，疑似 Muse 缓存旧片），已拒绝返回"
            ),
            account_status=result.account_status,
        )
    hashes[digest] = {
        "job_id": job_id,
        "account_id": account.get("id"),
        "at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
    }
    if len(hashes) > 50:
        ordered = sorted(hashes.items(), key=lambda kv: str(kv[1].get("at") or ""))
        hashes = dict(ordered[-50:])
    _save_muse_recent_hashes(hashes)
    return result


async def generate_muse_video(
    mgr: BrowserManager,
    account: dict[str, Any],
    *,
    job_id: int,
    mode: str = "text_to_video",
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
    """执行 Muse 视频生成：画幅校验 + 最多 1 次强化画幅重试 + 重复缓存片拦截。"""
    common = dict(
        mode=mode,
        prompt=prompt,
        image_path=image_path,
        aspect_ratio=aspect_ratio,
        duration_seconds=duration_seconds,
        resolution=resolution,
        video_preset=video_preset,
        timeout_seconds=timeout_seconds,
        on_stage=on_stage,
        cancel_event=cancel_event,
    )
    result = await _run_muse_video_attempt(
        mgr, account, job_id=job_id, strict_orientation=False, **common
    )
    result = _guard_muse_duplicate_result(account, job_id, result)
    if not result.ok or not _orientation_kind(aspect_ratio):
        return result

    ok_orient, reason = _verify_video_orientation(
        result.video_width, result.video_height, aspect_ratio
    )
    if ok_orient:
        return result

    _cleanup_muse_result_files(result)
    if cancel_event is not None and cancel_event.is_set():
        return GrokGenerationResult(ok=False, error="任务已取消", account_status="logged_in")

    await _notify_stage(
        on_stage,
        f"画幅不符（{reason}），正在强化画幅指令自动重试（1/1）…",
    )
    retry_res = await _run_muse_video_attempt(
        mgr, account, job_id=job_id, strict_orientation=True, **common
    )
    retry_res = _guard_muse_duplicate_result(account, job_id, retry_res)
    if not retry_res.ok:
        return retry_res

    ok_retry, reason_retry = _verify_video_orientation(
        retry_res.video_width, retry_res.video_height, aspect_ratio
    )
    if ok_retry:
        return retry_res

    _cleanup_muse_result_files(retry_res)
    return GrokGenerationResult(
        ok=False,
        source_video_url=retry_res.source_video_url,
        error=f"画幅校验失败（重试后仍不符）：{reason_retry}",
        account_status=retry_res.account_status or "logged_in",
    )
