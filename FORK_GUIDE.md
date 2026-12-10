# Fork 维护与上游同步规范（Upstream-Friendly Guide）

本仓库是上游 [3441293738/creatorhub](https://github.com/3441293738/creatorhub) 的长期维护 Fork。为保证能够低成本、高频次同步 `upstream/main`，所有本地改进与修复都必须遵循**最小侵入、零冲突优先**原则。

---

## 一、核心原则：减少与上游的合并冲突

在实施任何功能增强、Bug 修复、部署脚本或文档补充时，按以下优先级选择实现方式：

### 1. 优先新增独立文件（零改动上游）
- 运维/部署脚本、工具脚本、本地配置模板、Fork 文档一律使用独立新文件（如 `pm2.sh`、`ecosystem.config.cjs`、`FORK_GUIDE.md`）。
- 不要顺手修改或重排上游已有文件（包括格式化、调整 import 顺序、改写无关注释）。

### 2. 扩展上游模块行为时，优先「独立补丁模块 + 最小挂载点」
- 对上游高频变更的核心文件（例如 `app/platforms/*/publish.py`、`app/engine/*.py`、`app/api/*.py`、`frontend/` 等），**优先保持上游原文件 0 行改动**。
- 将本地增强逻辑集中写在同目录的独立文件（如 `*_patch.py` / `*_local.py`），仅在低频变动的包入口（如 `__init__.py` 文件末尾）通过 **1 行导入** 挂载生效。
- 挂载补丁时必须满足以下工程要求：
  - **幂等安装**：通过模块标记避免重复包装（`double-wrapping`）。
  - **保留上游签名**：包装函数时使用 `@functools.wraps` 与 `inspect.signature(...).bind(...)`，确保调用方的反射逻辑（如 `_run_browser_publish` 对 `on_stage`、`upload_timeout_seconds` 的自动注入）以及上游未来新增参数均不受影响。
  - **动态继承上游配置**：扩展选择器、关键词等常量时采用“基于上游值去重合并”或运行时 `getattr` 读取，而非硬拷贝整份上游常量，避免掩盖上游后续修复。
  - **并发安全**：单次任务级状态使用 `contextvars.ContextVar` 隔离，避免多账号并发发布互相串态。
  - **退化友好**：挂载前检查上游内部符号是否存在，若上游重构导致挂载点变更，记录 `warning` 日志提示而不阻断应用启动。

### 3. 确需直接修改上游文件时的约束
- 仅当运行时挂载无法实现（或复杂度明显高于直接修改）时，才直接改动上游文件。
- 改动应保持最小行数，优先追加在文件末尾或稳定区块，避免修改高频改动行附近的代码。
- 在改动处保留简短注释说明原因，并在下方「当前本地改动清单」中登记，方便同步上游时快速判断取舍。

### 4. 文档变更同样遵循低冲突原则
- Fork 专属说明、维护规范、排障记录优先写入本文件 `FORK_GUIDE.md`，尽量避免大段修改上游 `README.md`、`CHANGELOG.md` 等频繁更新的文档。

---

## 二、当前本地改动清单

| 类别 | 文件 | 对上游文件影响 | 说明 |
| --- | --- | --- | --- |
| 部署托管 | `ecosystem.config.cjs`、`pm2.sh`、`README.md` | 仅在 `README.md` 追加 PM2 小节 | PM2 常驻进程托管与开机自启脚本 |
| 快手发布增强 | `app/platforms/kuaishou/publish_patch.py`、`app/platforms/kuaishou/__init__.py` | `publish.py` **0 行改动**；`__init__.py` 末尾追加 1 行导入 | 自定义封面稳健上传、500 字描述/话题预算与超限重试、引导弹窗关闭、微应用加载失败自动刷新、扫码验证弹窗（iframe）检测与等待用户扫码（上传停滞计时暂停至硬上限） |
| AI 视频/图片生成（Grok / Muse / Gemini） | `app/grok/*`、`app/api/__init__.py` | 上游前端/模型/浏览器管理器 **0 行改动**；`app/api/__init__.py` 末尾追加 2 行插件挂载 | 统一 AI 视频生成工作台（`/ai-video`，兼容 `/grok`），支持 Grok (`grok.com`) 与 Muse (`muse.ai`) 复用现有账号 Profile 或独立 Profile、文生/图生视频、批量队列自动下载 MP4、一键发送至多平台发布与视频二创工坊、CLI 与独立 MCP Server。新增 Gemini (`gemini.google.com`) 引擎（`app/grok/gemini_automation.py`）：文生图/图生图（Create images）与文生视频/图生视频（Veo，Create videos），选择器热覆写 `data/grok/gemini_selectors.json`，图片产物可发送至图文发布 |
| 今日头条发布（微头条 / 文章） | `app/toutiao/*`、`app/api/__init__.py`、`tests/test_toutiao.py` | 上游前端/模型/发布引擎 **0 行改动**；`app/api/__init__.py` 末尾追加 2 行插件挂载 | 今日头条创作者平台（`mp.toutiao.com`）微头条与头条文章发布工作台（`/toutiao`），支持多头条号独立或复用 Profile、Markdown 转头条富文本、多图配图与自定义封面（单图/三图/无封面/自动）、原创与首发声明、草稿箱/本地草稿、定时与多号错峰群发、选择器热覆写、CLI 与独立 MCP Server |
| 统一 CLI | `app/cli/*`、`creatorhub-cli`、`creatorhub-cli.cmd`、`tests/test_cli.py` | 独立新文件（0 冲突） | 通过本地 HTTP API 统一驱动登录（扫码 / 轮询 / Cookie 导入）、账号与账号浏览器、发布、任务队列、监控 / 关键词采集 / 内容库、运维诊断，并转发 `grok` / `toutiao` 既有 CLI |
| 功能文档 | `docs/FEATURES.md` | 独立新文件（0 冲突） | 应用功能模块、平台能力矩阵、入口文件与关键接口梳理 |
| 维护规范 | `FORK_GUIDE.md` | 独立新文件（0 冲突） | 本 Fork 的上游低冲突开发与同步规范 |

---

## 三、同步上游（`upstream/main`）检查清单

```bash
git fetch upstream
git log --oneline HEAD..upstream/main
git merge upstream/main   # 或按习惯 rebase
```

同步完成后按顺序检查：
1. **核对差异面**：运行 `git diff --stat upstream/main -- app/`，确认上游业务文件的直接改动仍保持在最小范围。
2. **验证补丁挂载**：启动或运行导入校验，确认日志中无 `*_patch` 挂载点缺失告警（`warning`）。
3. **清理已被上游吸收的补丁**：若上游已官方修复某项问题（例如快手封面上传或描述字数限制），直接删减或移除对应 `*_patch.py` 中的片段即可，持续缩减本地维护负担。
