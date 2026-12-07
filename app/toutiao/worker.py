"""今日头条（微头条 / 头条文章）异步发布队列与定时调度器。

特性：
- 同账号严格串行（避免同一持久化 Profile 并发占用），多账号可控并发（默认 1~2）。
- 支持定时发布（scheduled_at）自动到点唤醒执行。
- 跨过点击发布边界后由 on_submit 落盘 submitted=1，异常/中断后标为 uncertain 防止重复发文。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from app import runtime as app_runtime

from .browser_automation import (
    ToutiaoPublishResult,
    check_toutiao_login_status,
    inspect_toutiao_page,
    open_toutiao_login_window,
    publish_article,
    publish_weitoutiao,
)
from .store import (
    cancel_job as store_cancel_job,
    claim_next_due_job,
    claim_specific_job,
    get_account,
    get_job,
    update_account,
    update_job_runtime,
    utc_now_iso,
)

_log = logging.getLogger("creatorhub.toutiao.worker")


class ToutiaoPublishWorker:
    """管理今日头条账号登录窗口与微头条/文章发布任务队列。"""

    def __init__(self, *, max_concurrent: int = 1) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self._running_by_account: dict[int, asyncio.Task] = {}
        self._running_job_by_account: dict[int, int] = {}
        self._cancel_events: dict[int, asyncio.Event] = {}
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
            self._dispatcher_task = loop.create_task(
                self._dispatch_loop(), name="toutiao-publish-dispatcher"
            )
        self._wake_event.set()

    def notify(self) -> None:
        self.ensure_started()
        if self._wake_event is not None:
            self._wake_event.set()

    def is_account_busy(self, account_id: int) -> bool:
        task = self._running_by_account.get(int(account_id))
        return task is not None and not task.done()

    async def open_login_browser(self, account_id: int) -> dict[str, Any]:
        acc = get_account(account_id)
        if acc is None:
            raise ValueError(f"今日头条账号不存在: {account_id}")
        if self.is_account_busy(account_id):
            raise RuntimeError("该头条号当前有发布任务正在执行，请等待完成或取消后再打开登录窗口")
        mgr = self._require_browser()
        ctx, _page = await open_toutiao_login_window(mgr, acc)
        self._login_contexts[int(account_id)] = ctx
        return {
            "account_id": int(account_id),
            "opened": True,
            "message": "已在有头浏览器中打开头条号创作平台（mp.toutiao.com），请完成扫码或手机登录后点击「检测登录态」",
        }

    async def close_login_browser(self, account_id: int) -> dict[str, Any]:
        ctx = self._login_contexts.pop(int(account_id), None)
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                pass
        return {"account_id": int(account_id), "closed": True}

    async def verify_login(self, account_id: int, *, close_after: bool = False) -> dict[str, Any]:
        acc = get_account(account_id)
        if acc is None:
            raise ValueError(f"今日头条账号不存在: {account_id}")
        mgr = self._require_browser()
        existing_ctx = self._login_contexts.get(int(account_id))
        logged_in, status, detail, nickname = await check_toutiao_login_status(
            mgr,
            acc,
            existing_ctx=existing_ctx,
            close_after=close_after,
        )
        updates: dict[str, Any] = {"status": status}
        if logged_in:
            updates["last_login_at"] = utc_now_iso()
        if nickname:
            updates["nickname"] = nickname
        updated = update_account(account_id, **updates)
        if close_after and int(account_id) in self._login_contexts:
            try:
                await self._login_contexts[int(account_id)].close()
            except Exception:
                pass
            self._login_contexts.pop(int(account_id), None)
        return {
            "account": updated,
            "logged_in": logged_in,
            "status": status,
            "nickname": nickname,
            "detail": detail,
        }

    async def inspect_account_page(
        self,
        account_id: int,
        *,
        target: str = "weitoutiao",
        wait_s: float = 4.0,
    ) -> dict[str, Any]:
        acc = get_account(account_id)
        if acc is None:
            raise ValueError(f"今日头条账号不存在: {account_id}")
        if self.is_account_busy(account_id):
            raise RuntimeError("该头条号当前有发布任务正在执行，请稍后再探测页面")
        mgr = self._require_browser()
        return await inspect_toutiao_page(mgr, acc, target=target, wait_s=wait_s)

    async def run_job_now(self, job_id: int) -> dict[str, Any]:
        """手动立即触发某条任务（跳过定时等待）。"""
        existing = get_job(job_id)
        if existing is None:
            raise ValueError(f"发布任务不存在: {job_id}")
        acc_id = int(existing["account_id"])
        if self.is_account_busy(acc_id):
            raise RuntimeError("该头条号当前已有任务正在执行，请稍后再试")
        job = claim_specific_job(job_id)
        if job is None:
            raise ValueError(f"发布任务不存在: {job_id}")
        self._launch_job_task(job)
        return job

    async def cancel_job(self, job_id: int) -> dict[str, Any] | None:
        ev = self._cancel_events.get(int(job_id))
        if ev is not None:
            ev.set()
        job = store_cancel_job(job_id)
        self.notify()
        return job

    def _launch_job_task(self, job: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()
        acc_id = int(job["account_id"])
        job_id = int(job["id"])
        cancel_event = asyncio.Event()
        self._cancel_events[job_id] = cancel_event
        self._running_job_by_account[acc_id] = job_id

        task = loop.create_task(
            self._execute_job(job, cancel_event),
            name=f"toutiao-publish-job-{job_id}",
        )
        self._running_by_account[acc_id] = task

        def _cleanup(_t: asyncio.Task) -> None:
            if self._running_by_account.get(acc_id) is _t:
                self._running_by_account.pop(acc_id, None)
            if self._running_job_by_account.get(acc_id) == job_id:
                self._running_job_by_account.pop(acc_id, None)
            self._cancel_events.pop(job_id, None)
            if self._wake_event is not None:
                self._wake_event.set()

        task.add_done_callback(_cleanup)

    async def _dispatch_loop(self) -> None:
        while not self._stopped:
            try:
                # 清理已完成任务句柄
                for aid, t in list(self._running_by_account.items()):
                    if t.done():
                        self._running_by_account.pop(aid, None)
                        self._running_job_by_account.pop(aid, None)

                while len(self._running_by_account) < self.max_concurrent:
                    if app_runtime.browser is None:
                        break
                    busy_accounts = set(self._running_by_account.keys()) | set(self._login_contexts.keys())
                    job = claim_next_due_job(exclude_account_ids=busy_accounts)
                    if job is None:
                        break
                    self._launch_job_task(job)
            except Exception:
                _log.exception("今日头条队列调度异常")

            assert self._wake_event is not None
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    async def _execute_job(self, job: dict[str, Any], cancel_event: asyncio.Event) -> None:
        job_id = int(job["id"])
        acc_id = int(job["account_id"])
        acc = get_account(acc_id)
        if acc is None:
            update_job_runtime(
                job_id,
                status="failed",
                stage="账号不存在",
                error="绑定的今日头条账号已被删除",
                finished_at=utc_now_iso(),
            )
            return

        # 若该账号之前有打开的登录窗口，先关闭以免 Profile 锁冲突
        login_ctx = self._login_contexts.pop(acc_id, None)
        if login_ctx is not None:
            try:
                await login_ctx.close()
            except Exception:
                pass

        try:
            mgr = self._require_browser()
        except Exception as exc:
            update_job_runtime(
                job_id,
                status="failed",
                stage="浏览器未就绪",
                error=str(exc),
                finished_at=utc_now_iso(),
            )
            return

        def _on_stage(msg: str) -> None:
            update_job_runtime(job_id, stage=str(msg or "")[:200])

        def _on_submit() -> None:
            update_job_runtime(job_id, submitted=True)

        content_type = str(job.get("content_type") or "weitoutiao").lower()
        publish_action = str(job.get("publish_action") or "publish").lower()
        is_draft = publish_action == "draft"

        try:
            if content_type == "article":
                result: ToutiaoPublishResult = await publish_article(
                    mgr,
                    acc,
                    title=str(job.get("title") or ""),
                    content=str(job.get("content") or ""),
                    content_format=str(job.get("content_format") or "markdown"),
                    images=list(job.get("images") or []),
                    cover_mode=str(job.get("cover_mode") or "auto"),
                    cover_paths=list(job.get("cover_paths") or []),
                    original=bool(job.get("original")),
                    exclusive=bool(job.get("exclusive")),
                    publish_action=publish_action,
                    on_stage=_on_stage,
                    on_submit=_on_submit,
                    cancel_event=cancel_event,
                )
            else:
                result = await publish_weitoutiao(
                    mgr,
                    acc,
                    content=str(job.get("content") or ""),
                    topics=list(job.get("topics") or []),
                    images=list(job.get("images") or []),
                    publish_action=publish_action,
                    on_stage=_on_stage,
                    on_submit=_on_submit,
                    cancel_event=cancel_event,
                )
        except asyncio.CancelledError:
            cur = get_job(job_id)
            if cur and cur.get("submitted"):
                update_job_runtime(
                    job_id,
                    status="uncertain",
                    stage="任务已中断（已提交待核对）",
                    error="任务在点击发布后被中断，请到头条号后台核对是否已发布",
                    finished_at=utc_now_iso(),
                )
            else:
                update_job_runtime(
                    job_id,
                    status="canceled",
                    stage="已取消",
                    error="任务已取消",
                    finished_at=utc_now_iso(),
                )
            raise
        except Exception as exc:
            _log.exception("今日头条发布任务 #%s 异常", job_id)
            cur = get_job(job_id)
            submitted_flag = bool(cur and cur.get("submitted"))
            update_job_runtime(
                job_id,
                status="uncertain" if submitted_flag else "failed",
                stage="已提交待核对" if submitted_flag else "执行异常",
                error=f"发布执行异常: {exc!r}",
                finished_at=utc_now_iso(),
            )
            return

        # 同步账号状态与昵称
        acc_updates: dict[str, Any] = {}
        if result.account_status:
            acc_updates["status"] = result.account_status
            if result.account_status == "logged_in":
                acc_updates["last_login_at"] = utc_now_iso()
        if result.nickname:
            acc_updates["nickname"] = result.nickname
        if acc_updates:
            try:
                update_account(acc_id, **acc_updates)
            except Exception:
                pass

        if cancel_event.is_set() and not result.ok and not result.submitted:
            update_job_runtime(
                job_id,
                status="canceled",
                stage="已取消",
                error=result.error or "用户手动取消",
                debug_snapshot=result.debug_snapshot,
                finished_at=utc_now_iso(),
            )
            return

        if result.ok:
            ok_stage = "已保存至头条号草稿箱" if is_draft else (
                "头条文章发布成功" if content_type == "article" else "微头条发布成功"
            )
            update_job_runtime(
                job_id,
                status="done",
                submitted=bool(result.submitted),
                stage=ok_stage,
                result_url=result.result_url,
                error="",
                debug_snapshot=result.debug_snapshot,
                finished_at=utc_now_iso(),
            )
        elif result.submitted:
            update_job_runtime(
                job_id,
                status="uncertain",
                submitted=True,
                stage="已提交发布，结果待人工核对",
                result_url=result.result_url,
                error=result.error or "已点击发布按钮但未捕获确认信号，请到头条号后台核对",
                debug_snapshot=result.debug_snapshot,
                finished_at=utc_now_iso(),
            )
        else:
            update_job_runtime(
                job_id,
                status="failed",
                submitted=False,
                stage="存草稿失败" if is_draft else "发布失败",
                error=result.error or "发布失败",
                debug_snapshot=result.debug_snapshot,
                finished_at=utc_now_iso(),
            )

    async def shutdown(self) -> None:
        self._stopped = True
        if self._wake_event is not None:
            self._wake_event.set()
        if self._dispatcher_task is not None and not self._dispatcher_task.done():
            self._dispatcher_task.cancel()
            try:
                await self._dispatcher_task
            except (asyncio.CancelledError, Exception):
                pass
        for t in list(self._running_by_account.values()):
            if not t.done():
                t.cancel()
        for ctx in list(self._login_contexts.values()):
            try:
                await ctx.close()
            except Exception:
                pass
        self._login_contexts.clear()


toutiao_worker = ToutiaoPublishWorker(max_concurrent=1)
