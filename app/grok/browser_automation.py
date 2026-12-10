"""Grok (grok.com/imagine) 网页视频生成浏览器自动化引擎。

设计要点：
- 复用 CreatorHub 的 BrowserManager + Identity（独立持久化 Profile、代理、防关联指纹）。
- 始终在有头浏览器窗口运行；遇到 Cloudflare / 人机验证或登录拦截时绝不尝试绕过，
  而是提示用户在可见浏览器窗口中人工处理。
- 3 层冗余捕获生成视频（页面下载按钮 -> 浏览器上下文鉴权请求 -> 页面内 fetch/blob），
  并支持通过 data/grok/selectors.json 热覆写选择器以应对网页改版。
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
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

from .store import build_grok_identity, grok_data_dir, grok_media_dir

GROK_HOME_URL = "https://grok.com/"
GROK_IMAGINE_URL = "https://grok.com/imagine"
_DEBUG_DIR = Path("./data/debug")

_log = logging.getLogger("creatorhub.grok.browser")

_DEFAULT_SELECTORS: dict[str, tuple[str, ...]] = {
    "prompt_input": (
        'main div[contenteditable="true"][aria-label="Message Grok"]',
        'div[contenteditable="true"][aria-label="Message Grok"]',
        'main div[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"][role="textbox"]',
        'main textarea[placeholder*="Imagine" i]',
        'main textarea[placeholder*="video" i]',
        'main textarea[placeholder*="Describe" i]',
        'main div[contenteditable="true"]',
        'main textarea',
    ),
    "video_mode_trigger": (
        'main button:text-is("Create a video")',
        'main [role="button"]:text-is("Create a video")',
        'main :text-is("Create a video")',
        'main button[role="tab"]:text-is("Video")',
        'main button:text-is("Video")',
        'main button:text-is("Make video")',
        'main button[role="tab"]:text-is("视频")',
        'main button:text-is("生成视频")',
    ),
    "settings_trigger": (
        'main button[aria-label="Video options"]',
        'main button[aria-label*="Video options" i]',
        'main button[aria-label="Image options"]',
        'main button[aria-label*="options" i]',
        'main button[aria-label*="Settings" i]',
        'main button[aria-label*="Aspect" i]',
        'main button[aria-label*="Duration" i]',
    ),
    "file_input": (
        'input[type="file"][accept*="image" i]',
        'input[type="file"]',
    ),
    "attach_button": (
        'main button[aria-label="Add files, skills, and connectors"]',
        'main button[aria-label*="Add files" i]',
        'main button[aria-label*="Attach" i]',
        'main button[aria-label*="Upload" i]',
        'main button[aria-label*="Add image" i]',
    ),
    "upload_menu_item": (
        '[role="menuitem"]:has-text("Upload a file")',
        '[role="menuitem"]:has-text("Upload")',
        '[role="menuitem"]:has-text("上传")',
    ),
    "submit_button": (
        'main button[aria-label="Submit"]',
        'main button[aria-label="Send"]',
        'main button[aria-label*="Submit" i]',
        'main button[aria-label*="Make video" i]',
        'main button[aria-label*="Generate" i]',
        'main button[type="submit"]',
    ),
    "make_video_from_image": (
        'main button:text-is("Make video")',
        'main button:text-is("Animate")',
        'main button:text-is("生成视频")',
        'main button[aria-label*="Make video" i]',
    ),
    "download_button": (
        'main button[aria-label*="Download" i]',
        'main a[aria-label*="Download" i]',
        'main a[download]',
        'main button:text-is("Download")',
        'main button:text-is("下载")',
    ),
}

_VERIFY_KEYWORDS = (
    "verify you are human",
    "just a moment",
    "checking your browser",
    "performing security verification",
    "complete the security check",
    "验证您是真人",
    "安全验证",
)
_LOGIN_URL_PARTS = ("/sign-in", "/signin", "/login", "accounts.x.ai", "x.com/i/flow/login")
_LOGIN_PROMPT_KEYWORDS = (
    "sign in to continue",
    "log in to grok",
    "sign in with x",
    "continue with x",
    "sign up to continue",
)
_MODERATION_OR_LIMIT_KEYWORDS = (
    "content moderated",
    "violates our",
    "rate limit",
    "reached your limit",
    "limit reached",
    "too many requests",
    "upgrade to supergrok",
    "try again later",
    "已达上限",
    "请求过于频繁",
)
_MP4_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+\.(?:mp4|webm)(?:\?[^\s\"'<>\\]*)?", re.IGNORECASE)

_GROK_ASSET_MP4_RE = re.compile(r"(?:https?://assets\.grok\.com/)?(users/[0-9a-f-]+/generated/[0-9a-f-]+/[^\s\x22\x27<>\\]+\.(?:mp4|webm))", re.IGNORECASE)


@dataclass
class GrokGenerationResult:
    ok: bool
    output_path: str = ""
    thumb_path: str = ""
    source_video_url: str = ""
    file_size: int = 0
    video_duration: float = 0.0
    video_width: int = 0
    video_height: int = 0
    error: str = ""
    debug_snapshot: str = ""
    account_status: str = ""  # "", "logged_in", "expired", "needs_verify"


def load_selectors(key: str) -> tuple[str, ...]:
    """合并 data/grok/selectors.json（可选用户覆写）与内置选择器。"""
    defaults = _DEFAULT_SELECTORS.get(key, ())
    override_file = grok_data_dir() / "selectors.json"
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
        _log.warning("读取 data/grok/selectors.json 失败（使用默认选择器）: %r", exc)
    return defaults


async def _notify_stage(
    on_stage: Callable[[str], object | Awaitable[object]] | None,
    message: str,
) -> None:
    if on_stage is None:
        return
    try:
        res = on_stage(message)
        if inspect.isawaitable(res):
            await res
    except Exception:
        pass


async def _dump_debug(page, tag: str) -> str:
    try:
        _DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = _DEBUG_DIR / f"grok_{tag}_{stamp}"
        png = str(base.with_suffix(".png"))
        try:
            await page.screenshot(path=png, full_page=False)
        except Exception:
            png = ""
        try:
            text = await page.locator("body").inner_text(timeout=5000)
        except Exception:
            text = ""
        try:
            base.with_suffix(".txt").write_text(
                f"url: {getattr(page, 'url', '')}\n\n{text[:8000]}",
                encoding="utf-8",
            )
        except Exception:
            pass
        return png
    except Exception:
        return ""


async def _body_text_lower(page) -> str:
    try:
        return (await page.locator("body").inner_text(timeout=5000) or "").lower()
    except Exception:
        return ""


async def _detect_human_verification(page) -> str:
    """检测页面是否处于 Cloudflare / Turnstile / 人机验证拦截状态（只检测，绝不自动点击/绕过）。"""
    try:
        for sel in (
            'iframe[src*="challenges.cloudflare.com"]',
            'iframe[src*="turnstile"]',
            '#challenge-stage',
            '.cf-turnstile',
        ):
            loc = page.locator(sel)
            if await loc.count():
                return "Cloudflare Turnstile / 安全验证"
    except Exception:
        pass
    body_l = await _body_text_lower(page)
    for kw in _VERIFY_KEYWORDS:
        if kw in body_l:
            return kw
    return ""


async def _is_logged_in(page, ctx) -> tuple[bool, str]:
    """判断当前 Grok 页面是否已登录。"""
    url_l = str(getattr(page, "url", "") or "").lower()
    if any(part in url_l for part in _LOGIN_URL_PARTS):
        return False, "当前处于登录页"

    verify = await _detect_human_verification(page)
    if verify:
        return False, f"needs_verify:{verify}"

    body_l = await _body_text_lower(page)
    if any(kw in body_l for kw in _LOGIN_PROMPT_KEYWORDS):
        # 有些页面底部会有宣传文案，确认是否缺少输入框再判未登录
        has_prompt = await _has_visible_any(page, load_selectors("prompt_input"))
        if not has_prompt:
            return False, "页面提示需要登录 Grok 账号"

    has_auth_cookie = False
    try:
        cookies = await ctx.cookies(["https://grok.com", "https://accounts.x.ai"])
        for c in cookies:
            name = str(c.get("name") or "").lower()
            val = str(c.get("value") or "")
            if val and (name in {"sso", "sso-rw", "x-userid"} or "session" in name or "auth" in name):
                has_auth_cookie = True
                break
    except Exception:
        pass

    has_prompt = await _has_visible_any(page, load_selectors("prompt_input"))
    if has_auth_cookie and has_prompt:
        return True, "已登录"
    if has_auth_cookie:
        return True, "已检测到登录 Cookie"
    # 检查是否有明显的「Sign in / Log in」主按钮
    try:
        sign_in_btn = page.locator('button:has-text("Sign in"), a:has-text("Sign in"), button:has-text("登录")').first
        if await sign_in_btn.count() and await sign_in_btn.is_visible():
            return False, "页面显示「Sign in / 登录」按钮，请先完成登录"
    except Exception:
        pass
    if has_prompt:
        return True, "已进入创作界面"
    return False, "未检测到已登录的 Grok Imagine 界面"


async def _has_visible_any(page, selectors: tuple[str, ...]) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for idx in range(min(await loc.count(), 5)):
                if await loc.nth(idx).is_visible():
                    return True
        except Exception:
            continue
    return False


async def _wait_for_prompt_ready(
    page,
    selectors: tuple[str, ...],
    *,
    timeout_seconds: int = 35,
    cancel_event: asyncio.Event | None = None,
) -> bool:
    """等待 Next.js / React SPA 水合完成并渲染出可见提示词输入框。"""
    deadline = asyncio.get_running_loop().time() + max(5, int(timeout_seconds))
    while asyncio.get_running_loop().time() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if await _has_visible_any(page, selectors):
            return True
        await human_wait(page, 1000)
    return await _has_visible_any(page, selectors)


async def _wait_for_manual_verification(
    page,
    on_stage=None,
    cancel_event: asyncio.Event | None = None,
    max_wait_seconds: int = 90,
) -> str:
    """若触发人机验证，暂停并等待用户在可见浏览器窗口手动完成（绝不尝试绕过）。"""
    verify = await _detect_human_verification(page)
    if not verify:
        return ""
    await _notify_stage(
        on_stage,
        f"检测到安全验证（{verify}），请在弹出的浏览器窗口中手动完成验证…",
    )
    _log.warning("Grok 页面触发安全验证(%s)，等待用户手动完成（最多 %ds）", verify, max_wait_seconds)
    deadline = asyncio.get_running_loop().time() + max_wait_seconds
    while asyncio.get_running_loop().time() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return "任务已取消"
        await human_wait(page, 2000)
        verify = await _detect_human_verification(page)
        if not verify:
            await human_wait(page, 1200)
            return ""
    return f"needs_verify:页面持续停留在安全验证（{verify}），请在浏览器窗口手动通过后重试"


async def _goto_with_retry(
    page,
    url: str,
    *,
    wait_until: str = "domcontentloaded",
    timeout: int = 45000,
    attempts: int = 4,
) -> None:
    """导航并在遇到 Linux/代理环境偶发 net::ERR_NETWORK_CHANGED 时自动重试。"""
    last_exc: Exception | None = None
    for idx in range(max(1, attempts)):
        try:
            await page.goto(url, wait_until=wait_until, timeout=timeout)
            return
        except Exception as exc:
            last_exc = exc
            if idx + 1 < attempts and "ERR_NETWORK_CHANGED" in str(exc):
                _log.info("导航 %s 遇到瞬时 ERR_NETWORK_CHANGED，1.5s 后自动重试", url)
                await asyncio.sleep(1.5)
                continue
            raise
    if last_exc is not None:
        raise last_exc


async def open_grok_login_window(mgr: BrowserManager, account: dict[str, Any]) -> tuple[Any, Any]:
    """打开有头浏览器窗口跳转到 grok.com/imagine，供用户手动登录与处理验证。"""
    identity = build_grok_identity(account)
    ctx = await mgr.open_headed(identity, foreground=True)
    pages = list(getattr(ctx, "pages", ()) or ())
    page = pages[0] if pages else await ctx.new_page()
    try:
        await _goto_with_retry(page, GROK_IMAGINE_URL, wait_until="commit", timeout=25000)
    except Exception as exc:
        _log.warning("打开 grok.com/imagine 初始加载超时（窗口保持打开供手动操作）: %r", exc)
    return ctx, page


async def check_grok_login_status(
    mgr: BrowserManager,
    account: dict[str, Any],
    *,
    existing_ctx: Any = None,
    close_after: bool = False,
) -> tuple[bool, str, str]:
    """检测账号在 grok.com 的登录状态，返回 (logged_in, status, detail)。"""
    identity = build_grok_identity(account)
    ctx = existing_ctx
    opened_here = False
    if ctx is None:
        ctx = await mgr.open_headed(identity, foreground=False)
        opened_here = True
    try:
        pages = [p for p in (getattr(ctx, "pages", ()) or ()) if not p.is_closed()]
        page = next((p for p in pages if "grok.com" in str(getattr(p, "url", "") or "").lower()), None)
        if page is None:
            page = pages[0] if pages else await ctx.new_page()
            await page.goto(GROK_IMAGINE_URL, wait_until="domcontentloaded", timeout=45000)
            await human_wait(page, 2500)
        ok, detail = await _is_logged_in(page, ctx)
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


def _extract_mp4_urls_from_text(text: str, found: list[str]) -> None:
    if not text:
        return
    for m in _MP4_URL_RE.findall(text):
        if m not in found:
            found.append(m)
    for rel in _GROK_ASSET_MP4_RE.findall(text):
        full = f"https://assets.grok.com/{rel.lstrip('/')}"
        if full not in found:
            found.append(full)


def _extract_mp4_urls_from_obj(obj: Any, found: list[str]) -> None:
    if isinstance(obj, str):
        for m in _MP4_URL_RE.findall(obj):
            if m not in found:
                found.append(m)
    elif isinstance(obj, dict):
        for v in obj.values():
            _extract_mp4_urls_from_obj(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _extract_mp4_urls_from_obj(v, found)


async def _collect_dom_video_urls(page) -> list[str]:
    """读取当前页面上所有 <video> 及 <source> 的地址。"""
    try:
        urls = await page.evaluate(
            """() => {
                const out = [];
                for (const v of document.querySelectorAll('video')) {
                    const candidates = [v.currentSrc, v.src];
                    for (const s of v.querySelectorAll('source')) {
                        candidates.push(s.src);
                    }
                    for (const u of candidates) {
                        if (u && typeof u === 'string' && !out.includes(u)) {
                            out.push(u);
                        }
                    }
                }
                for (const a of document.querySelectorAll('a[href*=".mp4"], a[href*=".webm"]')) {
                    const u = a.href;
                    if (u && typeof u === 'string' && !out.includes(u)) {
                        out.push(u);
                    }
                }
                return out;
            }"""
        )
        return [str(u) for u in (urls or []) if u]
    except Exception:
        return []


async def _try_select_video_mode(page) -> bool:
    """将 Grok 切换到 Video 生成模式（严格限定主区域，绝不点击侧边栏历史对话）。"""
    # 1. 直接匹配主区域的「Create a video」/「Video」按钮
    for sel in load_selectors("video_mode_trigger"):
        try:
            loc = page.locator(sel)
            for idx in range(min(await loc.count(), 4)):
                cand = loc.nth(idx)
                if not await cand.is_visible():
                    continue
                aria_sel = str(await cand.get_attribute("aria-selected") or "").lower()
                data_state = str(await cand.get_attribute("data-state") or "").lower()
                if aria_sel == "true" or data_state in {"active", "on", "checked"}:
                    return True
                await DEFAULT_HUMAN_ENGINE.click_locator(cand, page=page, timeout=2500)
                await human_wait(page, 800)
                return True
        except Exception:
            continue

    # 2. 兜底：通过「+ (Add files, skills, and connectors) -> Skills -> Video」激活 Video 技能
    try:
        if await human_click_first(page, load_selectors("attach_button"), timeout=2500):
            await human_wait(page, 500)
            skills_item = page.locator('[role="menuitem"]:has-text("Skills")').first
            if await skills_item.count() and await skills_item.is_visible():
                await skills_item.hover(timeout=2000)
                await human_wait(page, 500)
                vid_item = page.locator('[role="menuitem"]:has-text("Video")').first
                if await vid_item.count() and await vid_item.is_visible():
                    await DEFAULT_HUMAN_ENGINE.click_locator(vid_item, page=page, timeout=2500)
                    await human_wait(page, 700)
                    return True
            await page.keyboard.press("Escape")
    except Exception:
        pass
    return False


def _orientation_kind(aspect_ratio: str) -> str:
    ar = str(aspect_ratio or "").strip().lower()
    if ar in ("16:9", "3:2", "横屏", "宽屏", "landscape", "widescreen", "horizontal"):
        return "landscape"
    if ar in ("9:16", "2:3", "竖屏", "portrait", "vertical", "shorts"):
        return "portrait"
    if ar in ("1:1", "方屏", "方形", "square"):
        return "square"
    return ""


def _aspect_ratio_aliases(aspect_ratio: str) -> tuple[str, ...]:
    ar = str(aspect_ratio or "").strip()
    kind = _orientation_kind(ar)
    if ar == "16:9" or kind == "landscape":
        return (ar or "16:9", "16:9", "16:9 (Landscape)", "Landscape", "Widescreen", "Horizontal", "横屏")
    if ar == "9:16" or kind == "portrait":
        return (ar or "9:16", "9:16", "9:16 (Portrait)", "Portrait", "Vertical", "竖屏")
    if ar == "1:1" or kind == "square":
        return ("1:1", "1:1 (Square)", "Square", "方形")
    return (ar,) if ar else ()


def _inject_aspect_ratio_prompt(prompt: str, aspect_ratio: str, *, strict: bool = False) -> str:
    clean = str(prompt or "").strip()
    kind = _orientation_kind(aspect_ratio)
    if not kind or not clean:
        return clean
    low = clean.lower()
    has_video = ("video" in low) or ("视频" in low)
    if kind == "landscape":
        ar = aspect_ratio or "16:9"
        if strict:
            return (
                f"Generate a STRICTLY {ar} HORIZONTAL WIDESCREEN LANDSCAPE VIDEO "
                f"(width > height, never vertical 9:16, animated video not a static photo): {clean}"
            )
        has_orient = any(k in low for k in ("16:9", "landscape", "widescreen", "horizontal", "横屏", "宽屏"))
        if has_orient and has_video:
            return clean
        if has_video:
            return f"{clean}, {ar} horizontal widescreen landscape video, width greater than height"
        return f"Create a {ar} horizontal widescreen landscape video: {clean}, smooth natural motion"
    if kind == "portrait":
        ar = aspect_ratio or "9:16"
        if strict:
            return (
                f"Generate a STRICTLY {ar} VERTICAL PORTRAIT VIDEO "
                f"(height > width, never horizontal 16:9, animated video not a static photo): {clean}"
            )
        has_orient = any(k in low for k in ("9:16", "portrait", "vertical", "竖屏"))
        if has_orient and has_video:
            return clean
        if has_video:
            return f"{clean}, {ar} vertical portrait video, height greater than width"
        return f"Create a {ar} vertical portrait video: {clean}, smooth natural motion"
    if kind == "square":
        if strict:
            return (
                f"Generate a STRICTLY 1:1 SQUARE VIDEO "
                f"(width equals height, animated video not a static photo): {clean}"
            )
        has_orient = any(k in low for k in ("1:1", "square", "方形"))
        if has_orient and has_video:
            return clean
        if has_video:
            return f"{clean}, 1:1 square video"
        return f"Create a 1:1 square video: {clean}, smooth natural motion"
    return clean


def _verify_video_orientation(width: int, height: int, aspect_ratio: str) -> tuple[bool, str]:
    kind = _orientation_kind(aspect_ratio)
    if not kind:
        return True, ""
    if width <= 0 or height <= 0:
        return False, f"无法探测生成视频尺寸 ({width}×{height})"
    ratio = width / float(height)
    if kind == "landscape":
        ok = width > height and ratio >= 1.15
        return ok, f"期望横屏({aspect_ratio})，实际为 {width}×{height}"
    if kind == "portrait":
        ok = height > width and (1.0 / ratio) >= 1.15
        return ok, f"期望竖屏({aspect_ratio})，实际为 {width}×{height}"
    if kind == "square":
        ok = 0.85 <= ratio <= 1.15
        return ok, f"期望方形(1:1)，实际为 {width}×{height}"
    return True, ""


async def _try_apply_options(
    page,
    *,
    aspect_ratio: str = "",
    duration_seconds: int = 0,
    resolution: str = "",
    video_preset: str = "",
) -> bool:
    """尽力设置画幅/时长/分辨率/预设，返回是否成功点击到画幅控件。"""
    async def _click_token(tok: str) -> bool:
        scoped_selectors = (
            f'main button:text-is("{tok}")',
            f'[role="menu"] button:text-is("{tok}")',
            f'[role="listbox"] button:text-is("{tok}")',
            f'[role="dialog"] button:text-is("{tok}")',
            f'[role="radiogroup"] button:text-is("{tok}")',
            f'[role="menuitem"]:has-text("{tok}")',
            f'[role="option"]:has-text("{tok}")',
            f'[role="radio"]:has-text("{tok}")',
            f'main button[aria-label*="{tok}" i]',
            f'[role="menu"] button[aria-label*="{tok}" i]',
            f'[role="dialog"] button[aria-label*="{tok}" i]',
            f'main [data-aspect-ratio="{tok}"]',
            f'[role="dialog"] [data-aspect-ratio="{tok}"]',
            f'[role="menu"] button:has-text("{tok}")',
            f'[role="dialog"] button:has-text("{tok}")',
            f'main button:has-text("{tok}")',
        )
        for sel in scoped_selectors:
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
            if tok and await _click_token(tok):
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

    remaining_other = [tok for tok in other_tokens if not await _click_token(tok)]

    if (aspect_aliases and not aspect_applied) or remaining_other:
        if await human_click_first(page, load_selectors("settings_trigger"), timeout=2000):
            await human_wait(page, 500)
            if aspect_aliases and not aspect_applied:
                aspect_applied = await _click_any_alias(aspect_aliases)
            for tok in remaining_other:
                await _click_token(tok)
            try:
                open_pop = page.locator('[role="menu"]:visible, [role="listbox"]:visible, [role="dialog"]:visible')
                if await open_pop.count():
                    await page.keyboard.press("Escape")
                    await human_wait(page, 250)
            except Exception:
                pass
    return aspect_applied


async def _grok_upload_failed_visible(page) -> bool:
    """检测提示词区是否出现 Upload failed / 上传失败。"""
    try:
        for sel in ("text=Upload failed", "text=上传失败"):
            loc = page.locator(sel)
            if await loc.count() and await loc.first.is_visible():
                return True
    except Exception:
        pass
    body = await _body_text_lower(page)
    return "upload failed" in body or "上传失败" in body


async def _click_grok_upload_retry(page) -> bool:
    """点击附件条上的重试/刷新按钮（用户手动点多次常可成功）。"""
    selectors = (
        'button[aria-label*="Retry" i]',
        'button[aria-label*="重试" i]',
        'button[aria-label*="retry upload" i]',
        'button[title*="Retry" i]',
        'button[title*="重试" i]',
        '[aria-label*="Upload failed" i] button',
        'text=Upload failed >> xpath=ancestor::*[self::div or self::li][1]//button',
    )
    if await human_click_first(page, selectors, timeout=2500):
        await human_wait(page, 2000)
        return True
    return False


async def _dismiss_failed_grok_attachment(page) -> None:
    """关掉失败的附件 chip，方便下一轮重新 set_input_files。"""
    for sel in (
        'button[aria-label*="Remove" i]',
        'button[aria-label*="删除" i]',
        'button[aria-label*="Close" i]',
        'button[aria-label*="Dismiss" i]',
        'text=Upload failed >> xpath=ancestor::*[self::div or self::li][1]//button[last()]',
    ):
        try:
            loc = page.locator(sel)
            n = min(await loc.count(), 3)
            for i in range(n):
                cand = loc.nth(i)
                if await cand.is_visible():
                    await DEFAULT_HUMAN_ENGINE.click_locator(cand, page=page, timeout=2000)
                    await human_wait(page, 400)
        except Exception:
            continue


async def _upload_reference_image_once(page, resolved: str) -> bool:
    """单次尝试：file input 直填，失败再走附件菜单。"""
    for sel in load_selectors("file_input"):
        try:
            loc = page.locator(sel)
            for idx in range(min(await loc.count(), 5)):
                cand = loc.nth(idx)
                acc = str(await cand.get_attribute("accept") or "").lower()
                if "video" in acc and "image" not in acc:
                    continue
                await cand.set_input_files(resolved, timeout=10000)
                await human_wait(page, 1800)
                return True
        except Exception:
            continue

    try:
        if await human_click_first(page, load_selectors("attach_button"), timeout=3000):
            await human_wait(page, 500)
            async with page.expect_file_chooser(timeout=6000) as fc_info:
                clicked_menu = await human_click_first(page, load_selectors("upload_menu_item"), timeout=3000)
                if not clicked_menu:
                    raise RuntimeError("未找到 Upload a file 菜单项")
            chooser = await fc_info.value
            await chooser.set_files(resolved)
            await human_wait(page, 2000)
            return True
    except Exception as exc:
        _log.warning("Grok 参考图菜单上传未命中: %r", exc)
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
    return False


async def _wait_grok_upload_settle(page, *, timeout_seconds: float = 20.0) -> str:
    """等待上传结果：ok / failed / unknown。"""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    saw_failed = False
    while asyncio.get_running_loop().time() < deadline:
        if await _grok_upload_failed_visible(page):
            saw_failed = True
            await human_wait(page, 1200)
            if await _grok_upload_failed_visible(page):
                return "failed"
            return "ok"
        try:
            preview = page.locator(
                'main img[src^="blob:"], main img[src*="grok" i], '
                'main [data-testid*="attachment" i], main button:has-text(".png"), '
                'main button:has-text(".jpg"), main button:has-text(".jpeg")'
            )
            if await preview.count() and await preview.first.is_visible():
                await human_wait(page, 600)
                if not await _grok_upload_failed_visible(page):
                    return "ok"
        except Exception:
            pass
        await human_wait(page, 700)
    return "failed" if saw_failed else "unknown"


async def _upload_reference_image(page, image_path: str, *, max_attempts: int = 5) -> bool:
    """向 Grok Imagine 上传参考图；遇到 Upload failed 自动点重试/重新上传。"""
    resolved = str(Path(image_path).resolve())
    if not Path(resolved).is_file():
        _log.warning("参考图不存在: %s", resolved)
        return False

    for attempt in range(1, max_attempts + 1):
        _log.info(
            "Grok 参考图上传 attempt %s/%s: %s",
            attempt,
            max_attempts,
            Path(resolved).name,
        )
        started = await _upload_reference_image_once(page, resolved)
        if not started and attempt < max_attempts:
            await _dismiss_failed_grok_attachment(page)
            await human_wait(page, 800)
            continue
        if not started:
            return False

        status = await _wait_grok_upload_settle(page, timeout_seconds=22.0)
        if status == "ok":
            _log.info("Grok 参考图上传成功 (attempt %s)", attempt)
            return True

        # 先点 UI 重试按钮（与用户手动操作一致），可连点几次
        for _ in range(3):
            if not await _grok_upload_failed_visible(page):
                _log.info("Grok 参考图上传成功（UI 重试后）")
                return True
            clicked = await _click_grok_upload_retry(page)
            if not clicked:
                break
            status = await _wait_grok_upload_settle(page, timeout_seconds=18.0)
            if status == "ok":
                _log.info("Grok 参考图上传成功（点击 Retry）")
                return True

        _log.warning(
            "Grok 参考图 Upload failed (attempt %s/%s)，准备重新上传",
            attempt,
            max_attempts,
        )
        await _dismiss_failed_grok_attachment(page)
        await human_wait(page, 1000)

    return False


async def _fill_prompt_and_submit(page, prompt: str) -> bool:
    """填入提示词并提交视频生成（保护 TipTap/ProseMirror 内的 Video 技能胶囊不被清空）。"""
    prompt_sels = load_selectors("prompt_input")
    if prompt:
        filled = False
        for sel in prompt_sels:
            try:
                loc = page.locator(sel).first
                if not await loc.count() or not await loc.is_visible():
                    continue
                tag = await loc.evaluate("el => el.tagName.toLowerCase()")
                if tag == "textarea":
                    await loc.click(timeout=3000)
                    await loc.fill(prompt, timeout=5000)
                else:
                    # ProseMirror/TipTap 内部含 Video 胶囊节点：严禁 Ctrl+A Backspace 清空胶囊，
                    # 直接点击并把光标移到末尾后插入文本
                    await loc.click(timeout=3000)
                    await human_wait(page, 200)
                    await page.keyboard.press("End")
                    await page.keyboard.insert_text(prompt)
                filled = True
                break
            except Exception:
                continue
        if not filled:
            return False
        await human_wait(page, 600)

    # 优先点击主区域内可用的提交按钮
    for sel in load_selectors("submit_button"):
        try:
            loc = page.locator(sel)
            for idx in range(await loc.count() - 1, -1, -1):
                cand = loc.nth(idx)
                if not await cand.is_visible():
                    continue
                aria_dis = str(await cand.get_attribute("aria-disabled") or "").lower()
                if aria_dis == "true":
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

    # 兜底回车提交
    try:
        await page.keyboard.press("Enter")
        return True
    except Exception:
        return False


async def _download_video_to_file(
    page,
    ctx,
    video_url: str,
    dest_path: Path,
    *,
    referer: str = GROK_IMAGINE_URL,
    download_selectors: tuple[str, ...] | None = None,
) -> tuple[bool, str]:
    """3 层兜底下载生成的 MP4：下载按钮 -> ctx.request 鉴权拉取 -> 页面内 fetch/blob。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dl_sels = download_selectors if download_selectors is not None else load_selectors("download_button")

    # 方式 1：点击页面原生 Download 按钮触发浏览器下载事件
    for sel in dl_sels:
        try:
            loc = page.locator(sel)
            for idx in range(await loc.count() - 1, -1, -1):
                cand = loc.nth(idx)
                if not await cand.is_visible():
                    continue
                try:
                    async with page.expect_download(timeout=20000) as dl_info:
                        await DEFAULT_HUMAN_ENGINE.click_locator(cand, page=page, timeout=3000)
                    dl = await dl_info.value
                    await dl.save_as(str(dest_path))
                    if dest_path.is_file() and dest_path.stat().st_size > 10_000:
                        return True, "download_button"
                except Exception:
                    continue
        except Exception:
            continue

    # 方式 2：使用当前 BrowserContext 的 request（自动复用 Cookie + 代理 + UA）
    if video_url and video_url.startswith(("http://", "https://")):
        try:
            resp = await ctx.request.get(
                video_url,
                headers={"Referer": referer},
                timeout=90000,
            )
            if resp.ok:
                data = await resp.body()
                if len(data) > 10_000:
                    dest_path.write_bytes(data)
                    return True, "context_request"
        except Exception as exc:
            _log.warning("Grok 视频 ctx.request 下载失败，尝试页面内 fetch 兜底: %r", exc)

    # 方式 3：页面内 fetch（支持 blob: URL 及同源带 Cookie 地址）
    if video_url:
        try:
            b64_data = await page.evaluate(
                """async (url) => {
                    const res = await fetch(url, { credentials: 'include' });
                    if (!res.ok) return '';
                    const buf = await res.arrayBuffer();
                    const bytes = new Uint8Array(buf);
                    let binary = '';
                    const chunk = 0x8000;
                    for (let i = 0; i < bytes.length; i += chunk) {
                        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                    }
                    return btoa(binary);
                }""",
                video_url,
            )
            if b64_data:
                raw = base64.b64decode(b64_data)
                if len(raw) > 10_000:
                    dest_path.write_bytes(raw)
                    return True, "page_fetch"
        except Exception as exc:
            _log.warning("Grok 视频页面内 fetch 下载失败: %r", exc)

    return False, "所有下载方式均未获取到有效视频文件"


def _probe_and_thumbnail(video_path: Path, thumb_path: Path) -> tuple[float, int, int, str]:
    """使用系统 ffprobe/ffmpeg 提取时长、分辨率和封面图（环境缺失时优雅降级）。"""
    duration, width, height = 0.0, 0, 0
    saved_thumb = ""
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            proc = subprocess.run(
                [
                    ffprobe, "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=width,height:format=duration",
                    "-of", "json",
                    str(video_path),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                info = json.loads(proc.stdout)
                streams = info.get("streams") or []
                if streams:
                    width = int(streams[0].get("width") or 0)
                    height = int(streams[0].get("height") or 0)
                fmt = info.get("format") or {}
                duration = float(fmt.get("duration") or 0.0)
        except Exception:
            pass

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        try:
            thumb_path.parent.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                [
                    ffmpeg, "-y", "-ss", "0.5", "-i", str(video_path),
                    "-vframes", "1", "-q:v", "3", str(thumb_path),
                ],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and thumb_path.is_file() and thumb_path.stat().st_size > 1000:
                saved_thumb = str(thumb_path.resolve())
        except Exception:
            pass

    return duration, width, height, saved_thumb


async def _try_trigger_video_from_generated_image(
    page, existing_image_srcs: set[str]
) -> bool:
    """When Grok outputs a still image with overlay action buttons, hover it and click its video/animate button."""
    if await human_click_first(page, load_selectors("make_video_from_image"), timeout=1000):
        return True

    # Inspect explicit image-action selectors across main first
    for sel in (
        'main button[aria-label*="video" i]',
        'main button[title*="video" i]',
        'main button[aria-label*="animate" i]',
        'main button[title*="animate" i]',
        'main button:has-text("Make video")',
        'main button:has-text("Animate")',
        'main button:has-text("生成视频")',
        'main button:has-text("制作视频")',
    ):
        try:
            loc = page.locator(sel)
            cnt = await loc.count()
            if cnt <= 0:
                continue
            cand = loc.nth(cnt - 1)
            if await cand.is_visible():
                await DEFAULT_HUMAN_ENGINE.click_locator(cand, page=page, timeout=1800)
                await human_wait(page, 600)
                return True
        except Exception:
            continue

    # Find newly rendered large image inside main, hover it, and check overlay buttons
    try:
        imgs = page.locator("main img")
        img_count = await imgs.count()
        target_img = None
        target_box = None
        for idx in range(img_count - 1, -1, -1):
            cand = imgs.nth(idx)
            try:
                if not await cand.is_visible():
                    continue
                src_val = str(await cand.evaluate("el => el.currentSrc || el.src || ''") or "")
                if not src_val or src_val in existing_image_srcs or src_val.startswith("data:image/svg"):
                    continue
                box = await cand.bounding_box()
                if not box or box.get("width", 0) < 280 or box.get("height", 0) < 160:
                    continue
                target_img = cand
                target_box = box
                break
            except Exception:
                continue

        if target_img is None or target_box is None:
            return False

        try:
            await target_img.scroll_into_view_if_needed(timeout=1500)
            await target_img.hover(timeout=1500)
            await human_wait(page, 450)
        except Exception:
            pass

        # 1) Try labeled video/animate button inside image ancestor container
        container = target_img.locator('xpath=ancestor::*[self::div or self::figure or self::section][.//button][1]')
        if await container.count():
            for sel in (
                'button[aria-label*="video" i]',
                'button[title*="video" i]',
                'button[aria-label*="animate" i]',
                'button[title*="animate" i]',
                'button:has-text("Video")',
                'button:has-text("Animate")',
                'button:has-text("视频")',
            ):
                try:
                    btn = container.locator(sel).first
                    if await btn.count() and await btn.is_visible():
                        await DEFAULT_HUMAN_ENGINE.click_locator(btn, page=page, timeout=1800)
                        await human_wait(page, 600)
                        return True
                except Exception:
                    continue

            # 2) Fallback: small icon button positioned in the bottom-right corner over the image (exclude download/save/copy/share)
            btns = container.locator("button")
            bcnt = min(await btns.count(), 12)
            right_edge = target_box["x"] + target_box["width"]
            bottom_edge = target_box["y"] + target_box["height"]
            candidates: list[tuple[float, object]] = []
            for bi in range(bcnt):
                b = btns.nth(bi)
                try:
                    if not await b.is_visible():
                        continue
                    bbox = await b.bounding_box()
                    if not bbox or bbox["width"] > 72 or bbox["height"] > 72:
                        continue
                    cx = bbox["x"] + bbox["width"] / 2.0
                    cy = bbox["y"] + bbox["height"] / 2.0
                    if not (
                        target_box["x"] + target_box["width"] * 0.55 <= cx <= right_edge + 12
                        and target_box["y"] + target_box["height"] * 0.55 <= cy <= bottom_edge + 12
                    ):
                        continue
                    meta = " ".join([
                        str(await b.get_attribute("aria-label") or ""),
                        str(await b.get_attribute("title") or ""),
                        str(await b.inner_text() or ""),
                    ]).lower()
                    if any(skip in meta for skip in ("download", "save", "copy", "share", "more", "menu", "下载", "保存", "复制", "分享")):
                        continue
                    candidates.append((bbox["x"], b))
                except Exception:
                    continue
            if candidates:
                # Leftmost bottom-right overlay icon button is the video-camera trigger (before download icon)
                candidates.sort(key=lambda item: item[0])
                await DEFAULT_HUMAN_ENGINE.click_locator(candidates[0][1], page=page, timeout=1800)
                await human_wait(page, 600)
                return True
    except Exception:
        pass
    return False


async def _run_grok_video_attempt(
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
    strict_orientation: bool = False,
    on_stage: Callable[[str], object | Awaitable[object]] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> GrokGenerationResult:
    """使用有头持久化浏览器执行单次 Grok 视频生成尝试。"""
    identity = build_grok_identity(account)
    await _notify_stage(on_stage, "正在打开 Grok 持久化浏览器…")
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
            if any(t in ctype for t in ("json", "text/event-stream", "text/plain", "ndjson")) and ("grok.com" in url or "x.ai" in url):
                if any(k in url.lower() for k in ("imagine", "video", "media", "post", "asset", "generate", "conversation", "chat", "responses", "files", "attachment")):
                    try:
                        body_txt = await response.text()
                        found: list[str] = []
                        _extract_mp4_urls_from_text(body_txt, found)
                        for u in found:
                            if u not in existing_video_urls and u not in captured_video_urls:
                                captured_video_urls.append(u)
                    except Exception:
                        pass
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        entry_url = str(account.get("entry_url") or "").strip() or GROK_HOME_URL
        await _notify_stage(on_stage, f"正在打开 {entry_url} …")
        await _goto_with_retry(page, entry_url, wait_until="commit", timeout=30000)
        await human_wait(page, 3000)

        verify_err = await _wait_for_manual_verification(
            page, on_stage=on_stage, cancel_event=cancel_event, max_wait_seconds=90
        )
        if verify_err:
            snap = await _dump_debug(page, f"verify_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error=verify_err,
                debug_snapshot=snap,
                account_status="needs_verify" if verify_err.startswith("needs_verify:") else "",
            )

        logged_in, login_detail = await _is_logged_in(page, ctx)
        if not logged_in:
            snap = await _dump_debug(page, f"loggedout_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error=f"logged_out:Grok 账号未登录（{login_detail}），请先点击「打开浏览器登录」完成登录",
                debug_snapshot=snap,
                account_status="expired",
            )

        await _notify_stage(on_stage, "正在等待 Grok Imagine 界面加载完成…")
        if not await _wait_for_prompt_ready(
            page, load_selectors("prompt_input"), timeout_seconds=35, cancel_event=cancel_event
        ):
            # 再检查一次是否在 SPA 水合后跳到了登录页或安全验证
            verify_err = await _wait_for_manual_verification(
                page, on_stage=on_stage, cancel_event=cancel_event, max_wait_seconds=90
            )
            if verify_err:
                snap = await _dump_debug(page, f"verify_late_{job_id}")
                return GrokGenerationResult(
                    ok=False,
                    error=verify_err,
                    debug_snapshot=snap,
                    account_status="needs_verify" if verify_err.startswith("needs_verify:") else "",
                )
            logged_in2, login_detail2 = await _is_logged_in(page, ctx)
            if not logged_in2:
                snap = await _dump_debug(page, f"loggedout_late_{job_id}")
                return GrokGenerationResult(
                    ok=False,
                    error=f"logged_out:Grok 账号未登录（{login_detail2}），请先点击「打开浏览器登录」完成登录",
                    debug_snapshot=snap,
                    account_status="expired",
                )
            snap = await _dump_debug(page, f"no_prompt_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error="Grok Imagine 页面加载超时，未渲染出提示词输入框（已保存诊断快照）",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        # 记录提交前页面上已有的历史视频 URL 与大图 URL，避免误匹配旧作品
        for u in await _collect_dom_video_urls(page):
            existing_video_urls.add(u)
        existing_image_srcs: set[str] = set()
        try:
            imgs_before = await page.evaluate(
                """() => Array.from(document.querySelectorAll('main img')).map(i => i.currentSrc || i.src || '').filter(Boolean)"""
            )
            for s in (imgs_before or []):
                existing_image_srcs.add(str(s))
        except Exception:
            pass

        await _notify_stage(on_stage, "正在切换到视频模式并配置参数…")
        await _try_select_video_mode(page)
        await _try_apply_options(
            page,
            aspect_ratio=aspect_ratio,
            duration_seconds=duration_seconds,
            resolution=resolution,
            video_preset=video_preset,
        )
        # Re-confirm Video skill remains active after closing/interacting with options popovers
        await _try_select_video_mode(page)

        if image_path:
            await _notify_stage(on_stage, "正在上传参考图到 Grok Imagine（失败将自动重试）…")
            if not await _upload_reference_image(page, image_path, max_attempts=5):
                snap = await _dump_debug(page, f"upload_img_{job_id}")
                return GrokGenerationResult(
                    ok=False,
                    error="参考图上传失败（已自动重试多次仍出现 Upload failed / 未找到上传控件，已保存诊断快照）",
                    debug_snapshot=snap,
                    account_status="logged_in",
                )

        effective_prompt = _inject_aspect_ratio_prompt(
            prompt, aspect_ratio, strict=strict_orientation
        )
        # 提交前开启网络监听
        listening_active["enabled"] = True
        await _notify_stage(on_stage, "正在填写提示词并提交视频生成…")
        if not await _fill_prompt_and_submit(page, effective_prompt):
            snap = await _dump_debug(page, f"submit_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error="未找到 Grok Imagine 提示词输入框或提交按钮（已保存诊断快照）",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        await _notify_stage(on_stage, "已提交生成请求，正在等待 Grok 渲染视频…")
        deadline = asyncio.get_running_loop().time() + max(60, int(timeout_seconds or 300))
        clicked_make_video_after_img = False
        clicked_mp4_card = False
        direct_downloaded_path: Path | None = None
        chosen_video_url = ""
        poll_round = 0

        while asyncio.get_running_loop().time() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return GrokGenerationResult(ok=False, error="任务已取消", account_status="logged_in")

            verify = await _detect_human_verification(page)
            if verify:
                verify_err = await _wait_for_manual_verification(
                    page, on_stage=on_stage, cancel_event=cancel_event, max_wait_seconds=90
                )
                if verify_err:
                    snap = await _dump_debug(page, f"verify_mid_{job_id}")
                    return GrokGenerationResult(
                        ok=False,
                        error=verify_err,
                        debug_snapshot=snap,
                        account_status="needs_verify",
                    )

            # 1. 检查新捕获的网络视频响应
            if captured_video_urls:
                chosen_video_url = captured_video_urls[-1]
                break

            # 2. 检查页面新渲染出的 <video> 元素
            for u in await _collect_dom_video_urls(page):
                if u not in existing_video_urls:
                    chosen_video_url = u
                    break
            if chosen_video_url:
                break

            # 3. 检查是否落在了图片预览阶段，需要再点一次「Make video / Animate」或悬停点击图生视频图标
            if not clicked_make_video_after_img and poll_round >= 3:
                if await _try_trigger_video_from_generated_image(page, existing_image_srcs):
                    clicked_make_video_after_img = True
                    await _notify_stage(on_stage, "已触发图片转视频（Make video / Animate）渲染…")

            # 3b. 兜底：若页面上出现了 .mp4 附件卡片（例如 4p9D3.mp4），点击触发预览或下载
            if not clicked_mp4_card and poll_round >= 2 and not chosen_video_url:
                for mp4_sel in (
                    'main button:has-text(".mp4")',
                    'main a:has-text(".mp4")',
                    'main [role="button"]:has-text(".mp4")',
                    'main div:has-text(".mp4")',
                ):
                    try:
                        loc = page.locator(mp4_sel)
                        cnt = await loc.count()
                        if cnt <= 0:
                            continue
                        cand = loc.nth(cnt - 1)
                        if not await cand.is_visible():
                            continue
                        txt_c = str(await cand.inner_text() or "").strip()
                        if len(txt_c) > 120 or ".mp4" not in txt_c.lower():
                            continue
                        clicked_mp4_card = True
                        await _notify_stage(on_stage, "检测到 MP4 附件卡片，尝试点击打开/下载…")
                        tmp_card_dl = (grok_media_dir() / f"job_{job_id}" / f"card_{job_id}.mp4").resolve()
                        tmp_card_dl.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            async with page.expect_download(timeout=8000) as dl_info:
                                await DEFAULT_HUMAN_ENGINE.click_locator(cand, page=page, timeout=3000)
                            dl = await dl_info.value
                            await dl.save_as(str(tmp_card_dl))
                            if tmp_card_dl.is_file() and tmp_card_dl.stat().st_size > 10_000:
                                direct_downloaded_path = tmp_card_dl
                                chosen_video_url = "card_download://mp4"
                        except Exception:
                            await human_wait(page, 1500)
                        break
                    except Exception:
                        continue
            if chosen_video_url:
                break

            # 4. 检查风控/限额/审核提示
            body_l = await _body_text_lower(page)
            for kw in _MODERATION_OR_LIMIT_KEYWORDS:
                if kw in body_l:
                    snap = await _dump_debug(page, f"rejected_{job_id}")
                    return GrokGenerationResult(
                        ok=False,
                        error=f"Grok 页面提示生成受限或被拦截（命中：{kw}），请检查账号额度或提示词",
                        debug_snapshot=snap,
                        account_status="logged_in",
                    )

            # 汇报进度百分比（若页面有显示）
            m_pct = re.search(r"\b(\d{1,2}|100)%", body_l)
            if m_pct and poll_round % 2 == 0:
                await _notify_stage(on_stage, f"Grok 正在生成视频（约 {m_pct.group(1)}%）…")

            poll_round += 1
            await human_wait(page, 2500)

        if not chosen_video_url:
            snap = await _dump_debug(page, f"timeout_{job_id}")
            return GrokGenerationResult(
                ok=False,
                error=f"等待 Grok 生成视频超时（已等待 {timeout_seconds} 秒），已保存 data/debug 诊断快照",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        # 稍作等待，确保视频流与下载按钮稳定就绪
        await human_wait(page, 1800)
        await _notify_stage(on_stage, "视频已生成，正在下载 MP4 到本地…")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        job_dir = grok_media_dir() / f"job_{job_id}"
        dest_mp4 = (job_dir / f"grok_{job_id}_{stamp}.mp4").resolve()
        thumb_jpg = (job_dir / f"grok_{job_id}_{stamp}.jpg").resolve()

        if direct_downloaded_path is not None and direct_downloaded_path.is_file():
            dest_mp4.parent.mkdir(parents=True, exist_ok=True)
            direct_downloaded_path.replace(dest_mp4)
            dl_ok, dl_method = True, "mp4_card_click"
        else:
            dl_ok, dl_method = await _download_video_to_file(page, ctx, chosen_video_url, dest_mp4)
        if not dl_ok or not dest_mp4.is_file():
            snap = await _dump_debug(page, f"download_{job_id}")
            return GrokGenerationResult(
                ok=False,
                source_video_url=chosen_video_url,
                error=f"已检测到生成视频，但下载到本地失败（{dl_method}）",
                debug_snapshot=snap,
                account_status="logged_in",
            )

        file_size = dest_mp4.stat().st_size
        duration, width, height, saved_thumb = await asyncio.to_thread(
            _probe_and_thumbnail, dest_mp4, thumb_jpg
        )
        await _notify_stage(on_stage, f"视频已保存（{file_size / (1024 * 1024):.1f} MB，方式：{dl_method}）")
        return GrokGenerationResult(
            ok=True,
            output_path=str(dest_mp4),
            thumb_path=saved_thumb,
            source_video_url=chosen_video_url,
            file_size=file_size,
            video_duration=duration,
            video_width=width,
            video_height=height,
            account_status="logged_in",
        )
    except asyncio.CancelledError:
        return GrokGenerationResult(ok=False, error="任务已取消", account_status="logged_in")
    except Exception as exc:
        snap = await _dump_debug(page, f"exception_{job_id}")
        return GrokGenerationResult(
            ok=False,
            error=f"Grok 生成视频异常: {exc!r}",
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



async def generate_grok_video(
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
    """执行 Grok 视频生成，并按目标横/竖屏做尺寸校验与最多 1 次强化画幅重试。"""
    result = await _run_grok_video_attempt(
        mgr,
        account,
        job_id=job_id,
        mode=mode,
        prompt=prompt,
        image_path=image_path,
        aspect_ratio=aspect_ratio,
        duration_seconds=duration_seconds,
        resolution=resolution,
        video_preset=video_preset,
        timeout_seconds=timeout_seconds,
        strict_orientation=False,
        on_stage=on_stage,
        cancel_event=cancel_event,
    )
    if not result.ok or not _orientation_kind(aspect_ratio):
        return result

    ok_orient, reason = _verify_video_orientation(
        result.video_width, result.video_height, aspect_ratio
    )
    if ok_orient:
        return result

    # 清理错画幅产物并执行 1 次强化画幅自动重试
    for bad in (result.output_path, result.thumb_path):
        if bad:
            try:
                Path(bad).unlink(missing_ok=True)
            except Exception:
                pass

    if cancel_event is not None and cancel_event.is_set():
        return GrokGenerationResult(ok=False, error="任务已取消", account_status="logged_in")

    await _notify_stage(
        on_stage,
        f"画幅不符（{reason}），正在强化画幅指令自动重试（1/1）…",
    )
    retry_res = await _run_grok_video_attempt(
        mgr,
        account,
        job_id=job_id,
        mode=mode,
        prompt=prompt,
        image_path=image_path,
        aspect_ratio=aspect_ratio,
        duration_seconds=duration_seconds,
        resolution=resolution,
        video_preset=video_preset,
        timeout_seconds=timeout_seconds,
        strict_orientation=True,
        on_stage=on_stage,
        cancel_event=cancel_event,
    )
    if not retry_res.ok:
        return retry_res

    ok_retry, reason_retry = _verify_video_orientation(
        retry_res.video_width, retry_res.video_height, aspect_ratio
    )
    if ok_retry:
        return retry_res

    for bad in (retry_res.output_path, retry_res.thumb_path):
        if bad:
            try:
                Path(bad).unlink(missing_ok=True)
            except Exception:
                pass
    return GrokGenerationResult(
        ok=False,
        source_video_url=retry_res.source_video_url,
        error=f"画幅校验失败（重试后仍不符）：{reason_retry}",
        account_status=retry_res.account_status or "logged_in",
    )
