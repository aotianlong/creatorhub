"""今日头条（微头条 / 头条文章）发布 REST API 与独立工作台路由（/toutiao, /api/toutiao/*）。"""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field as PydanticField
from sqlmodel import select

from app.db import get_session
from app.models import DouyinAccount

from .browser_automation import (
    debug_dir_path,
    get_all_selectors,
    save_selector_overrides,
)
from .markdown_utils import (
    build_weitoutiao_text,
    prepare_article_payload,
)
from .store import (
    create_account,
    create_batch_jobs,
    create_job,
    delete_account,
    delete_job,
    get_account,
    get_job,
    list_accounts,
    list_jobs,
    promote_draft_job,
    retry_job,
    toutiao_uploads_dir,
    update_account,
    update_job_fields,
)
from .worker import toutiao_worker

router = APIRouter()

_STUDIO_HTML_PATH = Path(__file__).with_name("studio.html")
_ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
_MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB


class ToutiaoAccountIn(BaseModel):
    name: str
    proxy: str = ""
    entry_url: str = ""
    linked_account_id: int = 0
    timezone_id: str = "Asia/Shanghai"
    locale: str = "zh-CN"
    note: str = ""


class ToutiaoAccountUpdate(BaseModel):
    name: str | None = None
    proxy: str | None = None
    entry_url: str | None = None
    linked_account_id: int | None = None
    timezone_id: str | None = None
    locale: str | None = None
    note: str | None = None


class ToutiaoJobIn(BaseModel):
    account_id: int
    content_type: str = "weitoutiao"       # weitoutiao | article
    publish_action: str = "publish"        # publish | draft
    save_as_local_draft: bool = False      # True=暂存本地草稿不自动入队
    title: str = ""                        # 头条文章标题（2~30字）
    content: str = ""                      # 正文内容
    content_format: str = ""               # markdown | plain | html
    topics: list[str] | str = PydanticField(default_factory=list)
    images: list[str] = PydanticField(default_factory=list)
    cover_mode: str = "auto"               # auto | none | single | triple
    cover_paths: list[str] = PydanticField(default_factory=list)
    original: bool = False                 # 声明原创
    exclusive: bool = False                # 头条首发
    allow_comment: bool = True
    scheduled_at: str | None = None        # ISO-8601 定时发布时间
    extra_options: dict[str, Any] = PydanticField(default_factory=dict)


class ToutiaoJobUpdate(BaseModel):
    account_id: int | None = None
    content_type: str | None = None
    publish_action: str | None = None
    save_as_local_draft: bool | None = None
    title: str | None = None
    content: str | None = None
    content_format: str | None = None
    topics: list[str] | str | None = None
    images: list[str] | None = None
    cover_mode: str | None = None
    cover_paths: list[str] | None = None
    original: bool | None = None
    exclusive: bool | None = None
    allow_comment: bool | None = None
    scheduled_at: str | None = None
    extra_options: dict[str, Any] | None = None


class ToutiaoBatchIn(BaseModel):
    account_ids: list[int] = PydanticField(default_factory=list)
    stagger_minutes: int = 0
    content_type: str = "weitoutiao"
    publish_action: str = "publish"
    save_as_local_draft: bool = False
    title: str = ""
    content: str = ""
    content_format: str = ""
    topics: list[str] | str = PydanticField(default_factory=list)
    images: list[str] = PydanticField(default_factory=list)
    cover_mode: str = "auto"
    cover_paths: list[str] = PydanticField(default_factory=list)
    original: bool = False
    exclusive: bool = False
    allow_comment: bool = True
    scheduled_at: str | None = None
    extra_options: dict[str, Any] = PydanticField(default_factory=dict)


class ToutiaoPreviewIn(BaseModel):
    content_type: str = "article"
    title: str = ""
    content: str = ""
    content_format: str = "markdown"
    topics: list[str] | str = PydanticField(default_factory=list)


class ToutiaoPromoteIn(BaseModel):
    scheduled_at: str | None = None


class ToutiaoSelectorsIn(BaseModel):
    selectors: dict[str, list[str]] = PydanticField(default_factory=dict)


class ToutiaoInspectIn(BaseModel):
    target: str = "weitoutiao"  # weitoutiao | article | full URL
    wait_s: float = 4.0


# ─────────────────────────── Web Studio Page ───────────────────────────

@router.get("/toutiao", response_class=HTMLResponse)
async def toutiao_studio_page():
    html = _STUDIO_HTML_PATH.read_text(encoding="utf-8")
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


# ─────────────────────────── Status & Preview ───────────────────────────

@router.get("/api/toutiao/status")
async def toutiao_status():
    accounts = list_accounts()
    jobs = list_jobs(limit=300)
    counts = {
        "draft": 0, "queued": 0, "running": 0,
        "done": 0, "uncertain": 0, "failed": 0, "canceled": 0,
    }
    type_counts = {"weitoutiao": 0, "article": 0}
    for j in jobs:
        st = j.get("status", "")
        if st in counts:
            counts[st] += 1
        ct = j.get("content_type", "")
        if ct in type_counts:
            type_counts[ct] += 1
    return {
        "accounts_total": len(accounts),
        "accounts_logged_in": sum(1 for a in accounts if a.get("status") == "logged_in"),
        "jobs_total": len(jobs),
        "counts": counts,
        "type_counts": type_counts,
        "running_accounts": sorted(toutiao_worker._running_by_account.keys()),
    }


@router.post("/api/toutiao/preview")
async def toutiao_preview(body: ToutiaoPreviewIn):
    ct = str(body.content_type or "article").strip().lower()
    if ct == "weitoutiao":
        full_text = build_weitoutiao_text(body.content, body.topics)
        return {
            "content_type": "weitoutiao",
            "plain_text": full_text,
            "char_count": len(full_text),
        }
    html_out, plain_out = prepare_article_payload(body.content, body.content_format)
    return {
        "content_type": "article",
        "title": body.title.strip(),
        "title_len": len(body.title.strip()),
        "html": html_out,
        "plain_text": plain_out,
        "char_count": len(plain_out),
    }


# ─────────────────────────── CreatorHub Profile Candidates ───────────────────────────

@router.get("/api/toutiao/linkable-profiles")
async def toutiao_linkable_profiles():
    """返回 CreatorHub 已有平台账号列表，支持头条号按需复用其浏览器 Profile。"""
    items: list[dict[str, Any]] = []
    try:
        with get_session() as s:
            rows = s.exec(select(DouyinAccount).order_by(DouyinAccount.id.asc())).all()
            for r in rows:
                items.append({
                    "id": int(r.id or 0),
                    "platform": str(r.platform or ""),
                    "nickname": str(r.nickname or ""),
                    "alias": str(r.alias or ""),
                    "status": str(r.status or ""),
                    "has_profile": bool(r.profile_dir),
                })
    except Exception:
        pass
    return {"items": items}


# ─────────────────────────── Accounts ───────────────────────────

@router.get("/api/toutiao/accounts")
async def toutiao_list_accounts():
    return {"accounts": list_accounts()}


@router.post("/api/toutiao/accounts")
async def toutiao_create_account(body: ToutiaoAccountIn):
    try:
        acc = create_account(
            body.name,
            proxy=body.proxy,
            entry_url=body.entry_url,
            linked_account_id=body.linked_account_id,
            timezone_id=body.timezone_id,
            locale=body.locale,
            note=body.note,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"account": acc}


@router.patch("/api/toutiao/accounts/{account_id}")
async def toutiao_update_account(account_id: int, body: ToutiaoAccountUpdate):
    try:
        acc = update_account(
            account_id,
            name=body.name,
            proxy=body.proxy,
            entry_url=body.entry_url,
            linked_account_id=body.linked_account_id,
            timezone_id=body.timezone_id,
            locale=body.locale,
            note=body.note,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if acc is None:
        raise HTTPException(404, "今日头条账号不存在")
    return {"account": acc}


@router.delete("/api/toutiao/accounts/{account_id}")
async def toutiao_delete_account(account_id: int, purge_profile: bool = Query(default=False)):
    if toutiao_worker.is_account_busy(account_id):
        raise HTTPException(409, "该头条号正在执行发布任务，请先取消后再删除")
    await toutiao_worker.close_login_browser(account_id)
    ok = delete_account(account_id, purge_profile=purge_profile)
    if not ok:
        raise HTTPException(404, "今日头条账号不存在")
    return {"deleted": True, "account_id": account_id}


@router.post("/api/toutiao/accounts/{account_id}/login/open")
async def toutiao_open_login(account_id: int):
    try:
        return await toutiao_worker.open_login_browser(account_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/api/toutiao/accounts/{account_id}/login/check")
async def toutiao_check_login(account_id: int, close_after: bool = Query(default=False)):
    try:
        return await toutiao_worker.verify_login(account_id, close_after=close_after)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/api/toutiao/accounts/{account_id}/login/close")
async def toutiao_close_login(account_id: int):
    return await toutiao_worker.close_login_browser(account_id)


@router.post("/api/toutiao/accounts/{account_id}/inspect")
async def toutiao_inspect_account(account_id: int, body: ToutiaoInspectIn):
    try:
        return await toutiao_worker.inspect_account_page(
            account_id, target=body.target, wait_s=body.wait_s
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None


# ─────────────────────────── Image Uploads ───────────────────────────

@router.post("/api/toutiao/upload")
async def toutiao_upload_images(files: list[UploadFile] = File(...)):
    """上传微头条配图、文章正文插图或文章自定义封面图。"""
    if not files:
        raise HTTPException(400, "请选择要上传的图片文件")
    up_dir = toutiao_uploads_dir()
    saved: list[dict[str, Any]] = []
    for f in files:
        ext = Path(f.filename or "").suffix.lower()
        if ext not in _ALLOWED_IMAGE_EXTS:
            raise HTTPException(422, f"仅支持常见图片格式（JPG/PNG/WEBP/GIF/BMP），收到: {f.filename}")
        fname = f"{uuid.uuid4().hex}{ext}"
        dest = up_dir / fname
        size = 0
        with dest.open("wb") as out:
            while True:
                chunk = await f.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > _MAX_IMAGE_BYTES:
                    out.close()
                    dest.unlink(missing_ok=True)
                    raise HTTPException(413, f"单张图片不能超过 20MB: {f.filename}")
                out.write(chunk)
        if size <= 0:
            dest.unlink(missing_ok=True)
            raise HTTPException(422, f"上传的图片为空: {f.filename}")
        saved.append({
            "name": f.filename or fname,
            "filename": fname,
            "path": str(dest.resolve()),
            "url": f"/api/toutiao/uploads/{fname}",
            "size": size,
        })
    return {"files": saved}


@router.get("/api/toutiao/uploads/{filename}")
async def toutiao_get_upload(filename: str):
    safe = Path(filename).name
    if safe != filename:
        raise HTTPException(400, "非法文件名")
    target = toutiao_uploads_dir() / safe
    if not target.is_file():
        raise HTTPException(404, "图片不存在")
    return FileResponse(target, filename=safe, content_disposition_type="inline")


@router.get("/api/toutiao/debug/{filename}")
async def toutiao_get_debug_snapshot(filename: str):
    safe = Path(filename).name
    if safe != filename:
        raise HTTPException(400, "非法文件名")
    target = debug_dir_path() / safe
    if not target.is_file():
        raise HTTPException(404, "调试快照不存在")
    return FileResponse(target, filename=safe, content_disposition_type="inline")


# ─────────────────────────── Publish Jobs ───────────────────────────

@router.get("/api/toutiao/jobs")
async def toutiao_list_jobs(
    account_id: int | None = Query(default=None),
    content_type: str = Query(default=""),
    status: str = Query(default=""),
    batch_id: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
):
    try:
        jobs = list_jobs(
            account_id=account_id,
            content_type=content_type,
            status=status,
            batch_id=batch_id,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"jobs": jobs}


@router.get("/api/toutiao/jobs/{job_id}")
async def toutiao_get_job(job_id: int):
    job = get_job(job_id)
    if job is None:
        raise HTTPException(404, "发布任务不存在")
    return {"job": job}


@router.post("/api/toutiao/jobs")
async def toutiao_create_job(body: ToutiaoJobIn):
    try:
        job = create_job(
            body.account_id,
            content_type=body.content_type,
            publish_action=body.publish_action,
            save_as_local_draft=body.save_as_local_draft,
            title=body.title,
            content=body.content,
            content_format=body.content_format,
            topics=body.topics,
            images=body.images,
            cover_mode=body.cover_mode,
            cover_paths=body.cover_paths,
            original=body.original,
            exclusive=body.exclusive,
            allow_comment=body.allow_comment,
            scheduled_at=body.scheduled_at,
            extra_options=body.extra_options,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if job["status"] == "queued":
        toutiao_worker.notify()
    return {"job": job}


@router.post("/api/toutiao/jobs/batch")
async def toutiao_create_batch(body: ToutiaoBatchIn):
    try:
        batch_id, jobs = create_batch_jobs(
            body.account_ids,
            stagger_minutes=body.stagger_minutes,
            scheduled_at=body.scheduled_at,
            content_type=body.content_type,
            publish_action=body.publish_action,
            save_as_local_draft=body.save_as_local_draft,
            title=body.title,
            content=body.content,
            content_format=body.content_format,
            topics=body.topics,
            images=body.images,
            cover_mode=body.cover_mode,
            cover_paths=body.cover_paths,
            original=body.original,
            exclusive=body.exclusive,
            allow_comment=body.allow_comment,
            extra_options=body.extra_options,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if any(j["status"] == "queued" for j in jobs):
        toutiao_worker.notify()
    return {"batch_id": batch_id, "jobs": jobs}


@router.patch("/api/toutiao/jobs/{job_id}")
async def toutiao_update_job(job_id: int, body: ToutiaoJobUpdate):
    try:
        job = update_job_fields(
            job_id,
            account_id=body.account_id,
            content_type=body.content_type,
            publish_action=body.publish_action,
            save_as_local_draft=body.save_as_local_draft,
            title=body.title,
            content=body.content,
            content_format=body.content_format,
            topics=body.topics,
            images=body.images,
            cover_mode=body.cover_mode,
            cover_paths=body.cover_paths,
            original=body.original,
            exclusive=body.exclusive,
            allow_comment=body.allow_comment,
            scheduled_at=body.scheduled_at,
            extra_options=body.extra_options,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if job is None:
        raise HTTPException(404, "发布任务不存在")
    if job["status"] == "queued":
        toutiao_worker.notify()
    return {"job": job}


@router.post("/api/toutiao/jobs/{job_id}/promote")
async def toutiao_promote_job(job_id: int, body: ToutiaoPromoteIn | None = None):
    try:
        job = promote_draft_job(job_id, scheduled_at=(body.scheduled_at if body else None))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if job is None:
        raise HTTPException(404, "发布任务不存在")
    toutiao_worker.notify()
    return {"job": job}


@router.post("/api/toutiao/jobs/{job_id}/run")
async def toutiao_run_job_now(job_id: int):
    try:
        job = await toutiao_worker.run_job_now(job_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"job": job}


@router.post("/api/toutiao/jobs/{job_id}/retry")
async def toutiao_retry_job(job_id: int):
    try:
        job = retry_job(job_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if job is None:
        raise HTTPException(404, "发布任务不存在")
    toutiao_worker.notify()
    return {"job": job}


@router.post("/api/toutiao/jobs/{job_id}/cancel")
async def toutiao_cancel_job(job_id: int):
    job = await toutiao_worker.cancel_job(job_id)
    if job is None:
        raise HTTPException(404, "发布任务不存在")
    return {"job": job}


@router.delete("/api/toutiao/jobs/{job_id}")
async def toutiao_delete_job(job_id: int):
    try:
        ok = delete_job(job_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if not ok:
        raise HTTPException(404, "发布任务不存在")
    return {"deleted": True, "job_id": job_id}


# ─────────────────────────── Selectors Hot Override ───────────────────────────

@router.get("/api/toutiao/selectors")
async def toutiao_get_selectors():
    return {"selectors": get_all_selectors()}


@router.put("/api/toutiao/selectors")
async def toutiao_put_selectors(body: ToutiaoSelectorsIn):
    merged = save_selector_overrides(body.selectors)
    return {"selectors": merged}
