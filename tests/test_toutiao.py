"""今日头条（微头条 / 头条文章）发布扩展单元测试与 API/Worker 集成测试。"""
from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from app import runtime as app_runtime
from app.toutiao import cli as tt_cli
from app.toutiao import mcp_server as tt_mcp
from app.toutiao.browser_automation import (
    ToutiaoPublishResult,
    get_all_selectors,
    save_selector_overrides,
)
from app.toutiao.markdown_utils import (
    build_weitoutiao_text,
    clean_article_title,
    html_to_plain_text,
    markdown_to_toutiao_html,
    normalize_topics,
    prepare_article_payload,
)
from app.toutiao.plugin import inject_toutiao_nav_link, install_toutiao_plugin
from app.toutiao.store import (
    claim_next_due_job,
    create_account,
    create_batch_jobs,
    create_job,
    get_account,
    get_job,
    init_store,
    list_accounts,
    list_jobs,
    promote_draft_job,
    recover_interrupted_jobs,
    retry_job,
    update_job_fields,
    update_job_runtime,
)
from app.toutiao.worker import ToutiaoPublishWorker


class TestMarkdownUtils(unittest.TestCase):
    def test_normalize_topics_and_weitoutiao_text(self):
        topics = normalize_topics("#AI工具#, 科技资讯，效率提升 ai工具")
        self.assertEqual(topics, ["AI工具", "科技资讯", "效率提升"])
        body = build_weitoutiao_text("今天测试一下 #AI工具# 的工作流", topics)
        self.assertIn("#AI工具#", body)
        self.assertEqual(body.count("#AI工具#"), 1)
        self.assertIn("#科技资讯# #效率提升#", body)

    def test_clean_article_title(self):
        self.assertEqual(clean_article_title("  头条\n测试标题  ", strict=True), "头条 测试标题")
        with self.assertRaises(ValueError):
            clean_article_title("一", strict=True)
        with self.assertRaises(ValueError):
            clean_article_title("字" * 31, strict=True)

    def test_markdown_to_toutiao_html(self):
        md = (
            "# 核心观点\n\n"
            "这是一段包含 **加粗**、*斜体* 和 `code` 的正文。\n\n"
            "> 这是一段引用\n\n"
            "- 第一条\n"
            "- 第二条\n\n"
            "---\n\n"
            "```\nprint('hi')\n```"
        )
        rendered = markdown_to_toutiao_html(md)
        self.assertIn("<h1>核心观点</h1>", rendered)
        self.assertIn("<strong>加粗</strong>", rendered)
        self.assertIn("<em>斜体</em>", rendered)
        self.assertIn("<code>code</code>", rendered)
        self.assertIn("<blockquote><p>这是一段引用</p></blockquote>", rendered)
        self.assertIn("<ul><li>第一条</li><li>第二条</li></ul>", rendered)
        self.assertIn("<hr />", rendered)
        self.assertIn("<pre><code>print(&#x27;hi&#x27;)</code></pre>", rendered)
        plain = html_to_plain_text(rendered)
        self.assertIn("核心观点", plain)
        self.assertIn("第一条", plain)

    def test_prepare_article_payload_formats(self):
        h1, p1 = prepare_article_payload("第一段\n\n第二段", "plain")
        self.assertEqual(h1, "<p>第一段</p>\n<p>第二段</p>")
        self.assertEqual(p1, "第一段\n\n第二段")
        h2, p2 = prepare_article_payload("<p>Hello <b>World</b></p>", "html")
        self.assertEqual(h2, "<p>Hello <b>World</b></p>")
        self.assertEqual(p2, "Hello World")


class TestPluginNavInjection(unittest.TestCase):
    def test_inject_idempotent(self):
        raw = '<nav><button class="navitem" data-tab="publish"><span>内容发布</span></button></nav>'
        once = inject_toutiao_nav_link(raw)
        self.assertIn('href="/toutiao"', once)
        self.assertIn("今日头条发布", once)
        twice = inject_toutiao_nav_link(once)
        self.assertEqual(once, twice)


class TestStoreApiAndWorker(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_data_dir = os.environ.get("CREATORHUB_TOUTIAO_DATA_DIR")
        self._old_db = os.environ.get("CREATORHUB_TOUTIAO_DB")
        os.environ["CREATORHUB_TOUTIAO_DATA_DIR"] = self._tmp.name
        os.environ["CREATORHUB_TOUTIAO_DB"] = str(Path(self._tmp.name) / "toutiao.db")
        init_store()

    def tearDown(self):
        if self._old_data_dir is None:
            os.environ.pop("CREATORHUB_TOUTIAO_DATA_DIR", None)
        else:
            os.environ["CREATORHUB_TOUTIAO_DATA_DIR"] = self._old_data_dir
        if self._old_db is None:
            os.environ.pop("CREATORHUB_TOUTIAO_DB", None)
        else:
            os.environ["CREATORHUB_TOUTIAO_DB"] = self._old_db
        self._tmp.cleanup()

    def _make_dummy_image(self, name: str = "demo.png") -> str:
        p = Path(self._tmp.name) / name
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        return str(p)

    def test_store_lifecycle_and_schedule(self):
        acc = create_account("科技主号", note="测试头条号")
        self.assertEqual(len(list_accounts()), 1)

        img1 = self._make_dummy_image("img1.png")
        # 1) 本地草稿 -> 编辑 -> 转入队列
        draft = create_job(
            acc["id"],
            content_type="article",
            title="",
            content="先写个草稿",
            save_as_local_draft=True,
        )
        self.assertEqual(draft["status"], "draft")
        updated = update_job_fields(
            draft["id"],
            title="深度拆解头条文章发布",
            content="# 第一节\n正文内容",
            cover_mode="single",
            cover_paths=[img1],
            original=True,
            save_as_local_draft=True,
        )
        self.assertEqual(updated["title"], "深度拆解头条文章发布")
        self.assertTrue(updated["original"])
        promoted = promote_draft_job(draft["id"])
        self.assertEqual(promoted["status"], "queued")

        # 2) 未来定时任务不应被立即领取
        future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        sched_job = create_job(
            acc["id"],
            content_type="weitoutiao",
            content="定时微头条",
            topics=["定时"],
            scheduled_at=future_iso,
        )
        first_claimed = claim_next_due_job()
        self.assertIsNotNone(first_claimed)
        self.assertEqual(first_claimed["id"], draft["id"])
        # 再领一次应为 None（未来任务未到点）
        self.assertIsNone(claim_next_due_job())

        # 3) 中断恢复：submitted=1 -> uncertain, submitted=0 -> failed
        update_job_runtime(first_claimed["id"], submitted=True)
        wt_running = create_job(acc["id"], content_type="weitoutiao", content="立即微头条")
        claimed2 = claim_next_due_job()
        self.assertEqual(claimed2["id"], wt_running["id"])
        recovered = recover_interrupted_jobs()
        self.assertEqual(recovered, 2)
        self.assertEqual(get_job(first_claimed["id"])["status"], "uncertain")
        self.assertEqual(get_job(claimed2["id"])["status"], "failed")
        with self.assertRaises(ValueError):
            retry_job(first_claimed["id"])
        retried = retry_job(claimed2["id"])
        self.assertEqual(retried["status"], "queued")

        # 4) 多号错峰批量创建
        acc2 = create_account("副号B")
        batch_id, jobs = create_batch_jobs(
            [acc["id"], acc2["id"]],
            stagger_minutes=15,
            content_type="weitoutiao",
            content="多号群发微头条",
        )
        self.assertTrue(batch_id.startswith("ttb_"))
        self.assertEqual(len(jobs), 2)
        self.assertNotEqual(jobs[0]["scheduled_at"], jobs[1]["scheduled_at"])
        self.assertGreaterEqual(len(list_jobs(batch_id=batch_id)), 2)

        # 确保定时微头条仍在队列中
        self.assertEqual(get_job(sched_job["id"])["status"], "queued")

    def test_selectors_override(self):
        merged = save_selector_overrides({"weitoutiao_publish_btn": ["button.custom-pub"]})
        self.assertEqual(merged["weitoutiao_publish_btn"][0], "button.custom-pub")
        self.assertGreater(len(get_all_selectors()["weitoutiao_publish_btn"]), 1)

    def test_api_routes_and_nav_middleware(self):
        test_app = FastAPI()

        @test_app.get("/", response_class=HTMLResponse)
        async def _index():
            return '<html><body><button class="navitem" data-tab="publish">内容发布</button></body></html>'

        install_toutiao_plugin(test_app)
        # 再次调用验证幂等性
        install_toutiao_plugin(test_app)

        client = TestClient(test_app)

        # 主页注入检查
        r_idx = client.get("/")
        self.assertEqual(r_idx.status_code, 200)
        self.assertIn('href="/toutiao"', r_idx.text)

        # Studio 页面检查
        r_studio = client.get("/toutiao")
        self.assertEqual(r_studio.status_code, 200)
        self.assertIn("今日头条发布工作台", r_studio.text)

        # 创建账号
        r_acc = client.post("/api/toutiao/accounts", json={"name": "接口测试号"})
        self.assertEqual(r_acc.status_code, 200)
        acc_id = r_acc.json()["account"]["id"]

        # 上传图片
        r_up = client.post(
            "/api/toutiao/upload",
            files=[("files", ("cover.png", b"\x89PNG\r\n\x1a\n" + b"1" * 40, "image/png"))],
        )
        self.assertEqual(r_up.status_code, 200)
        up_file = r_up.json()["files"][0]
        r_img = client.get(up_file["url"])
        self.assertEqual(r_img.status_code, 200)

        # 预览接口
        r_prev = client.post(
            "/api/toutiao/preview",
            json={"content_type": "article", "title": "预览标题", "content": "## 小节\n**加粗**", "content_format": "markdown"},
        )
        self.assertEqual(r_prev.status_code, 200)
        self.assertIn("<h2>小节</h2>", r_prev.json()["html"])

        # 创建微头条任务
        r_wt = client.post(
            "/api/toutiao/jobs",
            json={
                "account_id": acc_id,
                "content_type": "weitoutiao",
                "content": "微头条接口测试",
                "topics": ["测试"],
                "images": [up_file["path"]],
                "save_as_local_draft": True,
            },
        )
        self.assertEqual(r_wt.status_code, 200)
        self.assertEqual(r_wt.json()["job"]["status"], "draft")

        # 创建头条文章任务（标题不合法返回 400）
        r_bad = client.post(
            "/api/toutiao/jobs",
            json={"account_id": acc_id, "content_type": "article", "title": "短", "content": "正文"},
        )
        self.assertEqual(r_bad.status_code, 400)

        r_art = client.post(
            "/api/toutiao/jobs",
            json={
                "account_id": acc_id,
                "content_type": "article",
                "title": "头条文章接口测试标题",
                "content": "# 章节一\n正文内容",
                "cover_mode": "single",
                "cover_paths": [up_file["path"]],
                "original": True,
                "publish_action": "draft",
                "save_as_local_draft": True,
            },
        )
        self.assertEqual(r_art.status_code, 200)
        self.assertEqual(r_art.json()["job"]["content_type"], "article")

        # 状态接口
        r_st = client.get("/api/toutiao/status")
        self.assertEqual(r_st.status_code, 200)
        self.assertEqual(r_st.json()["accounts_total"], 1)
        self.assertEqual(r_st.json()["type_counts"]["weitoutiao"], 1)
        self.assertEqual(r_st.json()["type_counts"]["article"], 1)

    def test_worker_execution_mocked(self):
        acc = create_account("执行测试号")
        wt = create_job(acc["id"], content_type="weitoutiao", content="测试微头条执行", topics=["AI"])
        art = create_job(acc["id"], content_type="article", title="测试文章执行标题", content="# 标题\n正文")

        async def _run():
            worker = ToutiaoPublishWorker(max_concurrent=1)
            fake_mgr = object()
            old_browser = app_runtime.browser
            app_runtime.browser = fake_mgr
            try:
                with patch(
                    "app.toutiao.worker.publish_weitoutiao",
                    new=AsyncMock(
                        return_value=ToutiaoPublishResult(
                            ok=True,
                            result_url="https://mp.toutiao.com/profile_v4/weitoutiao",
                            submitted=True,
                            account_status="logged_in",
                            nickname="测试头条昵称",
                        )
                    ),
                ), patch(
                    "app.toutiao.worker.publish_article",
                    new=AsyncMock(
                        return_value=ToutiaoPublishResult(
                            ok=False,
                            error="未捕获明确确认信号",
                            submitted=True,
                            account_status="logged_in",
                            nickname="测试头条昵称",
                        )
                    ),
                ):
                    j1 = claim_next_due_job()
                    await worker._execute_job(j1, asyncio.Event())
                    j2 = claim_next_due_job()
                    await worker._execute_job(j2, asyncio.Event())
            finally:
                app_runtime.browser = old_browser

        asyncio.run(_run())
        self.assertEqual(get_job(wt["id"])["status"], "done")
        self.assertEqual(get_job(wt["id"])["result_url"], "https://mp.toutiao.com/profile_v4/weitoutiao")
        self.assertEqual(get_job(art["id"])["status"], "uncertain")
        self.assertEqual(get_account(acc["id"])["nickname"], "测试头条昵称")
        self.assertEqual(get_account(acc["id"])["status"], "logged_in")

    def test_cli_and_mcp_contracts(self):
        parser = tt_cli.build_parser()
        args = parser.parse_args([
            "article", "--account-id", "1", "--title", "命令行标题",
            "--content", "正文", "--cover-mode", "single", "--original",
        ])
        self.assertEqual(args.cmd, "article")
        self.assertTrue(args.original)

        tool_names = {t["name"] for t in tt_mcp.TOOL_SPECS}
        self.assertIn("toutiao_publish_weitoutiao", tool_names)
        self.assertIn("toutiao_publish_article", tool_names)
        self.assertIn("toutiao_open_login", tool_names)


if __name__ == "__main__":
    unittest.main()
