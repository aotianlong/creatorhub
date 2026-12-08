"""账号管理子命令：列表、查看、打开 / 关闭账号浏览器、重登、保活、环境与指纹、删除、元信息。"""
from __future__ import annotations

import argparse
from typing import Any

from . import PLATFORMS, platform_label
from .client import CreatorHubClient, CreatorHubError
from .login import poll_login
from .output import emit, emit_list, progress, split_csv

ACCOUNT_COLUMNS = [
    ("ID", "id"),
    ("平台", "platform_label"),
    ("昵称", "nickname"),
    ("别名", "alias"),
    ("状态", "status"),
    ("角色", "account_role"),
    ("可发布", "publishable"),
    ("可读取", "readable"),
    ("粉丝", "fans"),
    ("代理", "proxy"),
    ("风险", "risk_level"),
]


def add_accounts_parser(sub: argparse._SubParsersAction) -> None:
    accounts = sub.add_parser("accounts", help="管理多平台账号与账号浏览器")
    acc = accounts.add_subparsers(dest="acc_cmd", required=True)

    lst = acc.add_parser("list", help="列出账号")
    lst.add_argument("--platform", choices=list(PLATFORMS))
    lst.set_defaults(handler=handle_accounts_list)

    show = acc.add_parser("show", help="查看单个账号完整信息")
    show.add_argument("account_id", type=int)
    show.set_defaults(handler=handle_accounts_show)

    op = acc.add_parser("open", help="用该账号登录态打开真实浏览器窗口（关闭窗口即落盘 Cookie）")
    op.add_argument("account_id", type=int)
    op.add_argument("--url", default="", help="打开后停留的本平台地址（默认平台首页）")
    op.add_argument("--environment-check", action="store_true", help="只打开环境检测页")
    op.set_defaults(handler=handle_accounts_open)

    cl = acc.add_parser("close", help="关闭已打开的账号浏览器窗口")
    cl.add_argument("account_ids", nargs="*", type=int)
    cl.add_argument("--all", action="store_true", help="关闭全部已打开窗口")
    cl.add_argument("--yes", action="store_true", help="确认批量操作，不再询问")
    cl.set_defaults(handler=handle_accounts_close)

    rel = acc.add_parser("relogin", help="对已有账号重新扫码登录")
    rel.add_argument("account_id", type=int)
    rel.add_argument("--scope", choices=["auto", "read", "creator"], default="auto",
                     help="登录范围：读取 / 创作中心；默认按账号现状自动判断")
    rel.add_argument("--timeout", type=int, default=300)
    rel.add_argument("--poll-interval", type=float, default=2.0)
    rel.add_argument("--no-wait", action="store_true")
    rel.set_defaults(handler=handle_accounts_relogin)

    ref = acc.add_parser("refresh", help="刷新账号资料（昵称/头像/粉丝数等）")
    ref.add_argument("account_id", type=int)
    ref.set_defaults(handler=handle_accounts_refresh)

    ka = acc.add_parser("keepalive", help="保活账号会话（手动触发 Cookie 续期）")
    ka.add_argument("account_id", type=int, nargs="?")
    ka.add_argument("--all", action="store_true", help="对所有账号执行保活")
    ka.set_defaults(handler=handle_accounts_keepalive)

    env = acc.add_parser("env", help="查看账号浏览器环境与指纹快照")
    env.add_argument("account_id", type=int)
    env.set_defaults(handler=handle_accounts_env)

    dele = acc.add_parser("delete", help="删除账号（不删除已下载媒体）")
    dele.add_argument("account_id", type=int)
    dele.add_argument("--yes", action="store_true")
    dele.set_defaults(handler=handle_accounts_delete)

    meta = acc.add_parser("meta", help="修改账号备注、分组、标签、角色、置顶")
    meta.add_argument("account_id", type=int)
    meta.add_argument("--alias", default=None, help="备注别名（空串表示清空）")
    meta.add_argument("--group", default=None, help="矩阵分组名")
    meta.add_argument("--role", choices=["publish", "crawler", "hybrid"], default=None,
                     help="发布主号 / 仅采集号 / 混合号")
    meta.add_argument("--tags", default=None, help="逗号分隔标签（整体覆盖）")
    meta.add_argument("--pin", action="store_true", help="置顶")
    meta.add_argument("--unpin", action="store_true", help="取消置顶")
    meta.add_argument("--sort-order", type=int, default=None)
    meta.set_defaults(handler=handle_accounts_meta)


def _fetch_accounts(client: CreatorHubClient, platform: str = "") -> list[dict[str, Any]]:
    data = client.get("/api/accounts", params={"platform": platform})
    return [row for row in data or [] if isinstance(row, dict)]


def _find_account(client: CreatorHubClient, account_id: int) -> dict[str, Any]:
    for row in _fetch_accounts(client):
        if int(row.get("id") or 0) == int(account_id):
            return row
    raise CreatorHubError(f"账号 #{account_id} 不存在")


def _table_rows(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for acc in accounts:
        rows.append({
            "id": acc.get("id"),
            "platform_label": platform_label(str(acc.get("platform") or "")),
            "nickname": acc.get("nickname") or "",
            "alias": acc.get("alias") or "",
            "status": acc.get("status") or "",
            "account_role": acc.get("account_role") or "",
            "publishable": bool(acc.get("has_creator")),
            "readable": bool(acc.get("has_read_login")),
            "fans": acc.get("follower_count") or 0,
            "proxy": acc.get("proxy") or "直连",
            "risk_level": acc.get("risk_level") or 0,
        })
    return rows


def handle_accounts_list(client: CreatorHubClient, args: argparse.Namespace) -> int:
    accounts = _fetch_accounts(client, platform=args.platform or "")
    emit_list(accounts, _table_rows(accounts), columns=ACCOUNT_COLUMNS, json_mode=args.json)
    return 0


def handle_accounts_show(client: CreatorHubClient, args: argparse.Namespace) -> int:
    emit(_find_account(client, args.account_id), json_mode=True)
    return 0


def handle_accounts_open(client: CreatorHubClient, args: argparse.Namespace) -> int:
    params: dict[str, Any] = {}
    if args.url:
        params["url"] = args.url
    if args.environment_check:
        params["environment_check"] = "true"
    res = client.post(f"/api/accounts/{args.account_id}/open-browser", params=params, timeout=180.0)
    state = str(res.get("login_state") or "")
    if res.get("logged_out"):
        progress("警告: 页面显示未登录，请在该窗口中重新登录")
    elif state:
        progress(f"页面登录态: {state}")
    progress("浏览器窗口已在服务所在机器打开；关闭窗口后自动落盘 Cookie")
    emit(res, json_mode=args.json)
    return 0


def handle_accounts_close(client: CreatorHubClient, args: argparse.Namespace) -> int:
    ids = [int(value) for value in args.account_ids or []]
    if args.all:
        ids = [int(row["id"]) for row in _fetch_accounts(client) if row.get("id")]
    if not ids:
        raise CreatorHubError("请指定账号 ID，或使用 --all 关闭全部窗口")
    if args.all and not args.yes:
        raise CreatorHubError(f"将关闭 {len(ids)} 个账号窗口，如确认请追加 --yes")
    res = client.post(
        "/api/matrix/accounts/batch",
        json={"account_ids": ids, "action": "close_browsers"},
    )
    emit(res, json_mode=args.json)
    return 0


def handle_accounts_relogin(client: CreatorHubClient, args: argparse.Namespace) -> int:
    res = client.post(f"/api/accounts/{args.account_id}/relogin/start", params={"scope": args.scope})
    progress(str(res.get("hint") or "已打开浏览器窗口，请扫码重新登录"))
    task_id = str(res.get("task_id") or "")
    if not task_id:
        raise CreatorHubError("服务端未返回登录任务 ID")
    if args.no_wait:
        emit(res, json_mode=args.json)
        return 0
    info = poll_login(client, task_id, timeout=args.timeout, interval=args.poll_interval)
    progress("重新登录成功")
    emit({"ok": True, "account_id": args.account_id, "task_id": task_id, **info}, json_mode=args.json)
    return 0


def handle_accounts_refresh(client: CreatorHubClient, args: argparse.Namespace) -> int:
    res = client.post(f"/api/accounts/{args.account_id}/refresh-profile", timeout=180.0)
    emit(res, json_mode=args.json)
    return 0


def handle_accounts_keepalive(client: CreatorHubClient, args: argparse.Namespace) -> int:
    if args.all:
        res = client.post("/api/accounts/keepalive-all", timeout=300.0)
    elif args.account_id is not None:
        res = client.post(f"/api/accounts/{args.account_id}/keepalive", timeout=180.0)
    else:
        raise CreatorHubError("请指定账号 ID，或使用 --all")
    emit(res, json_mode=args.json)
    return 0


def handle_accounts_env(client: CreatorHubClient, args: argparse.Namespace) -> int:
    environment = client.get(f"/api/accounts/{args.account_id}/environment")
    fingerprint = client.get(f"/api/accounts/{args.account_id}/fingerprint")
    emit({"environment": environment, "fingerprint": fingerprint}, json_mode=True)
    return 0


def handle_accounts_delete(client: CreatorHubClient, args: argparse.Namespace) -> int:
    if not args.yes:
        raise CreatorHubError(f"将删除账号 #{args.account_id}，如确认请追加 --yes")
    res = client.delete(f"/api/accounts/{args.account_id}")
    emit(res, json_mode=args.json)
    return 0


def handle_accounts_meta(client: CreatorHubClient, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {}
    if args.alias is not None:
        body["alias"] = args.alias
    if args.group is not None:
        body["group_name"] = args.group
    if args.role is not None:
        body["account_role"] = args.role
    if args.tags is not None:
        body["tags"] = split_csv(args.tags)
    if args.pin and args.unpin:
        raise CreatorHubError("--pin 与 --unpin 不能同时使用")
    if args.pin:
        body["pinned"] = True
    elif args.unpin:
        body["pinned"] = False
    if args.sort_order is not None:
        body["sort_order"] = args.sort_order
    if not body:
        raise CreatorHubError("请至少提供一个要修改的字段（--alias/--group/--role/--tags/--pin 等）")
    res = client.put(f"/api/accounts/{args.account_id}/meta", json=body)
    emit(res, json_mode=args.json)
    return 0
