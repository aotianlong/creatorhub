"""Grok 视频生成异步批量队列调度器（同账号串行、多账号可控并发）。"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from app import runtime as app_runtime

from .browser_automation import (
    check_grok_login_status,
    generate_grok_video,
    open_grok_login_window,
)
from .gemini_automation import (
    check_gemini_login_status,
    generate_gemini_media,
    open_gemini_login_window,
)
from .muse_automation import (
    check_muse_login_status,
    generate_muse_video,
    open_muse_login_window,
)
from .store import (
    build_grok_identity,
    cancel_job as store_cancel_job,
    claim_next_queued_job,
    get_account,
    get_job,
    update_account,
    update_job,
    utc_now_iso,
)

_log = logging.getLogger("creatorhub.grok.worker")


class GrokQueueWorker:
    """管理 Grok 登录窗口、视频生成队列与任务取消。"""

    def __init__(self, *, max_concurrent: int = 2) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self._running_by_account: dict[int, asyncio.Task] = {}
        self._cancel_events: dict[int, asyncio.Event] = {}
        self._running_job_by_account: dict[int, int] = {}
        self._login_contexts: dict[int, Any] = {}
        self._wake_event: asyncio.Event | None = None
        self._dispatcher_task: asyncio.Task | None = None
        self._stopped = False

    def _require_browser(self):
        mgr = app_runtime.browser
        if mgr is None:
            raise RuntimeError("CreatorHub 浏览器管理器尚未初始化，请稍后重试")
        return mgr

    def ensure_started(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._wake_event is None:
            self._wake_event = asyncio.Event()
        if self._dispatcher_task is None or self._dispatcher_task.done():
            self._stopped = False
            self._dispatcher_task = loop.create_task(self._dispatch_loop(), name="grok-queue-dispatcher")
        self._wake_event.set()

    def notify(self) -> None:
        self.ensure_started()
        if self._wake_event is not None:
            self._wake_event.set()

    async def open_login_browser(self, account_id: int) -> dict[str, Any]:
        acc = get_account(account_id)
        if acc is None:
            raise ValueError(f"账号不存在: {account_id}")
        if account_id in self._running_by_account and not self._running_by_account[account_id].done():
            raise RuntimeError("该账号当前有视频生成任务正在运行，请等待任务完成或取消后再打开登录窗口")
        mgr = self._require_browser()
        provider = str(acc.get("provider") or "grok").lower()
        if provider == "gemini":
            ctx, _page = await open_gemini_login_window(mgr, acc)
            site_label = acc.get("effective_entry_url") or "gemini.google.com"
        elif provider == "muse":
            ctx, _page = await open_muse_login_window(mgr, acc)
            site_label = acc.get("effective_entry_url") or "muse.ai"
        else:
            ctx, _page = await open_grok_login_window(mgr, acc)
            site_label = "grok.com/imagine"
        self._login_contexts[account_id] = ctx
        return {
            "account_id": account_id,
            "provider": provider,
            "opened": True,
            "message": f"已在有头浏览器中打开 {site_label}，请在窗口中完成登录后点击「检测登录态」",
        }

    async def verify_login(self, account_id: int, *, close_after: bool = False) -> dict[str, Any]:
        acc = get_account(account_id)
        if acc is None:
            raise ValueError(f"账号不存在: {account_id}")
        mgr = self._require_browser()
        existing_ctx = self._login_contexts.get(account_id)
        provider = str(acc.get("provider") or "grok").lower()
        check_fn = {"muse": check_muse_login_status, "gemini": check_gemini_login_status}.get(
            provider, check_grok_login_status
        )
        logged_in, status, detail = await check_fn(
            mgr,
            acc,
            existing_ctx=existing_ctx,
            close_after=close_after,
        )
        updates: dict[str, Any] = {"status": status}
        if logged_in:
            updates["last_login_at"] = utc_now_iso()
        updated = update_account(account_id, **updates)
        if close_after and account_id in self._login_contexts:
            try:
                await self._login_contexts[account_id].close()
            except Exception:
                pass
            self._login_contexts.pop(account_id, None)
        return {
            "account": updated,
            "logged_in": logged_in,
            "status": status,
            "detail": detail,
        }

    async def inspect_account_page(
        self,
        account_id: int,
        *,
        url: str = "",
        click_aria: str = "",
        click_text: str = "",
        click_selector: str = "",
        wait_s: float = 5.0,
    ) -> dict[str, Any]:
        """打开目标页并抓取截图与主要交互控件元数据，便于快速校准选择器。"""
        acc = get_account(account_id)
        if acc is None:
            raise ValueError(f"账号不存在: {account_id}")
        mgr = self._require_browser()
        identity = build_grok_identity(acc)
        ctx = await mgr.open_headed(identity, foreground=False)
        page = await ctx.new_page()
        try:
            target = url.strip() or acc.get("effective_entry_url") or "https://grok.com/imagine"
            from .browser_automation import _dump_debug, _goto_with_retry
            await _goto_with_retry(page, target, wait_until="commit", timeout=30000)
            await asyncio.sleep(max(1.0, min(float(wait_s or 5.0), 20.0)))
            if click_selector:
                loc = page.locator(click_selector).last
                if await loc.count():
                    await loc.click(timeout=5000)
                    await asyncio.sleep(2.5)
            elif click_aria:
                loc = page.locator(f'button[aria-label="{click_aria}"]').first
                if await loc.count():
                    await loc.click(timeout=5000)
                    await asyncio.sleep(2.5)
            elif click_text:
                loc = page.locator(f'button:has-text("{click_text}"), a:has-text("{click_text}")').first
                if await loc.count():
                    await loc.click(timeout=5000)
                    await asyncio.sleep(3.0)
            snap = await _dump_debug(page, f"inspect_{acc.get('provider','grok')}_{account_id}")
            controls = await page.evaluate(
                """() => {
                    const pack = (el) => {
                        const rect = el.getBoundingClientRect();
                        return {
                            tag: el.tagName.toLowerCase(),
                            role: el.getAttribute('role') || '',
                            type: el.getAttribute('type') || '',
                            aria: el.getAttribute('aria-label') || '',
                            placeholder: el.getAttribute('placeholder') || el.getAttribute('data-placeholder') || '',
                            testid: el.getAttribute('data-testid') || '',
                            text: (el.innerText || '').trim().slice(0, 60),
                            x: Math.round(rect.x),
                            y: Math.round(rect.y),
                            w: Math.round(rect.width),
                            h: Math.round(rect.height),
                        };
                    };
                    const inputs = [];
                    for (const el of document.querySelectorAll('textarea, [contenteditable="true"], [role="textbox"], input')) {
                        const p = pack(el);
                        if (p.w > 0 && p.h > 0 || p.tag === 'input') inputs.push(p);
                    }
                    const out = [];
                    for (const el of document.querySelectorAll('button, [role="tab"], [role="menu"] *, [role="dialog"] button, [role="listbox"] *, [data-radix-popper-content-wrapper] button, [data-radix-popper-content-wrapper] [role="menuitem"]')) {
                        const p = pack(el);
                        if (!(p.w > 0 && p.h > 0)) continue;
                        if (p.y < -50 || p.x > 1250) continue;
                        if (!p.text && !p.aria && !p.testid) continue;
                        out.push(p);
                    }
                    const videos = Array.from(document.querySelectorAll('video')).map(v => ({
                        src: v.currentSrc || v.src || (v.querySelector('source') && v.querySelector('source').src) || '',
                        poster: (v.poster || '').slice(0, 140),
                        w: Math.round(v.getBoundingClientRect().width),
                        h: Math.round(v.getBoundingClientRect().height),
                    }));
                    const imgs = Array.from(document.querySelectorAll('img')).map(im => ({
                        src: (im.currentSrc || im.src || '').slice(0, 160),
                        alt: (im.alt || '').slice(0, 80),
                        w: Math.round(im.getBoundingClientRect().width),
                        h: Math.round(im.getBoundingClientRect().height),
                        nw: im.naturalWidth || 0,
                        nh: im.naturalHeight || 0,
                    })).filter(im => im.w >= 120 || im.nw >= 256).slice(-12);
                    return {inputs, controls: out.slice(0, 120), videos, imgs};
                }"""
            )
            return {"url": page.url, "snapshot": snap, **controls}
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def close_account_browser(self, account_id: int) -> bool:
        acc = get_account(account_id)
        ctx = self._login_contexts.pop(account_id, None)
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                pass
        if acc is not None and app_runtime.browser is not None:
            try:
                identity = build_grok_identity(acc)
                await app_runtime.browser.close_context(identity.key)
            except Exception:
                pass
        return True

    async def cancel_job(self, job_id: int) -> dict[str, Any] | None:
        ev = self._cancel_events.get(int(job_id))
        if ev is not None:
            ev.set()
        job = store_cancel_job(job_id)
        return job

    def status_summary(self) -> dict[str, Any]:
        running = {
            acc_id: self._running_job_by_account.get(acc_id)
            for acc_id, t in self._running_by_account.items()
            if not t.done()
        }
        return {
            "dispatcher_alive": bool(self._dispatcher_task and not self._dispatcher_task.done()),
            "max_concurrent": self.max_concurrent,
            "running_accounts": running,
            "open_login_accounts": sorted(self._login_contexts.keys()),
        }

    def _busy_account_ids_for_dispatch(self) -> set[int]:
        """返回当前不可并发领取任务的 account_id 集合（含共享同一 profile_dir 的账号，防止 Profile 锁冲突）。"""
        busy_ids = set(self._running_by_account.keys())
        if not busy_ids:
            return busy_ids
        busy_profiles: set[str] = set()
        for aid in busy_ids:
            acc = get_account(aid)
            if acc and acc.get("profile_dir"):
                busy_profiles.add(str(acc["profile_dir"]))
        if busy_profiles:
            from .store import list_accounts
            for acc in list_accounts():
                if str(acc.get("profile_dir") or "") in busy_profiles:
                    busy_ids.add(int(acc["id"]))
        return busy_ids

    async def _dispatch_loop(self) -> None:
        while not self._stopped:
            # 清理已完成任务引用
            for acc_id in list(self._running_by_account.keys()):
                if self._running_by_account[acc_id].done():
                    self._running_by_account.pop(acc_id, None)
                    self._running_job_by_account.pop(acc_id, None)

            while len(self._running_by_account) < self.max_concurrent:
                busy_accounts = self._busy_account_ids_for_dispatch()
                job = claim_next_queued_job(exclude_account_ids=busy_accounts)
                if job is None:
                    break
                acc_id = int(job["account_id"])
                job_id = int(job["id"])
                cancel_ev = asyncio.Event()
                self._cancel_events[job_id] = cancel_ev
                self._running_job_by_account[acc_id] = job_id
                task = asyncio.create_task(
                    self._run_one_job(job, cancel_ev),
                    name=f"grok-job-{job_id}",
                )
                self._running_by_account[acc_id] = task
                task.add_done_callback(lambda _t: self._wake_event.set() if self._wake_event else None)

            if self._wake_event is None:
                await asyncio.sleep(1.0)
                continue
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                continue

    async def _run_one_job(self, job: dict[str, Any], cancel_ev: asyncio.Event) -> None:
        job_id = int(job["id"])
        acc_id = int(job["account_id"])
        try:
            acc = get_account(acc_id)
            if acc is None:
                update_job(
                    job_id,
                    status="failed",
                    stage="账号不存在",
                    error=f"Grok 账号 {acc_id} 已被删除",
                    finished_at=utc_now_iso(),
                )
                return

            mgr = self._require_browser()

            def _on_stage(msg: str) -> None:
                cur = get_job(job_id)
                if cur and cur["status"] == "running":
                    update_job(job_id, stage=str(msg or "")[:240])

            provider = str(job.get("provider") or acc.get("provider") or "grok").lower()
            gen_fn = {"muse": generate_muse_video, "gemini": generate_gemini_media}.get(provider, generate_grok_video)
            result = await gen_fn(
                mgr,
                acc,
                job_id=job_id,
                mode=job["mode"],
                prompt=job["prompt"],
                image_path=job["image_path"],
                aspect_ratio=job["aspect_ratio"],
                duration_seconds=int(job["duration_seconds"] or 0),
                resolution=job["resolution"],
                video_preset=job["video_preset"],
                timeout_seconds=int(job["timeout_seconds"] or 300),
                on_stage=_on_stage,
                cancel_event=cancel_ev,
            )

            if result.account_status:
                acc_updates: dict[str, Any] = {"status": result.account_status}
                if result.account_status == "logged_in":
                    acc_updates["last_login_at"] = utc_now_iso()
                update_account(acc_id, **acc_updates)

            # 若任务在执行过程中已被用户手动取消，保留 canceled 状态
            latest = get_job(job_id)
            if latest and latest["status"] == "canceled":
                return

            if result.ok:
                update_job(
                    job_id,
                    status="done",
                    stage="生成完成",
                    error="",
                    output_path=result.output_path,
                    thumb_path=result.thumb_path,
                    source_video_url=result.source_video_url,
                    file_size=result.file_size,
                    video_duration=result.video_duration,
                    video_width=result.video_width,
                    video_height=result.video_height,
                    debug_snapshot=result.debug_snapshot,
                    finished_at=utc_now_iso(),
                )
            else:
                update_job(
                    job_id,
                    status="failed",
                    stage="生成失败",
                    error=result.error or "未知错误",
                    source_video_url=result.source_video_url,
                    debug_snapshot=result.debug_snapshot,
                    finished_at=utc_now_iso(),
                )
        except Exception as exc:
            _log.exception("执行 Grok 视频生成任务 #%s 异常", job_id)
            update_job(
                job_id,
                status="failed",
                stage="执行异常",
                error=f"任务执行异常: {exc!r}",
                finished_at=utc_now_iso(),
            )
        finally:
            self._cancel_events.pop(job_id, None)
            self._running_job_by_account.pop(acc_id, None)
            if self._wake_event is not None:
                self._wake_event.set()

    async def shutdown(self) -> None:
        self._stopped = True
        for ev in list(self._cancel_events.values()):
            ev.set()
        if self._wake_event is not None:
            self._wake_event.set()
        if self._dispatcher_task is not None and not self._dispatcher_task.done():
            self._dispatcher_task.cancel()
        for task in list(self._running_by_account.values()):
            if not task.done():
                task.cancel()
        for ctx in list(self._login_contexts.values()):
            try:
                await ctx.close()
            except Exception:
                pass
        self._login_contexts.clear()


grok_worker = GrokQueueWorker(max_concurrent=2)
