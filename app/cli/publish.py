"""多平台发布子命令：列表、上传、创建任务、入队 / 立即发布、删除与等待结果。"""
from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Any

from . import PLATFORMS, platform_label
from .client import CreatorHubClient, CreatorHubError
from .output import emit, emit_list, iter_items, progress

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".flv"}
PUBLISH_TERMINAL = {"done", "failed", "canceled", "uncertain", "partial"}

PUBLISH_COLUMNS = [
    ("ID", "id"),
    ("平台", "platform_label"),
    ("标题", "title"),
    ("媒体", "media_type"),
    ("状态", "status"),
    ("方式", "publish_action"),
    ("账号", "account_id"),
    ("预约时间", "scheduled_at"),
    ("创建时间", "created_at"),
]


def add_publish_parser(sub: argparse._SubParsersAction) -> None:
    publish = sub.add_parser("publish", help="创建并管理多平台发布任务")
    pub = publish.add_subparsers(dest="pub_cmd", required=True)

    lst = pub.add_parser("list", help="列出发布任务")
    lst.add_argument("--platform", choices=list(PLATFORMS))
    lst.add_argument("--limit", type=int, default=30, help="最多显示条数（默认 30）")
    lst.set_defaults(handler=handle_publish_list)

    up = pub.add_parser("upload", help="上传媒体文件到服务端，输出可用本地路径")
    up.add_argument("paths", nargs="+", help="本地文件路径")
    up.set_defaults(handler=handle_publish_upload)

    create = pub.add_parser("create", help="创建发布任务（媒体文件会自动上传）")
    create.add_argument("--account-id", type=int, required=True)
    create.add_argument("--media", nargs="*", default=[], help="图集 / 视频本地路径")
    create.add_argument("--media-type", choices=["images", "video"], default="",
                        help="媒体类型；不填时按扩展名自动判断")
    create.add_argument("--title", default="")
    create.add_argument("--desc", default="")
    create.add_argument("--desc-file", default="", help="从文本文件读取正文")
    create.add_argument("--topics", default="", help="话题，逗号分隔")
    create.add_argument("--cover", default="", help="自定义封面本地图片路径")
    create.add_argument("--visibility", default="public",
                        choices=["public", "friends", "private", "unlisted"])
    create.add_argument("--platform-draft", action="store_true",
                        help="发布到平台草稿箱（publish_action=draft）")
    create.add_argument("--local-draft", action="store_true",
                        help="仅保存为 CreatorHub 本地草稿，不入队")
    create.add_argument("--scheduled-at", default="", help="预约发布时间（ISO-8601，可带时区偏移）")
    create.add_argument("--enqueue", action="store_true", help="创建后加入自动发布队列")
    create.add_argument("--run-now", action="store_true", help="创建后立即执行发布")
    create.add_argument("--wait", action="store_true", help="等待任务到达终态")
    create.add_argument("--wait-timeout", type=int, default=900, help="等待发布完成的秒数（默认 900）")
    create.set_defaults(handler=handle_publish_create)

    enq = pub.add_parser("enqueue", help="把本地草稿 / 失败任务重新加入队列")
    enq.add_argument("task_id", type=int)
    enq.add_argument("--wait", action="store_true")
    enq.add_argument("--wait-timeout", type=int, default=900)
    enq.set_defaults(handler=handle_publish_enqueue)

    run = pub.add_parser("run", help="立即执行一条发布任务")
    run.add_argument("task_id", type=int)
    run.add_argument("--wait", action="store_true")
    run.add_argument("--wait-timeout", type=int, default=900)
    run.set_defaults(handler=handle_publish_run)

    dele = pub.add_parser("delete", help="删除发布任务记录")
    dele.add_argument("task_id", type=int)
    dele.add_argument("--yes", action="store_true")
    dele.set_defaults(handler=handle_publish_delete)


def _upload_paths(client: CreatorHubClient, raw_paths: list[str]) -> list[str]:
    paths = []
    for raw in raw_paths:
        path = Path(raw).expanduser().resolve()
        if not path.is_file():
            raise CreatorHubError(f"文件不存在: {raw}")
        paths.append(path)
    if not paths:
        return []
    return client.upload_files(paths)


def _infer_media_type(paths: list[Path]) -> str:
    return "video" if any(path.suffix.lower() in VIDEO_EXTS for path in paths) else "images"


def _find_publish(client: CreatorHubClient, task_id: int) -> dict[str, Any]:
    tasks = iter_items(client.get("/api/publish"))
    for task in tasks:
        if int(task.get("id") or 0) == int(task_id):
            return task
    raise CreatorHubError(f"发布任务 #{task_id} 不存在")


def wait_publish(
    client: CreatorHubClient,
    task_id: int,
    *,
    timeout: float = 900.0,
    interval: float = 3.0,
) -> dict[str, Any]:
    """轮询发布任务列表直到终态；draft 也视为可返回的稳定态。"""
    deadline = time.monotonic() + max(5.0, float(timeout))
    last_status = ""
    while True:
        task = _find_publish(client, task_id)
        status = str(task.get("status") or "")
        if status != last_status:
            progress(f"发布任务 #{task_id} 状态: {status}")
            last_status = status
        if status in PUBLISH_TERMINAL or status == "draft":
            return task
        if time.monotonic() >= deadline:
            raise CreatorHubError(
                f"等待发布任务 #{task_id} 完成超时（{int(timeout)}s），可用 `publish list` 查看最新状态"
            )
        time.sleep(max(0.1, float(interval)))


def _table_rows(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for task in tasks:
        rows.append({
            "id": task.get("id"),
            "platform_label": platform_label(str(task.get("platform") or "")),
            "title": task.get("title") or task.get("desc") or "",
            "media_type": task.get("media_type") or "",
            "status": task.get("status") or "",
            "publish_action": task.get("publish_action") or "",
            "account_id": task.get("account_id"),
            "scheduled_at": task.get("scheduled_at") or "",
            "created_at": task.get("created_at") or "",
        })
    return rows


def handle_publish_list(client: CreatorHubClient, args: argparse.Namespace) -> int:
    tasks = iter_items(client.get("/api/publish", params={"platform": args.platform or ""}))
    visible = tasks[: max(1, args.limit)]
    emit_list(visible, _table_rows(visible), columns=PUBLISH_COLUMNS, json_mode=args.json)
    return 0


def handle_publish_upload(client: CreatorHubClient, args: argparse.Namespace) -> int:
    paths = _upload_paths(client, args.paths)
    emit({"ok": True, "files": paths}, json_mode=args.json)
    return 0


def handle_publish_create(client: CreatorHubClient, args: argparse.Namespace) -> int:
    if args.local_draft and (args.enqueue or args.run_now):
        raise CreatorHubError("--local-draft 与 --enqueue / --run-now 不能同时使用")
    if args.platform_draft and (args.enqueue or args.run_now):
        raise CreatorHubError("--platform-draft（存平台草稿箱）与 --enqueue / --run-now 不能同时使用")

    desc = args.desc
    if args.desc_file:
        path = Path(args.desc_file).expanduser()
        if not path.is_file():
            raise CreatorHubError(f"正文文件不存在: {args.desc_file}")
        desc = path.read_text(encoding="utf-8")

    media_paths: list[Path] = []
    for raw in args.media or []:
        path = Path(raw).expanduser().resolve()
        if not path.is_file():
            raise CreatorHubError(f"媒体文件不存在: {raw}")
        media_paths.append(path)
    uploaded_media = _upload_paths(client, [str(path) for path in media_paths]) if media_paths else []
    uploaded_cover = _upload_paths(client, [args.cover])[0] if args.cover else ""

    media_type = args.media_type or _infer_media_type(media_paths)
    body: dict[str, Any] = {
        "account_id": args.account_id,
        "media_type": media_type,
        "title": args.title,
        "desc": desc,
        "topics": args.topics,
        "media_paths": uploaded_media,
        "cover_path": uploaded_cover,
        "publish_action": "draft" if args.platform_draft else "publish",
        "save_as_draft": bool(args.local_draft),
        "visibility": args.visibility,
        "scheduled_at": args.scheduled_at or None,
    }
    task = client.post("/api/publish", json=body, timeout=180.0)
    task_id = int(task.get("id") or 0)
    if not task_id:
        raise CreatorHubError("服务端未返回发布任务 ID")
    progress(f"已创建发布任务 #{task_id}（状态: {task.get('status')}）")

    if args.enqueue:
        progress("重新入队")
        client.post(f"/api/publish/{task_id}/enqueue")
    if args.run_now:
        progress("立即执行发布")
        res = client.post(f"/api/publish/{task_id}/run-now", params={"async_mode": "true"})
        if res.get("ok") is False:
            raise CreatorHubError(str(res.get("error") or "启动发布失败"))
    if args.wait:
        task = wait_publish(client, task_id, timeout=args.wait_timeout)
    emit(task, json_mode=args.json)
    return 0


def handle_publish_enqueue(client: CreatorHubClient, args: argparse.Namespace) -> int:
    res = client.post(f"/api/publish/{args.task_id}/enqueue")
    if args.wait:
        res = wait_publish(client, args.task_id, timeout=args.wait_timeout)
    emit(res, json_mode=args.json)
    return 0


def handle_publish_run(client: CreatorHubClient, args: argparse.Namespace) -> int:
    res = client.post(f"/api/publish/{args.task_id}/run-now", params={"async_mode": "true"})
    if res.get("ok") is False:
        raise CreatorHubError(str(res.get("error") or "启动发布失败"))
    progress("发布任务已在服务端启动")
    if args.wait:
        res = wait_publish(client, args.task_id, timeout=args.wait_timeout)
    emit(res, json_mode=args.json)
    return 0


def handle_publish_delete(client: CreatorHubClient, args: argparse.Namespace) -> int:
    if not args.yes:
        raise CreatorHubError(f"将删除发布任务 #{args.task_id}，如确认请追加 --yes")
    res = client.delete(f"/api/publish/{args.task_id}")
    emit(res, json_mode=args.json)
    return 0
