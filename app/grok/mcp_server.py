"""Grok 视频生成独立 stdio MCP Server。

通过本地 CreatorHub HTTP API (/api/grok/*) 暴露文生视频、图生视频、批量队列、
账号状态检测与一键发送到多平台发布等工具，零改动上游 app/agent/mcp_server.py。

运行方式（需先安装 requirements-mcp.txt 并启动 CreatorHub）：
  CREATORHUB_URL=http://127.0.0.1:8000 python -m app.grok.mcp_server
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
        "name": "grok_status",
        "description": "获取 AI 视频生成队列状态（支持按 provider=grok|muse 筛选）、账号数量与任务统计",
        "inputSchema": {
            "type": "object",
            "properties": {"provider": {"type": "string", "enum": ["", "grok", "muse", "gemini"], "default": ""}},
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_list_accounts",
        "description": "列出所有独立 AI 视频账号（Grok / Meta Muse）及其登录状态、代理和独立浏览器 Profile 信息",
        "inputSchema": {
            "type": "object",
            "properties": {"provider": {"type": "string", "enum": ["", "grok", "muse", "gemini"], "default": ""}},
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_create_account",
        "description": "创建一个独立 Grok (grok.com) 或 Muse (muse.ai) 视频生成账号及持久化浏览器 Profile",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "enum": ["grok", "muse", "gemini"], "default": "grok"},
                "name": {"type": "string"},
                "proxy": {"type": "string", "default": ""},
                "entry_url": {"type": "string", "default": ""},
                "linked_account_id": {"type": "integer", "minimum": 0, "default": 0, "description": ">0 时复用对应 CreatorHub 平台账号的浏览器 Profile"},
                "timezone_id": {"type": "string", "default": "America/Los_Angeles"},
                "note": {"type": "string", "default": ""},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_open_login",
        "description": "在有头浏览器窗口中打开账号对应的网页（grok.com/imagine 或 muse.ai）供人工完成登录或人机验证",
        "inputSchema": {
            "type": "object",
            "properties": {"account_id": {"type": "integer", "minimum": 1}},
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_verify_login",
        "description": "检测指定 Grok 或 Muse 账号当前是否已完成登录",
        "inputSchema": {
            "type": "object",
            "properties": {"account_id": {"type": "integer", "minimum": 1}},
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_generate_video",
        "description": "提交一条 Grok 或 Meta Muse 网页视频生成任务（支持文生视频与图生视频），完成后自动下载 MP4 到本地 media/grok/",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "integer", "minimum": 1},
                "provider": {"type": "string", "enum": ["", "grok", "muse", "gemini"], "default": ""},
                "mode": {"type": "string", "enum": ["text_to_video", "image_to_video", "text_to_image", "image_to_image"], "default": "text_to_video"},
                "prompt": {"type": "string", "default": ""},
                "image_path": {"type": "string", "default": "", "description": "本地参考图绝对路径（图生视频必填）"},
                "aspect_ratio": {"type": "string", "enum": ["", "16:9", "9:16", "1:1", "3:2", "2:3"], "default": ""},
                "duration_seconds": {"type": "integer", "minimum": 0, "maximum": 30, "default": 0},
                "resolution": {"type": "string", "enum": ["", "480p", "720p", "1080p"], "default": ""},
                "video_preset": {"type": "string", "enum": ["", "normal", "cinematic", "fun", "custom", "spicy"], "default": ""},
                "timeout_seconds": {"type": "integer", "minimum": 60, "maximum": 1800, "default": 300},
            },
            "required": ["account_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_create_batch",
        "description": "批量提交多条 Grok 或 Meta Muse 视频生成任务到队列，依次生成并自动下载 MP4",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "integer", "minimum": 1},
                "provider": {"type": "string", "enum": ["", "grok", "muse", "gemini"], "default": ""},
                "mode": {"type": "string", "enum": ["text_to_video", "image_to_video", "text_to_image", "image_to_image"], "default": "text_to_video"},
                "aspect_ratio": {"type": "string", "default": ""},
                "duration_seconds": {"type": "integer", "default": 0},
                "resolution": {"type": "string", "default": ""},
                "video_preset": {"type": "string", "default": ""},
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 100,
                    "items": {
                        "type": "object",
                        "properties": {
                            "prompt": {"type": "string"},
                            "image_path": {"type": "string"},
                            "mode": {"type": "string"},
                            "aspect_ratio": {"type": "string"},
                            "duration_seconds": {"type": "integer"},
                        },
                    },
                },
            },
            "required": ["account_id", "items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_list_jobs",
        "description": "查询 AI 视频生成任务列表（支持按 provider=grok|muse 与 status 筛选）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "enum": ["", "grok", "muse", "gemini"], "default": ""},
                "status": {"type": "string", "enum": ["", "queued", "running", "done", "failed", "canceled"], "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_get_job",
        "description": "查询单条 Grok 视频任务的详细进度、本地 MP4 路径及错误信息",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer", "minimum": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_cancel_job",
        "description": "取消一条排队中或运行中的 Grok 视频生成任务",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer", "minimum": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_retry_job",
        "description": "重试一条失败或已取消的 Grok 视频生成任务",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "integer", "minimum": 1}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grok_list_publish_accounts",
        "description": "列出 CreatorHub 中可接收 Grok 成片的各平台发布账号",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "grok_send_to_publish",
        "description": "将已生成的 Grok 本地视频一键发送到 CreatorHub 发布草稿或发布队列",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "integer", "minimum": 1},
                "publish_account_id": {"type": "integer", "minimum": 1},
                "title": {"type": "string", "default": ""},
                "desc": {"type": "string", "default": ""},
                "topics": {"type": "string", "default": ""},
                "save_as_draft": {"type": "boolean", "default": True},
            },
            "required": ["job_id", "publish_account_id"],
            "additionalProperties": False,
        },
    },
]


def validate_base(value: str) -> str:
    value = value.rstrip("/")
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    try:
        local = ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost"
    if (
        not local
        or parsed.scheme not in {"http", "https"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ValueError("CREATORHUB_URL 须为本机回环地址，不含路径或凭据")
    _ = parsed.port
    return value


async def local_request(base: str, method: str, path: str, payload: dict | None = None) -> Any:
    async with httpx.AsyncClient(
        base_url=validate_base(base),
        timeout=60.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        resp = await client.request(method, path, json=payload)
    if resp.status_code >= 400:
        raise ValueError(f"CreatorHub 返回 HTTP {resp.status_code}: {resp.text[:400]}")
    return resp.json()


async def dispatch_tool(base: str, name: str, arguments: dict[str, Any]) -> Any:
    args = dict(arguments or {})
    if name == "grok_status":
        pv = str(args.get("provider") or "")
        return await local_request(base, "GET", f"/api/grok/status?provider={pv}")
    if name == "grok_list_accounts":
        pv = str(args.get("provider") or "")
        return await local_request(base, "GET", f"/api/grok/accounts?provider={pv}")
    if name == "grok_create_account":
        return await local_request(base, "POST", "/api/grok/accounts", args)
    if name == "grok_open_login":
        return await local_request(base, "POST", f"/api/grok/accounts/{int(args['account_id'])}/open-login")
    if name == "grok_verify_login":
        return await local_request(base, "POST", f"/api/grok/accounts/{int(args['account_id'])}/verify-login")
    if name == "grok_generate_video":
        return await local_request(base, "POST", "/api/grok/jobs", args)
    if name == "grok_create_batch":
        return await local_request(base, "POST", "/api/grok/jobs/batch", args)
    if name == "grok_list_jobs":
        pv = str(args.get("provider") or "")
        st = str(args.get("status") or "")
        lim = int(args.get("limit") or 30)
        return await local_request(base, "GET", f"/api/grok/jobs?provider={pv}&status={st}&limit={lim}")
    if name == "grok_get_job":
        return await local_request(base, "GET", f"/api/grok/jobs/{int(args['job_id'])}")
    if name == "grok_cancel_job":
        return await local_request(base, "POST", f"/api/grok/jobs/{int(args['job_id'])}/cancel")
    if name == "grok_retry_job":
        return await local_request(base, "POST", f"/api/grok/jobs/{int(args['job_id'])}/retry")
    if name == "grok_list_publish_accounts":
        return await local_request(base, "GET", "/api/grok/publish-accounts")
    if name == "grok_send_to_publish":
        job_id = int(args.pop("job_id"))
        payload = {
            "account_id": int(args["publish_account_id"]),
            "title": str(args.get("title") or ""),
            "desc": str(args.get("desc") or ""),
            "topics": str(args.get("topics") or ""),
            "save_as_draft": bool(args.get("save_as_draft", True)),
        }
        return await local_request(base, "POST", f"/api/grok/jobs/{job_id}/publish", payload)
    raise ValueError(f"未知工具: {name}")


def build_server(base: str):
    import mcp.types as types
    from mcp.server.lowlevel import Server

    validated = validate_base(base)
    server = Server("creatorhub-grok-video")

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name=spec["name"],
                description=spec["description"],
                inputSchema=spec["inputSchema"],
            )
            for spec in TOOL_SPECS
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        result = await dispatch_tool(validated, name, arguments or {})
        return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    return server


async def serve():
    from mcp.server.stdio import stdio_server

    server = build_server(os.environ.get("CREATORHUB_URL", "http://127.0.0.1:8000"))
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(serve())
