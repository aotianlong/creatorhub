"""CreatorHub 统一 CLI（app/cli）单元测试：客户端、登录轮询、发布与队列请求契约。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import httpx

from app.cli import accounts, login, publish, queue
from app.cli.client import CreatorHubClient, CreatorHubError, format_detail, parse_server_config
from app.cli.main import build_parser


def make_client(handler) -> CreatorHubClient:
    return CreatorHubClient("http://creatorhub.test", transport=httpx.MockTransport(handler))


class TestClientHelpers(unittest.TestCase):
    def test_parse_server_config(self):
        text = (
            "server:\n"
            "  host: 0.0.0.0\n"
            "  port: 8123\n"
            "\n"
            "engine:\n"
            "  port: 1\n"
        )
        self.assertEqual(parse_server_config(text), ("0.0.0.0", 8123))

    def test_parse_server_config_defaults(self):
        self.assertEqual(parse_server_config("engine:\n  x: 1\n"), ("127.0.0.1", 8000))

    def test_format_detail(self):
        self.assertEqual(format_detail({"detail": "账号不存在"}), "账号不存在")
        errors = [{"loc": ["body", "title"], "msg": "field required"}]
        self.assertEqual(format_detail({"detail": errors}), "title: field required")

    def test_request_error_raises_with_detail(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(409, json={"detail": "已有扫码登录窗口正在等待操作"})

        client = make_client(handler)
        with self.assertRaises(CreatorHubError) as ctx:
            client.get("/api/login/xhs/start")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("已有扫码登录窗口", str(ctx.exception))
        client.close()

    def test_connect_error_is_friendly(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        client = make_client(handler)
        with self.assertRaises(CreatorHubError) as ctx:
            client.get("/health")
        self.assertIn("无法连接 CreatorHub 服务", str(ctx.exception))
        client.close()

    def test_request_drops_empty_params(self):
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(dict(request.url.params))
            return httpx.Response(200, json={"ok": True})

        client = make_client(handler)
        client.get("/api/accounts", params={"platform": "", "page": "1"})
        self.assertEqual(seen, {"page": "1"})
        client.close()


class TestLogin(unittest.TestCase):
    def _run_login(self, argv: list[str], poll_statuses: list[str], requests: list[httpx.Request]):
        it = iter(poll_statuses)

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path.endswith("/start"):
                return httpx.Response(200, json={
                    "task_id": "task-1", "status": "opening", "hint": "已打开浏览器窗口"})
            if request.url.path == "/api/login/browser/poll":
                return httpx.Response(200, json={
                    "task_id": "task-1",
                    "status": next(it),
                    "account_id": 9,
                    "nickname": "测试号",
                    "platform": "xhs",
                })
            return httpx.Response(404, json={"detail": "unexpected path"})

        parser = build_parser()
        args = parser.parse_args(argv)
        client = make_client(handler)
        code = login.handle_login(client, args)
        client.close()
        return code, args

    def test_login_xhs_creator_route_and_poll(self):
        requests: list[httpx.Request] = []
        code, _ = self._run_login(
            ["login", "xhs", "--creator", "--timeout", "5", "--poll-interval", "0.01"],
            ["waiting", "confirmed"],
            requests,
        )
        self.assertEqual(code, 0)
        start = requests[0]
        self.assertEqual(start.url.path, "/api/login/xhs-creator/start")
        self.assertEqual(start.method, "POST")
        self.assertEqual(start.url.params.get("proxy"), "auto")
        polls = [req for req in requests if req.url.path == "/api/login/browser/poll"]
        self.assertEqual(len(polls), 2)

    def test_login_douyin_creator_route(self):
        requests: list[httpx.Request] = []
        self._run_login(
            ["login", "douyin", "--creator", "--timeout", "5", "--poll-interval", "0.01"],
            ["confirmed"],
            requests,
        )
        self.assertEqual(requests[0].url.path, "/api/login/creator/start")

    def test_login_no_wait_returns_task_id(self):
        requests: list[httpx.Request] = []
        code, _ = self._run_login(
            ["login", "youtube", "--no-wait"],
            [],
            requests,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].url.path, "/api/login/youtube/start")

    def test_login_creator_unsupported_rejected(self):
        parser = build_parser()
        args = parser.parse_args(["login", "shipinhao", "--creator", "--no-wait"])
        client = make_client(lambda request: httpx.Response(500))
        with self.assertRaises(CreatorHubError):
            login.handle_login(client, args)
        client.close()

    def test_login_expired_raises(self):
        requests: list[httpx.Request] = []
        with self.assertRaises(CreatorHubError) as ctx:
            self._run_login(
                ["login", "xhs", "--timeout", "5", "--poll-interval", "0.01"],
                ["expired"],
                requests,
            )
        self.assertIn("过期", str(ctx.exception))


class TestAccounts(unittest.TestCase):
    def test_close_posts_batch_action(self):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/matrix/accounts/batch")
            captured.update(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "closed": 2})

        parser = build_parser()
        args = parser.parse_args(["accounts", "close", "1", "2"])
        client = make_client(handler)
        code = accounts.handle_accounts_close(client, args)
        client.close()
        self.assertEqual(code, 0)
        self.assertEqual(captured, {"account_ids": [1, 2], "action": "close_browsers"})

    def test_close_all_requires_yes(self):
        parser = build_parser()
        args = parser.parse_args(["accounts", "close", "--all"])
        client = make_client(lambda request: httpx.Response(200, json=[]))
        with self.assertRaises(CreatorHubError):
            accounts.handle_accounts_close(client, args)
        client.close()

    def test_list_filters_platform(self):
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(dict(request.url.params))
            return httpx.Response(200, json=[{
                "id": 1, "platform": "douyin", "nickname": "主号", "status": "active",
                "has_creator": True, "has_read_login": True,
            }])

        parser = build_parser()
        args = parser.parse_args(["accounts", "list", "--platform", "douyin", "--json"])
        client = make_client(handler)
        self.assertEqual(accounts.handle_accounts_list(client, args), 0)
        client.close()
        self.assertEqual(seen.get("platform"), "douyin")


class TestPublish(unittest.TestCase):
    def test_create_uploads_media_and_runs(self):
        calls: list[str] = []
        publish_body: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            calls.append(path)
            if path == "/api/publish/upload":
                self.assertIn(b'name="files"', request.content)
                return httpx.Response(200, json={"files": [{"path": "/data/media.mp4", "name": "a.mp4"}]})
            if path == "/api/publish" and request.method == "POST":
                publish_body.update(json.loads(request.content))
                return httpx.Response(200, json={"id": 7, "status": "pending", "platform": "douyin"})
            if path == "/api/publish/7/run-now":
                self.assertEqual(request.url.params.get("async_mode"), "true")
                return httpx.Response(200, json={"ok": True, "queued": True})
            if path == "/api/publish":
                return httpx.Response(200, json=[{"id": 7, "status": "done", "platform": "douyin"}])
            return httpx.Response(404, json={"detail": f"unexpected {path}"})

        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "a.mp4"
            media.write_bytes(b"fake-video")
            parser = build_parser()
            args = parser.parse_args([
                "publish", "create", "--account-id", "1", "--media", str(media),
                "--title", "标题", "--run-now", "--wait", "--wait-timeout", "5",
            ])
            client = make_client(handler)
            code = publish.handle_publish_create(client, args)
            client.close()

        self.assertEqual(code, 0)
        self.assertEqual(publish_body["media_type"], "video")
        self.assertEqual(publish_body["media_paths"], ["/data/media.mp4"])
        self.assertEqual(publish_body["publish_action"], "publish")
        self.assertIn("/api/publish/7/run-now", calls)

    def test_local_draft_conflicts_with_run_now(self):
        parser = build_parser()
        args = parser.parse_args([
            "publish", "create", "--account-id", "1", "--local-draft", "--run-now",
        ])
        client = make_client(lambda request: httpx.Response(500))
        with self.assertRaises(CreatorHubError):
            publish.handle_publish_create(client, args)
        client.close()


class TestQueue(unittest.TestCase):
    def test_stop_by_ids(self):
        payload: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            payload.update(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "stopped": 2})

        parser = build_parser()
        args = parser.parse_args(["queue", "stop", "11", "12", "--type", "collections"])
        client = make_client(handler)
        self.assertEqual(queue.handle_queue_stop(client, args), 0)
        client.close()
        self.assertEqual(payload["items"], [
            {"queue_type": "collections", "id": 11},
            {"queue_type": "collections", "id": 12},
        ])

    def test_stop_by_scope_requires_yes(self):
        parser = build_parser()
        args = parser.parse_args(["queue", "stop", "--platform", "douyin"])
        client = make_client(lambda request: httpx.Response(200))
        with self.assertRaises(CreatorHubError):
            queue.handle_queue_stop(client, args)
        client.close()


class TestParser(unittest.TestCase):
    def test_parser_wires_groups(self):
        parser = build_parser()
        args = parser.parse_args(["queue", "list", "--state", "all"])
        self.assertEqual(args.queue_type, "")
        self.assertEqual(args.state, "all")
        self.assertTrue(callable(args.handler))

        args = parser.parse_args(["contents", "download", "1", "2"])
        self.assertEqual(args.ids, [1, 2])

        args = parser.parse_args(["ops", "logs", "--level", "error"])
        self.assertEqual(args.level, "error")

        args = parser.parse_args(["status"])
        self.assertTrue(callable(args.handler))

    def test_grok_forward_passes_remainder(self):
        parser = build_parser()
        args = parser.parse_args(["grok", "status", "--provider", "gemini"])
        self.assertEqual(args.args, ["status", "--provider", "gemini"])
        self.assertTrue(callable(args.handler))


if __name__ == "__main__":
    unittest.main()
