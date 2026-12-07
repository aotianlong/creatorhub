"""今日头条（微头条 / 头条文章）发布独立 stdio MCP Server。

通过本地 CreatorHub HTTP API (/api/toutiao/*) 暴露头条号账号管理、登录校验、
微头条发布、头条文章发布（支持 Markdown/HTML、配图、封面模式、原创声明、存草稿、定时发布）
与任务队列控制，零改动上游 app/agent/mcp_server.py。

运行方式：
  CREATORHUB_URL=http://127.0.0.1:8000 python -m app.toutiao.mcp_server
"""
from __future__ import annotations

import asyncio
import json
import os
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

import httpx

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "toutiao_status",
        "description": "获取今日头条发布队列统计、在线头条号数量与微头条/文章任务汇总",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "toutiao_list_accounts",
        "description": "列出所有已配置的今日头条账号及其登录状态、昵称和浏览器 Profile 信息",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "toutiao_create_account",
        "description": "新建一个今日头条账号（支持独立 Profile 或复用现有 CreatorHub 账号 Profile）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "头条号备注名称"},
                "proxy": {"type": "string", "default": ""},
                "linked_account_id": {"type": "integer", "minimum": 0, "default": 0},
                "note": {"type": "string", "default": ""},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "toutiao_open_login",
        "description": "在有头浏览器窗口中打开 mp.toutiao.com 供用户完成今日头条扫码/短信登录",
        "inputSchema": {
            "type": "object",
            "properties": {"account_id": {"type": "integer", "minimum": 1}},
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "toutiao_check_login",
        "description": "检测指定今日头条账号当前是否已登录，并自动同步头条号昵称",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "integer", "minimum": 1},
                "close_after": {"type": "boolean", "default": True},
            },
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "toutiao_publish_weitoutiao",
        "description": "提交一条今日头条「微头条」发布任务（支持纯文本、话题、最多18张配图、定时发布、存头条草稿箱或本地草稿）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "integer", "minimum": 1},
                "content": {"type": "string", "default": ""},
                "topics": {"type": "array", "items": {"type": "string"}, "default": []},
                "images": {"type": "array", "items": {"type": "string"}, "default": []},
                "publish_action": {"type": "string", "enum": ["publish", "draft"], "default": "publish"},
                "save_as_local_draft": {"type": "boolean", "default": False},
                "scheduled_at": {"type": "string", "default": ""},
            },
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "toutiao_publish_article",
        "description": "提交一条今日头条「文章」发布任务（支持 Markdown/HTML/纯文本、标题2~30字、正文插图、封面模式 auto/single/triple/none、自定义封面、原创与头条首发声明、存草稿与定时）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "integer", "minimum": 1},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "content_format": {"type": "string", "enum": ["markdown", "plain", "html"], "default": "markdown"},
                "images": {"type": "array", "items": {"type": "string"}, "default": []},
                "cover_mode": {"type": "string", "enum": ["auto", "none", "single", "triple"], "default": "auto"},
                "cover_paths": {"type": "array", "items": {"type": "string"}, "default": []},
                "original": {"type": "boolean", "default": False},
                "exclusive": {"type": "boolean", "default": False},
                "publish_action": {"type": "string", "enum": ["publish", "draft"], "default": "publish"},
                "save_as_local_draft": {"type": "boolean", "default": False},
                "scheduled_at": {"type": "string", "default": ""},
            },
            "required": ["account_id", "title", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "toutiao_list_jobs",
        "description": "查询今日头条微头条与文章发布任务列表",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "integer", "minimum": 1},
                "content_type": {"type": "string", "enum": ["", "weitoutiao", "article"], "default": ""},
                "status": {"type": "string", "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "toutiao_get_job",
        "description": "获取单条今日头条发布任务的详细状态、结果链接与错误原因",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer", "minimum": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "toutiao_retry_job",
        "description": "重新排队执行失败或已取消的今日头条发布任务",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer", "minimum": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "toutiao_cancel_job",
        "description": "取消正在排队或运行中的今日头条发布任务",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer", "minimum": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
]


def _local_base_url() -> str:
    raw = os.environ.get("CREATORHUB_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").strip().lower()
    if host not in {"localhost"}:
        try:
            if not ip_address(host).is_loopback:
                raise ValueError(f"仅允许连接本机 CreatorHub 服务，拒绝: {raw}")
        except ValueError as exc:
            raise ValueError(f"CREATORHUB_URL 必须为本机地址: {raw}") from exc
    return raw


async def _call_api(method: str, path: str, *, json_body: dict | None = None, params: dict | None = None) -> Any:
    base = _local_base_url()
    async with httpx.AsyncClient(base_url=base, timeout=60.0, trust_env=False) as client:
        resp = await client.request(method, path, json=json_body, params=params)
        try:
            data = resp.json()
        except Exception:
            data = {"raw": resp.text}
        if resp.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else str(data)
            raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
        return data


async def dispatch_tool(name: str, arguments: dict[str, Any]) -> Any:
    args = dict(arguments or {})
    if name == "toutiao_status":
        return await _call_api("GET", "/api/toutiao/status")
    if name == "toutiao_list_accounts":
        return await _call_api("GET", "/api/toutiao/accounts")
    if name == "toutiao_create_account":
        return await _call_api("POST", "/api/toutiao/accounts", json_body=args)
    if name == "toutiao_open_login":
        return await _call_api("POST", f"/api/toutiao/accounts/{int(args['account_id'])}/login/open")
    if name == "toutiao_check_login":
        close_after = "true" if args.get("close_after", True) else "false"
        return await _call_api("POST", f"/api/toutiao/accounts/{int(args['account_id'])}/login/check?close_after={close_after}")
    if name == "toutiao_publish_weitoutiao":
        body = {
            "account_id": int(args["account_id"]),
            "content_type": "weitoutiao",
            "content": str(args.get("content") or ""),
            "content_format": "plain",
            "topics": list(args.get("topics") or []),
            "images": list(args.get("images") or []),
            "publish_action": str(args.get("publish_action") or "publish"),
            "save_as_local_draft": bool(args.get("save_as_local_draft", False)),
            "scheduled_at": str(args.get("scheduled_at") or "").strip() or None,
        }
        return await _call_api("POST", "/api/toutiao/jobs", json_body=body)
    if name == "toutiao_publish_article":
        body = {
            "account_id": int(args["account_id"]),
            "content_type": "article",
            "title": str(args.get("title") or ""),
            "content": str(args.get("content") or ""),
            "content_format": str(args.get("content_format") or "markdown"),
            "images": list(args.get("images") or []),
            "cover_mode": str(args.get("cover_mode") or "auto"),
            "cover_paths": list(args.get("cover_paths") or []),
            "original": bool(args.get("original", False)),
            "exclusive": bool(args.get("exclusive", False)),
            "publish_action": str(args.get("publish_action") or "publish"),
            "save_as_local_draft": bool(args.get("save_as_local_draft", False)),
            "scheduled_at": str(args.get("scheduled_at") or "").strip() or None,
        }
        return await _call_api("POST", "/api/toutiao/jobs", json_body=body)
    if name == "toutiao_list_jobs":
        params = {k: v for k, v in args.items() if v not in ("", None)}
        return await _call_api("GET", "/api/toutiao/jobs", params=params)
    if name == "toutiao_get_job":
        return await _call_api("GET", f"/api/toutiao/jobs/{int(args['job_id'])}")
    if name == "toutiao_retry_job":
        return await _call_api("POST", f"/api/toutiao/jobs/{int(args['job_id'])}/retry")
    if name == "toutiao_cancel_job":
        return await _call_api("POST", f"/api/toutiao/jobs/{int(args['job_id'])}/cancel")
    raise ValueError(f"未知的今日头条 MCP 工具: {name}")


async def _serve_stdio() -> None:
    try:
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
        from mcp.types import TextContent, Tool
    except ImportError as exc:
        raise SystemExit("未安装 mcp 依赖，请先执行 pip install -r requirements-mcp.txt") from exc

    server = Server("creatorhub-toutiao")

    @server.list_tools()
    async def list_tools():
        return [
            Tool(name=s["name"], description=s["description"], inputSchema=s["inputSchema"])
            for s in TOOL_SPECS
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any] | None = None):
        result = await dispatch_tool(name, arguments or {})
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]

    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> int:
    asyncio.run(_serve_stdio())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
