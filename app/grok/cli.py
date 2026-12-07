"""Grok 视频生成命令行工具（调用本地 CreatorHub /api/grok/* 接口）。

用法示例：
  .venv/bin/python -m app.grok.cli status
  .venv/bin/python -m app.grok.cli accounts add --name "主号" --proxy http://127.0.0.1:7890
  .venv/bin/python -m app.grok.cli accounts open-login 1
  .venv/bin/python -m app.grok.cli accounts verify-login 1
  .venv/bin/python -m app.grok.cli generate --account-id 1 --prompt "Cinematic drone shot..." --wait
  .venv/bin/python -m app.grok.cli generate --account-id 1 --image ./ref.png --prompt "Slow zoom in" --wait
  .venv/bin/python -m app.grok.cli batch --account-id 1 --prompts-file prompts.txt --ratio 9:16
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx

def _default_base_url() -> str:
    env_url = os.environ.get("CREATORHUB_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    cfg_path = Path("config.yaml")
    if cfg_path.is_file():
        try:
            in_server = False
            for line in cfg_path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if not line.startswith((" ", "\t")):
                    in_server = stripped.startswith("server:")
                    continue
                if in_server and stripped.startswith("port:"):
                    val = stripped.split(":", 1)[1].split("#", 1)[0].strip().strip("'\"")
                    if val.isdigit():
                        return f"http://127.0.0.1:{val}"
        except Exception:
            pass
    return "http://127.0.0.1:8000"


DEFAULT_BASE = _default_base_url()


def _client(base: str) -> httpx.Client:
    return httpx.Client(base_url=base.rstrip("/"), timeout=60.0, trust_env=False)


def _req(client: httpx.Client, method: str, path: str, **kwargs) -> Any:
    resp = client.request(method, path, **kwargs)
    try:
        data = resp.json()
    except Exception:
        data = resp.text
    if resp.status_code >= 400:
        msg = data.get("detail") if isinstance(data, dict) else data
        raise SystemExit(f"请求失败 (HTTP {resp.status_code}): {msg}")
    return data


def _upload_image_if_needed(client: httpx.Client, path_str: str) -> str:
    p = Path(path_str).expanduser().resolve()
    if not p.is_file():
        raise SystemExit(f"参考图不存在: {path_str}")
    with p.open("rb") as fh:
        res = _req(client, "POST", "/api/grok/upload-image", files={"file": (p.name, fh)})
    return str(res["image_path"])


def _wait_jobs(client: httpx.Client, job_ids: list[int], poll_interval: float = 3.0) -> list[dict[str, Any]]:
    pending = set(job_ids)
    results: dict[int, dict[str, Any]] = {}
    while pending:
        for jid in list(pending):
            data = _req(client, "GET", f"/api/grok/jobs/{jid}")
            job = data["job"]
            st = job.get("status")
            print(f"[job #{jid}] status={st} stage={job.get('stage', '')}", file=sys.stderr)
            if st in ("done", "failed", "canceled"):
                results[jid] = job
                pending.remove(jid)
        if pending:
            time.sleep(poll_interval)
    return [results[jid] for jid in job_ids]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-video-cli", description="CreatorHub AI 视频生成 CLI（支持 Grok / Muse）")
    parser.add_argument("--base", default=DEFAULT_BASE, help=f"CreatorHub 服务地址（默认 {DEFAULT_BASE}）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    st_p = sub.add_parser("status", help="查看 AI 视频队列与账号状态")
    st_p.add_argument("--provider", default="", choices=["", "grok", "muse", "gemini"])

    # accounts
    acc = sub.add_parser("accounts", help="管理 Grok / Muse 账号与浏览器登录")
    acc_sub = acc.add_subparsers(dest="acc_cmd", required=True)
    acc_list = acc_sub.add_parser("list", help="列出账号")
    acc_list.add_argument("--provider", default="", choices=["", "grok", "muse", "gemini"])
    acc_add = acc_sub.add_parser("add", help="创建账号")
    acc_add.add_argument("--provider", default="grok", choices=["grok", "muse", "gemini"], help="生成引擎：grok / muse / gemini（gemini 支持图片与视频）")
    acc_add.add_argument("--name", required=True)
    acc_add.add_argument("--proxy", default="")
    acc_add.add_argument("--entry-url", default="", help="可选自定义网页入口地址")
    acc_add.add_argument("--linked-account-id", type=int, default=0, help="复用现有 CreatorHub 账号 ID 的浏览器 Profile")
    acc_add.add_argument("--timezone", default="America/Los_Angeles")
    acc_add.add_argument("--note", default="")
    for action, desc in (
        ("open-login", "打开有头浏览器窗口进行登录"),
        ("verify-login", "检测登录状态"),
        ("close-browser", "关闭账号浏览器窗口"),
    ):
        p = acc_sub.add_parser(action, help=desc)
        p.add_argument("account_id", type=int)

    # generate
    gen = sub.add_parser("generate", help="创建单条视频生成任务（支持 Grok / Muse 文生视频与图生视频）")
    gen.add_argument("--account-id", type=int, required=True)
    gen.add_argument("--provider", default="", choices=["", "grok", "muse", "gemini"])
    gen.add_argument("--prompt", default="")
    gen.add_argument("--image", default="", help="本地参考图路径（传入后自动切为 image_to_video）")
    gen.add_argument("--mode", default="", choices=["", "text_to_video", "image_to_video", "text_to_image", "image_to_image"])
    gen.add_argument("--ratio", default="", help="画幅比例：16:9 / 9:16 / 1:1 / 2:3 / 3:2")
    gen.add_argument("--duration", type=int, default=0, help="时长秒数（0 表示默认）")
    gen.add_argument("--resolution", default="", choices=["", "480p", "720p", "1080p"])
    gen.add_argument("--preset", default="", choices=["", "normal", "cinematic", "fun", "custom", "spicy"])
    gen.add_argument("--timeout", type=int, default=300)
    gen.add_argument("--wait", action="store_true", help="阻塞等待任务完成")

    # batch
    bat = sub.add_parser("batch", help="批量提交多条视频生成任务")
    bat.add_argument("--account-id", type=int, required=True)
    bat.add_argument("--provider", default="", choices=["", "grok", "muse", "gemini"])
    bat.add_argument("--prompts-file", default="", help="每行一条提示词的文本文件")
    bat.add_argument("--prompt", default="", help="图生视频统一提示词")
    bat.add_argument("--images", nargs="*", default=[], help="多张参考图路径（每张图生成一条任务）")
    bat.add_argument("--ratio", default="")
    bat.add_argument("--duration", type=int, default=0)
    bat.add_argument("--resolution", default="", choices=["", "480p", "720p", "1080p"])
    bat.add_argument("--preset", default="", choices=["", "normal", "cinematic", "fun", "custom", "spicy"])
    bat.add_argument("--timeout", type=int, default=300)
    bat.add_argument("--wait", action="store_true")

    # jobs
    jobs = sub.add_parser("jobs", help="查询/控制视频生成任务")
    jobs_sub = jobs.add_subparsers(dest="job_cmd", required=True)
    jl = jobs_sub.add_parser("list")
    jl.add_argument("--provider", default="", choices=["", "grok", "muse", "gemini"])
    jl.add_argument("--status", default="")
    jl.add_argument("--limit", type=int, default=50)
    for action in ("get", "cancel", "retry"):
        p = jobs_sub.add_parser(action)
        p.add_argument("job_id", type=int)

    # publish
    pub = sub.add_parser("publish", help="将已生成视频发送到 CreatorHub 多平台发布")
    pub.add_argument("job_id", type=int)
    pub.add_argument("--publish-account-id", type=int, required=True)
    pub.add_argument("--title", default="")
    pub.add_argument("--desc", default="")
    pub.add_argument("--topics", default="")
    pub.add_argument("--run-now", action="store_true", help="直接入队发布（默认存为本地草稿）")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    with _client(args.base) as client:
        if args.cmd == "status":
            q = f"?provider={args.provider}" if args.provider else ""
            out = _req(client, "GET", f"/api/grok/status{q}")
        elif args.cmd == "accounts":
            if args.acc_cmd == "list":
                q = f"?provider={args.provider}" if args.provider else ""
                out = _req(client, "GET", f"/api/grok/accounts{q}")
            elif args.acc_cmd == "add":
                out = _req(
                    client,
                    "POST",
                    "/api/grok/accounts",
                    json={
                        "provider": args.provider,
                        "name": args.name,
                        "proxy": args.proxy,
                        "entry_url": args.entry_url,
                        "linked_account_id": args.linked_account_id,
                        "timezone_id": args.timezone,
                        "note": args.note,
                    },
                )
            else:
                out = _req(client, "POST", f"/api/grok/accounts/{args.account_id}/{args.acc_cmd}")
        elif args.cmd == "generate":
            img_path = _upload_image_if_needed(client, args.image) if args.image else ""
            mode = args.mode or ("image_to_video" if img_path else "text_to_video")
            out = _req(
                client,
                "POST",
                "/api/grok/jobs",
                json={
                    "account_id": args.account_id,
                    "provider": args.provider,
                    "mode": mode,
                    "prompt": args.prompt,
                    "image_path": img_path,
                    "aspect_ratio": args.ratio,
                    "duration_seconds": args.duration,
                    "resolution": args.resolution,
                    "video_preset": args.preset,
                    "timeout_seconds": args.timeout,
                },
            )
            if args.wait:
                out = {"job": _wait_jobs(client, [int(out["job"]["id"])])[0]}
        elif args.cmd == "batch":
            lines: list[str] = []
            if args.prompts_file:
                lines = [
                    s.strip()
                    for s in Path(args.prompts_file).read_text(encoding="utf-8").splitlines()
                    if s.strip()
                ]
            items: list[dict[str, Any]] = []
            if args.images:
                uploaded = [_upload_image_if_needed(client, p) for p in args.images]
                for idx, img in enumerate(uploaded):
                    p_txt = lines[idx] if idx < len(lines) else (lines[0] if len(lines) == 1 else args.prompt)
                    items.append({"mode": "image_to_video", "image_path": img, "prompt": p_txt})
                mode = "image_to_video"
            else:
                if not lines:
                    raise SystemExit("批量文生视频需要提供 --prompts-file")
                items = [{"mode": "text_to_video", "prompt": line} for line in lines]
                mode = "text_to_video"
            out = _req(
                client,
                "POST",
                "/api/grok/jobs/batch",
                json={
                    "account_id": args.account_id,
                    "provider": args.provider,
                    "mode": mode,
                    "aspect_ratio": args.ratio,
                    "duration_seconds": args.duration,
                    "resolution": args.resolution,
                    "video_preset": args.preset,
                    "timeout_seconds": args.timeout,
                    "items": items,
                },
            )
            if args.wait:
                out["jobs"] = _wait_jobs(client, [int(j["id"]) for j in out["jobs"]])
        elif args.cmd == "jobs":
            if args.job_cmd == "list":
                out = _req(client, "GET", f"/api/grok/jobs?provider={args.provider}&status={args.status}&limit={args.limit}")
            elif args.job_cmd == "get":
                out = _req(client, "GET", f"/api/grok/jobs/{args.job_id}")
            else:
                out = _req(client, "POST", f"/api/grok/jobs/{args.job_id}/{args.job_cmd}")
        elif args.cmd == "publish":
            out = _req(
                client,
                "POST",
                f"/api/grok/jobs/{args.job_id}/publish",
                json={
                    "account_id": args.publish_account_id,
                    "title": args.title,
                    "desc": args.desc,
                    "topics": args.topics,
                    "save_as_draft": not args.run_now,
                },
            )
        else:
            raise SystemExit(f"未知命令: {args.cmd}")

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
