"""今日头条发布命令行工具（调用本地 CreatorHub /api/toutiao/* 接口）。

用法示例：
  .venv/bin/python -m app.toutiao.cli status
  .venv/bin/python -m app.toutiao.cli accounts add --name "科技主号"
  .venv/bin/python -m app.toutiao.cli accounts open-login 1
  .venv/bin/python -m app.toutiao.cli accounts check-login 1
  .venv/bin/python -m app.toutiao.cli weitoutiao --account-id 1 --content "今天分享一个提效小技巧" --topics "效率,AI" --images ./a.jpg --wait
  .venv/bin/python -m app.toutiao.cli article --account-id 1 --title "深度解析2026年AI创作工具" --content-file ./post.md --cover-mode single --covers ./cover.jpg --original --wait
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


def _upload_images(client: httpx.Client, paths: list[str]) -> list[str]:
    if not paths:
        return []
    uploaded: list[str] = []
    for raw in paths:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise SystemExit(f"图片文件不存在: {raw}")
        with p.open("rb") as fh:
            res = _req(client, "POST", "/api/toutiao/upload", files=[("files", (p.name, fh))])
        for item in res.get("files") or []:
            uploaded.append(str(item["path"]))
    return uploaded


def _wait_job(client: httpx.Client, job_id: int, poll_interval: float = 2.5) -> dict[str, Any]:
    while True:
        data = _req(client, "GET", f"/api/toutiao/jobs/{job_id}")
        job = data["job"]
        st = job.get("status")
        print(f"[toutiao job #{job_id}] status={st} stage={job.get('stage', '')}", file=sys.stderr)
        if st in ("done", "failed", "uncertain", "canceled"):
            return job
        time.sleep(poll_interval)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="toutiao-cli",
        description="CreatorHub 今日头条发布 CLI（微头条 / 头条文章）",
    )
    parser.add_argument("--base", default=DEFAULT_BASE, help=f"CreatorHub 服务地址（默认 {DEFAULT_BASE}）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="查看今日头条账号与任务队列状态")

    # accounts
    acc = sub.add_parser("accounts", help="管理今日头条账号与浏览器登录")
    acc_sub = acc.add_subparsers(dest="acc_cmd", required=True)
    acc_sub.add_parser("list", help="列出今日头条账号")
    acc_add = acc_sub.add_parser("add", help="创建头条号账号")
    acc_add.add_argument("--name", required=True, help="备注名称")
    acc_add.add_argument("--proxy", default="", help="可选代理地址")
    acc_add.add_argument("--linked-account-id", type=int, default=0, help="可选复用 CreatorHub 账号 ID")
    acc_add.add_argument("--note", default="")
    for action, desc in (
        ("open-login", "打开有头浏览器窗口进行头条号登录"),
        ("check-login", "检测头条号登录态"),
        ("close-login", "关闭头条号登录窗口"),
        ("delete", "删除头条号账号"),
    ):
        p = acc_sub.add_parser(action, help=desc)
        p.add_argument("account_id", type=int)

    # weitoutiao
    wt = sub.add_parser("weitoutiao", help="发布微头条")
    wt.add_argument("--account-id", type=int, required=True)
    wt.add_argument("--content", default="", help="微头条正文文本")
    wt.add_argument("--content-file", default="", help="从文本文件读取微头条正文")
    wt.add_argument("--topics", default="", help="话题列表，逗号分隔")
    wt.add_argument("--images", nargs="*", default=[], help="配图本地路径列表")
    wt.add_argument("--action", default="publish", choices=["publish", "draft"], help="publish=直接发布 / draft=存头条草稿箱")
    wt.add_argument("--local-draft", action="store_true", help="仅存为本地草稿不入队")
    wt.add_argument("--scheduled-at", default="", help="定时发布 ISO-8601 时间")
    wt.add_argument("--wait", action="store_true", help="等待发布完成并输出结果")

    # article
    art = sub.add_parser("article", help="发布头条文章")
    art.add_argument("--account-id", type=int, required=True)
    art.add_argument("--title", required=True, help="文章标题（2~30字）")
    art.add_argument("--content", default="", help="文章正文内容")
    art.add_argument("--content-file", default="", help="从 Markdown/HTML/TXT 文件读取文章正文")
    art.add_argument("--format", default="markdown", choices=["markdown", "plain", "html"])
    art.add_argument("--images", nargs="*", default=[], help="正文配图本地路径列表")
    art.add_argument("--cover-mode", default="auto", choices=["auto", "none", "single", "triple"])
    art.add_argument("--covers", nargs="*", default=[], help="自定义封面本地图片路径（单图1张/三图3张）")
    art.add_argument("--original", action="store_true", help="勾选原创声明")
    art.add_argument("--exclusive", action="store_true", help="勾选头条首发")
    art.add_argument("--action", default="publish", choices=["publish", "draft"])
    art.add_argument("--local-draft", action="store_true")
    art.add_argument("--scheduled-at", default="")
    art.add_argument("--wait", action="store_true")

    # jobs
    jobs = sub.add_parser("jobs", help="查看或操作发布任务")
    jobs_sub = jobs.add_subparsers(dest="jobs_cmd", required=True)
    jl = jobs_sub.add_parser("list", help="列出发布任务")
    jl.add_argument("--content-type", default="", choices=["", "weitoutiao", "article"])
    jl.add_argument("--status", default="")
    for action, desc in (
        ("get", "查看任务详情"),
        ("run", "立即执行任务"),
        ("retry", "重试失败任务"),
        ("cancel", "取消任务"),
        ("delete", "删除任务"),
    ):
        p = jobs_sub.add_parser(action, help=desc)
        p.add_argument("job_id", type=int)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    with _client(args.base) as client:
        if args.cmd == "status":
            print(json.dumps(_req(client, "GET", "/api/toutiao/status"), ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "accounts":
            if args.acc_cmd == "list":
                res = _req(client, "GET", "/api/toutiao/accounts")
            elif args.acc_cmd == "add":
                res = _req(client, "POST", "/api/toutiao/accounts", json={
                    "name": args.name,
                    "proxy": args.proxy,
                    "linked_account_id": args.linked_account_id,
                    "note": args.note,
                })
            elif args.acc_cmd == "open-login":
                res = _req(client, "POST", f"/api/toutiao/accounts/{args.account_id}/login/open")
            elif args.acc_cmd == "check-login":
                res = _req(client, "POST", f"/api/toutiao/accounts/{args.account_id}/login/check?close_after=true")
            elif args.acc_cmd == "close-login":
                res = _req(client, "POST", f"/api/toutiao/accounts/{args.account_id}/login/close")
            else:
                res = _req(client, "DELETE", f"/api/toutiao/accounts/{args.account_id}")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "weitoutiao":
            content = args.content
            if args.content_file:
                content = Path(args.content_file).expanduser().read_text(encoding="utf-8")
            images = _upload_images(client, args.images)
            res = _req(client, "POST", "/api/toutiao/jobs", json={
                "account_id": args.account_id,
                "content_type": "weitoutiao",
                "publish_action": args.action,
                "save_as_local_draft": args.local_draft,
                "content": content,
                "content_format": "plain",
                "topics": args.topics,
                "images": images,
                "scheduled_at": args.scheduled_at or None,
            })
            job = res["job"]
            if args.wait and job["status"] == "queued":
                job = _wait_job(client, int(job["id"]))
            print(json.dumps(job, ensure_ascii=False, indent=2))
            return 0 if job.get("status") in ("done", "queued", "draft") else 1

        if args.cmd == "article":
            content = args.content
            if args.content_file:
                content = Path(args.content_file).expanduser().read_text(encoding="utf-8")
            images = _upload_images(client, args.images)
            covers = _upload_images(client, args.covers)
            res = _req(client, "POST", "/api/toutiao/jobs", json={
                "account_id": args.account_id,
                "content_type": "article",
                "publish_action": args.action,
                "save_as_local_draft": args.local_draft,
                "title": args.title,
                "content": content,
                "content_format": args.format,
                "images": images,
                "cover_mode": args.cover_mode,
                "cover_paths": covers,
                "original": args.original,
                "exclusive": args.exclusive,
                "scheduled_at": args.scheduled_at or None,
            })
            job = res["job"]
            if args.wait and job["status"] == "queued":
                job = _wait_job(client, int(job["id"]))
            print(json.dumps(job, ensure_ascii=False, indent=2))
            return 0 if job.get("status") in ("done", "queued", "draft") else 1

        if args.cmd == "jobs":
            if args.jobs_cmd == "list":
                res = _req(client, "GET", "/api/toutiao/jobs", params={
                    "content_type": args.content_type,
                    "status": args.status,
                })
            elif args.jobs_cmd == "get":
                res = _req(client, "GET", f"/api/toutiao/jobs/{args.job_id}")
            elif args.jobs_cmd == "run":
                res = _req(client, "POST", f"/api/toutiao/jobs/{args.job_id}/run")
            elif args.jobs_cmd == "retry":
                res = _req(client, "POST", f"/api/toutiao/jobs/{args.job_id}/retry")
            elif args.jobs_cmd == "cancel":
                res = _req(client, "POST", f"/api/toutiao/jobs/{args.job_id}/cancel")
            else:
                res = _req(client, "DELETE", f"/api/toutiao/jobs/{args.job_id}")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
