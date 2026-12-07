"""快手发布的本地增强补丁（独立模块，减少与上游 ``publish.py`` 的合并冲突）。

将自定义封面稳健上传、500 字描述/话题预算与超字数重试、新手引导关闭、
以及微应用加载失败自动刷新等改动集中在本模块中，通过运行时挂载到
``app.platforms.kuaishou.publish`` 生效，从而保持上游 ``publish.py`` 零改动。
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import re
from pathlib import Path
from typing import List

from . import publish as _publish

MAX_TOPICS = 3

_EXTRA_JOYRIDE_SKIP = (
    '#react-joyride-portal [aria-label="Skip"]',
    '#react-joyride-portal [aria-label="Close"]',
)
_DESC_LIMIT_ERR_KW = ("作品描述超过字数限制",)
_COVER_TRIGGER_SEL = (
    'div[class*="cover-full-editor"]',
    'div[class*="default-cover"]',
    'button:has-text("封面设置")',
    'button:has-text("更换封面")',
    'button:has-text("编辑封面")',
    'button:has-text("设置封面")',
    'div[class*="cover"]:not([class*="label"]) :text-is("编辑封面")',
    'div[class*="cover"]:not([class*="label"]) :text-is("更换封面")',
    'div[class*="cover"]:not([class*="label"]) :text-is("上传封面")',
)
_COVER_UPLOAD_SEL = (
    '.ant-modal div[class*="header-title-item"]:has-text("上传封面")',
    '.ant-modal :text-is("上传封面")',
    '[role="dialog"] div[class*="header-title-item"]:has-text("上传封面")',
    '[role="dialog"] :text-is("上传封面")',
    '.ant-modal :text-is("本地上传")',
    '[role="dialog"] :text-is("本地上传")',
    '.ant-modal button:has-text("上传")',
    '[role="dialog"] button:has-text("上传")',
)
_COVER_MODAL_UPLOAD_BTN_SEL = (
    '.ant-modal :text-is("上传图片")',
    '.ant-modal [class*="cropper-upload"]',
    '.ant-modal button:has-text("上传图片")',
    '[role="dialog"] :text-is("上传图片")',
)
_COVER_INPUT_SEL = (
    '.ant-modal input[type="file"][accept*="image"]',
    '.ant-modal input[type="file"]',
    '[role="dialog"] input[type="file"][accept*="image"]',
    '[role="dialog"] input[type="file"]',
)
_DEFAULT_COVER_CONFIRM_SEL = (
    '.ant-modal button:has-text("确认")',
    '[role="dialog"] button:has-text("确认")',
    '.ant-modal button:has-text("确定")',
    '[role="dialog"] button:has-text("确定")',
    '.ant-modal button:has-text("完成")',
    '[role="dialog"] button:has-text("完成")',
    '.ant-modal button:has-text("保存")',
    '[role="dialog"] button:has-text("保存")',
)

_run_state_var: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "_ks_publish_patch_state", default=None
)


def _merge_joyride_skip(existing: tuple[str, ...]) -> tuple[str, ...]:
    """保留上游 _JOYRIDE_SKIP 选择器并补充 react-joyride-portal 兜底项。"""
    items = list(existing)
    insert_at = 0
    for idx, sel in enumerate(items):
        if "react-joyride" in sel:
            insert_at = idx + 1
    result: list[str] = []
    seen: set[str] = set()
    for sel in [*items[:insert_at], *_EXTRA_JOYRIDE_SKIP, *items[insert_at:]]:
        if sel not in seen:
            seen.add(sel)
            result.append(sel)
    return tuple(result)


def _kuaishou_effective_len(text: str) -> int:
    """估算快手 contenteditable 描述框 innerText 长度（空行 <div><br></div> 额外占 1 字）。"""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return len(normalized) + len(re.findall(r"\n(?=\n)", normalized))


def _trim_to_kuaishou_limit(text: str, max_len: int) -> str:
    s = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    while s and _kuaishou_effective_len(s) > max_len:
        overflow = _kuaishou_effective_len(s) - max_len
        s = s[:-max(1, overflow)].rstrip()
    return s


def _build_kuaishou_body(
    title: str,
    desc: str,
    topics: str = "",
    max_len: int = 500,
    max_topics: int = MAX_TOPICS,
) -> str:
    """组装快手作品描述与话题，兼容逗号/空格分隔话题，限制话题数量并避免 contenteditable 空行溢出 500 字上限。"""
    seen: set[str] = set()
    tags: List[str] = []
    for raw in re.split(r"[,，\s]+", str(topics or "")):
        tag = raw.strip().lstrip("#")
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)

    title_s = str(title or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    desc_s = str(desc or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    base = (f"{title_s}\n{desc_s}" if title_s and desc_s else (title_s or desc_s)).strip()
    base = _trim_to_kuaishou_limit(base, max_len)

    existing_topics = len(re.findall(r"(?:^|[\s\u3000])#[^\s#]+", base))
    allowed_topics = max(0, int(max_topics) - existing_topics)
    tags = tags[:allowed_topics]
    if not tags:
        return base

    chosen: List[str] = []
    for tag in tags:
        candidate_tags = " ".join(f"#{t}" for t in (*chosen, tag))
        candidate = f"{base}\n{candidate_tags}" if base else candidate_tags
        if _kuaishou_effective_len(candidate) <= max_len:
            chosen.append(tag)
        else:
            break
    if not chosen:
        return base
    tag_line = " ".join(f"#{t}" for t in chosen)
    return f"{base}\n{tag_line}" if base else tag_line


async def _has_visible_cover_modal(page) -> bool:
    """判断快手封面设置弹窗是否仍处于可见状态（忽略页面常驻隐藏的 el-dialog）。"""
    for sel in (".ant-modal", '[role="dialog"]'):
        try:
            loc = page.locator(sel)
            for idx in range(min(await loc.count(), 8)):
                cand = loc.nth(idx)
                if not await cand.is_visible():
                    continue
                if sel == ".ant-modal":
                    return True
                txt = (await cand.inner_text() or "").strip()
                if any(k in txt for k in ("封面截取", "上传封面", "裁剪比例", "上传图片")):
                    return True
        except Exception:
            continue
    return False


async def _find_cover_modal_input(page):
    """只在封面弹窗内部查找图片上传 input，避免误命中主表单隐藏文件控件。"""
    for sel in _COVER_INPUT_SEL:
        try:
            loc = page.locator(sel)
            for idx in range(await loc.count()):
                cand = loc.nth(idx)
                acc = str(await cand.get_attribute("accept") or "").lower()
                if "video" in acc or "mp4" in acc:
                    continue
                return cand
        except Exception:
            continue
    return None


async def _cover_upload_ready_in_modal(page) -> bool:
    """确认自定义封面已真正加载到「上传封面」裁剪区（而非被视频解析重置回「封面截取」）。"""
    for sel in (
        '.ant-modal :text-is("清空上传")',
        '[role="dialog"] :text-is("清空上传")',
        '.ant-modal :text-is("重新上传")',
        '[role="dialog"] :text-is("重新上传")',
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                return True
        except Exception:
            continue
    return False


async def _apply_kuaishou_cover(page, cover_path: str, on_stage=None) -> str:
    """上传快手视频自定义封面并确认，成功返回空串，失败返回明确原因。"""
    resolved = str(Path(cover_path).resolve())
    if not Path(resolved).is_file():
        return f"自定义封面文件不存在: {cover_path}"
    await _publish._notify_stage(on_stage, "正在上传快手自定义视频封面…")
    await _publish._dismiss_guides(page)
    fc_state = {"handled": 0}

    def _on_fc(fc):
        fc_state["handled"] += 1
        asyncio.ensure_future(fc.set_files(resolved))

    page.on("filechooser", _on_fc)
    cover_confirm_sel = getattr(_publish, "_COVER_CONFIRM_SEL", _DEFAULT_COVER_CONFIRM_SEL)
    try:
        modal_opened = False
        for attempt in range(2):
            try:
                cover_box = page.locator('div[class*="default-cover"]').first
                if await cover_box.count() and await cover_box.is_visible():
                    await cover_box.scroll_into_view_if_needed(timeout=3000)
                    await cover_box.hover(timeout=2000)
                    await _publish.human_wait(page, 350)
            except Exception:
                pass
            opened = await _publish._click_first_visible(page, _COVER_TRIGGER_SEL, timeout=3500)
            if not opened and attempt == 0:
                await _publish._dismiss_guides(page)
                continue
            if not opened:
                return "未找到快手「封面设置 / 编辑封面」入口，已停止提交以防使用默认封面"
            for _ in range(6):
                await _publish.human_wait(page, 400)
                if fc_state["handled"] > 0 or await _has_visible_cover_modal(page):
                    modal_opened = True
                    break
            if modal_opened:
                break
        if not modal_opened:
            return "点击快手封面入口后未弹出封面设置弹窗，已停止提交以防使用默认封面"

        uploaded = fc_state["handled"] > 0
        if not uploaded:
            # 封面弹窗刚打开时视频帧解析可能重置回「封面截取」，需确保切到「上传封面」并看到「清空上传」
            for _ in range(5):
                await _publish._click_first_visible(page, _COVER_UPLOAD_SEL, timeout=2500)
                await _publish.human_wait(page, 900)
                before_fc = fc_state["handled"]
                submitted_file = False
                if await _publish._click_first_visible(page, _COVER_MODAL_UPLOAD_BTN_SEL, timeout=1500):
                    for _wait_fc in range(5):
                        await _publish.human_wait(page, 400)
                        if fc_state["handled"] > before_fc:
                            submitted_file = True
                            break
                if not submitted_file:
                    modal_input = await _find_cover_modal_input(page)
                    if modal_input is not None:
                        await modal_input.set_input_files(resolved, timeout=10000)
                        submitted_file = True
                if submitted_file:
                    for _wait_ready in range(6):
                        await _publish.human_wait(page, 500)
                        if await _cover_upload_ready_in_modal(page):
                            uploaded = True
                            break
                if uploaded:
                    break

        if not uploaded:
            return "已打开快手封面弹窗，但自定义封面未成功加载到裁剪区（已停止提交以防使用默认封面）"

        await _publish.human_wait(page, 800)
        confirmed = False
        for _ in range(6):
            if await _publish._click_first_visible(page, cover_confirm_sel, timeout=2500):
                confirmed = True
                for _wait in range(10):
                    await _publish.human_wait(page, 600)
                    if not await _has_visible_cover_modal(page):
                        break
                if not await _has_visible_cover_modal(page):
                    break
            elif confirmed:
                if not await _has_visible_cover_modal(page):
                    break
                await _publish.human_wait(page, 600)
            else:
                await _publish.human_wait(page, 500)
        if not confirmed:
            return "已选择快手自定义封面图，但未找到弹窗「确认/完成」按钮"
        # 弹窗关闭后快手会异步完成封面上传并回填 coverKey，稍作等待确保表单状态已绑定
        await _publish.human_wait(page, 1800)
        _publish._log("已完成快手自定义视频封面设置")
        return ""
    except Exception as exc:
        return f"设置快手自定义封面异常: {exc!r}"
    finally:
        try:
            page.remove_listener("filechooser", _on_fc)
        except Exception:
            pass


def install_kuaishou_publish_patch():
    """幂等地将本地增强挂载到 ``app.platforms.kuaishou.publish``。"""
    if getattr(_publish, "_ks_local_patch_installed", False):
        return _publish.publish_kuaishou

    # 1. 补充新手引导跳过选择器
    if hasattr(_publish, "_JOYRIDE_SKIP"):
        _publish._JOYRIDE_SKIP = _merge_joyride_skip(tuple(_publish._JOYRIDE_SKIP))
    else:
        _publish._pub_log.warning("kuaishou publish_patch: 上游缺少 _JOYRIDE_SKIP，跳过引导选择器补丁")

    # 2. 在首次引导关闭前检查「应用加载失败」并自动刷新页面一次
    if hasattr(_publish, "_dismiss_guides"):
        _orig_dismiss_guides = _publish._dismiss_guides

        @functools.wraps(_orig_dismiss_guides)
        async def _patched_dismiss_guides(page) -> None:
            state = _run_state_var.get()
            if state is not None and not state.get("microapp_checked"):
                state["microapp_checked"] = True
                try:
                    body_text = await page.locator("body").inner_text()
                except Exception:
                    body_text = ""
                if "应用加载失败" in body_text:
                    _publish._log("快手发布页微应用加载失败，尝试刷新页面重试")
                    await page.reload(wait_until="domcontentloaded", timeout=40000)
                    await _publish.human_wait(page, 3500)
            await _orig_dismiss_guides(page)

        _publish._dismiss_guides = _patched_dismiss_guides
    else:
        _publish._pub_log.warning("kuaishou publish_patch: 上游缺少 _dismiss_guides，跳过微应用重试补丁")

    # 3. 填写作品描述后若页面提示超字数，自动按安全步长缩减重填
    if hasattr(_publish, "_fill_first") and hasattr(_publish, "_DESC_SEL"):
        _orig_fill_first = _publish._fill_first

        @functools.wraps(_orig_fill_first)
        async def _patched_fill_first(page, selectors, text, timeout=4000) -> bool:
            ok = await _orig_fill_first(page, selectors, text, timeout=timeout)
            if not ok or not text or selectors != _publish._DESC_SEL:
                return ok
            body = str(text)
            for _trim_attempt in range(4):
                await _publish.human_wait(page, 450)
                if not await _publish._visible_text(page, _DESC_LIMIT_ERR_KW):
                    break
                body = _trim_to_kuaishou_limit(body[:-12], max(100, len(body) - 12))
                _publish._log(f"检测到快手描述超字数提示，自动缩减至 {len(body)} 字重试")
                await _orig_fill_first(page, selectors, body, timeout=timeout)
            return ok

        _publish._fill_first = _patched_fill_first
    else:
        _publish._pub_log.warning("kuaishou publish_patch: 上游缺少 _fill_first/_DESC_SEL，跳过描述超限重试补丁")

    # 4. 替换自定义封面上传实现
    if hasattr(_publish, "_apply_kuaishou_cover"):
        _publish._apply_kuaishou_cover = _apply_kuaishou_cover
    else:
        _publish._pub_log.warning("kuaishou publish_patch: 上游缺少 _apply_kuaishou_cover，跳过封面补丁")

    # 5. 包装 publish_kuaishou：预处理描述与话题并初始化单次运行状态（保留上游函数签名）
    _orig_publish_kuaishou = _publish.publish_kuaishou
    _orig_sig = inspect.signature(_orig_publish_kuaishou)

    @functools.wraps(_orig_publish_kuaishou)
    async def _patched_publish_kuaishou(*args, **kwargs):
        bound = _orig_sig.bind(*args, **kwargs)
        bound.apply_defaults()
        if all(k in bound.arguments for k in ("title", "desc", "topics")):
            prepared_body = _build_kuaishou_body(
                bound.arguments["title"],
                bound.arguments["desc"],
                bound.arguments["topics"],
                max_len=500,
            )
            bound.arguments["title"] = ""
            bound.arguments["desc"] = prepared_body
            bound.arguments["topics"] = ""
        token = _run_state_var.set({"microapp_checked": False})
        try:
            return await _orig_publish_kuaishou(*bound.args, **bound.kwargs)
        finally:
            _run_state_var.reset(token)

    _publish.publish_kuaishou = _patched_publish_kuaishou
    _publish._ks_local_patch_installed = True
    return _patched_publish_kuaishou


publish_kuaishou = install_kuaishou_publish_patch()
