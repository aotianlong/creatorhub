"""采集 / 监控 / 内容库子命令：主页作品监控、关键词采集、内容记录与批量下载。"""
from __future__ import annotations

import argparse
import time
from typing import Any

from . import PLATFORMS, platform_label
from .client import CreatorHubClient, CreatorHubError
from .output import emit, emit_list, iter_items, progress, split_csv

MONITOR_COLUMNS = [
    ("ID", "id"),
    ("平台", "platform_label"),
    ("昵称/目标", "target_label"),
    ("别名", "alias"),
    ("分组", "group_name"),
    ("启用", "enabled"),
    ("间隔(秒)", "interval_seconds"),
    ("作品数", "content_count"),
    ("最近抓取", "last_scan_at"),
    ("错误", "last_error"),
]

COLLECTION_COLUMNS = [
    ("ID", "id"),
    ("平台", "platform_label"),
    ("关键词", "keywords_label"),
    ("状态", "status"),
    ("进度", "progress_label"),
    ("账号", "account_id"),
    ("创建时间", "created_at"),
]

CONTENT_COLUMNS = [
    ("ID", "id"),
    ("平台", "platform_label"),
    ("标题/简介", "desc"),
    ("类型", "media_type"),
    ("下载状态", "download_status"),
    ("点赞", "like_count"),
    ("评论", "comment_count"),
    ("捕获时间", "captured_at"),
]

COLLECTION_TERMINAL = {"done", "partial", "failed", "canceled"}


def _platform_choices(parser: argparse.ArgumentParser, *, default: str | None = None) -> None:
    kwargs: dict[str, Any] = {"choices": list(PLATFORMS)}
    if default is not None:
        kwargs["default"] = default
    parser.add_argument("--platform", **kwargs)


def add_collect_parser(sub: argparse._SubParsersAction) -> None:
    _add_monitors_parser(sub)
    _add_keyword_parser(sub)
    _add_contents_parser(sub)


# ── 主页作品监控 ──────────────────────────────────────────────
def _add_monitors_parser(sub: argparse._SubParsersAction) -> None:
    monitors = sub.add_parser("monitors", help="主页作品监控（创作者主页定时抓取）")
    mon = monitors.add_subparsers(dest="mon_cmd", required=True)

    lst = mon.add_parser("list", help="列出监控目标")
    lst.add_argument("--platform", choices=list(PLATFORMS))
    lst.set_defaults(handler=handle_monitors_list)

    add = mon.add_parser("add", help="添加创作者主页监控")
    add.add_argument("target", help="创作者主页链接 / 分享文案 / 平台 ID")
    _platform_choices(add, default="douyin")
    add.add_argument("--account-id", type=int, default=0, help="执行抓取的账号 ID（可选）")
    add.add_argument("--interval", type=int, default=300, help="自动抓取间隔秒数（默认 300）")
    add.add_argument("--alias", default="")
    add.add_argument("--group", default="")
    add.add_argument("--tags", default="", help="逗号分隔标签")
    add.add_argument("--no-download", action="store_true", help="只记录作品，不自动下载媒体")
    add.add_argument("--media-filter", choices=["all", "video", "images"], default="",
                     help="自动下载的媒体类型过滤")
    add.add_argument("--initial-backfill-count", type=int, default=None, help="首次回填作品条数")
    add.add_argument("--min-likes", type=int, default=0)
    add.add_argument("--min-comments", type=int, default=0)
    add.add_argument("--recent-days", type=int, default=0)
    add.add_argument("--include-keywords", default="", help="只记录包含这些关键词的作品（逗号分隔）")
    add.add_argument("--exclude-keywords", default="", help="排除包含这些关键词的作品（逗号分隔）")
    add.set_defaults(handler=handle_monitors_add)

    run = mon.add_parser("run", help="立即抓取一次")
    run.add_argument("target_id", type=int)
    run.add_argument("--block", action="store_true", help="阻塞等待本机抓取完成（默认异步触发）")
    run.set_defaults(handler=handle_monitors_run)

    toggle = mon.add_parser("toggle", help="启用 / 停用监控")
    toggle.add_argument("target_id", type=int)
    toggle.set_defaults(handler=handle_monitors_toggle)

    dele = mon.add_parser("delete", help="删除监控目标")
    dele.add_argument("target_id", type=int)
    dele.add_argument("--yes", action="store_true")
    dele.set_defaults(handler=handle_monitors_delete)


def handle_monitors_list(client: CreatorHubClient, args: argparse.Namespace) -> int:
    raw = client.get("/api/monitors", params={"platform": args.platform or ""})
    rows = iter_items(raw)
    for row in rows:
        row["platform_label"] = platform_label(str(row.get("platform") or ""))
        row["target_label"] = row.get("nickname") or row.get("keyword") or row.get("sec_uid") or ""
        row["last_error"] = row.get("last_error") or ""
    emit_list(raw, rows, columns=MONITOR_COLUMNS, json_mode=args.json)
    return 0


def handle_monitors_add(client: CreatorHubClient, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        "url_or_secuid": args.target,
        "platform": args.platform,
        "target_kind": "creator",
        "account_id": args.account_id or None,
        "interval_seconds": args.interval,
        "alias": args.alias,
        "group_name": args.group,
        "tags": split_csv(args.tags),
        "download_enabled": not args.no_download,
        "min_like_count": args.min_likes,
        "min_comment_count": args.min_comments,
        "recent_days": args.recent_days,
        "include_keywords": split_csv(args.include_keywords),
        "exclude_keywords": split_csv(args.exclude_keywords),
    }
    if args.media_filter:
        body["media_filter"] = args.media_filter
    if args.initial_backfill_count is not None:
        body["initial_backfill_count"] = args.initial_backfill_count
    res = client.post("/api/monitors", json=body, timeout=180.0)
    emit(res, json_mode=args.json)
    return 0


def handle_monitors_run(client: CreatorHubClient, args: argparse.Namespace) -> int:
    params = {} if args.block else {"async_mode": "true"}
    res = client.post(f"/api/monitors/{args.target_id}/run-now", params=params, timeout=None if args.block else 60.0)
    emit(res, json_mode=args.json)
    if not args.block:
        progress("抓取已在服务端异步执行；可用 monitors list 或 queue list 查看进度")
    return 0


def handle_monitors_toggle(client: CreatorHubClient, args: argparse.Namespace) -> int:
    emit(client.post(f"/api/monitors/{args.target_id}/toggle"), json_mode=args.json)
    return 0


def handle_monitors_delete(client: CreatorHubClient, args: argparse.Namespace) -> int:
    if not args.yes:
        raise CreatorHubError(f"将删除监控 #{args.target_id}，如确认请追加 --yes")
    emit(client.delete(f"/api/monitors/{args.target_id}"), json_mode=args.json)
    return 0


# ── 关键词采集 ──────────────────────────────────────────────
def _add_keyword_parser(sub: argparse._SubParsersAction) -> None:
    collect = sub.add_parser("collect", help="关键词搜索采集（按平台搜索词抓取作品）")
    col = collect.add_subparsers(dest="col_cmd", required=True)

    kw = col.add_parser("keyword", help="创建关键词采集任务")
    kw.add_argument("keywords", nargs="+", help="一个或多个搜索关键词")
    _platform_choices(kw, default="douyin")
    kw.add_argument("--account-id", type=int, default=0)
    kw.add_argument("--max-per-keyword", type=int, default=20, help="每个关键词最多采集条数（默认 20）")
    kw.add_argument("--max-pages", type=int, default=12, help="每个关键词最多翻页数（默认 12）")
    kw.add_argument("--min-likes", type=int, default=0)
    kw.add_argument("--min-comments", type=int, default=0)
    kw.add_argument("--download-media", action="store_true", help="采集时自动下载媒体")
    kw.add_argument("--video-quality", default="", choices=["", "highest", "1080", "720", "540", "lowest"])
    kw.add_argument("--download-dir", default="")
    kw.add_argument("--wait", action="store_true", help="等待采集任务完成")
    kw.add_argument("--timeout", type=int, default=1800, help="等待采集完成的秒数（默认 1800）")
    kw.add_argument("--poll-interval", type=float, default=5.0)
    kw.set_defaults(handler=handle_collect_keyword)

    lst = col.add_parser("list", help="列出关键词采集任务")
    lst.add_argument("--platform", choices=list(PLATFORMS))
    lst.add_argument("--limit", type=int, default=30)
    lst.set_defaults(handler=handle_collect_list)

    get = col.add_parser("get", help="查看采集任务详情")
    get.add_argument("job_id", type=int)
    get.set_defaults(handler=handle_collect_get)

    cancel = col.add_parser("cancel", help="取消采集任务")
    cancel.add_argument("job_id", type=int)
    cancel.set_defaults(handler=handle_collect_cancel)


def wait_collection(
    client: CreatorHubClient,
    job_id: int,
    *,
    timeout: float = 1800.0,
    interval: float = 5.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(5.0, float(timeout))
    last_marker = ""
    while True:
        job = client.get(f"/api/collections/{job_id}")
        status = str(job.get("status") or "")
        percent = job.get("progress_percent")
        marker = f"{status}|{percent}"
        if marker != last_marker:
            progress(f"采集任务 #{job_id} 状态: {status}" + (f"（{percent}%）" if percent is not None else ""))
            last_marker = marker
        if status in COLLECTION_TERMINAL:
            return job
        if time.monotonic() >= deadline:
            raise CreatorHubError(
                f"等待采集任务 #{job_id} 完成超时（{int(timeout)}s），可用 `collect get {job_id}` 查看进度"
            )
        time.sleep(max(0.05, float(interval)))


def handle_collect_keyword(client: CreatorHubClient, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        "platform": args.platform,
        "account_id": args.account_id or None,
        "source_type": "keyword",
        "keywords": args.keywords,
        "max_contents_per_keyword": args.max_per_keyword,
        "max_pages_per_keyword": args.max_pages,
        "min_likes": args.min_likes,
        "min_comments": args.min_comments,
        "download_media": bool(args.download_media),
        "download_dir": args.download_dir,
    }
    if args.video_quality:
        body["video_quality"] = args.video_quality
    job = client.post("/api/collections", json=body, timeout=120.0)
    job_id = int(job.get("id") or 0)
    if not job_id:
        raise CreatorHubError("服务端未返回采集任务 ID")
    progress(f"已创建采集任务 #{job_id}（状态: {job.get('status')}）")
    if args.wait:
        job = wait_collection(client, job_id, timeout=args.timeout, interval=args.poll_interval)
    emit(job, json_mode=args.json)
    return 0


def handle_collect_list(client: CreatorHubClient, args: argparse.Namespace) -> int:
    raw = client.get("/api/collections", params={
        "platform": args.platform or "", "limit": args.limit,
    })
    jobs = iter_items(raw)
    for job in jobs:
        job["platform_label"] = platform_label(str(job.get("platform") or ""))
        keywords = job.get("keywords") or []
        job["keywords_label"] = "、".join(str(item) for item in keywords[:3])
        percent = job.get("progress_percent")
        job["progress_label"] = f"{percent}%" if percent is not None else ""
    emit_list(raw, jobs, columns=COLLECTION_COLUMNS, json_mode=args.json)
    return 0


def handle_collect_get(client: CreatorHubClient, args: argparse.Namespace) -> int:
    emit(client.get(f"/api/collections/{args.job_id}"), json_mode=True)
    return 0


def handle_collect_cancel(client: CreatorHubClient, args: argparse.Namespace) -> int:
    emit(client.post(f"/api/collections/{args.job_id}/cancel"), json_mode=args.json)
    return 0


# ── 内容库 ──────────────────────────────────────────────────
def _add_contents_parser(sub: argparse._SubParsersAction) -> None:
    contents = sub.add_parser("contents", help="监控内容库（浏览与批量下载）")
    con = contents.add_subparsers(dest="con_cmd", required=True)

    lst = con.add_parser("list", help="浏览内容记录")
    lst.add_argument("--platform", choices=list(PLATFORMS))
    lst.add_argument("--q", default="", help="标题 / 简介关键词")
    lst.add_argument("--download-status", default="",
                     help="下载状态过滤，如 done / pending / failed")
    lst.add_argument("--media-type", choices=["", "video", "images"], default="")
    lst.add_argument("--page", type=int, default=1)
    lst.add_argument("--page-size", type=int, default=20, help="每页条数（默认 20）")
    lst.set_defaults(handler=handle_contents_list)

    down = con.add_parser("download", help="批量下载内容媒体")
    down.add_argument("ids", nargs="+", type=int, help="内容记录 ID（contents list 中的 ID）")
    down.set_defaults(handler=handle_contents_download)


def handle_contents_list(client: CreatorHubClient, args: argparse.Namespace) -> int:
    data = client.get("/api/contents", params={
        "platform": args.platform or "",
        "q": args.q,
        "download_status": args.download_status,
        "media_type": args.media_type,
        "page": args.page,
        "page_size": args.page_size,
        "paginate": "true",
    })
    rows = iter_items(data)
    for row in rows:
        row["platform_label"] = platform_label(str(row.get("platform") or ""))
        row["captured_at"] = row.get("captured_at") or ""
    emit_list(data, rows, columns=CONTENT_COLUMNS, json_mode=args.json)
    if not args.json and isinstance(data, dict):
        print(f"\n共 {data.get('total', len(rows))} 条 · 第 {data.get('page', 1)}/{data.get('pages', 1)} 页")
    return 0


def handle_contents_download(client: CreatorHubClient, args: argparse.Namespace) -> int:
    ids = sorted({int(value) for value in args.ids if int(value) > 0})
    if not ids:
        raise CreatorHubError("请提供有效的内容记录 ID")
    res = client.post("/api/contents/batch-download", json={"ids": ids})
    emit(res, json_mode=args.json)
    return 0
