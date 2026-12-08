"""浏览器扫码登录子命令：login <platform> / login poll / login cookie。

登录窗口由运行中的 CreatorHub 服务在其所在机器上打开（有头浏览器），CLI 通过轮询
/api/login/browser/poll 跟踪状态；状态 confirmed 表示登录态已写入账号。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

from . import PLATFORM_LABELS, PLATFORMS, platform_label
from .client import CreatorHubClient, CreatorHubError
from .output import emit, progress

# 平台 -> (普通登录路由, 创作中心登录路由)；None 表示该平台没有独立的创作中心入口。
LOGIN_ROUTES: dict[str, tuple[str, str | None]] = {
    "douyin": ("/api/login/browser/start", "/api/login/creator/start"),
    "xhs": ("/api/login/xhs/start", "/api/login/xhs-creator/start"),
    "rednote": ("/api/login/rednote/start", "/api/login/rednote-creator/start"),
    "kuaishou": ("/api/login/kuaishou/start", "/api/login/kuaishou-creator/start"),
    "shipinhao": ("/api/login/shipinhao/start", None),
    "tiktok": ("/api/login/tiktok/start", None),
    "bilibili": ("/api/login/bilibili/start", None),
    "instagram": ("/api/login/instagram/start", None),
    "twitter": ("/api/login/twitter/start", None),
    "facebook": ("/api/login/facebook/start", None),
    "youtube": ("/api/login/youtube/start", None),
}

# 服务端未返回终态前需要继续等待的状态（persisted 表示登录态已落盘、仍在收尾）。
ACTIVE_STATUSES = {"opening", "waiting", "verification", "persisted"}
TERMINAL_OK = {"confirmed"}
TERMINAL_BAD = {"expired", "error"}


def poll_login(
    client: CreatorHubClient,
    task_id: str,
    *,
    timeout: float = 300.0,
    interval: float = 2.0,
) -> dict[str, Any]:
    """轮询登录任务直到 confirmed；返回终态详情，失败时抛出 CreatorHubError。"""
    deadline = time.monotonic() + max(5.0, float(timeout))
    last_status = ""
    while True:
        try:
            info = client.get("/api/login/browser/poll", params={"task_id": task_id})
        except CreatorHubError as exc:
            if exc.status_code == 404:
                raise CreatorHubError(
                    "登录任务不存在（可能已完成并被页面取走，或服务重启过）。"
                    "请用 accounts list 确认账号状态"
                ) from exc
            raise
        status = str(info.get("status") or "")
        if status != last_status:
            progress(f"登录状态: {status}")
            last_status = status
        if status in TERMINAL_OK:
            return info
        if status in TERMINAL_BAD:
            reason = str(info.get("error") or "").strip()
            if not reason:
                reason = "登录窗口已关闭或二维码过期" if status == "expired" else "登录失败"
            raise CreatorHubError(reason)
        if status == "verification":
            progress("需要在浏览器窗口中完成安全验证（验证码/滑块/短信）")
        if time.monotonic() >= deadline:
            raise CreatorHubError(
                f"等待登录确认超时（{int(timeout)}s）。窗口可能仍在后台打开，"
                f"可稍后运行 `python -m app.cli login poll --task-id {task_id}` 继续等待"
            )
        time.sleep(max(0.05, float(interval)))


def _add_wait_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--timeout", type=int, default=300, help="等待扫码确认的秒数（默认 300）")
    parser.add_argument("--poll-interval", type=float, default=2.0, help="轮询间隔秒数（默认 2）")
    parser.add_argument("--no-wait", action="store_true", help="只发起登录并打印 task_id，不等待确认")


def add_login_parser(sub: argparse._SubParsersAction) -> None:
    login = sub.add_parser(
        "login",
        help="浏览器扫码登录（在服务所在机器打开有头窗口）",
        description="为指定平台发起扫码 / 网页登录，并轮询到登录态写入账号。",
    )
    login_sub = login.add_subparsers(dest="login_cmd", required=True)

    for platform in PLATFORMS:
        label = PLATFORM_LABELS[platform]
        p = login_sub.add_parser(platform, help=f"登录{label}")
        p.add_argument("--creator", action="store_true", help="登录创作中心（发布用）；仅 douyin/xhs/rednote/kuaishou 支持")
        p.add_argument("--proxy", default="auto", help="代理选择：auto / direct / http://host:port")
        p.add_argument("--browser-backend", default="default", help="浏览器后端（默认 default）")
        p.add_argument("--browser-runtime-id", default="", help="指定指纹浏览器运行时 ID")
        _add_wait_flags(p)
        p.set_defaults(handler=handle_login, platform=platform)

    poll = login_sub.add_parser("poll", help="继续等待已有登录任务")
    poll.add_argument("--task-id", required=True, help="login 命令返回的 task_id")
    poll.add_argument("--timeout", type=int, default=300)
    poll.add_argument("--poll-interval", type=float, default=2.0)
    poll.set_defaults(handler=handle_login_poll)

    cookie = login_sub.add_parser("cookie", help="粘贴 Cookie / Token 导入登录态")
    cookie.add_argument("--platform", required=True, choices=list(PLATFORMS))
    cookie.add_argument("--cookie", default="", help="Cookie / Token 字符串；传 - 从标准输入读取")
    cookie.add_argument("--cookie-file", default="", help="从文件读取 Cookie / Token")
    cookie.add_argument("--nickname", default="", help="账号备注昵称（可选）")
    cookie.set_defaults(handler=handle_login_cookie)


def handle_login(client: CreatorHubClient, args: argparse.Namespace) -> int:
    read_route, creator_route = LOGIN_ROUTES[args.platform]
    route = creator_route if args.creator else read_route
    if not route:
        raise CreatorHubError(f"{platform_label(args.platform)} 暂不支持创作中心登录入口")
    params = {
        "proxy": args.proxy,
        "browser_backend": args.browser_backend,
        "browser_runtime_id": args.browser_runtime_id,
    }
    res = client.post(route, params=params)
    hint = str(res.get("hint") or "已打开浏览器窗口，请完成登录")
    progress(hint)
    task_id = str(res.get("task_id") or "")
    if not task_id:
        raise CreatorHubError("服务端未返回登录任务 ID")
    if args.no_wait:
        emit(res, json_mode=args.json)
        return 0
    if res.get("reused"):
        progress("复用已有登录窗口，继续等待确认")
    info = poll_login(client, task_id, timeout=args.timeout, interval=args.poll_interval)
    progress("登录成功，登录态已写入账号")
    emit({"ok": True, "task_id": task_id, **info}, json_mode=args.json)
    return 0


def handle_login_poll(client: CreatorHubClient, args: argparse.Namespace) -> int:
    info = poll_login(client, str(args.task_id), timeout=args.timeout, interval=args.poll_interval)
    emit(info, json_mode=args.json)
    return 0


def _read_cookie(args: argparse.Namespace) -> str:
    if args.cookie_file:
        path = Path(args.cookie_file).expanduser()
        if not path.is_file():
            raise CreatorHubError(f"Cookie 文件不存在: {args.cookie_file}")
        return path.read_text(encoding="utf-8").strip()
    raw = str(args.cookie or "").strip()
    if raw == "-":
        return sys.stdin.read().strip()
    return raw


def handle_login_cookie(client: CreatorHubClient, args: argparse.Namespace) -> int:
    cookie = _read_cookie(args)
    if not cookie:
        raise CreatorHubError("请通过 --cookie 或 --cookie-file 提供 Cookie / Token")
    res = client.post(
        "/api/login/cookie",
        json={"platform": args.platform, "cookie": cookie, "nickname": args.nickname},
    )
    warning = str(res.get("warning") or "")
    if warning:
        progress(f"提示: {warning}")
    emit(res, json_mode=args.json)
    return 0
