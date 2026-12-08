"""运维与诊断子命令：状态总览、健康检查、诊断日志 / 导出、代理池、浏览器内核与设置。"""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path

from . import platform_label
from .client import CreatorHubClient, CreatorHubError
from .output import emit, emit_list, iter_items, print_json

PROXY_COLUMNS = [
    ("ID", "id"),
    ("标签", "label"),
    ("代理", "url"),
    ("状态", "status"),
    ("启用", "enabled"),
    ("绑定账号", "used_by"),
    ("出口 IP", "exit_ip"),
    ("地区", "region_text"),
    ("最近检测", "last_checked_at"),
]

RUNTIME_COLUMNS = [
    ("ID", "id"),
    ("名称", "name"),
    ("版本", "version"),
    ("平台", "platform"),
    ("默认", "is_default"),
    ("启用", "enabled"),
    ("可用", "available"),
    ("状态", "status"),
    ("路径", "executable_path"),
]

LOG_COLUMNS = [
    ("时间", "timestamp"),
    ("级别", "level"),
    ("Logger", "logger"),
    ("内容", "message_text"),
]


def add_ops_parser(sub: argparse._SubParsersAction) -> None:
    ops = sub.add_parser("ops", help="运维与诊断")
    osub = ops.add_subparsers(dest="ops_cmd", required=True)

    osub.add_parser("health", help="服务健康检查").set_defaults(handler=handle_health)

    diag = osub.add_parser("diagnostics", help="诊断摘要（环境、版本、日志目录等）")
    diag.set_defaults(handler=handle_diagnostics)

    logs = osub.add_parser("logs", help="查看最近日志")
    logs.add_argument("--level", default="warn", choices=["all", "warn", "error"])
    logs.add_argument("--source", default="memory", choices=["memory", "app.log", "error.log"])
    logs.add_argument("--logger", default="", help="按 logger 名称过滤")
    logs.add_argument("--q", default="", help="关键词过滤")
    logs.add_argument("--limit", type=int, default=100)
    logs.set_defaults(handler=handle_logs)

    export = osub.add_parser("export", help="导出诊断包 zip")
    export.add_argument("--out", default="", help="保存路径（默认 creatorhub-diagnostics.zip）")
    export.add_argument("--note", default="", help="附带问题描述")
    export.set_defaults(handler=handle_export)

    proxies = osub.add_parser("proxies", help="代理池管理")
    psub = proxies.add_subparsers(dest="proxy_cmd", required=True)
    psub.add_parser("list", help="列出代理池").set_defaults(handler=handle_proxies_list)
    ptest = psub.add_parser("test", help="检测代理连通性与出口 IP")
    ptest.add_argument("proxy_id", type=int)
    ptest.set_defaults(handler=handle_proxies_test)
    pimp = psub.add_parser("import", help="从文件批量导入代理（每行一个）")
    pimp.add_argument("file", help="代理列表文本文件")
    pimp.set_defaults(handler=handle_proxies_import)

    osub.add_parser("runtimes", help="列出指纹浏览器内核").set_defaults(handler=handle_runtimes)
    osub.add_parser("settings", help="查看当前设置（完整 JSON）").set_defaults(handler=handle_settings)


def handle_health(client: CreatorHubClient, args: argparse.Namespace) -> int:
    emit(client.get("/health"), json_mode=args.json)
    return 0


def handle_status(client: CreatorHubClient, args: argparse.Namespace) -> int:
    """顶层 status：服务健康 + 账号概况 + 队列汇总，供日常巡检。"""
    health = client.get("/health")
    accounts = iter_items(client.get("/api/accounts"))
    queue_data = client.get("/api/task-queue/summary") or {}
    summary = queue_data.get("summary") or {}

    platform_counts = Counter(str(acc.get("platform") or "") for acc in accounts)
    status_counts = Counter(str(acc.get("status") or "unknown") for acc in accounts)
    payload = {
        "base_url": client.base_url,
        "health": health,
        "accounts": {
            "total": len(accounts),
            "by_platform": {platform_label(key): value for key, value in sorted(platform_counts.items())},
            "by_status": dict(status_counts),
        },
        "queue": summary,
    }
    if args.json:
        print_json(payload)
        return 0

    platform_text = " · ".join(f"{label} {count}" for label, count in payload["accounts"]["by_platform"].items())
    abnormal = sum(count for name, count in status_counts.items() if name not in {"active", "unknown"})
    print(f"服务: {client.base_url}（health: {health.get('status', 'unknown')}）")
    print(f"账号: {len(accounts)} 个" + (f"（{platform_text}）" if platform_text else "") +
          (f"；非正常 {abnormal} 个" if abnormal else ""))
    print(
        "队列: 活跃 {active}（待处理 {pending} · 运行中 {running} · 已阻断 {blocked}）"
        " · 失败 {failed} · 已完成 {completed}".format(
            active=summary.get("active", 0), pending=summary.get("pending", 0),
            running=summary.get("running", 0), blocked=summary.get("blocked", 0),
            failed=summary.get("failed", 0), completed=summary.get("completed", 0),
        )
    )
    return 0


def handle_diagnostics(client: CreatorHubClient, args: argparse.Namespace) -> int:
    emit(client.get("/api/diagnostics/summary"), json_mode=True)
    return 0


def handle_logs(client: CreatorHubClient, args: argparse.Namespace) -> int:
    # 服务端约束 limit ∈ [10, 500]，这里保持一致避免直接 422。
    limit = max(10, min(500, int(args.limit)))
    data = client.get("/api/diagnostics/logs", params={
        "level": args.level, "source": args.source, "logger": args.logger,
        "q": args.q, "limit": limit,
    })
    entries = iter_items(data, "entries")
    for entry in entries:
        message = str(entry.get("message") or "")
        exception = str(entry.get("exception") or "").strip()
        if exception:
            message = f"{message} | {exception.splitlines()[0]}"
        entry["message_text"] = message
    emit_list(data, entries, columns=LOG_COLUMNS, json_mode=args.json)
    return 0


def handle_export(client: CreatorHubClient, args: argparse.Namespace) -> int:
    content = client.request_bytes("/api/diagnostics/export.zip", params={"note": args.note})
    out = Path(args.out or "creatorhub-diagnostics.zip").expanduser()
    out.write_bytes(content)
    print_json({"ok": True, "path": str(out.resolve()), "bytes": len(content)})
    return 0


def handle_proxies_list(client: CreatorHubClient, args: argparse.Namespace) -> int:
    raw = client.get("/api/proxies")
    rows = iter_items(raw)
    for row in rows:
        region = " / ".join(part for part in (row.get("country"), row.get("region"), row.get("city")) if part)
        row["region_text"] = region
    emit_list(raw, rows, columns=PROXY_COLUMNS, json_mode=args.json)
    return 0


def handle_proxies_test(client: CreatorHubClient, args: argparse.Namespace) -> int:
    emit(client.post(f"/api/proxies/{args.proxy_id}/test", timeout=120.0), json_mode=args.json)
    return 0


def handle_proxies_import(client: CreatorHubClient, args: argparse.Namespace) -> int:
    path = Path(args.file).expanduser()
    if not path.is_file():
        raise CreatorHubError(f"代理列表文件不存在: {args.file}")
    text = path.read_text(encoding="utf-8")
    emit(client.post("/api/proxies/import", json={"text": text}, timeout=180.0), json_mode=args.json)
    return 0


def handle_runtimes(client: CreatorHubClient, args: argparse.Namespace) -> int:
    data = client.get("/api/browser-runtimes")
    runtimes = iter_items(data, "runtimes")
    emit_list(data, runtimes, columns=RUNTIME_COLUMNS, json_mode=args.json)
    if not args.json and isinstance(data, dict):
        print(f"\n默认内核: {data.get('default_runtime_id') or '（未设置）'} · 扫描目录: {data.get('root') or ''}")
    return 0


def handle_settings(client: CreatorHubClient, args: argparse.Namespace) -> int:
    emit(client.get("/api/settings"), json_mode=True)
    return 0
