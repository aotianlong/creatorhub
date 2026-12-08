"""统一 CLI 参数装配与分发。

命令分组：
  login     浏览器扫码登录 / 轮询 / Cookie 导入
  accounts  账号列表、账号浏览器、重登、保活、环境与指纹
  publish   多平台发布任务
  queue     统一任务队列
  monitors  主页作品监控
  collect   关键词采集
  contents  内容库与批量下载
  ops       运维与诊断（健康、日志、导出、代理池、浏览器内核、设置）
  status    服务 + 账号 + 队列一屏总览
  grok      转发到 app.grok.cli（AI 视频 / 图片生成）
  toutiao   转发到 app.toutiao.cli（微头条 / 文章发布）
"""
from __future__ import annotations

import argparse
import importlib
import sys

from . import __version__
from .accounts import add_accounts_parser
from .client import CreatorHubClient, CreatorHubError
from .collect import add_collect_parser
from .login import add_login_parser
from .ops import add_ops_parser, handle_status
from .publish import add_publish_parser
from .queue import add_queue_parser

FORWARD_TARGETS = {
    "grok": ("app.grok.cli", "转发到 AI 视频生成 CLI（Grok / Muse / Gemini）"),
    "toutiao": ("app.toutiao.cli", "转发到今日头条发布 CLI（微头条 / 文章）"),
}


def _make_forward(module_name: str):
    def _forward(_client: CreatorHubClient, args: argparse.Namespace) -> int:
        argv = list(getattr(args, "args", []) or [])
        if args.base and "--base" not in argv:
            argv = ["--base", args.base, *argv]
        module = importlib.import_module(module_name)
        return int(module.main(argv) or 0)

    return _forward


def _allow_trailing_json(parser: argparse.ArgumentParser) -> None:
    """让 `--json` 既可写在子命令前，也可写在子命令末尾。

    叶子解析器用 SUPPRESS 默认值，避免未提供时覆盖全局值；转发型子命令
    （grok / toutiao）保留 REMAINDER 语义，不注入该选项。
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, subparser in action.choices.items():
            if getattr(subparser, "_creatorhub_forward", False):
                continue
            if not any(opt.dest == "json" for opt in subparser._actions):
                subparser.add_argument(
                    "--json", action="store_true", default=argparse.SUPPRESS,
                    help=argparse.SUPPRESS)
            _allow_trailing_json(subparser)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="creatorhub-cli",
        description="CreatorHub 统一命令行入口：账号登录、发布、队列、采集、内容库与运维诊断",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  creatorhub-cli login xhs --creator          # 小红书创作中心扫码登录\n"
            "  creatorhub-cli accounts list --platform douyin\n"
            "  creatorhub-cli accounts open 3 --url https://www.douyin.com/user/xxx\n"
            "  creatorhub-cli publish create --account-id 1 --media ./a.mp4 --title 标题 --run-now --wait\n"
            "  creatorhub-cli queue summary\n"
            "  creatorhub-cli collect keyword AI工具 --platform xhs --download-media --wait\n"
            "  creatorhub-cli grok status\n"
        ),
    )
    parser.add_argument("--base", default="",
                        help="CreatorHub 服务地址（默认 CREATORHUB_URL 或 config.yaml 的 server 配置）")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON（便于脚本处理）")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    add_login_parser(sub)
    add_accounts_parser(sub)
    add_publish_parser(sub)
    add_queue_parser(sub)
    add_collect_parser(sub)
    add_ops_parser(sub)

    status = sub.add_parser("status", help="服务 + 账号 + 队列一屏总览")
    status.set_defaults(handler=handle_status)

    for name, (module_name, help_text) in FORWARD_TARGETS.items():
        forwarded = sub.add_parser(name, help=help_text, add_help=False)
        forwarded.add_argument("args", nargs=argparse.REMAINDER)
        forwarded.set_defaults(handler=_make_forward(module_name))
        forwarded._creatorhub_forward = True  # 标记：跳过 --json 注入

    _allow_trailing_json(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    try:
        with CreatorHubClient(args.base) as client:
            return int(handler(client, args) or 0)
    except CreatorHubError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已取消", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
