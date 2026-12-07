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
            raise ValueError(f"Grok 账号不存在: {account_id}")
        if account_id in self._running_by_account and not self._running_by_account[account_id].done():
            raise RuntimeError("该账号当前有视频生成任务正在运行，请等待任务完成或取消后再打开登录窗口")
        mgr = self._require_browser()
        ctx, _page = await open_grok_login_window(mgr, acc)
        self._login_contexts[account_id] = ctx
        return {
            "account_id": account_id,
            "opened": True,
            "message": "已在有头浏览器中打开 grok.com/imagine，请在窗口中完成登录后点击「检测登录状态」",
        }

    async def verify_login(self, account_id: int, *, close_after: bool = False) -> dict[str, Any]:
        acc = get_account(account_id)
        if acc is None:
            raise ValueError(f"Grok 账号不存在: {account_id}")
        mgr = self._require_browser()
        existing_ctx = self._login_contexts.get(account_id)
        logged_in, status, detail = await check_grok_login_status(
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

    async def _dispatch_loop(self) -> None:
        while not self._stopped:
            # 清理已完成任务引用
            for acc_id in list(self._running_by_account.keys()):
                if self._running_by_account[acc_id].done():
                    self._running_by_account.pop(acc_id, None)
                    self._running_job_by_account.pop(acc_id, None)

            while len(self._running_by_account) < self.max_concurrent:
                busy_accounts = set(self._running_by_account.keys())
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

            result = await generate_grok_video(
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
