"""统一任务队列子命令：汇总、列表、批量停止、人工核对结果。"""
from __future__ import annotations

import argparse

from . import platform_label
from .client import CreatorHubClient, CreatorHubError
from .output import emit, emit_list, iter_items

QUEUE_TYPES = ["collections", "publishes", "comments", "actions"]
QUEUE_STATES = ["active", "pending", "running", "blocked", "failed", "completed", "all"]

QUEUE_COLUMNS = [
    ("队列", "queue_label"),
    ("ID", "id"),
    ("平台", "platform_label"),
    ("标题", "title"),
    ("状态", "state"),
    ("账号", "account_name"),
    ("计划时间", "scheduled_at"),
    ("错误", "error"),
]


def add_queue_parser(sub: argparse._SubParsersAction) -> None:
    queue = sub.add_parser("queue", help="查看与操作统一任务队列")
    qsub = queue.add_subparsers(dest="queue_cmd", required=True)

    summary = qsub.add_parser("summary", help="队列状态汇总（轻量计数）")
    summary.add_argument("--platform", choices=["douyin", "xhs", "rednote", "kuaishou", "shipinhao",
                                                  "tiktok", "bilibili", "instagram", "twitter",
                                                  "facebook", "youtube"])
    summary.set_defaults(handler=handle_queue_summary)

    lst = qsub.add_parser("list", help="列出队列任务")
    lst.add_argument("--platform", default="")
    lst.add_argument("--type", dest="queue_type", default="", choices=[""] + QUEUE_TYPES)
    lst.add_argument("--state", default="active", choices=QUEUE_STATES)
    lst.add_argument("--q", default="", help="标题 / 错误关键词过滤")
    lst.add_argument("--page", type=int, default=1)
    lst.add_argument("--page-size", type=int, default=20)
    lst.set_defaults(handler=handle_queue_list)

    stop = qsub.add_parser("stop", help="停止任务（按 ID，或按平台 / 账号范围）")
    stop.add_argument("task_ids", nargs="*", type=int, help="要停止的任务 ID")
    stop.add_argument("--type", dest="queue_type", default="publishes", choices=QUEUE_TYPES,
                      help="按 ID 停止时的队列类型（默认 publishes）")
    stop.add_argument("--platform", default="", help="按平台范围停止")
    stop.add_argument("--account-id", type=int, default=0, help="按账号范围停止")
    stop.add_argument("--yes", action="store_true", help="确认按范围批量停止")
    stop.set_defaults(handler=handle_queue_stop)

    resolve = qsub.add_parser("resolve", help="人工核对结果待确认（uncertain）的写操作任务")
    resolve.add_argument("queue_type", choices=QUEUE_TYPES)
    resolve.add_argument("task_id", type=int)
    resolve.add_argument("--outcome", required=True, choices=["done", "canceled"],
                         help="done=平台已生效 / canceled=取消后续处理")
    resolve.add_argument("--note", required=True, help="平台核对说明（必填）")
    resolve.set_defaults(handler=handle_queue_resolve)


def handle_queue_summary(client: CreatorHubClient, args: argparse.Namespace) -> int:
    data = client.get("/api/task-queue/summary", params={"platform": args.platform or ""})
    emit(data, json_mode=True)
    return 0


def handle_queue_list(client: CreatorHubClient, args: argparse.Namespace) -> int:
    data = client.get("/api/task-queue", params={
        "platform": args.platform,
        "queue_type": args.queue_type,
        "state": args.state,
        "q": args.q,
        "page": args.page,
        "page_size": args.page_size,
    })
    items = iter_items(data)
    for item in items:
        item["platform_label"] = platform_label(str(item.get("platform") or ""))
        item["error"] = item.get("error") or item.get("blocked_reason") or ""
    emit_list(data, items, columns=QUEUE_COLUMNS, json_mode=args.json)
    if not args.json and isinstance(data, dict):
        summary = data.get("summary") or {}
        print(
            "\n汇总: 总数 {total} · 活跃 {active}（待处理 {pending} · 运行中 {running} · 已阻断 {blocked}）"
            " · 失败 {failed} · 已完成 {completed} · 第 {page}/{pages} 页".format(
                total=summary.get("total", 0), active=summary.get("active", 0),
                pending=summary.get("pending", 0), running=summary.get("running", 0),
                blocked=summary.get("blocked", 0), failed=summary.get("failed", 0),
                completed=summary.get("completed", 0),
                page=data.get("page", 1), pages=data.get("pages", 1),
            )
        )
    return 0


def handle_queue_stop(client: CreatorHubClient, args: argparse.Namespace) -> int:
    ids = [int(value) for value in args.task_ids or []]
    if ids:
        body = {"items": [{"queue_type": args.queue_type, "id": value} for value in ids]}
    elif args.platform or args.account_id:
        if not args.yes:
            raise CreatorHubError("将按范围批量停止任务，如确认请追加 --yes")
        body = {
            "items": [],
            "platform": args.platform,
            "account_ids": [args.account_id] if args.account_id else [],
        }
    else:
        raise CreatorHubError("请提供任务 ID（--type 指定队列），或使用 --platform / --account-id 指定范围")
    res = client.post("/api/task-queue/batch-stop", json=body)
    emit(res, json_mode=args.json)
    return 0


def handle_queue_resolve(client: CreatorHubClient, args: argparse.Namespace) -> int:
    res = client.post(
        f"/api/task-queue/{args.queue_type}/{args.task_id}/resolve",
        json={"outcome": args.outcome, "note": args.note},
    )
    emit(res, json_mode=args.json)
    return 0
