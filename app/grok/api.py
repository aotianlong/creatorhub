"""Grok (grok.com) 视频生成 REST API 与独立 Studio 页面路由（/grok, /api/grok/*）。"""
from __future__ import annotations

import mimetypes
import shutil
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field as PydanticField
from sqlmodel import select

from app.api.publishing import PublishIn, add_publish
from app.db import get_session
from app.models import DouyinAccount

from .store import (
    PROVIDER_META,
    append_publish_task_id,
    create_account,
    create_batch_jobs,
    create_job,
    delete_account,
    delete_job,
    get_account,
    get_job,
    grok_uploads_dir,
    list_accounts,
    list_jobs,
    retry_job,
    update_account,
)
from .worker import grok_worker

router = APIRouter()

_STUDIO_HTML_PATH = Path(__file__).with_name("studio.html")
_ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
_MAX_IMAGE_BYTES = 30 * 1024 * 1024  # 30 MB
_PUBLISH_PLATFORMS = frozenset({
    "douyin", "xhs", "rednote", "kuaishou", "shipinhao",
    "tiktok", "bilibili", "instagram", "twitter", "facebook", "youtube",
})


class GrokAccountIn(BaseModel):
    provider: str = "grok"       # grok | muse | gemini
    name: str
    proxy: str = ""
    entry_url: str = ""          # 可选自定义网页入口地址
    linked_account_id: int = 0   # >0 时复用对应 CreatorHub 账号的浏览器 Profile 与原生指纹
    timezone_id: str = "America/Los_Angeles"
    locale: str = "en-US"
    note: str = ""


class GrokAccountUpdate(BaseModel):
    name: str | None = None
    proxy: str | None = None
    entry_url: str | None = None
    linked_account_id: int | None = None
    timezone_id: str | None = None
    locale: str | None = None
    note: str | None = None


class GrokJobIn(BaseModel):
    account_id: int
    provider: str = ""           # 空表示自动跟随所选账号引擎（grok | muse | gemini）
    mode: str = "text_to_video"  # text_to_video | image_to_video | text_to_image | image_to_image
    prompt: str = ""
    image_path: str = ""
    aspect_ratio: str = ""       # "" | 16:9 | 9:16 | 1:1 | 3:2 | 2:3
    duration_seconds: int = 0    # 0=默认
    resolution: str = ""         # "" | 480p | 720p | 1080p
    video_preset: str = ""       # "" | normal | fun | custom | spicy | cinematic
    timeout_seconds: int = 300


class GrokBatchItemIn(BaseModel):
    account_id: int | None = None
    provider: str = ""
    mode: str = ""
    prompt: str = ""
    image_path: str = ""
    aspect_ratio: str | None = None
    duration_seconds: int | None = None
    resolution: str | None = None
    video_preset: str | None = None
    timeout_seconds: int | None = None


class GrokBatchIn(BaseModel):
    account_id: int
    provider: str = ""
    mode: str = "text_to_video"
    aspect_ratio: str = ""
    duration_seconds: int = 0
    resolution: str = ""
    video_preset: str = ""
    timeout_seconds: int = 300
    items: list[GrokBatchItemIn] = PydanticField(default_factory=list)


class GrokSendPublishIn(BaseModel):
    account_id: int
    title: str = ""
    desc: str = ""
    topics: str = ""
    visibility: str = "public"
    publish_action: str = "publish"  # publish | draft
    save_as_draft: bool = True       # 默认先存为 CreatorHub 本地草稿，确认后再发
    use_thumb_as_cover: bool = False


class GrokSendRemixIn(BaseModel):
    target_platform: str = "douyin"
    title_override: str = ""
    recipe_id: str = "vertical_title_frame"


# ─────────────────────────── Studio Web Page ───────────────────────────

@router.get("/ai-video", response_class=HTMLResponse)
@router.get("/grok", response_class=HTMLResponse)
async def grok_studio_page():
    html = _STUDIO_HTML_PATH.read_text(encoding="utf-8")
    return HTMLResponse(
        html,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


# ─────────────────────────── Status & Accounts ───────────────────────────

@router.get("/api/grok/status")
async def grok_status(provider: str = Query(default="")):
    try:
        accounts = list_accounts(provider=provider)
        jobs = list_jobs(provider=provider, limit=200)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    counts = {"queued": 0, "running": 0, "done": 0, "failed": 0, "canceled": 0}
    provider_counts = {"grok": 0, "muse": 0, "gemini": 0}
    for j in jobs:
        st = j.get("status", "")
        if st in counts:
            counts[st] += 1
        pv = j.get("provider", "grok")
        if pv in provider_counts:
            provider_counts[pv] += 1
    return {
        "providers": PROVIDER_META,
        "worker": grok_worker.status_summary(),
        "account_count": len(accounts),
        "logged_in_count": sum(1 for a in accounts if a.get("status") == "logged_in"),
        "job_counts": counts,
        "provider_job_counts": provider_counts,
    }


@router.get("/api/grok/accounts")
async def api_list_accounts(provider: str = Query(default="")):
    try:
        return {"accounts": list_accounts(provider=provider), "providers": PROVIDER_META}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/api/grok/accounts")
async def api_create_account(body: GrokAccountIn):
    try:
        acc = create_account(
            body.name,
            provider=body.provider,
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


@router.put("/api/grok/accounts/{account_id}")
async def api_update_account(account_id: int, body: GrokAccountUpdate):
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
        raise HTTPException(404, "账号不存在")
    if body.proxy is not None or body.linked_account_id is not None:
        await grok_worker.close_account_browser(account_id)
    return {"account": acc}


@router.delete("/api/grok/accounts/{account_id}")
async def api_delete_account(account_id: int, remove_profile: bool = Query(default=False)):
    await grok_worker.close_account_browser(account_id)
    ok = delete_account(account_id, remove_profile=remove_profile)
    if not ok:
        raise HTTPException(404, "Grok 账号不存在")
    return {"ok": True}


@router.post("/api/grok/accounts/{account_id}/open-login")
async def api_open_login(account_id: int):
    try:
        return await grok_worker.open_login_browser(account_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/api/grok/accounts/{account_id}/verify-login")
async def api_verify_login(account_id: int, close_after: bool = Query(default=False)):
    try:
        return await grok_worker.verify_login(account_id, close_after=close_after)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/api/grok/accounts/{account_id}/inspect")
async def api_inspect_account_page(
    account_id: int,
    url: str = Query(default=""),
    click_aria: str = Query(default=""),
    click_text: str = Query(default=""),
    click_selector: str = Query(default=""),
    wait_s: float = Query(default=5.0),
):
    try:
        return await grok_worker.inspect_account_page(
            account_id,
            url=url,
            click_aria=click_aria,
            click_text=click_text,
            click_selector=click_selector,
            wait_s=wait_s,
        )
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None


@router.post("/api/grok/accounts/{account_id}/close-browser")
async def api_close_browser(account_id: int):
    if get_account(account_id) is None:
        raise HTTPException(404, "Grok 账号不存在")
    await grok_worker.close_account_browser(account_id)
    return {"ok": True}


# ─────────────────────────── Image Upload ───────────────────────────

@router.post("/api/grok/upload-image")
async def api_upload_reference_image(file: UploadFile = File(...)):
    orig_name = Path(file.filename or "image.png").name
    ext = Path(orig_name).suffix.lower() or ".png"
    if ext not in _ALLOWED_IMAGE_EXTS:
        raise HTTPException(400, f"仅支持常见图片格式: {', '.join(sorted(_ALLOWED_IMAGE_EXTS))}")
    dest = (grok_uploads_dir() / f"ref_{uuid.uuid4().hex[:12]}{ext}").resolve()
    total = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_IMAGE_BYTES:
                    raise HTTPException(413, "参考图超过 30MB 上限")
                out.write(chunk)
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    if total <= 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "上传图片内容为空")
    return {
        "image_path": str(dest),
        "filename": dest.name,
        "size": total,
    }


# ─────────────────────────── Jobs CRUD & Queue ───────────────────────────

@router.get("/api/grok/jobs")
async def api_list_jobs(
    provider: str = Query(default=""),
    account_id: int | None = Query(default=None),
    status: str = Query(default=""),
    batch_id: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
):
    try:
        jobs = list_jobs(
            provider=provider,
            account_id=account_id,
            status=status,
            batch_id=batch_id,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {
        "jobs": jobs,
        "worker": grok_worker.status_summary(),
    }


@router.get("/api/grok/jobs/{job_id}")
async def api_get_job(job_id: int):
    job = get_job(job_id)
    if job is None:
        raise HTTPException(404, "视频生成任务不存在")
    return {"job": job}


@router.post("/api/grok/jobs")
async def api_create_job(body: GrokJobIn):
    try:
        job = create_job(
            body.account_id,
            provider=body.provider,
            mode=body.mode,
            prompt=body.prompt,
            image_path=body.image_path,
            aspect_ratio=body.aspect_ratio,
            duration_seconds=body.duration_seconds,
            resolution=body.resolution,
            video_preset=body.video_preset,
            timeout_seconds=body.timeout_seconds,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    grok_worker.notify()
    return {"job": job}


@router.post("/api/grok/jobs/batch")
async def api_create_batch(body: GrokBatchIn):
    try:
        batch_id, jobs = create_batch_jobs(
            body.account_id,
            [item.model_dump() for item in body.items],
            defaults={
                "provider": body.provider,
                "mode": body.mode,
                "aspect_ratio": body.aspect_ratio,
                "duration_seconds": body.duration_seconds,
                "resolution": body.resolution,
                "video_preset": body.video_preset,
                "timeout_seconds": body.timeout_seconds,
            },
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    grok_worker.notify()
    return {"batch_id": batch_id, "count": len(jobs), "jobs": jobs}


@router.post("/api/grok/jobs/{job_id}/cancel")
async def api_cancel_job(job_id: int):
    job = await grok_worker.cancel_job(job_id)
    if job is None:
        raise HTTPException(404, "Grok 视频任务不存在")
    return {"job": job}


@router.post("/api/grok/jobs/{job_id}/retry")
async def api_retry_job(job_id: int):
    try:
        job = retry_job(job_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if job is None:
        raise HTTPException(404, "Grok 视频任务不存在")
    grok_worker.notify()
    return {"job": job}


@router.delete("/api/grok/jobs/{job_id}")
async def api_delete_job(job_id: int, delete_files: bool = Query(default=False)):
    try:
        ok = delete_job(job_id, delete_files=delete_files)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if not ok:
        raise HTTPException(404, "Grok 视频任务不存在")
    return {"ok": True}


# ─────────────────────────── Media Preview & Download ───────────────────────────

@router.get("/api/grok/jobs/{job_id}/video")
async def api_job_video(job_id: int, download: bool = Query(default=False)):
    job = get_job(job_id)
    if job is None or not job.get("output_path"):
        raise HTTPException(404, "该任务暂无可播放视频")
    p = Path(job["output_path"])
    if not p.is_file():
        raise HTTPException(404, "本地视频文件不存在")
    if download:
        return FileResponse(str(p), media_type="video/mp4", filename=p.name)
    return FileResponse(str(p), media_type="video/mp4")


@router.get("/api/grok/jobs/{job_id}/media")
async def api_job_media(job_id: int, download: bool = Query(default=False)):
    """通用产物预览/下载（图片或视频，按扩展名返回 MIME）。"""
    job = get_job(job_id)
    if job is None or not job.get("output_path"):
        raise HTTPException(404, "该任务暂无产物")
    p = Path(job["output_path"])
    if not p.is_file():
        raise HTTPException(404, "本地产物文件不存在")
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    return FileResponse(str(p), media_type=mime, filename=p.name if download else None)


@router.get("/api/grok/jobs/{job_id}/thumb")
async def api_job_thumb(job_id: int):
    job = get_job(job_id)
    if job is None or not job.get("thumb_path"):
        raise HTTPException(404, "该任务暂无封面图")
    p = Path(job["thumb_path"])
    if not p.is_file():
        raise HTTPException(404, "封面文件不存在")
    return FileResponse(str(p), media_type=mimetypes.guess_type(p.name)[0] or "image/jpeg")


@router.get("/api/grok/jobs/{job_id}/image")
async def api_job_ref_image(job_id: int):
    job = get_job(job_id)
    if job is None or not job.get("image_path"):
        raise HTTPException(404, "该任务无参考图")
    p = Path(job["image_path"])
    if not p.is_file():
        raise HTTPException(404, "参考图文件不存在")
    return FileResponse(str(p))


# ─────────────────────────── CreatorHub Publish & Remix Bridges ───────────────────────────

@router.get("/api/grok/publish-accounts")
async def api_publish_accounts():
    """列出 CreatorHub 中可用于发布视频或复用浏览器 Profile 的已配置平台账号。"""
    with get_session() as s:
        rows = s.exec(select(DouyinAccount).order_by(DouyinAccount.id.asc())).all()
        items = []
        for acc in rows:
            pf = str(acc.platform or "").lower()
            role = str(acc.account_role or "hybrid").lower()
            if pf not in _PUBLISH_PLATFORMS or role == "crawler":
                continue
            has_auth = bool(acc.creator_storage_state or acc.storage_state or acc.cookie)
            items.append({
                "id": acc.id,
                "platform": pf,
                "nickname": acc.nickname or f"{pf}#{acc.id}",
                "status": acc.status,
                "account_role": role,
                "profile_dir": acc.profile_dir or "",
                "ready": has_auth,
            })
    return {"accounts": items}


@router.post("/api/grok/jobs/{job_id}/publish")
async def api_send_to_publish(job_id: int, body: GrokSendPublishIn, request: Request):
    """将 Grok 生成的本地 MP4 一键发送到 CreatorHub 多平台发布队列或本地草稿。"""
    job = get_job(job_id)
    if job is None or not job.get("output_path") or not Path(job["output_path"]).is_file():
        raise HTTPException(404, "该任务尚未生成有效的本地视频文件")

    title = (body.title or "").strip() or (job.get("prompt") or f"Grok 视频 #{job_id}")[:30]
    desc = (body.desc or "").strip() or (job.get("prompt") or "")
    cover = (
        str(job["thumb_path"])
        if body.use_thumb_as_cover and job.get("media_type") != "image" and job.get("thumb_path") and Path(job["thumb_path"]).is_file()
        else ""
    )

    pub_in = PublishIn(
        account_id=body.account_id,
        media_type="images" if job.get("media_type") == "image" else "video",
        title=title,
        desc=desc,
        topics=body.topics,
        media_paths=[str(Path(job["output_path"]).resolve())],
        cover_path=cover,
        publish_action=body.publish_action,
        save_as_draft=body.save_as_draft,
        visibility=body.visibility,
    )
    created = await add_publish(pub_in, request=request)
    pub_id = int(created.get("id") or 0) if isinstance(created, dict) else 0
    if pub_id:
        append_publish_task_id(job_id, pub_id)
    return {
        "ok": True,
        "publish_task": created,
        "job": get_job(job_id),
    }


@router.post("/api/grok/jobs/{job_id}/send-to-remix")
async def api_send_to_remix(job_id: int, body: GrokSendRemixIn):
    """将 Grok 生成的本地 MP4 一键导入 CreatorHub 视频二创工坊。"""
    job = get_job(job_id)
    if job is None or not job.get("output_path") or not Path(job["output_path"]).is_file():
        raise HTTPException(404, "该任务尚未生成有效的本地视频文件")
    if job.get("media_type") == "image":
        raise HTTPException(400, "图片产物不支持导入视频二创工坊")
    from app.remix.pipeline import create_project_from_source

    title = (body.title_override or "").strip() or (job.get("prompt") or f"Grok 成片 #{job_id}")[:60]
    try:
        project = await create_project_from_source(
            source_kind="local",
            local_paths=[str(Path(job["output_path"]).resolve())],
            recipe_id=body.recipe_id or "vertical_title_frame",
            target_platform=body.target_platform or "douyin",
            title_override=title,
            auto_direct=False,
        )
    except Exception as exc:
        raise HTTPException(400, f"导入视频二创工坊失败: {exc}") from None
    return {"ok": True, "project": project}
