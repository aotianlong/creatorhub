"""今日头条创作者平台（mp.toutiao.com）微头条与文章浏览器自动化发布引擎。

设计原则：
- 复用 CreatorHub 的 BrowserManager + Identity（有头持久化 Profile、代理、防关联指纹）。
- 遇到登录失效、短信/扫码二次验证或人机滑块验证时，绝不尝试绕过，而是在可见浏览器中提示用户人工处理。
- 所有关键 DOM 选择器支持通过 data/toutiao/selectors.json 热覆写，并提供 inspect_toutiao_page 快速探测页面结构。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.browser.human_interaction import DEFAULT_HUMAN_ENGINE, human_wait
from app.browser.manager import BrowserManager

from .markdown_utils import (
    build_weitoutiao_text,
    clean_article_title,
    prepare_article_payload,
)
from .store import build_toutiao_identity, toutiao_data_dir

MP_HOME_URL = "https://mp.toutiao.com/"
WEITOUTIAO_PUBLISH_URL = "https://mp.toutiao.com/profile_v4/weitoutiao/publish"
WEITOUTIAO_MANAGE_URL = "https://mp.toutiao.com/profile_v4/weitoutiao"
ARTICLE_PUBLISH_URL = "https://mp.toutiao.com/profile_v4/graphic/publish"
CONTENT_MANAGE_URL = "https://mp.toutiao.com/profile_v4/manage/content/all"

_log = logging.getLogger("creatorhub.toutiao.browser")

_LOGIN_COOKIES = frozenset({
    "sessionid",
    "sessionid_ss",
    "sid_tt",
    "uid_tt",
    "uid_tt_ss",
    "sid_guard",
    "passport_csrf_token",
})

_LOGIN_URL_HINTS = (
    "sso.toutiao.com",
    "/auth/page/login",
    "/login",
    "passport.",
)

_VERIFY_KEYWORDS = (
    "安全验证",
    "请完成下列验证",
    "滑动滑块",
    "拖动下方滑块",
    "点选图中",
    "图形验证码",
    "短信验证码",
    "手机验证",
    "验证码验证",
    "身份验证",
    "账号安全验证",
)

_SUCCESS_TOAST_KEYWORDS = (
    "发布成功",
    "发表成功",
    "已提交审核",
    "内容已发布",
    "微头条发布成功",
    "文章发布成功",
)

_DRAFT_SUCCESS_KEYWORDS = (
    "草稿保存成功",
    "草稿已保存",
    "已存草稿",
    "保存草稿成功",
    "保存成功",
    "已自动保存",
)

_ERROR_TOAST_KEYWORDS = (
    "标题不能少于",
    "标题不能超过",
    "字数超出",
    "字数超过",
    "正文不能为空",
    "内容不能为空",
    "请先上传封面",
    "请选择封面",
    "图片上传失败",
    "发布失败",
    "发布过于频繁",
    "触发风控",
    "今日发文次数已达上限",
    "包含违禁词",
    "敏感词",
)

DEFAULT_SELECTORS: dict[str, tuple[str, ...]] = {
    "dismiss_popup": (
        '.byte-modal-wrapper button:has-text("我知道了")',
        '.byte-modal-wrapper button:has-text("跳过")',
        '.byte-modal-wrapper button:has-text("暂不")',
        '.byte-modal-wrapper button:has-text("取消")',
        '[role="dialog"] button:has-text("我知道了")',
        '[role="dialog"] button:has-text("跳过")',
        'button:text-is("我知道了")',
        'button:text-is("跳过引导")',
        '.byte-modal-close-icon',
        '.arco-modal-close-btn',
    ),
    "account_nickname": (
        '.auth-avator-name',
        '.user-name',
        '[class*="user-info"] [class*="name"]',
        '[class*="header-user"] [class*="name"]',
        '[class*="avatar"] + span',
        '.mp-header-user-name',
    ),
    # ── 微头条 ──
    "weitoutiao_nav": (
        'a[href*="/profile_v4/weitoutiao"]',
        'a:has-text("微头条")',
        'button:has-text("发微头条")',
        'span:text-is("微头条")',
    ),
    "weitoutiao_editor": (
        '.ProseMirror[contenteditable="true"]',
        'div[contenteditable="true"][class*="editor"]',
        'div[contenteditable="true"][data-placeholder]',
        'div[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
        'textarea[placeholder*="新鲜事"]',
        'textarea[placeholder*="想法"]',
        'textarea[placeholder*="分享"]',
        'textarea',
    ),
    "weitoutiao_image_trigger": (
        'button:has-text("图片")',
        '[class*="toolbar"] [title*="图片"]',
        '[class*="toolbar"] span:text-is("图片")',
        '[class*="upload-image"]',
        '.syl-toolbar-tool:has-text("图片")',
        'div[role="button"]:has-text("图片")',
    ),
    "weitoutiao_file_input": (
        'input[type="file"][accept*="image" i]',
        'input[type="file"]',
    ),
    "weitoutiao_draft_btn": (
        'button:has-text("存草稿")',
        'button:has-text("保存草稿")',
        'span:text-is("存草稿")',
    ),
    "weitoutiao_publish_btn": (
        'button.publish-content:has-text("发布")',
        'button[class*="publish"]:has-text("发布")',
        'button:text-is("发布")',
        'button:has-text("发布")',
        'button:has-text("发表")',
    ),
    # ── 头条文章 ──
    "article_title": (
        'textarea[placeholder*="请输入文章标题"]',
        'textarea[placeholder*="标题"]',
        'input[placeholder*="请输入文章标题"]',
        'input[placeholder*="标题"]',
        '[class*="editor-title"] textarea',
        '[class*="article-title"] textarea',
        '[class*="title-wrapper"] textarea',
        '[class*="title"] [contenteditable="true"]',
    ),
    "article_editor": (
        '.ProseMirror[contenteditable="true"]',
        '.syl-editor .ProseMirror',
        'div.ProseMirror',
        'div[contenteditable="true"][class*="editor"]',
        'div[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
    ),
    "article_image_toolbar": (
        '.syl-toolbar-tool[data-name="image"]',
        'button[title*="图片"]',
        'button[aria-label*="图片"]',
        '[class*="toolbar"] button:has-text("图片")',
        '[class*="toolbar"] [class*="image"]',
        'span:text-is("图片")',
    ),
    "article_local_upload_tab": (
        '[role="dialog"] :text-is("本地上传")',
        '.byte-modal-wrapper :text-is("本地上传")',
        '.arco-modal :text-is("本地上传")',
        '[class*="modal"] :text-is("本地上传")',
        'button:has-text("本地上传")',
    ),
    "article_modal_file_input": (
        '[role="dialog"] input[type="file"][accept*="image" i]',
        '.byte-modal-wrapper input[type="file"][accept*="image" i]',
        '.arco-modal input[type="file"][accept*="image" i]',
        '[class*="modal"] input[type="file"][accept*="image" i]',
        'input[type="file"][accept*="image" i]',
        'input[type="file"]',
    ),
    "article_modal_confirm": (
        '[role="dialog"] button:text-is("确定")',
        '[role="dialog"] button:text-is("确认")',
        '[role="dialog"] button:has-text("插入")',
        '.byte-modal-wrapper button:text-is("确定")',
        '.byte-modal-wrapper button:text-is("确认")',
        '.arco-modal button:text-is("确定")',
        '[class*="modal"] button.byte-btn-primary',
        '[class*="modal"] button:has-text("确定")',
    ),
    "cover_none_radio": (
        'label:has-text("无封面")',
        'span:text-is("无封面")',
    ),
    "cover_single_radio": (
        'label:has-text("单图")',
        'span:text-is("单图")',
    ),
    "cover_triple_radio": (
        'label:has-text("三图")',
        'span:text-is("三图")',
    ),
    "cover_auto_radio": (
        'label:has-text("自动")',
        'span:text-is("自动")',
    ),
    "cover_slot": (
        '.article-cover-add',
        '[class*="article-cover"] [class*="cover-add"]',
        '[class*="article-cover"] [class*="upload"]',
        '[class*="cover-images"] [class*="add"]',
        '[class*="cover-item"]',
        'div:has-text("选择封面")',
    ),
    "article_original_toggle": (
        'label:has-text("声明原创")',
        'label:has-text("原创")',
        'span:text-is("声明原创")',
    ),
    "article_exclusive_toggle": (
        'label:has-text("头条首发")',
        'label:has-text("首发")',
        'span:text-is("头条首发")',
    ),
    "article_draft_btn": (
        'button:has-text("存草稿")',
        'button:has-text("保存草稿")',
        'button:text-is("存草稿")',
    ),
    "article_publish_btn": (
        'button:has-text("预览并发布")',
        'button.publish-btn-last:has-text("发布")',
        'button[class*="publish"]:has-text("发布")',
        'button:text-is("发布")',
        'button:has-text("发表")',
    ),
    "article_confirm_publish_btn": (
        'button:has-text("确认发布")',
        'button:text-is("确认发布")',
        '.publish-preview button:has-text("发布")',
        '[role="dialog"] button:has-text("确认发布")',
        '[role="dialog"] button:text-is("发布")',
        'button:has-text("立即发布")',
    ),
}


@dataclass
class ToutiaoPublishResult:
    ok: bool
    result_url: str = ""
    error: str = ""
    debug_snapshot: str = ""
    submitted: bool = False
    account_status: str = ""  # "", "logged_in", "expired", "needs_verify"
    nickname: str = ""


def selectors_file_path() -> Path:
    return toutiao_data_dir() / "selectors.json"


def debug_dir_path() -> Path:
    p = toutiao_data_dir() / "debug"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_all_selectors() -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {k: list(v) for k, v in DEFAULT_SELECTORS.items()}
    path = selectors_file_path()
    if path.is_file():
        try:
            overrides = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(overrides, dict):
                for k, v in overrides.items():
                    if isinstance(v, list) and v:
                        cleaned = [str(s).strip() for s in v if str(s).strip()]
                        if cleaned:
                            # 覆写项置于最前，同时保留默认兜底项
                            existing = merged.get(k, [])
                            merged[k] = list(dict.fromkeys([*cleaned, *existing]))
        except Exception as exc:
            _log.warning("读取今日头条自定义 selectors.json 失败: %r", exc)
    return merged


def save_selector_overrides(overrides: dict[str, list[str]]) -> dict[str, list[str]]:
    clean: dict[str, list[str]] = {}
    for k, v in (overrides or {}).items():
        key = str(k or "").strip()
        if not key or not isinstance(v, list):
            continue
        items = [str(s).strip() for s in v if str(s).strip()]
        if items:
            clean[key] = items
    path = selectors_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return get_all_selectors()


def load_selectors(key: str) -> tuple[str, ...]:
    return tuple(get_all_selectors().get(key, DEFAULT_SELECTORS.get(key, ())))


async def _emit(cb: Callable[[str], Any] | None, msg: str) -> None:
    if cb is None:
        return
    try:
        res = cb(msg)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        pass


async def _goto_with_retry(page, url: str, *, wait_until: str = "domcontentloaded", timeout: int = 35000) -> None:
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            await page.goto(url, wait_until=wait_until, timeout=timeout)
            return
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                await asyncio.sleep(1.5)
    if last_exc is not None:
        raise last_exc


async def _dump_debug(page, prefix: str) -> str:
    """保存失败或诊断时的页面截图及 DOM 关键信息快照，返回截图路径。"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = debug_dir_path()
    png_path = out_dir / f"{prefix}_{ts}.png"
    json_path = out_dir / f"{prefix}_{ts}.json"
    try:
        await page.screenshot(path=str(png_path), full_page=False)
    except Exception:
        png_path = Path("")
    try:
        meta = await page.evaluate(
            """() => {
                const vis = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const s = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
                };
                const buttons = Array.from(document.querySelectorAll('button, [role="button"], a'))
                    .filter(vis)
                    .slice(0, 60)
                    .map(el => ({
                        tag: el.tagName.toLowerCase(),
                        text: (el.innerText || el.textContent || '').trim().slice(0, 50),
                        cls: String(el.className || '').slice(0, 80),
                        aria: el.getAttribute('aria-label') || '',
                        href: el.getAttribute('href') || '',
                    }));
                const inputs = Array.from(document.querySelectorAll('input, textarea, [contenteditable="true"]'))
                    .slice(0, 30)
                    .map(el => ({
                        tag: el.tagName.toLowerCase(),
                        type: el.getAttribute('type') || '',
                        placeholder: el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || '',
                        cls: String(el.className || '').slice(0, 80),
                        visible: vis(el),
                    }));
                return {
                    url: location.href,
                    title: document.title,
                    body_head: (document.body?.innerText || '').slice(0, 800),
                    buttons,
                    inputs,
                };
            }"""
        )
        json_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return str(png_path) if png_path else ""


async def _find_first_visible(page, selectors: tuple[str, ...], *, timeout_ms: int = 3000):
    deadline = asyncio.get_running_loop().time() + max(0.2, timeout_ms / 1000.0)
    while True:
        for sel in selectors:
            try:
                loc = page.locator(sel)
                cnt = await loc.count()
                for idx in range(min(cnt, 8)):
                    cand = loc.nth(idx)
                    if await cand.is_visible():
                        return cand, sel
            except Exception:
                continue
        if asyncio.get_running_loop().time() >= deadline:
            return None, ""
        await asyncio.sleep(0.25)


async def _find_first_attached(page, selectors: tuple[str, ...]):
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if await loc.count() > 0:
                return loc.first, sel
        except Exception:
            continue
    return None, ""


async def _click_first_visible(page, selectors: tuple[str, ...], *, timeout_ms: int = 3000) -> bool:
    loc, _ = await _find_first_visible(page, selectors, timeout_ms=timeout_ms)
    if loc is None:
        return False
    try:
        await loc.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        pass
    try:
        await DEFAULT_HUMAN_ENGINE.click_locator(loc, page=page, timeout=3000)
        return True
    except Exception:
        try:
            await loc.click(timeout=3000)
            return True
        except Exception:
            return False


async def _dismiss_popups(page) -> None:
    sels = load_selectors("dismiss_popup")
    for _ in range(3):
        clicked = await _click_first_visible(page, sels, timeout_ms=600)
        if not clicked:
            break
        await asyncio.sleep(0.35)


async def _read_body_text(page) -> str:
    try:
        return str(await page.evaluate("() => (document.body && document.body.innerText) || ''") or "")
    except Exception:
        return ""


async def _read_nickname(page) -> str:
    for sel in load_selectors("account_nickname"):
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                text = (await loc.inner_text() or "").strip()
                if text and len(text) <= 40 and "登录" not in text:
                    return text
        except Exception:
            continue
    return ""


async def _is_login_required(page, ctx) -> tuple[bool, str]:
    url = str(page.url or "").lower()
    if any(hint in url for hint in _LOGIN_URL_HINTS):
        return True, f"当前停留在登录页: {page.url}"
    try:
        cookies = await ctx.cookies("https://mp.toutiao.com")
    except Exception:
        try:
            cookies = await ctx.cookies()
        except Exception:
            cookies = []
    names = {c.get("name", "") for c in cookies if c.get("value")}
    has_auth_cookie = bool(names & _LOGIN_COOKIES)
    body = await _read_body_text(page)
    if not has_auth_cookie:
        if any(k in body for k in ("扫码登录", "账号登录", "验证码登录", "立即登录", "登录头条号")):
            return True, "未检测到头条号登录 Cookie，且页面显示登录入口"
        if "/profile_v4" not in url:
            return True, "未检测到头条号登录 Cookie，请先完成扫码或短信登录"
    return False, ""


async def _detect_verification_prompt(page) -> str:
    body = await _read_body_text(page)
    for kw in _VERIFY_KEYWORDS:
        if kw in body:
            return kw
    try:
        captcha_frame = page.locator('iframe[src*="captcha"], iframe[src*="verify"], .captcha_verify_container')
        if await captcha_frame.count() > 0:
            for i in range(min(await captcha_frame.count(), 4)):
                if await captcha_frame.nth(i).is_visible():
                    return "人机安全验证弹窗"
    except Exception:
        pass
    return ""


async def _wait_for_manual_verify(
    page,
    on_stage: Callable[[str], Any] | None,
    *,
    cancel_event: asyncio.Event | None = None,
    timeout_seconds: float = 180.0,
) -> bool:
    """检测到安全验证时暂停自动化，在可见窗口中等待用户人工处理（绝不绕过验证码）。"""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    await _emit(on_stage, "检测到头条安全验证/滑块，请在打开的浏览器窗口中人工完成验证…")
    while asyncio.get_running_loop().time() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if page.is_closed():
            return False
        hit = await _detect_verification_prompt(page)
        if not hit:
            await asyncio.sleep(1.0)
            return True
        await asyncio.sleep(1.5)
    return False


async def _write_prosemirror_content(
    page,
    editor,
    *,
    html_content: str,
    plain_text: str,
    prefer_html: bool = True,
) -> bool:
    """稳健向今日头条 ProseMirror / contenteditable / textarea 写入内容，并校验非空。"""
    tag_name = ""
    try:
        tag_name = str(await editor.evaluate("el => el.tagName.toLowerCase()") or "")
    except Exception:
        pass

    await editor.scroll_into_view_if_needed(timeout=3000)
    await editor.click(timeout=5000)
    await asyncio.sleep(0.25)

    # 先清空已有残留草稿
    try:
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")
        await asyncio.sleep(0.15)
    except Exception:
        pass

    if tag_name in ("textarea", "input"):
        await editor.fill(plain_text)
        await editor.evaluate(
            """el => {
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            }"""
        )
        val = await editor.input_value()
        return bool(val.strip())

    # 策略 1：对富文本文章优先模拟真实 ClipboardEvent('paste')，触发 ProseMirror 原生 HTML Schema 解析
    if prefer_html and html_content.strip():
        try:
            await editor.evaluate(
                """(el, payload) => {
                    el.focus();
                    const dt = new DataTransfer();
                    dt.setData('text/html', payload.html);
                    dt.setData('text/plain', payload.plain);
                    const ev = new ClipboardEvent('paste', {
                        bubbles: true,
                        cancelable: true,
                        clipboardData: dt,
                    });
                    el.dispatchEvent(ev);
                }""",
                {"html": html_content, "plain": plain_text},
            )
            await asyncio.sleep(0.6)
            current = str(await editor.inner_text() or "").strip()
            if len(current) >= max(2, min(len(plain_text.strip()), 12) // 2):
                return True
        except Exception as exc:
            _log.debug("ProseMirror ClipboardEvent 写入未生效，准备降级: %r", exc)

        # 策略 2：execCommand('insertHTML') + InputEvent
        try:
            await editor.click(timeout=3000)
            await editor.evaluate(
                """(el, html) => {
                    el.focus();
                    document.execCommand('insertHTML', false, html);
                    el.dispatchEvent(new InputEvent('input', {
                        bubbles: true,
                        cancelable: true,
                        inputType: 'insertFromPaste',
                    }));
                }""",
                html_content,
            )
            await asyncio.sleep(0.5)
            current = str(await editor.inner_text() or "").strip()
            if len(current) >= max(2, min(len(plain_text.strip()), 12) // 2):
                return True
        except Exception as exc:
            _log.debug("ProseMirror insertHTML 写入未生效，准备降级文本输入: %r", exc)

    # 策略 3：按行 execCommand('insertText') + Enter（微头条首选，文章强兜底）
    lines = plain_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    try:
        await editor.click(timeout=3000)
        for idx, line in enumerate(lines):
            if line:
                await page.evaluate("(txt) => document.execCommand('insertText', false, txt)", line)
            if idx < len(lines) - 1:
                await page.keyboard.press("Enter")
                await asyncio.sleep(0.03)
        await asyncio.sleep(0.4)
        current = str(await editor.inner_text() or "").strip()
        if current:
            return True
    except Exception as exc:
        _log.debug("execCommand insertText 写入异常，回退 keyboard.insert_text: %r", exc)

    # 策略 4：Playwright keyboard.insert_text 逐行输入
    try:
        await editor.click(timeout=3000)
        for idx, line in enumerate(lines):
            if line:
                await page.keyboard.insert_text(line)
            if idx < len(lines) - 1:
                await page.keyboard.press("Enter")
        await asyncio.sleep(0.4)
        current = str(await editor.inner_text() or "").strip()
        return bool(current)
    except Exception:
        return False


async def _wait_images_uploaded(page, *, timeout_seconds: float = 45.0) -> None:
    """等待页面中上传进度条 / 上传中文案消失。"""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    await asyncio.sleep(1.0)
    while asyncio.get_running_loop().time() < deadline:
        try:
            busy = await page.evaluate(
                """() => {
                    const txt = (document.body?.innerText || '');
                    if (txt.includes('上传中') || txt.includes('正在上传')) return true;
                    const spinners = document.querySelectorAll('[class*="uploading"], [class*="upload-progress"], .byte-spin-loading');
                    for (const el of spinners) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) return true;
                    }
                    return false;
                }"""
            )
            if not busy:
                await asyncio.sleep(0.6)
                return
        except Exception:
            return
        await asyncio.sleep(0.6)


async def _upload_files_via_trigger_or_input(
    page,
    files: list[str],
    *,
    trigger_selectors: tuple[str, ...],
    input_selectors: tuple[str, ...],
    local_tab_selectors: tuple[str, ...] = (),
    confirm_selectors: tuple[str, ...] = (),
) -> bool:
    """通用文件上传：优先点击触发器并用 file_chooser / 弹窗 input[type=file] 注入本地图片。"""
    if not files:
        return True
    resolved = [str(Path(f).expanduser().resolve()) for f in files]

    # 1) 优先尝试点击图片工具按钮捕获原生 file chooser（最契合微头条及单步上传）
    trigger, _ = await _find_first_visible(page, trigger_selectors, timeout_ms=2500)
    if trigger is not None:
        try:
            async with page.expect_file_chooser(timeout=2800) as fc_info:
                await trigger.click(timeout=2500)
            fc = await fc_info.value
            await fc.set_files(resolved)
            await _wait_images_uploaded(page)
            if confirm_selectors:
                await _click_first_visible(page, confirm_selectors, timeout_ms=2000)
                await asyncio.sleep(0.5)
            return True
        except Exception:
            # 点击按钮后可能打开的是「图片库 / 本地上传」自定义弹窗，继续在弹窗里寻找本地上传 Tab 与 input
            await asyncio.sleep(0.6)
            if local_tab_selectors:
                await _click_first_visible(page, local_tab_selectors, timeout_ms=2000)
                await asyncio.sleep(0.4)

    # 2) 直接找 DOM 中的 input[type=file]（含弹窗内的隐藏 input）
    file_input, _ = await _find_first_attached(page, input_selectors)
    if file_input is not None:
        try:
            await file_input.set_input_files(resolved)
            await _wait_images_uploaded(page)
            if confirm_selectors:
                await _click_first_visible(page, confirm_selectors, timeout_ms=3500)
                await asyncio.sleep(0.6)
            return True
        except Exception as exc:
            _log.warning("通过 input[type=file] 上传图片失败: %r", exc)

    return False


async def _wait_submit_outcome(
    page,
    *,
    is_draft: bool,
    initial_url: str,
    on_stage: Callable[[str], Any] | None = None,
    cancel_event: asyncio.Event | None = None,
    timeout_seconds: float = 45.0,
) -> tuple[bool, str, str]:
    """轮询提交后的结果：成功 Toast / 页面跳转 / 明确错误提示 / 安全验证。"""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    success_kws = _DRAFT_SUCCESS_KEYWORDS if is_draft else _SUCCESS_TOAST_KEYWORDS
    while asyncio.get_running_loop().time() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            return False, "", "任务已取消"
        if page.is_closed():
            return False, "", "浏览器窗口在等待结果时被关闭"

        # 1) 检查是否触发安全验证弹窗，若有则等待人工完成
        verify_hit = await _detect_verification_prompt(page)
        if verify_hit:
            ok_v = await _wait_for_manual_verify(
                page, on_stage, cancel_event=cancel_event, timeout_seconds=180.0
            )
            if not ok_v:
                return False, "", f"触发安全验证（{verify_hit}），人工验证未完成或已超时"
            # 验证完成后给页面时间继续跳转
            deadline = max(deadline, asyncio.get_running_loop().time() + 25.0)
            continue

        # 2) 检查 URL 跳转（离开 /publish 页面进入管理页或列表页）
        cur_url = str(page.url or "")
        if not is_draft and cur_url and cur_url != initial_url:
            low = cur_url.lower()
            if (
                "mp.toutiao.com/profile_v4" in low
                and "/publish" not in low
                and not any(h in low for h in _LOGIN_URL_HINTS)
            ):
                return True, cur_url, ""

        # 3) 检查页面 Toast / 提示文案
        body = await _read_body_text(page)
        for kw in success_kws:
            if kw in body:
                return True, cur_url, ""
        for kw in _ERROR_TOAST_KEYWORDS:
            if kw in body:
                # 尽量截取包含错误关键词的短句
                m = re.search(rf"[^\n。！!]*{re.escape(kw)}[^\n。！!]*", body)
                detail = m.group(0).strip()[:120] if m else kw
                return False, "", f"头条号页面提示：{detail}"

        await asyncio.sleep(0.8)

    return False, "", "等待头条号保存/发布确认超时"


# ─────────────────────────── 登录与页面诊断 ───────────────────────────

async def open_toutiao_login_window(mgr: BrowserManager, acc: dict[str, Any]):
    """在有头浏览器窗口中打开头条号登录页，供用户扫码或短信登录。"""
    identity = build_toutiao_identity(acc)
    ctx = await mgr.open_headed(identity, foreground=True)
    page = await ctx.new_page()
    target = str(acc.get("effective_entry_url") or MP_HOME_URL).strip() or MP_HOME_URL
    await _goto_with_retry(page, target, wait_until="domcontentloaded", timeout=35000)
    try:
        await page.bring_to_front()
    except Exception:
        pass
    return ctx, page


async def check_toutiao_login_status(
    mgr: BrowserManager,
    acc: dict[str, Any],
    *,
    existing_ctx=None,
    close_after: bool = False,
) -> tuple[bool, str, str, str]:
    """检测头条号登录状态，返回 (logged_in, status, detail, nickname)。"""
    identity = build_toutiao_identity(acc)
    opened_here = False
    ctx = existing_ctx
    page = None
    try:
        if ctx is None:
            ctx = await mgr.open_headed(identity, foreground=False)
            opened_here = True
        pages = [p for p in ctx.pages if not p.is_closed()]
        if pages and "toutiao.com" in str(pages[-1].url or ""):
            page = pages[-1]
        else:
            page = await ctx.new_page()
            await _goto_with_retry(page, MP_HOME_URL, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(2.0)

        need_login, reason = await _is_login_required(page, ctx)
        if need_login:
            return False, "expired", reason, ""

        # 进入微头条页做一次真实创作者后台访问校验
        if "/profile_v4" not in str(page.url or ""):
            await _goto_with_retry(page, WEITOUTIAO_PUBLISH_URL, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(2.0)
            need_login, reason = await _is_login_required(page, ctx)
            if need_login:
                return False, "expired", reason, ""

        verify_hit = await _detect_verification_prompt(page)
        if verify_hit:
            return False, "needs_verify", f"当前页面需要完成安全验证：{verify_hit}", ""

        nickname = await _read_nickname(page)
        detail = f"已登录头条号创作后台{f'（{nickname}）' if nickname else ''}"
        return True, "logged_in", detail, nickname
    except Exception as exc:
        return False, "expired", f"检测登录态异常: {exc!r}", ""
    finally:
        if (opened_here or close_after) and ctx is not None:
            try:
                closer = getattr(mgr, "close_context", None)
                if callable(closer):
                    await closer(identity.key)
            except Exception:
                pass
            try:
                await ctx.close()
            except Exception:
                pass


async def inspect_toutiao_page(
    mgr: BrowserManager,
    acc: dict[str, Any],
    *,
    target: str = "weitoutiao",
    wait_s: float = 4.0,
) -> dict[str, Any]:
    """打开微头条或文章发布页并落盘截图与主要交互控件元数据，便于校准选择器。"""
    identity = build_toutiao_identity(acc)
    url = (
        target
        if target.startswith(("http://", "https://"))
        else (ARTICLE_PUBLISH_URL if target == "article" else WEITOUTIAO_PUBLISH_URL)
    )
    ctx = await mgr.open_headed(identity, foreground=False)
    page = await ctx.new_page()
    try:
        await _goto_with_retry(page, url, wait_until="domcontentloaded", timeout=35000)
        await asyncio.sleep(max(1.0, min(float(wait_s or 4.0), 20.0)))
        snap = await _dump_debug(page, f"inspect_{'article' if 'graphic' in url else 'weitoutiao'}")
        need_login, reason = await _is_login_required(page, ctx)
        nickname = await _read_nickname(page)
        return {
            "url": page.url,
            "title": await page.title(),
            "logged_in": not need_login,
            "login_detail": reason or "已登录",
            "nickname": nickname,
            "snapshot": snap,
        }
    finally:
        try:
            closer = getattr(mgr, "close_context", None)
            if callable(closer):
                await closer(identity.key)
        except Exception:
            pass
        try:
            await ctx.close()
        except Exception:
            pass


# ─────────────────────────── 微头条发布 ───────────────────────────

async def publish_weitoutiao(
    mgr: BrowserManager,
    acc: dict[str, Any],
    *,
    content: str,
    topics: list[str] | str | None = None,
    images: list[str] | None = None,
    publish_action: str = "publish",
    on_stage: Callable[[str], Any] | None = None,
    on_submit: Callable[[], Awaitable[None] | None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> ToutiaoPublishResult:
    """使用有头浏览器向今日头条创作者平台发布微头条（支持纯文字/多图/话题/存草稿）。"""
    is_draft = str(publish_action or "publish").strip().lower() == "draft"
    full_text = build_weitoutiao_text(content, topics)
    image_list = [str(p) for p in (images or []) if str(p or "").strip()]
    if not full_text and not image_list:
        return ToutiaoPublishResult(ok=False, error="微头条正文与配图不能同时为空")

    identity = build_toutiao_identity(acc)
    ctx = None
    page = None
    submitted = False
    try:
        await _emit(on_stage, "正在打开头条号微头条发布页…")
        ctx = await mgr.open_headed(identity, foreground=True)
        page = await ctx.new_page()
        await _goto_with_retry(page, WEITOUTIAO_PUBLISH_URL, wait_until="domcontentloaded", timeout=35000)
        await human_wait(page, 2200)
        await _dismiss_popups(page)

        need_login, reason = await _is_login_required(page, ctx)
        if need_login:
            snap = await _dump_debug(page, "wt_login_required")
            return ToutiaoPublishResult(
                ok=False,
                error=f"头条号未登录或登录态已失效（{reason}），请先点击「打开登录窗口」完成登录",
                debug_snapshot=snap,
                account_status="expired",
            )

        nickname = await _read_nickname(page)

        # 若直接进 /weitoutiao/publish 被重定向到首页，则尝试点击「微头条」导航入口
        editor, _ = await _find_first_visible(page, load_selectors("weitoutiao_editor"), timeout_ms=5000)
        if editor is None:
            await _click_first_visible(page, load_selectors("weitoutiao_nav"), timeout_ms=3000)
            await human_wait(page, 2000)
            await _dismiss_popups(page)
            editor, _ = await _find_first_visible(page, load_selectors("weitoutiao_editor"), timeout_ms=8000)

        if editor is None:
            snap = await _dump_debug(page, "wt_no_editor")
            return ToutiaoPublishResult(
                ok=False,
                error="未找到微头条正文编辑框（头条后台可能已改版，请查看调试截图并在 selectors.json 更新 weitoutiao_editor）",
                debug_snapshot=snap,
                account_status="logged_in",
                nickname=nickname,
            )

        if full_text:
            await _emit(on_stage, "正在填写微头条正文与话题…")
            written = await _write_prosemirror_content(
                page,
                editor,
                html_content="",
                plain_text=full_text,
                prefer_html=False,
            )
            if not written:
                snap = await _dump_debug(page, "wt_write_failed")
                return ToutiaoPublishResult(
                    ok=False,
                    error="微头条正文未能成功写入编辑器，请检查页面焦点或调试截图",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            await human_wait(page, 700)

        if image_list:
            await _emit(on_stage, f"正在上传微头条配图（共 {len(image_list)} 张）…")
            uploaded = await _upload_files_via_trigger_or_input(
                page,
                image_list,
                trigger_selectors=load_selectors("weitoutiao_image_trigger"),
                input_selectors=load_selectors("weitoutiao_file_input"),
                local_tab_selectors=load_selectors("article_local_upload_tab"),
                confirm_selectors=load_selectors("article_modal_confirm"),
            )
            if not uploaded:
                snap = await _dump_debug(page, "wt_upload_failed")
                return ToutiaoPublishResult(
                    ok=False,
                    error="微头条配图上传失败：未定位到图片上传控件",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            await human_wait(page, 1200)

        if cancel_event is not None and cancel_event.is_set():
            return ToutiaoPublishResult(ok=False, error="任务已在提交前取消", account_status="logged_in", nickname=nickname)

        await _dismiss_popups(page)
        initial_url = str(page.url or "")

        if is_draft:
            await _emit(on_stage, "正在保存微头条至头条号草稿箱…")
            clicked = await _click_first_visible(page, load_selectors("weitoutiao_draft_btn"), timeout_ms=5000)
            if not clicked:
                snap = await _dump_debug(page, "wt_no_draft_btn")
                return ToutiaoPublishResult(
                    ok=False,
                    error="未找到微头条「存草稿」按钮",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            ok, res_url, err = await _wait_submit_outcome(
                page,
                is_draft=True,
                initial_url=initial_url,
                on_stage=on_stage,
                cancel_event=cancel_event,
                timeout_seconds=25.0,
            )
            if not ok:
                snap = await _dump_debug(page, "wt_draft_timeout")
                return ToutiaoPublishResult(
                    ok=False,
                    error=err or "存草稿未检测到保存成功提示",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            return ToutiaoPublishResult(
                ok=True,
                result_url=res_url or WEITOUTIAO_MANAGE_URL,
                account_status="logged_in",
                nickname=nickname,
            )

        await _emit(on_stage, "正在点击发布微头条…")
        pub_btn, _ = await _find_first_visible(page, load_selectors("weitoutiao_publish_btn"), timeout_ms=6000)
        if pub_btn is None:
            snap = await _dump_debug(page, "wt_no_publish_btn")
            return ToutiaoPublishResult(
                ok=False,
                error="未找到微头条「发布」按钮",
                debug_snapshot=snap,
                account_status="logged_in",
                nickname=nickname,
            )

        # 跨过点击发布边界：立即标记 submitted，防止异常后自动重发导致重复微头条
        submitted = True
        if on_submit is not None:
            res = on_submit()
            if asyncio.iscoroutine(res):
                await res

        await pub_btn.scroll_into_view_if_needed(timeout=2000)
        await DEFAULT_HUMAN_ENGINE.click_locator(pub_btn, page=page, timeout=4000)
        await _emit(on_stage, "已提交微头条，正在等待平台确认…")

        ok, res_url, err = await _wait_submit_outcome(
            page,
            is_draft=False,
            initial_url=initial_url,
            on_stage=on_stage,
            cancel_event=cancel_event,
            timeout_seconds=45.0,
        )
        if not ok:
            snap = await _dump_debug(page, "wt_publish_uncertain")
            return ToutiaoPublishResult(
                ok=False,
                error=err or "微头条已点击发布，但未捕获到明确成功信号，请到头条后台核对",
                debug_snapshot=snap,
                submitted=submitted,
                account_status="logged_in",
                nickname=nickname,
            )
        return ToutiaoPublishResult(
            ok=True,
            result_url=res_url or WEITOUTIAO_MANAGE_URL,
            submitted=True,
            account_status="logged_in",
            nickname=nickname,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        snap = await _dump_debug(page, "wt_exception") if page is not None else ""
        return ToutiaoPublishResult(
            ok=False,
            error=f"微头条发布异常: {exc!r}",
            debug_snapshot=snap,
            submitted=submitted,
        )
    finally:
        if ctx is not None:
            try:
                closer = getattr(mgr, "close_context", None)
                if callable(closer):
                    await closer(identity.key)
            except Exception:
                pass
            try:
                await ctx.close()
            except Exception:
                pass


# ─────────────────────────── 头条文章发布 ───────────────────────────

async def _insert_article_body_images(
    page,
    editor,
    images: list[str],
    on_stage: Callable[[str], Any] | None = None,
) -> tuple[bool, str]:
    """将本地图片逐张插入头条文章正文末尾。"""
    if not images:
        return True, ""
    for idx, img_path in enumerate(images, start=1):
        await _emit(on_stage, f"正在插入文章正文配图（{idx}/{len(images)}）…")
        try:
            await editor.click(timeout=3000)
            await page.keyboard.press("Control+End")
            await page.keyboard.press("Enter")
            await asyncio.sleep(0.2)
        except Exception:
            pass
        ok = await _upload_files_via_trigger_or_input(
            page,
            [img_path],
            trigger_selectors=load_selectors("article_image_toolbar"),
            input_selectors=load_selectors("article_modal_file_input"),
            local_tab_selectors=load_selectors("article_local_upload_tab"),
            confirm_selectors=load_selectors("article_modal_confirm"),
        )
        if not ok:
            return False, f"第 {idx} 张正文配图上传失败（未找到图片上传控件）"
        await human_wait(page, 900)
    return True, ""


async def _configure_article_cover(
    page,
    *,
    cover_mode: str,
    cover_paths: list[str],
    on_stage: Callable[[str], Any] | None = None,
) -> tuple[bool, str]:
    """设置头条文章封面展示模式（无封面/单图/三图/自动）并按需上传自定义封面图。"""
    mode = str(cover_mode or "auto").strip().lower()
    if mode == "auto" and not cover_paths:
        return True, ""
    if mode == "auto" and cover_paths:
        mode = "triple" if len(cover_paths) >= 3 else "single"

    await _emit(on_stage, f"正在配置文章封面模式（{mode}）…")
    try:
        await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        await asyncio.sleep(0.6)
    except Exception:
        pass

    radio_key = {
        "none": "cover_none_radio",
        "single": "cover_single_radio",
        "triple": "cover_triple_radio",
        "auto": "cover_auto_radio",
    }.get(mode, "cover_single_radio")
    await _click_first_visible(page, load_selectors(radio_key), timeout_ms=3000)
    await asyncio.sleep(0.5)

    if mode in ("none", "auto") or not cover_paths:
        return True, ""

    target_count = 3 if mode == "triple" else 1
    upload_list = cover_paths[:target_count]
    slot_sels = load_selectors("cover_slot")
    for idx, img_path in enumerate(upload_list):
        await _emit(on_stage, f"正在上传文章封面图（{idx + 1}/{len(upload_list)}）…")
        clicked_slot = False
        for sel in slot_sels:
            try:
                loc = page.locator(sel)
                cnt = await loc.count()
                if cnt == 0:
                    continue
                target_loc = loc.nth(min(idx, cnt - 1))
                if await target_loc.is_visible():
                    await target_loc.scroll_into_view_if_needed(timeout=2000)
                    await target_loc.click(timeout=3000)
                    clicked_slot = True
                    break
            except Exception:
                continue
        if not clicked_slot:
            return False, f"未找到第 {idx + 1} 个文章封面上传槽位"
        await asyncio.sleep(0.6)
        await _click_first_visible(page, load_selectors("article_local_upload_tab"), timeout_ms=2500)
        await asyncio.sleep(0.4)
        file_input, _ = await _find_first_attached(page, load_selectors("article_modal_file_input"))
        if file_input is None:
            return False, "封面上传弹窗中未找到文件输入框"
        await file_input.set_input_files(str(Path(img_path).expanduser().resolve()))
        await _wait_images_uploaded(page)
        await _click_first_visible(page, load_selectors("article_modal_confirm"), timeout_ms=4000)
        await human_wait(page, 900)
    return True, ""


async def _toggle_article_checkbox(page, selectors: tuple[str, ...], label: str) -> None:
    """尽力勾选文章声明开关（如原创/头条首发）；若账号未开通权限则优雅跳过。"""
    loc, _ = await _find_first_visible(page, selectors, timeout_ms=2000)
    if loc is None:
        _log.info("未在页面找到「%s」控件（可能未开通对应权益），已跳过", label)
        return
    try:
        already = await loc.evaluate(
            """el => {
                const inp = el.tagName === 'INPUT' ? el : el.querySelector('input[type="checkbox"], input[type="radio"]');
                if (inp) return Boolean(inp.checked) || Boolean(inp.disabled);
                const cls = String(el.className || '');
                return cls.includes('checked') || cls.includes('disabled');
            }"""
        )
        if not already:
            await loc.click(timeout=2500)
            await asyncio.sleep(0.35)
    except Exception as exc:
        _log.info("勾选「%s」跳过: %r", label, exc)


async def publish_article(
    mgr: BrowserManager,
    acc: dict[str, Any],
    *,
    title: str,
    content: str,
    content_format: str = "markdown",
    images: list[str] | None = None,
    cover_mode: str = "auto",
    cover_paths: list[str] | None = None,
    original: bool = False,
    exclusive: bool = False,
    publish_action: str = "publish",
    on_stage: Callable[[str], Any] | None = None,
    on_submit: Callable[[], Awaitable[None] | None] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> ToutiaoPublishResult:
    """使用有头浏览器向今日头条创作者平台发布图文/长文章（支持 Markdown/HTML、正文插图、封面模式、原创声明、存草稿）。"""
    is_draft = str(publish_action or "publish").strip().lower() == "draft"
    try:
        clean_title = clean_article_title(title, strict=not is_draft)
    except ValueError as exc:
        return ToutiaoPublishResult(ok=False, error=str(exc))

    html_body, plain_body = prepare_article_payload(content, content_format)
    if not plain_body and not is_draft:
        return ToutiaoPublishResult(ok=False, error="头条文章正文不能为空")

    body_images = [str(p) for p in (images or []) if str(p or "").strip()]
    cover_list = [str(p) for p in (cover_paths or []) if str(p or "").strip()]

    identity = build_toutiao_identity(acc)
    ctx = None
    page = None
    submitted = False
    try:
        await _emit(on_stage, "正在打开头条号文章发布页…")
        ctx = await mgr.open_headed(identity, foreground=True)
        page = await ctx.new_page()
        await _goto_with_retry(page, ARTICLE_PUBLISH_URL, wait_until="domcontentloaded", timeout=35000)
        await human_wait(page, 2500)
        await _dismiss_popups(page)

        need_login, reason = await _is_login_required(page, ctx)
        if need_login:
            snap = await _dump_debug(page, "art_login_required")
            return ToutiaoPublishResult(
                ok=False,
                error=f"头条号未登录或登录态已失效（{reason}），请先点击「打开登录窗口」完成登录",
                debug_snapshot=snap,
                account_status="expired",
            )

        nickname = await _read_nickname(page)

        # 1) 填写标题
        if clean_title:
            await _emit(on_stage, "正在填写文章标题…")
            title_el, _ = await _find_first_visible(page, load_selectors("article_title"), timeout_ms=8000)
            if title_el is None:
                snap = await _dump_debug(page, "art_no_title")
                return ToutiaoPublishResult(
                    ok=False,
                    error="未找到文章标题输入框（头条后台可能已改版，请查看调试截图并更新 article_title 选择器）",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            ok_title = await _write_prosemirror_content(
                page,
                title_el,
                html_content="",
                plain_text=clean_title,
                prefer_html=False,
            )
            if not ok_title:
                snap = await _dump_debug(page, "art_title_failed")
                return ToutiaoPublishResult(
                    ok=False,
                    error="文章标题写入失败，请检查调试截图",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            await human_wait(page, 600)

        # 2) 填写富文本正文
        await _emit(on_stage, "正在写入文章正文内容…")
        editor, _ = await _find_first_visible(page, load_selectors("article_editor"), timeout_ms=8000)
        if editor is None:
            snap = await _dump_debug(page, "art_no_editor")
            return ToutiaoPublishResult(
                ok=False,
                error="未找到文章正文编辑器（ProseMirror），请查看调试截图",
                debug_snapshot=snap,
                account_status="logged_in",
                nickname=nickname,
            )
        if plain_body or html_body:
            written = await _write_prosemirror_content(
                page,
                editor,
                html_content=html_body,
                plain_text=plain_body,
                prefer_html=(str(content_format or "markdown").lower() != "plain"),
            )
            if not written:
                snap = await _dump_debug(page, "art_body_failed")
                return ToutiaoPublishResult(
                    ok=False,
                    error="文章正文未能成功写入 ProseMirror 编辑器，请查看调试截图",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            await human_wait(page, 900)

        # 3) 正文配图插入
        if body_images:
            ok_img, img_err = await _insert_article_body_images(page, editor, body_images, on_stage=on_stage)
            if not ok_img:
                snap = await _dump_debug(page, "art_body_image_failed")
                return ToutiaoPublishResult(
                    ok=False,
                    error=img_err,
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )

        # 4) 封面配置
        ok_cov, cov_err = await _configure_article_cover(
            page,
            cover_mode=cover_mode,
            cover_paths=cover_list,
            on_stage=on_stage,
        )
        if not ok_cov:
            snap = await _dump_debug(page, "art_cover_failed")
            return ToutiaoPublishResult(
                ok=False,
                error=cov_err,
                debug_snapshot=snap,
                account_status="logged_in",
                nickname=nickname,
            )

        # 5) 声明选项（原创 / 头条首发）
        if original:
            await _emit(on_stage, "正在勾选原创声明…")
            await _toggle_article_checkbox(page, load_selectors("article_original_toggle"), "声明原创")
        if exclusive:
            await _emit(on_stage, "正在勾选头条首发…")
            await _toggle_article_checkbox(page, load_selectors("article_exclusive_toggle"), "头条首发")

        if cancel_event is not None and cancel_event.is_set():
            return ToutiaoPublishResult(ok=False, error="任务已在提交前取消", account_status="logged_in", nickname=nickname)

        await _dismiss_popups(page)
        initial_url = str(page.url or "")

        # 6) 存草稿
        if is_draft:
            await _emit(on_stage, "正在保存文章至头条号草稿箱…")
            clicked = await _click_first_visible(page, load_selectors("article_draft_btn"), timeout_ms=5000)
            if not clicked:
                snap = await _dump_debug(page, "art_no_draft_btn")
                return ToutiaoPublishResult(
                    ok=False,
                    error="未找到文章「存草稿」按钮",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            ok, res_url, err = await _wait_submit_outcome(
                page,
                is_draft=True,
                initial_url=initial_url,
                on_stage=on_stage,
                cancel_event=cancel_event,
                timeout_seconds=25.0,
            )
            if not ok:
                snap = await _dump_debug(page, "art_draft_timeout")
                return ToutiaoPublishResult(
                    ok=False,
                    error=err or "文章存草稿未检测到保存成功提示",
                    debug_snapshot=snap,
                    account_status="logged_in",
                    nickname=nickname,
                )
            return ToutiaoPublishResult(
                ok=True,
                result_url=res_url or CONTENT_MANAGE_URL,
                account_status="logged_in",
                nickname=nickname,
            )

        # 7) 正式发布（支持「预览并发布」->「确认发布」两步流，也兼容直接「发布」）
        await _emit(on_stage, "正在点击「预览并发布」…")
        pub_btn, _ = await _find_first_visible(page, load_selectors("article_publish_btn"), timeout_ms=6000)
        if pub_btn is None:
            snap = await _dump_debug(page, "art_no_publish_btn")
            return ToutiaoPublishResult(
                ok=False,
                error="未找到文章「预览并发布 / 发布」按钮",
                debug_snapshot=snap,
                account_status="logged_in",
                nickname=nickname,
            )
        btn_text = (await pub_btn.inner_text() or "").strip()
        await pub_btn.scroll_into_view_if_needed(timeout=2000)
        await DEFAULT_HUMAN_ENGINE.click_locator(pub_btn, page=page, timeout=4000)
        await human_wait(page, 1400)

        # 检查是否弹出预览确认步骤的「确认发布」按钮
        confirm_btn, _ = await _find_first_visible(page, load_selectors("article_confirm_publish_btn"), timeout_ms=4500)
        if confirm_btn is not None:
            await _emit(on_stage, "正在点击「确认发布」…")
            submitted = True
            if on_submit is not None:
                res = on_submit()
                if asyncio.iscoroutine(res):
                    await res
            await DEFAULT_HUMAN_ENGINE.click_locator(confirm_btn, page=page, timeout=4000)
        elif "预览" not in btn_text:
            submitted = True
            if on_submit is not None:
                res = on_submit()
                if asyncio.iscoroutine(res):
                    await res
        else:
            # 点了「预览并发布」但没出现二次确认按钮，可能是表单校验未通过（如缺封面/标题过短）
            body = await _read_body_text(page)
            for kw in _ERROR_TOAST_KEYWORDS:
                if kw in body:
                    snap = await _dump_debug(page, "art_validation_error")
                    return ToutiaoPublishResult(
                        ok=False,
                        error=f"头条号发布前校验未通过：{kw}",
                        debug_snapshot=snap,
                        submitted=False,
                        account_status="logged_in",
                        nickname=nickname,
                    )
            submitted = True
            if on_submit is not None:
                res = on_submit()
                if asyncio.iscoroutine(res):
                    await res

        await _emit(on_stage, "已提交文章发布，正在等待平台确认…")
        ok, res_url, err = await _wait_submit_outcome(
            page,
            is_draft=False,
            initial_url=initial_url,
            on_stage=on_stage,
            cancel_event=cancel_event,
            timeout_seconds=50.0,
        )
        if not ok:
            snap = await _dump_debug(page, "art_publish_uncertain")
            return ToutiaoPublishResult(
                ok=False,
                error=err or "文章已提交发布，但未捕获到明确成功信号，请到头条后台核对",
                debug_snapshot=snap,
                submitted=submitted,
                account_status="logged_in",
                nickname=nickname,
            )
        return ToutiaoPublishResult(
            ok=True,
            result_url=res_url or CONTENT_MANAGE_URL,
            submitted=True,
            account_status="logged_in",
            nickname=nickname,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        snap = await _dump_debug(page, "art_exception") if page is not None else ""
        return ToutiaoPublishResult(
            ok=False,
            error=f"头条文章发布异常: {exc!r}",
            debug_snapshot=snap,
            submitted=submitted,
        )
    finally:
        if ctx is not None:
            try:
                closer = getattr(mgr, "close_context", None)
                if callable(closer):
                    await closer(identity.key)
            except Exception:
                pass
            try:
                await ctx.close()
            except Exception:
                pass
