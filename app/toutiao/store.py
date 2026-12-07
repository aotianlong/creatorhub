"""今日头条发布独立 SQLite 存储层（data/toutiao/toutiao.db）。

独立于上游 creatorhub.db，保持 app/models.py 与上游数据库迁移零改动、零冲突。
支持：
- 多头条号账号管理（独立持久化 Profile 或复用现有 CreatorHub 账号 Profile）
- 微头条（weitoutiao）与头条文章（article）发布任务队列、定时发布、草稿管理与状态流转
"""
from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.browser.identity import UA_POOL, VIEWPORTS, Identity

from .markdown_utils import clean_article_title, normalize_topics

_STORE_LOCK = threading.RLock()
_INITIALIZED_PATHS: set[str] = set()

VALID_CONTENT_TYPES = frozenset({"weitoutiao", "article"})
VALID_CONTENT_FORMATS = frozenset({"markdown", "plain", "html"})
VALID_PUBLISH_ACTIONS = frozenset({"publish", "draft"})
VALID_COVER_MODES = frozenset({"auto", "none", "single", "triple"})
VALID_JOB_STATUSES = frozenset({"draft", "queued", "running", "done", "uncertain", "failed", "canceled"})

DEFAULT_MP_URL = "https://mp.toutiao.com/"


def toutiao_data_dir() -> Path:
    raw = os.environ.get("CREATORHUB_TOUTIAO_DATA_DIR", "").strip()
    base = Path(raw) if raw else Path("./data/toutiao")
    base.mkdir(parents=True, exist_ok=True)
    return base


def toutiao_uploads_dir() -> Path:
    path = toutiao_data_dir() / "uploads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def toutiao_profiles_dir() -> Path:
    path = toutiao_data_dir() / "profiles"
    path.mkdir(parents=True, exist_ok=True)
    return path


def toutiao_db_path() -> Path:
    raw = os.environ.get("CREATORHUB_TOUTIAO_DB", "").strip()
    if raw:
        path = Path(raw)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return toutiao_data_dir() / "toutiao.db"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_scheduled_iso(raw: str | None) -> str:
    """将输入时间（ISO8601 或本地 YYYY-MM-DD HH:MM / YYYY-MM-DDTHH:MM）规范化为 UTC ISO 字符串。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.endswith("Z"):
        dt = datetime.fromisoformat(text[:-1]).replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"定时时间格式无效: {text}（请使用 ISO-8601 格式，如 2026-12-08T09:30:00+08:00）") from exc
    if dt.tzinfo is None:
        # 无时区偏移默认按本地系统时区（一般为东八区 Asia/Shanghai）解释
        local_tz = datetime.now().astimezone().tzinfo or timezone(timedelta(hours=8))
        dt = dt.replace(tzinfo=local_tz)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _connect():
    path = toutiao_db_path()
    resolved = str(path.resolve())
    with _STORE_LOCK:
        if resolved not in _INITIALIZED_PATHS:
            _init_schema(path)
            _INITIALIZED_PATHS.add(resolved)
        conn = sqlite3.connect(str(path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _init_schema(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS toutiao_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                nickname TEXT NOT NULL DEFAULT '',
                toutiao_uid TEXT NOT NULL DEFAULT '',
                avatar TEXT NOT NULL DEFAULT '',
                proxy TEXT NOT NULL DEFAULT '',
                entry_url TEXT NOT NULL DEFAULT '',
                linked_account_id INTEGER NOT NULL DEFAULT 0,
                profile_dir TEXT NOT NULL DEFAULT '',
                ua TEXT NOT NULL DEFAULT '',
                viewport_w INTEGER NOT NULL DEFAULT 1366,
                viewport_h INTEGER NOT NULL DEFAULT 860,
                timezone_id TEXT NOT NULL DEFAULT 'Asia/Shanghai',
                locale TEXT NOT NULL DEFAULT 'zh-CN',
                fp_seed TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT NOT NULL DEFAULT '',
                last_login_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS toutiao_publish_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL DEFAULT '',
                account_id INTEGER NOT NULL,
                content_type TEXT NOT NULL DEFAULT 'weitoutiao',
                publish_action TEXT NOT NULL DEFAULT 'publish',
                title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                content_format TEXT NOT NULL DEFAULT 'markdown',
                topics_json TEXT NOT NULL DEFAULT '[]',
                images_json TEXT NOT NULL DEFAULT '[]',
                cover_mode TEXT NOT NULL DEFAULT 'auto',
                cover_paths_json TEXT NOT NULL DEFAULT '[]',
                original INTEGER NOT NULL DEFAULT 0,
                exclusive INTEGER NOT NULL DEFAULT 0,
                allow_comment INTEGER NOT NULL DEFAULT 1,
                extra_options_json TEXT NOT NULL DEFAULT '{}',
                scheduled_at TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued',
                submitted INTEGER NOT NULL DEFAULT 0,
                stage TEXT NOT NULL DEFAULT '',
                result_url TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                debug_snapshot TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY (account_id) REFERENCES toutiao_accounts(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_toutiao_jobs_status ON toutiao_publish_jobs(status, scheduled_at, id);
            CREATE INDEX IF NOT EXISTS idx_toutiao_jobs_account ON toutiao_publish_jobs(account_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_toutiao_jobs_batch ON toutiao_publish_jobs(batch_id);
            CREATE INDEX IF NOT EXISTS idx_toutiao_jobs_type ON toutiao_publish_jobs(content_type, id DESC);
            """
        )
        conn.commit()
    finally:
        conn.close()


def init_store() -> Path:
    path = toutiao_db_path()
    resolved = str(path.resolve())
    with _STORE_LOCK:
        _init_schema(path)
        _INITIALIZED_PATHS.add(resolved)
    return path


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    try:
        val = json.loads(str(raw or ""))
        if isinstance(val, type(default)):
            return val
    except Exception:
        pass
    return default


def _lookup_linked_account_summary(linked_account_id: int) -> dict[str, Any] | None:
    if not linked_account_id or int(linked_account_id) <= 0:
        return None
    try:
        from app.db import get_session
        from app.models import DouyinAccount

        with get_session() as s:
            acc = s.get(DouyinAccount, int(linked_account_id))
            if acc is None:
                return None
            return {
                "id": int(acc.id or 0),
                "platform": str(acc.platform or ""),
                "nickname": str(acc.nickname or ""),
                "alias": str(acc.alias or ""),
                "status": str(acc.status or ""),
                "profile_dir": str(acc.profile_dir or ""),
                "proxy": str(acc.proxy or ""),
                "ua": str(acc.ua or ""),
                "viewport_w": int(acc.viewport_w or 1366),
                "viewport_h": int(acc.viewport_h or 860),
                "timezone_id": str(acc.timezone_id or "Asia/Shanghai"),
                "locale": str(acc.locale or "zh-CN"),
                "fp_seed": str(acc.fp_seed or ""),
                "identity_mode": str(acc.identity_mode or "native"),
                "browser_backend": str(acc.browser_backend or "default"),
                "browser_runtime_id": str(acc.browser_runtime_id or ""),
                "fp_platform": str(acc.fp_platform or ""),
                "fp_platform_version": str(acc.fp_platform_version or ""),
                "fp_brand": str(acc.fp_brand or ""),
                "fp_brand_version": str(acc.fp_brand_version or ""),
                "fp_hardware_concurrency": int(acc.fp_hardware_concurrency or 0),
                "fp_gpu_vendor": str(acc.fp_gpu_vendor or ""),
                "fp_gpu_renderer": str(acc.fp_gpu_renderer or ""),
                "fp_accept_languages": str(acc.fp_accept_languages or ""),
                "fp_disable_spoofing": str(acc.fp_disable_spoofing or ""),
                "fp_language_mode": str(acc.fp_language_mode or "auto"),
                "fp_timezone_mode": str(acc.fp_timezone_mode or "auto"),
                "fp_viewport_mode": str(acc.fp_viewport_mode or "auto"),
                "fp_location_mode": str(acc.fp_location_mode or "auto"),
                "fp_geolocation_permission": str(acc.fp_geolocation_permission or "allow"),
                "fp_webrtc_mode": str(acc.fp_webrtc_mode or "conceal"),
                "fp_extra_args": str(acc.fp_extra_args or ""),
                "geo_lat": float(acc.geo_lat or 0.0),
                "geo_lon": float(acc.geo_lon or 0.0),
            }
    except Exception:
        return None


def _row_to_account(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    linked_id = int(d.get("linked_account_id") or 0)
    d["linked_account_id"] = linked_id
    d["effective_entry_url"] = str(d.get("entry_url") or "").strip() or DEFAULT_MP_URL
    linked = _lookup_linked_account_summary(linked_id) if linked_id > 0 else None
    d["linked_account_label"] = (
        f"#{linked['id']} [{linked['platform']}] {linked['alias'] or linked['nickname'] or '未命名'}"
        if linked else ""
    )
    d["effective_profile_dir"] = (
        linked["profile_dir"] if (linked and linked.get("profile_dir")) else str(d.get("profile_dir") or "")
    )
    d["effective_proxy"] = (
        str(d.get("proxy") or "").strip() or (linked["proxy"] if linked else "")
    )
    return d


def _row_to_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["topics"] = _safe_json_loads(d.pop("topics_json", "[]"), [])
    d["images"] = _safe_json_loads(d.pop("images_json", "[]"), [])
    d["cover_paths"] = _safe_json_loads(d.pop("cover_paths_json", "[]"), [])
    d["extra_options"] = _safe_json_loads(d.pop("extra_options_json", "{}"), {})
    d["original"] = bool(d.get("original"))
    d["exclusive"] = bool(d.get("exclusive"))
    d["allow_comment"] = bool(d.get("allow_comment", 1))
    d["submitted"] = bool(d.get("submitted"))
    return d


# ─────────────────────────── Accounts CRUD ───────────────────────────

def list_accounts() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM toutiao_accounts ORDER BY id ASC").fetchall()
        return [_row_to_account(r) for r in rows if r is not None]  # type: ignore[misc]


def get_account(account_id: int) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM toutiao_accounts WHERE id = ?", (int(account_id),)).fetchone()
        return _row_to_account(row)


def create_account(
    name: str,
    *,
    proxy: str = "",
    entry_url: str = "",
    linked_account_id: int = 0,
    timezone_id: str = "Asia/Shanghai",
    locale: str = "zh-CN",
    note: str = "",
) -> dict[str, Any]:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("账号备注名不能为空")
    linked_id = max(0, int(linked_account_id or 0))
    if linked_id > 0:
        linked = _lookup_linked_account_summary(linked_id)
        if linked is None:
            raise ValueError(f"关联的 CreatorHub 账号不存在: {linked_id}")
        profile_dir = linked.get("profile_dir") or str((toutiao_profiles_dir() / f"tt_{uuid.uuid4().hex}").resolve())
        ua = linked.get("ua") or random.choice(UA_POOL)
        vw = int(linked.get("viewport_w") or 1366)
        vh = int(linked.get("viewport_h") or 860)
        fp_seed = linked.get("fp_seed") or uuid.uuid4().hex
        eff_tz = str(timezone_id or linked.get("timezone_id") or "Asia/Shanghai").strip() or "Asia/Shanghai"
        eff_locale = str(locale or linked.get("locale") or "zh-CN").strip() or "zh-CN"
    else:
        profile_path = (toutiao_profiles_dir() / f"tt_{uuid.uuid4().hex}").resolve()
        profile_path.mkdir(parents=True, exist_ok=True)
        profile_dir = str(profile_path)
        ua = random.choice(UA_POOL)
        vw, vh = random.choice(VIEWPORTS)
        fp_seed = uuid.uuid4().hex
        eff_tz = str(timezone_id or "Asia/Shanghai").strip() or "Asia/Shanghai"
        eff_locale = str(locale or "zh-CN").strip() or "zh-CN"

    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO toutiao_accounts (
                name, proxy, entry_url, linked_account_id, profile_dir, ua,
                viewport_w, viewport_h, timezone_id, locale, fp_seed,
                status, note, last_login_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, '', ?, ?)
            """,
            (
                clean_name[:80],
                str(proxy or "").strip(),
                str(entry_url or "").strip(),
                linked_id,
                profile_dir,
                ua,
                int(vw),
                int(vh),
                eff_tz,
                eff_locale,
                fp_seed,
                str(note or "").strip()[:300],
                now,
                now,
            ),
        )
        acc_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM toutiao_accounts WHERE id = ?", (acc_id,)).fetchone()
        res = _row_to_account(row)
        assert res is not None
        return res


def update_account(account_id: int, **fields: Any) -> dict[str, Any] | None:
    allowed = {
        "name", "nickname", "toutiao_uid", "avatar", "proxy", "entry_url",
        "linked_account_id", "timezone_id", "locale", "status", "note", "last_login_at",
    }
    updates: dict[str, Any] = {}
    for k, v in fields.items():
        if k not in allowed or v is None:
            continue
        if k == "linked_account_id":
            lid = max(0, int(v))
            if lid > 0 and _lookup_linked_account_summary(lid) is None:
                raise ValueError(f"关联的 CreatorHub 账号不存在: {lid}")
            updates[k] = lid
        else:
            updates[k] = str(v).strip()
    if not updates:
        return get_account(account_id)
    updates["updated_at"] = utc_now_iso()
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = [*updates.values(), int(account_id)]
    with _connect() as conn:
        conn.execute(f"UPDATE toutiao_accounts SET {cols} WHERE id = ?", vals)
        row = conn.execute("SELECT * FROM toutiao_accounts WHERE id = ?", (int(account_id),)).fetchone()
        return _row_to_account(row)


def delete_account(account_id: int, *, purge_profile: bool = False) -> bool:
    acc = get_account(account_id)
    if acc is None:
        return False
    with _connect() as conn:
        conn.execute("DELETE FROM toutiao_accounts WHERE id = ?", (int(account_id),))
    # 仅清理头条独立目录，绝不删除复用的主账号 Profile
    if purge_profile and not int(acc.get("linked_account_id") or 0):
        prof = str(acc.get("profile_dir") or "").strip()
        if prof:
            p = Path(prof)
            try:
                if p.exists() and p.is_dir() and toutiao_profiles_dir().resolve() in p.resolve().parents:
                    shutil.rmtree(p, ignore_errors=True)
            except Exception:
                pass
    return True


def build_toutiao_identity(acc: dict[str, Any]) -> Identity:
    """将头条号记录构造成 CreatorHub BrowserManager 使用的 Identity。"""
    linked_id = int(acc.get("linked_account_id") or 0)
    if linked_id > 0:
        linked = _lookup_linked_account_summary(linked_id)
        if linked is not None:
            return Identity(
                account_id=linked["id"],
                profile_dir=linked["profile_dir"] or str(acc.get("profile_dir") or ""),
                identity_mode=linked["identity_mode"],
                browser_backend=linked["browser_backend"],
                browser_runtime_id=linked["browser_runtime_id"],
                platform=linked["platform"] or "toutiao",
                proxy=str(acc.get("proxy") or "").strip() or linked["proxy"],
                ua=linked["ua"] or str(acc.get("ua") or ""),
                viewport_w=int(linked["viewport_w"] or 1366),
                viewport_h=int(linked["viewport_h"] or 860),
                timezone_id=str(acc.get("timezone_id") or linked["timezone_id"] or "Asia/Shanghai"),
                locale=str(acc.get("locale") or linked["locale"] or "zh-CN"),
                fp_seed=linked["fp_seed"] or str(acc.get("fp_seed") or ""),
                fp_platform=linked["fp_platform"],
                fp_platform_version=linked["fp_platform_version"],
                fp_brand=linked["fp_brand"],
                fp_brand_version=linked["fp_brand_version"],
                fp_hardware_concurrency=linked["fp_hardware_concurrency"],
                fp_gpu_vendor=linked["fp_gpu_vendor"],
                fp_gpu_renderer=linked["fp_gpu_renderer"],
                fp_accept_languages=linked["fp_accept_languages"],
                fp_disable_spoofing=linked["fp_disable_spoofing"],
                fp_language_mode=linked["fp_language_mode"],
                fp_timezone_mode=linked["fp_timezone_mode"],
                fp_viewport_mode=linked["fp_viewport_mode"],
                fp_location_mode=linked["fp_location_mode"],
                fp_geolocation_permission=linked["fp_geolocation_permission"],
                fp_webrtc_mode=linked["fp_webrtc_mode"],
                fp_extra_args=linked["fp_extra_args"],
                geo_lat=linked["geo_lat"],
                geo_lon=linked["geo_lon"],
            )

    profile_dir = str(acc.get("profile_dir") or "").strip()
    if not profile_dir:
        p = (toutiao_profiles_dir() / f"tt_{acc['id']}").resolve()
        p.mkdir(parents=True, exist_ok=True)
        profile_dir = str(p)
    return Identity(
        account_id=-(200_000 + int(acc["id"])),
        profile_dir=profile_dir,
        identity_mode="native",
        browser_backend="default",
        platform="toutiao",
        proxy=str(acc.get("proxy") or "").strip(),
        ua=str(acc.get("ua") or ""),
        viewport_w=int(acc.get("viewport_w") or 1366),
        viewport_h=int(acc.get("viewport_h") or 860),
        timezone_id=str(acc.get("timezone_id") or "Asia/Shanghai"),
        locale=str(acc.get("locale") or "zh-CN"),
        fp_seed=str(acc.get("fp_seed") or ""),
    )


# ─────────────────────────── Jobs CRUD ───────────────────────────

def _validate_image_paths(paths: list[str] | None, *, max_count: int, label: str) -> list[str]:
    clean = [str(p or "").strip() for p in (paths or []) if str(p or "").strip()]
    if len(clean) > max_count:
        raise ValueError(f"{label}最多支持 {max_count} 张图片（当前 {len(clean)} 张）")
    verified: list[str] = []
    for raw in clean:
        p = Path(raw).expanduser()
        if not p.is_file():
            raise ValueError(f"{label}文件不存在: {raw}")
        if p.stat().st_size <= 0:
            raise ValueError(f"{label}文件为空: {p.name}")
        verified.append(str(p))
    return verified


def _validate_job_payload(
    *,
    content_type: str,
    publish_action: str,
    title: str,
    content: str,
    content_format: str,
    topics: list[str] | str | None,
    images: list[str] | None,
    cover_mode: str,
    cover_paths: list[str] | None,
    save_as_local_draft: bool = False,
) -> dict[str, Any]:
    ct = str(content_type or "weitoutiao").strip().lower()
    if ct not in VALID_CONTENT_TYPES:
        raise ValueError(f"content_type 仅支持 weitoutiao（微头条）或 article（头条文章），收到: {content_type}")
    action = str(publish_action or "publish").strip().lower()
    if action not in VALID_PUBLISH_ACTIONS:
        raise ValueError("publish_action 仅支持 publish（直接发布）或 draft（存入头条草稿箱）")
    fmt = str(content_format or ("plain" if ct == "weitoutiao" else "markdown")).strip().lower()
    if fmt not in VALID_CONTENT_FORMATS:
        raise ValueError("content_format 仅支持 markdown、plain 或 html")
    cmode = str(cover_mode or "auto").strip().lower()
    if cmode not in VALID_COVER_MODES:
        raise ValueError("cover_mode 仅支持 auto、none、single 或 triple")

    norm_topics = normalize_topics(topics)
    norm_images = _validate_image_paths(images, max_count=18 if ct == "weitoutiao" else 30, label="配图")
    norm_covers = _validate_image_paths(cover_paths, max_count=3, label="封面图")

    clean_content = str(content or "").strip()
    clean_title = clean_article_title(title, strict=False) if title else ""

    if not save_as_local_draft:
        if ct == "article":
            clean_title = clean_article_title(title, strict=True)
            if not clean_content:
                raise ValueError("头条文章正文不能为空")
            if cmode == "triple" and norm_covers and len(norm_covers) < 3:
                raise ValueError("三图封面模式若指定自定义封面，请提供 3 张图片")
        else:
            if not clean_content and not norm_images:
                raise ValueError("微头条请至少填写正文内容或上传 1 张图片")
    else:
        if not clean_title and not clean_content and not norm_images and not norm_covers:
            raise ValueError("保存本地草稿请至少填写标题、正文或上传图片")

    return {
        "content_type": ct,
        "publish_action": action,
        "title": clean_title,
        "content": clean_content,
        "content_format": fmt,
        "topics": norm_topics,
        "images": norm_images,
        "cover_mode": cmode,
        "cover_paths": norm_covers,
    }


def create_job(
    account_id: int,
    *,
    content_type: str = "weitoutiao",
    publish_action: str = "publish",
    save_as_local_draft: bool = False,
    title: str = "",
    content: str = "",
    content_format: str = "",
    topics: list[str] | str | None = None,
    images: list[str] | None = None,
    cover_mode: str = "auto",
    cover_paths: list[str] | None = None,
    original: bool = False,
    exclusive: bool = False,
    allow_comment: bool = True,
    scheduled_at: str | None = None,
    extra_options: dict[str, Any] | None = None,
    batch_id: str = "",
) -> dict[str, Any]:
    if get_account(account_id) is None:
        raise ValueError(f"今日头条账号不存在: {account_id}")
    validated = _validate_job_payload(
        content_type=content_type,
        publish_action=publish_action,
        title=title,
        content=content,
        content_format=content_format,
        topics=topics,
        images=images,
        cover_mode=cover_mode,
        cover_paths=cover_paths,
        save_as_local_draft=save_as_local_draft,
    )
    sched_iso = parse_scheduled_iso(scheduled_at)
    status = "draft" if save_as_local_draft else "queued"
    stage = (
        "已暂存为本地草稿"
        if save_as_local_draft
        else (f"定时发布排队中（{sched_iso}）" if sched_iso else "排队等待发布")
    )
    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO toutiao_publish_jobs (
                batch_id, account_id, content_type, publish_action,
                title, content, content_format,
                topics_json, images_json, cover_mode, cover_paths_json,
                original, exclusive, allow_comment, extra_options_json,
                scheduled_at, status, submitted, stage, result_url, error, debug_snapshot,
                created_at, started_at, finished_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, '', '', '', ?, '', '', ?)
            """,
            (
                str(batch_id or ""),
                int(account_id),
                validated["content_type"],
                validated["publish_action"],
                validated["title"],
                validated["content"],
                validated["content_format"],
                json.dumps(validated["topics"], ensure_ascii=False),
                json.dumps(validated["images"], ensure_ascii=False),
                validated["cover_mode"],
                json.dumps(validated["cover_paths"], ensure_ascii=False),
                1 if original else 0,
                1 if exclusive else 0,
                1 if allow_comment else 0,
                json.dumps(extra_options or {}, ensure_ascii=False),
                sched_iso,
                status,
                stage,
                now,
                now,
            ),
        )
        job_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (job_id,)).fetchone()
        res = _row_to_job(row)
        assert res is not None
        return res


def create_batch_jobs(
    account_ids: list[int],
    *,
    stagger_minutes: int = 0,
    scheduled_at: str | None = None,
    **job_kwargs: Any,
) -> tuple[str, list[dict[str, Any]]]:
    clean_ids = list(dict.fromkeys(int(a) for a in account_ids if int(a) > 0))
    if not clean_ids:
        raise ValueError("请至少选择 1 个今日头条账号")
    batch_id = f"ttb_{uuid.uuid4().hex[:12]}"
    base_dt: datetime | None = None
    if scheduled_at:
        iso = parse_scheduled_iso(scheduled_at)
        base_dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    elif stagger_minutes > 0:
        base_dt = utc_now()
    step = max(0, int(stagger_minutes or 0))
    created: list[dict[str, Any]] = []
    for idx, acc_id in enumerate(clean_ids):
        item_sched = ""
        if base_dt is not None:
            dt = base_dt + timedelta(minutes=idx * step)
            item_sched = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        job = create_job(
            acc_id,
            batch_id=batch_id,
            scheduled_at=item_sched or None,
            **job_kwargs,
        )
        created.append(job)
    return batch_id, created


def list_jobs(
    *,
    account_id: int | None = None,
    content_type: str = "",
    status: str = "",
    batch_id: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if account_id is not None:
        clauses.append("account_id = ?")
        params.append(int(account_id))
    if content_type:
        ct = content_type.strip().lower()
        if ct not in VALID_CONTENT_TYPES:
            raise ValueError(f"无效的 content_type: {content_type}")
        clauses.append("content_type = ?")
        params.append(ct)
    if status:
        st = status.strip().lower()
        if st not in VALID_JOB_STATUSES:
            raise ValueError(f"无效的 status: {status}")
        clauses.append("status = ?")
        params.append(st)
    if batch_id:
        clauses.append("batch_id = ?")
        params.append(batch_id.strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM toutiao_publish_jobs {where} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        return [_row_to_job(r) for r in rows if r is not None]  # type: ignore[misc]


def get_job(job_id: int) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(row)


def update_job_fields(job_id: int, **fields: Any) -> dict[str, Any] | None:
    """编辑草稿/排队/失败任务的内容参数（运行中不可编辑）。"""
    job = get_job(job_id)
    if job is None:
        return None
    if job["status"] == "running":
        raise ValueError("任务正在执行中，无法编辑")
    next_account_id = int(fields["account_id"]) if fields.get("account_id") is not None else int(job["account_id"])
    if get_account(next_account_id) is None:
        raise ValueError(f"今日头条账号不存在: {next_account_id}")

    keep_draft = fields.get("save_as_local_draft")
    target_is_draft = bool(keep_draft) if keep_draft is not None else (job["status"] == "draft")

    validated = _validate_job_payload(
        content_type=fields["content_type"] if fields.get("content_type") is not None else job["content_type"],
        publish_action=fields["publish_action"] if fields.get("publish_action") is not None else job["publish_action"],
        title=fields["title"] if fields.get("title") is not None else job["title"],
        content=fields["content"] if fields.get("content") is not None else job["content"],
        content_format=fields["content_format"] if fields.get("content_format") is not None else job["content_format"],
        topics=fields["topics"] if fields.get("topics") is not None else job["topics"],
        images=fields["images"] if fields.get("images") is not None else job["images"],
        cover_mode=fields["cover_mode"] if fields.get("cover_mode") is not None else job["cover_mode"],
        cover_paths=fields["cover_paths"] if fields.get("cover_paths") is not None else job["cover_paths"],
        save_as_local_draft=target_is_draft,
    )
    sched_iso = (
        parse_scheduled_iso(fields["scheduled_at"])
        if "scheduled_at" in fields and fields["scheduled_at"] is not None
        else str(job.get("scheduled_at") or "")
    )
    next_status = "draft" if target_is_draft else ("queued" if job["status"] in ("draft", "failed", "canceled") else job["status"])
    next_stage = (
        "本地草稿已更新"
        if next_status == "draft"
        else (f"定时发布排队中（{sched_iso}）" if sched_iso else "排队等待发布")
    )
    now = utc_now_iso()
    with _connect() as conn:
        conn.execute(
            """
            UPDATE toutiao_publish_jobs
            SET account_id = ?, content_type = ?, publish_action = ?,
                title = ?, content = ?, content_format = ?,
                topics_json = ?, images_json = ?, cover_mode = ?, cover_paths_json = ?,
                original = ?, exclusive = ?, allow_comment = ?, extra_options_json = ?,
                scheduled_at = ?, status = ?, stage = ?, error = '', updated_at = ?
            WHERE id = ?
            """,
            (
                next_account_id,
                validated["content_type"],
                validated["publish_action"],
                validated["title"],
                validated["content"],
                validated["content_format"],
                json.dumps(validated["topics"], ensure_ascii=False),
                json.dumps(validated["images"], ensure_ascii=False),
                validated["cover_mode"],
                json.dumps(validated["cover_paths"], ensure_ascii=False),
                1 if (fields["original"] if fields.get("original") is not None else job["original"]) else 0,
                1 if (fields["exclusive"] if fields.get("exclusive") is not None else job["exclusive"]) else 0,
                1 if (fields["allow_comment"] if fields.get("allow_comment") is not None else job["allow_comment"]) else 0,
                json.dumps(
                    fields["extra_options"] if fields.get("extra_options") is not None else job["extra_options"],
                    ensure_ascii=False,
                ),
                sched_iso,
                next_status,
                next_stage,
                now,
                int(job_id),
            ),
        )
        row = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(row)


def update_job_runtime(job_id: int, **fields: Any) -> dict[str, Any] | None:
    """更新任务运行态字段（status/stage/submitted/result_url/error/debug_snapshot/timestamps）。"""
    allowed = {
        "status", "stage", "submitted", "result_url", "error",
        "debug_snapshot", "started_at", "finished_at",
    }
    updates: dict[str, Any] = {}
    for k, v in fields.items():
        if k not in allowed or v is None:
            continue
        if k == "submitted":
            updates[k] = 1 if v else 0
        else:
            updates[k] = v
    if not updates:
        return get_job(job_id)
    updates["updated_at"] = utc_now_iso()
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = [*updates.values(), int(job_id)]
    with _connect() as conn:
        conn.execute(f"UPDATE toutiao_publish_jobs SET {cols} WHERE id = ?", vals)
        row = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(row)


def claim_next_due_job(exclude_account_ids: set[int] | None = None) -> dict[str, Any] | None:
    """原子领取下一条已到执行时间的 queued 任务（同账号串行）。"""
    excluded = sorted(int(a) for a in (exclude_account_ids or set()))
    now = utc_now_iso()
    with _connect() as conn:
        if excluded:
            ph = ", ".join("?" for _ in excluded)
            row = conn.execute(
                f"""
                SELECT * FROM toutiao_publish_jobs
                WHERE status = 'queued'
                  AND (scheduled_at = '' OR scheduled_at <= ?)
                  AND account_id NOT IN ({ph})
                ORDER BY id ASC LIMIT 1
                """,
                [now, *excluded],
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM toutiao_publish_jobs
                WHERE status = 'queued'
                  AND (scheduled_at = '' OR scheduled_at <= ?)
                ORDER BY id ASC LIMIT 1
                """,
                (now,),
            ).fetchone()
        if row is None:
            return None
        job_id = int(row["id"])
        cur = conn.execute(
            """
            UPDATE toutiao_publish_jobs
            SET status = 'running', submitted = 0, stage = '正在启动头条浏览器环境…',
                error = '', started_at = ?, finished_at = '', updated_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (now, now, job_id),
        )
        if not cur.rowcount:
            return None
        updated = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(updated)


def claim_specific_job(job_id: int) -> dict[str, Any] | None:
    """立即强制领取指定任务（支持 draft / queued / failed 立即发布）。"""
    now = utc_now_iso()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        if row is None:
            return None
        if row["status"] == "running":
            raise ValueError("任务正在发布中")
        if row["status"] == "uncertain":
            raise ValueError("任务已跨过提交边界，请先到头条号后台核对是否已发布，避免重复发文")
        # 立即执行草稿前校验必要字段
        job_dict = _row_to_job(row)
        assert job_dict is not None
        _validate_job_payload(
            content_type=job_dict["content_type"],
            publish_action=job_dict["publish_action"],
            title=job_dict["title"],
            content=job_dict["content"],
            content_format=job_dict["content_format"],
            topics=job_dict["topics"],
            images=job_dict["images"],
            cover_mode=job_dict["cover_mode"],
            cover_paths=job_dict["cover_paths"],
            save_as_local_draft=False,
        )
        conn.execute(
            """
            UPDATE toutiao_publish_jobs
            SET status = 'running', submitted = 0, scheduled_at = '',
                stage = '正在启动头条浏览器环境…', error = '',
                started_at = ?, finished_at = '', updated_at = ?
            WHERE id = ?
            """,
            (now, now, int(job_id)),
        )
        updated = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(updated)


def promote_draft_job(job_id: int, *, scheduled_at: str | None = None) -> dict[str, Any] | None:
    """将本地草稿转为排队任务。"""
    job = get_job(job_id)
    if job is None:
        return None
    if job["status"] != "draft":
        raise ValueError(f"当前状态为 {job['status']}，仅本地草稿可执行入队")
    _validate_job_payload(
        content_type=job["content_type"],
        publish_action=job["publish_action"],
        title=job["title"],
        content=job["content"],
        content_format=job["content_format"],
        topics=job["topics"],
        images=job["images"],
        cover_mode=job["cover_mode"],
        cover_paths=job["cover_paths"],
        save_as_local_draft=False,
    )
    sched_iso = parse_scheduled_iso(scheduled_at) if scheduled_at is not None else str(job.get("scheduled_at") or "")
    now = utc_now_iso()
    stage = f"定时发布排队中（{sched_iso}）" if sched_iso else "排队等待发布"
    with _connect() as conn:
        conn.execute(
            """
            UPDATE toutiao_publish_jobs
            SET status = 'queued', scheduled_at = ?, stage = ?, error = '', updated_at = ?
            WHERE id = ?
            """,
            (sched_iso, stage, now, int(job_id)),
        )
        row = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(row)


def cancel_job(job_id: int) -> dict[str, Any] | None:
    now = utc_now_iso()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        if row is None:
            return None
        if row["status"] in ("queued", "running"):
            conn.execute(
                """
                UPDATE toutiao_publish_jobs
                SET status = 'canceled', stage = '已取消', error = '用户手动取消',
                    finished_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, int(job_id)),
            )
        updated = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(updated)


def retry_job(job_id: int) -> dict[str, Any] | None:
    now = utc_now_iso()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        if row is None:
            return None
        if row["status"] == "running":
            raise ValueError("任务正在执行中，无法重试")
        if row["status"] == "uncertain":
            raise ValueError("任务已提交过发布按钮（待核对），请先确认头条后台是否已发布；如需重发请新建或编辑")
        conn.execute(
            """
            UPDATE toutiao_publish_jobs
            SET status = 'queued', submitted = 0, scheduled_at = '',
                stage = '已重新排队', error = '', started_at = '', finished_at = '', updated_at = ?
            WHERE id = ?
            """,
            (now, int(job_id)),
        )
        updated = conn.execute("SELECT * FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(updated)


def delete_job(job_id: int) -> bool:
    job = get_job(job_id)
    if job is None:
        return False
    if job["status"] == "running":
        raise ValueError("任务正在执行中，请先取消后再删除")
    with _connect() as conn:
        conn.execute("DELETE FROM toutiao_publish_jobs WHERE id = ?", (int(job_id),))
    return True


def recover_interrupted_jobs() -> int:
    """服务重启时恢复中断的 running 任务：已跨提交边界标为 uncertain，其余标为 failed。"""
    now = utc_now_iso()
    with _connect() as conn:
        c1 = conn.execute(
            """
            UPDATE toutiao_publish_jobs
            SET status = 'uncertain', stage = '服务重启中断（已提交待核对）',
                error = '任务在点击发布后因服务重启中断，请前往头条号后台核对是否已发布',
                finished_at = ?, updated_at = ?
            WHERE status = 'running' AND submitted = 1
            """,
            (now, now),
        )
        c2 = conn.execute(
            """
            UPDATE toutiao_publish_jobs
            SET status = 'failed', stage = '服务重启中断',
                error = '服务重启导致发布任务中断，可点击重试继续执行',
                finished_at = ?, updated_at = ?
            WHERE status = 'running' AND submitted = 0
            """,
            (now, now),
        )
        return int((c1.rowcount or 0) + (c2.rowcount or 0))
