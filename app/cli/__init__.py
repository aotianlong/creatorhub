"""CreatorHub 统一命令行入口（Fork 扩展，零改动上游文件）。

通过本地 CreatorHub HTTP API 驱动运行中的服务，覆盖账号与浏览器登录、发布与任务队列、
采集 / 监控 / 内容库、运维与诊断，并把既有的 grok / toutiao 扩展 CLI 作为子命令转发。

用法示例：
  python -m app.cli --help
  python -m app.cli login xhs --creator
  python -m app.cli accounts list --platform douyin
  python -m app.cli publish create --account-id 1 --media ./clip.mp4 --title "标题" --run-now --wait
  python -m app.cli queue summary
  python -m app.cli grok accounts list

也可以直接使用仓库根目录的启动器：
  ./creatorhub-cli login xhs        # macOS / Linux
  creatorhub-cli.cmd login xhs      # Windows
"""
from __future__ import annotations

__version__ = "0.1.0"

# 与 app/api 中的平台白名单保持一致。
PLATFORMS: tuple[str, ...] = (
    "douyin", "xhs", "rednote", "kuaishou", "shipinhao", "tiktok",
    "bilibili", "instagram", "twitter", "facebook", "youtube",
)

PLATFORM_LABELS: dict[str, str] = {
    "douyin": "抖音",
    "xhs": "小红书",
    "rednote": "海外小红书",
    "kuaishou": "快手",
    "shipinhao": "视频号",
    "tiktok": "TikTok",
    "bilibili": "哔哩哔哩",
    "instagram": "Instagram",
    "twitter": "Twitter",
    "facebook": "Facebook",
    "youtube": "YouTube",
}


def platform_label(value: str) -> str:
    """把平台标识转成中文名；未知平台原样返回。"""
    return PLATFORM_LABELS.get(value, value or "")


def main(argv: list[str] | None = None) -> int:
    """延迟导入 main，避免 `python -m app.cli` 与包导入时的循环依赖。"""
    from .main import main as _main

    return _main(argv)
