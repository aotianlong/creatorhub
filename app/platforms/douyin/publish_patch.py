"""抖音发布本地增强补丁（独立模块，减少与上游 publish.py 合并冲突）。

主要修复：预览区出现「上传失败，重新上传」时，自动点击重试并重新 set_input_files，
避免一次瞬时上传失败直接判死整个任务。
"""
from __future__ import annotations

import contextvars
import functools
import inspect
from typing import Any

from . import publish as _publish

_upload_retry_var: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "dy_upload_retry", default=None
)

_REUPLOAD_SEL = (
    'div[class*="phone-screen"] :text-is("重新上传")',
    'div[class*="preview"] :text-is("重新上传")',
    'button:has-text("重新上传")',
    ':text-is("重新上传")',
    'text=重新上传',
)


async def _try_click_reupload(page) -> bool:
    if hasattr(_publish, "_click_first"):
        if await _publish._click_first(page, _REUPLOAD_SEL, timeout=2500):
            return True
    for sel in _REUPLOAD_SEL:
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                await loc.click(timeout=2500)
                return True
        except Exception:
            continue
    try:
        loc = page.get_by_text("重新上传", exact=False).first
        if await loc.count() and await loc.is_visible():
            await loc.click(timeout=2500)
            return True
    except Exception:
        pass
    return False


async def _patched_wait_upload_complete(
    page,
    timeout_ms: int,
    on_stage=None,
    net_monitor=None,
    size_label: str = "",
) -> str:
    """在上游等待逻辑上增加「上传失败 → 重新上传」自动重试。"""
    tracker = _publish.UploadProgressTracker(max(30.0, timeout_ms / 1000.0))
    last_prog = ""
    retries = 0
    max_retries = 3
    retry_payload = _upload_retry_var.get()

    while True:
        err_kw = await _publish._visible_any(page, _publish._UPLOAD_ERR_KW)
        if err_kw:
            can_retry = (
                retries < max_retries
                and ("上传失败" in err_kw or "转码失败" in err_kw)
                and isinstance(retry_payload, dict)
                and retry_payload.get("files")
            )
            if can_retry:
                retries += 1
                await _publish._notify_stage(
                    on_stage, f"检测到抖音上传失败，正在第 {retries}/{max_retries} 次重新上传…"
                )
                _publish._log(f"抖音上传失败({err_kw})，自动重试 {retries}/{max_retries}")
                await _try_click_reupload(page)
                await _publish.human_wait(page, 800)
                try:
                    await _publish._set_upload_files(
                        page,
                        str(retry_payload.get("media_type") or "video"),
                        list(retry_payload.get("files") or []),
                    )
                except Exception as exc:
                    _publish._log(f"抖音重新 set_input_files 失败: {exc!r}")
                    return f"抖音媒体上传失败({err_kw})；自动重试时重新选择文件失败: {exc!r}"
                await _publish.human_wait(page, 1500)
                tracker = _publish.UploadProgressTracker(max(30.0, timeout_ms / 1000.0))
                last_prog = ""
                if net_monitor is not None:
                    try:
                        net_monitor.consume_new()
                    except Exception:
                        pass
                continue
            return f"抖音媒体上传失败({err_kw})"

        prog_txt = await _publish._read_upload_progress(page)
        prog_busy = bool(prog_txt and "%" in prog_txt and "100%" not in prog_txt)
        busy_kw = await _publish._visible_any(page, _publish._UPLOAD_BUSY_KW)
        if prog_busy:
            tracker.note_activity(f"uploading:{prog_txt}", phase="uploading", label=prog_txt)
            if prog_txt != last_prog:
                last_prog = prog_txt
                await _publish._notify_stage(on_stage, f"正在上传视频（{prog_txt}）…")
        elif busy_kw:
            tracker.note_activity(f"busy:{busy_kw}", phase="processing", label=busy_kw)
            if last_prog != busy_kw:
                last_prog = busy_kw
                await _publish._notify_stage(on_stage, f"正在{busy_kw}…")
        if net_monitor is not None and net_monitor.consume_new():
            tracker.note_pulse(phase="uploading")
        if not prog_busy and not busy_kw:
            # 若仍可见失败文案，不要误判成功
            err_kw2 = await _publish._visible_any(page, _publish._UPLOAD_ERR_KW)
            if err_kw2:
                continue
            return ""
        reason = tracker.timeout_reason()
        if reason:
            size_part = f"文件 {size_label}，" if size_label else ""
            prog_part = f"最后进度：{tracker.last_label}，" if tracker.last_label else ""
            hint = (
                "可在「系统设置 → 专家参数」调大「发布上传等待上限（秒）」后重试"
                if reason == "hard_cap"
                else "长时间无进展，请检查网络或文件状态后重试"
            )
            return (
                f"抖音视频上传或转码超时（{size_part}{prog_part}"
                f"已等待 {int(round(tracker.elapsed()))} 秒）；{hint}"
            )
        await _publish.human_wait(page, 1500)


def install_douyin_publish_patch():
    """幂等地将本地增强挂载到 app.platforms.douyin.publish。"""
    if getattr(_publish, "_dy_local_patch_installed", False):
        return _publish.publish_douyin

    _publish._wait_upload_complete = _patched_wait_upload_complete

    _orig_publish = _publish.publish_douyin
    _orig_sig = inspect.signature(_orig_publish)

    @functools.wraps(_orig_publish)
    async def _patched_publish_douyin(*args, **kwargs):
        bound = _orig_sig.bind(*args, **kwargs)
        bound.apply_defaults()
        media_type = str(bound.arguments.get("media_type") or "video")
        media_paths = list(bound.arguments.get("media_paths") or [])
        files = [str(p) for p in media_paths if p]
        token = _upload_retry_var.set(
            {"media_type": media_type, "files": files[:1] if media_type == "video" else files}
        )
        try:
            return await _orig_publish(*bound.args, **bound.kwargs)
        finally:
            _upload_retry_var.reset(token)

    _publish.publish_douyin = _patched_publish_douyin
    _publish._dy_local_patch_installed = True
    _publish._pub_log.info("douyin publish_patch installed: upload auto-retry enabled")
    return _patched_publish_douyin


publish_douyin = install_douyin_publish_patch()
