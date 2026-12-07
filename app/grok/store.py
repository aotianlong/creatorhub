"""Grok 视频生成独立 SQLite 存储层（data/grok/grok.db）。

独立于上游 creatorhub.db，避免修改 app/models.py 或触发上游数据库迁移冲突。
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.browser.identity import UA_POOL, VIEWPORTS, Identity

_STORE_LOCK = threading.RLock()
_INITIALIZED_PATHS: set[str] = set()

VALID_PROVIDERS = frozenset({"grok", "muse", "gemini"})
VALID_MODES = frozenset({"text_to_video", "image_to_video", "text_to_image", "image_to_image"})
IMAGE_MODES = frozenset({"text_to_image", "image_to_image"})
VALID_ASPECT_RATIOS = frozenset({"", "16:9", "9:16", "1:1", "3:2", "2:3"})


def is_image_mode(mode: str | None) -> bool:
    return str(mode or "").strip().lower() in IMAGE_MODES
VALID_RESOLUTIONS = frozenset({"", "480p", "720p", "1080p"})
VALID_PRESETS = frozenset({"", "normal", "fun", "custom", "spicy", "cinematic"})
VALID_JOB_STATUSES = frozenset({"queued", "running", "done", "failed", "canceled"})

PROVIDER_META: dict[str, dict[str, str]] = {
    "grok": {
        "label": "Grok Imagine",
        "site": "grok.com/imagine",
        "default_url": "https://grok.com/imagine",
    },
    "muse": {
        "label": "Muse (muse.ai)",
        "site": "muse.ai",
        "default_url": "https://muse.ai/",
    },
    "gemini": {
        "label": "Gemini (gemini.google.com)",
        "site": "gemini.google.com",
        "default_url": "https://gemini.google.com/app",
    },
}


def normalize_provider(value: str | None, *, default: str = "grok") -> str:
    p = str(value or default).strip().lower()
    if p not in VALID_PROVIDERS:
        raise ValueError(f"不支持的视频生成引擎: {value}（仅支持 {', '.join(sorted(VALID_PROVIDERS))}）")
    return p


_ASPECT_RATIO_ALIASES: dict[str, str] = {
    "": "",
    "auto": "",
    "default": "",
    "16:9": "16:9",
    "16x9": "16:9",
    "横屏": "16:9",
    "宽屏": "16:9",
    "landscape": "16:9",
    "wide": "16:9",
    "widescreen": "16:9",
    "horizontal": "16:9",
    "9:16": "9:16",
    "9x16": "9:16",
    "竖屏": "9:16",
    "portrait": "9:16",
    "vertical": "9:16",
    "shorts": "9:16",
    "1:1": "1:1",
    "1x1": "1:1",
    "方屏": "1:1",
    "方形": "1:1",
    "square": "1:1",
    "3:2": "3:2",
    "3x2": "3:2",
    "2:3": "2:3",
    "2x3": "2:3",
}


def normalize_aspect_ratio(value: str | None) -> str:
    raw = str(value or "").strip()
    key = raw.lower().replace("：", ":").replace(" ", "")
    if key in _ASPECT_RATIO_ALIASES:
        return _ASPECT_RATIO_ALIASES[key]
    if raw in VALID_ASPECT_RATIOS:
        return raw
    raise ValueError(f"不支持的画幅比例: {value}（支持 16:9/横屏、9:16/竖屏、1:1/方形、3:2、2:3）")


def grok_data_dir() -> Path:
    raw = os.environ.get("CREATORHUB_GROK_DATA_DIR", "").strip()
    base = Path(raw) if raw else Path("./data/grok")
    base.mkdir(parents=True, exist_ok=True)
    return base


def grok_media_dir() -> Path:
    raw = os.environ.get("CREATORHUB_GROK_MEDIA_DIR", "").strip()
    base = Path(raw) if raw else Path("./media/grok")
    base.mkdir(parents=True, exist_ok=True)
    return base


def grok_uploads_dir() -> Path:
    path = grok_data_dir() / "uploads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def grok_profiles_dir() -> Path:
    path = grok_data_dir() / "profiles"
    path.mkdir(parents=True, exist_ok=True)
    return path


def grok_db_path() -> Path:
    raw = os.environ.get("CREATORHUB_GROK_DB", "").strip()
    if raw:
        path = Path(raw)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path
    return grok_data_dir() / "grok.db"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _connect():
    path = grok_db_path()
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
            CREATE TABLE IF NOT EXISTS grok_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL DEFAULT 'grok',
                name TEXT NOT NULL,
                proxy TEXT NOT NULL DEFAULT '',
                entry_url TEXT NOT NULL DEFAULT '',
                profile_dir TEXT NOT NULL DEFAULT '',
                ua TEXT NOT NULL DEFAULT '',
                viewport_w INTEGER NOT NULL DEFAULT 1366,
                viewport_h INTEGER NOT NULL DEFAULT 860,
                timezone_id TEXT NOT NULL DEFAULT 'America/Los_Angeles',
                locale TEXT NOT NULL DEFAULT 'en-US',
                fp_seed TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT NOT NULL DEFAULT '',
                last_login_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS grok_video_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL DEFAULT 'grok',
                batch_id TEXT NOT NULL DEFAULT '',
                account_id INTEGER NOT NULL,
                mode TEXT NOT NULL DEFAULT 'text_to_video',
                prompt TEXT NOT NULL DEFAULT '',
                image_path TEXT NOT NULL DEFAULT '',
                aspect_ratio TEXT NOT NULL DEFAULT '',
                duration_seconds INTEGER NOT NULL DEFAULT 0,
                resolution TEXT NOT NULL DEFAULT '',
                video_preset TEXT NOT NULL DEFAULT '',
                timeout_seconds INTEGER NOT NULL DEFAULT 300,
                status TEXT NOT NULL DEFAULT 'queued',
                stage TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                output_path TEXT NOT NULL DEFAULT '',
                thumb_path TEXT NOT NULL DEFAULT '',
                source_video_url TEXT NOT NULL DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                video_duration REAL NOT NULL DEFAULT 0.0,
                video_width INTEGER NOT NULL DEFAULT 0,
                video_height INTEGER NOT NULL DEFAULT 0,
                debug_snapshot TEXT NOT NULL DEFAULT '',
                publish_task_ids TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_grok_jobs_status
                ON grok_video_jobs(status, id);
            CREATE INDEX IF NOT EXISTS idx_grok_jobs_account
                ON grok_video_jobs(account_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_grok_jobs_batch
                ON grok_video_jobs(batch_id);
            """
        )
        # 兼容既有仅含 Grok 列的旧库，自动无损补齐 provider、entry_url 与 linked_account_id 列
        _ensure_column(conn, "grok_accounts", "provider", "TEXT NOT NULL DEFAULT 'grok'")
        _ensure_column(conn, "grok_accounts", "entry_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "grok_accounts", "linked_account_id", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "grok_video_jobs", "provider", "TEXT NOT NULL DEFAULT 'grok'")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_grok_jobs_provider ON grok_video_jobs(provider, id DESC)"
        )
        conn.commit()
    finally:
        conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_store() -> Path:
    path = grok_db_path()
    resolved = str(path.resolve())
    with _STORE_LOCK:
        _init_schema(path)
        _INITIALIZED_PATHS.add(resolved)
    return path


def _lookup_linked_creatorhub_account(linked_account_id: int):
    if not linked_account_id or int(linked_account_id) <= 0:
        return None
    try:
        from app.db import get_session
        from app.models import DouyinAccount
        with get_session() as s:
            acc = s.get(DouyinAccount, int(linked_account_id))
            if acc is None:
                return None
            # 脱离 session 返回轻量快照，避免 DetachedInstanceError
            return {
                "id": acc.id,
                "platform": acc.platform,
                "nickname": acc.nickname,
                "profile_dir": acc.profile_dir,
                "proxy": acc.proxy,
                "ua": acc.ua,
                "viewport_w": acc.viewport_w,
                "viewport_h": acc.viewport_h,
                "timezone_id": acc.timezone_id,
                "locale": acc.locale,
                "fp_seed": acc.fp_seed,
                "identity_mode": acc.identity_mode,
                "browser_backend": acc.browser_backend,
                "browser_runtime_id": getattr(acc, "browser_runtime_id", ""),
                "fp_platform": getattr(acc, "fp_platform", ""),
                "fp_platform_version": getattr(acc, "fp_platform_version", ""),
                "fp_brand": getattr(acc, "fp_brand", ""),
                "fp_brand_version": getattr(acc, "fp_brand_version", ""),
                "fp_hardware_concurrency": getattr(acc, "fp_hardware_concurrency", 0),
                "fp_gpu_vendor": getattr(acc, "fp_gpu_vendor", ""),
                "fp_gpu_renderer": getattr(acc, "fp_gpu_renderer", ""),
                "fp_accept_languages": getattr(acc, "fp_accept_languages", ""),
                "fp_disable_spoofing": getattr(acc, "fp_disable_spoofing", ""),
                "fp_language_mode": getattr(acc, "fp_language_mode", "auto"),
                "fp_timezone_mode": getattr(acc, "fp_timezone_mode", "auto"),
                "fp_viewport_mode": getattr(acc, "fp_viewport_mode", "auto"),
                "fp_location_mode": getattr(acc, "fp_location_mode", "auto"),
                "fp_geolocation_permission": getattr(acc, "fp_geolocation_permission", "allow"),
                "fp_webrtc_mode": getattr(acc, "fp_webrtc_mode", "conceal"),
                "fp_extra_args": getattr(acc, "fp_extra_args", ""),
                "geo_lat": getattr(acc, "geo_lat", 0.0),
                "geo_lon": getattr(acc, "geo_lon", 0.0),
                "account_role": getattr(acc, "account_role", "hybrid"),
            }
    except Exception:
        return None


def _row_to_account(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    prov = str(d.get("provider") or "grok").strip().lower()
    if prov not in VALID_PROVIDERS:
        prov = "grok"
    d["provider"] = prov
    meta = PROVIDER_META[prov]
    d["provider_label"] = meta["label"]
    d["provider_site"] = meta["site"]
    d["effective_entry_url"] = str(d.get("entry_url") or "").strip() or meta["default_url"]
    linked_id = int(d.get("linked_account_id") or 0)
    d["linked_account_id"] = linked_id
    linked_info = _lookup_linked_creatorhub_account(linked_id) if linked_id > 0 else None
    if linked_info:
        d["linked_account_label"] = f"[{linked_info['platform']}] {linked_info['nickname'] or linked_id}"
        if linked_info.get("profile_dir"):
            d["profile_dir"] = str(Path(linked_info["profile_dir"]).resolve())
    else:
        d["linked_account_label"] = ""
    d["profile_exists"] = bool(d.get("profile_dir") and Path(d["profile_dir"]).exists())
    return d


def _row_to_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    prov = str(d.get("provider") or "grok").strip().lower()
    if prov not in VALID_PROVIDERS:
        prov = "grok"
    d["provider"] = prov
    d["provider_label"] = PROVIDER_META[prov]["label"]
    try:
        parsed_ids = json.loads(d.get("publish_task_ids") or "[]")
        d["publish_task_ids"] = parsed_ids if isinstance(parsed_ids, list) else []
    except Exception:
        d["publish_task_ids"] = []
    d["output_exists"] = bool(d.get("output_path") and Path(d["output_path"]).is_file())
    d["image_exists"] = bool(d.get("image_path") and Path(d["image_path"]).is_file())
    d["thumb_exists"] = bool(d.get("thumb_path") and Path(d["thumb_path"]).is_file())
    d["media_type"] = "image" if is_image_mode(d.get("mode")) else "video"
    d["media_url"] = f"/api/grok/jobs/{d['id']}/media" if d["output_exists"] else ""
    d["video_url"] = f"/api/grok/jobs/{d['id']}/video" if d["output_exists"] else ""
    d["image_url"] = f"/api/grok/jobs/{d['id']}/image" if d["image_exists"] else ""
    d["thumb_url"] = f"/api/grok/jobs/{d['id']}/thumb" if d["thumb_exists"] else ""
    return d


# ─────────────────────────── Accounts CRUD ───────────────────────────

def create_account(
    name: str,
    *,
    provider: str = "grok",
    proxy: str = "",
    entry_url: str = "",
    linked_account_id: int = 0,
    timezone_id: str = "America/Los_Angeles",
    locale: str = "en-US",
    note: str = "",
) -> dict[str, Any]:
    prov = normalize_provider(provider)
    prefix = {"muse": "Muse", "gemini": "Gemini"}.get(prov, "Grok")
    clean_name = str(name or "").strip() or f"{prefix}-{uuid.uuid4().hex[:6]}"
    linked_id = max(0, int(linked_account_id or 0))
    linked_info = _lookup_linked_creatorhub_account(linked_id) if linked_id > 0 else None
    if linked_id > 0 and linked_info is None:
        raise ValueError(f"关联的 CreatorHub 账号不存在: {linked_id}")
    fp_seed = uuid.uuid4().hex
    rnd = random.Random(f"ai-video-identity|{prov}|{fp_seed}")
    ua = rnd.choice(UA_POOL)
    vw, vh = rnd.choice(VIEWPORTS)
    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO grok_accounts (
                provider, name, proxy, entry_url, linked_account_id, profile_dir, ua, viewport_w, viewport_h,
                timezone_id, locale, fp_seed, status, note, last_login_at,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, 'pending', ?, '', ?, ?)
            """,
            (
                prov,
                clean_name,
                str(proxy or "").strip(),
                str(entry_url or "").strip(),
                linked_id,
                ua,
                int(vw),
                int(vh),
                str(timezone_id or "America/Los_Angeles").strip() or "America/Los_Angeles",
                str(locale or "en-US").strip() or "en-US",
                fp_seed,
                str(note or "").strip(),
                now,
                now,
            ),
        )
        acc_id = int(cur.lastrowid)
        if linked_info and linked_info.get("profile_dir"):
            pdir = str(Path(linked_info["profile_dir"]).resolve())
        else:
            pdir = str((grok_profiles_dir() / f"{prov}_acc_{acc_id}").resolve())
            Path(pdir).mkdir(parents=True, exist_ok=True)
        conn.execute(
            "UPDATE grok_accounts SET profile_dir = ?, updated_at = ? WHERE id = ?",
            (pdir, now, acc_id),
        )
        row = conn.execute("SELECT * FROM grok_accounts WHERE id = ?", (acc_id,)).fetchone()
        return _row_to_account(row)  # type: ignore[return-value]


def list_accounts(*, provider: str = "") -> list[dict[str, Any]]:
    with _connect() as conn:
        if provider:
            prov = normalize_provider(provider)
            rows = conn.execute(
                "SELECT * FROM grok_accounts WHERE provider = ? ORDER BY id ASC",
                (prov,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM grok_accounts ORDER BY id ASC").fetchall()
        return [_row_to_account(r) for r in rows if r is not None]  # type: ignore[misc]


def get_account(account_id: int) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM grok_accounts WHERE id = ?", (int(account_id),)).fetchone()
        return _row_to_account(row)


def update_account(account_id: int, **fields: Any) -> dict[str, Any] | None:
    allowed = {"name", "proxy", "entry_url", "linked_account_id", "profile_dir", "timezone_id", "locale", "status", "note", "last_login_at"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "linked_account_id" in updates:
        lid = max(0, int(updates["linked_account_id"] or 0))
        updates["linked_account_id"] = lid
        if lid > 0:
            linked_info = _lookup_linked_creatorhub_account(lid)
            if linked_info is None:
                raise ValueError(f"关联的 CreatorHub 账号不存在: {lid}")
            if linked_info.get("profile_dir"):
                updates["profile_dir"] = str(Path(linked_info["profile_dir"]).resolve())
    if not updates:
        return get_account(account_id)
    updates["updated_at"] = utc_now_iso()
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = [*updates.values(), int(account_id)]
    with _connect() as conn:
        conn.execute(f"UPDATE grok_accounts SET {cols} WHERE id = ?", vals)
        row = conn.execute("SELECT * FROM grok_accounts WHERE id = ?", (int(account_id),)).fetchone()
        return _row_to_account(row)


def delete_account(account_id: int, *, remove_profile: bool = False) -> bool:
    acc = get_account(account_id)
    if acc is None:
        return False
    with _connect() as conn:
        conn.execute("DELETE FROM grok_accounts WHERE id = ?", (int(account_id),))
    # 关联复用 CreatorHub 主账号 Profile 时，绝不删除主账号的浏览器目录
    if remove_profile and not int(acc.get("linked_account_id") or 0) and acc.get("profile_dir"):
        shutil.rmtree(acc["profile_dir"], ignore_errors=True)
    return True


def build_grok_identity(account: dict[str, Any]) -> Identity:
    """将 AI 视频账号（Grok / Muse）转为 CreatorHub BrowserManager 使用的 Identity。

    - 若设置了 linked_account_id，则直接复用对应 CreatorHub 账号的真实 Profile、
      Identity Key、原生指纹与代理配置（与主账号 100% 同环境且共享锁机制）；
    - 否则使用独立 Profile（account_id=None，key 派生自 profile_dir 哈希）。
    """
    linked_id = int(account.get("linked_account_id") or 0)
    if linked_id > 0:
        linked = _lookup_linked_creatorhub_account(linked_id)
        if linked is not None:
            pdir = str(Path(linked["profile_dir"]).resolve()) if linked.get("profile_dir") else str(account.get("profile_dir") or "")
            Path(pdir).mkdir(parents=True, exist_ok=True)
            eff_proxy = str(account.get("proxy") or "").strip() or str(linked.get("proxy") or "").strip()
            return Identity(
                account_id=int(linked["id"]),
                profile_dir=pdir,
                identity_mode=str(linked.get("identity_mode") or "native"),
                browser_backend=str(linked.get("browser_backend") or "default"),
                browser_runtime_id=str(linked.get("browser_runtime_id") or ""),
                proxy=eff_proxy,
                ua=str(linked.get("ua") or ""),
                viewport_w=int(linked.get("viewport_w") or 1366),
                viewport_h=int(linked.get("viewport_h") or 860),
                timezone_id=str(linked.get("timezone_id") or account.get("timezone_id") or "America/Los_Angeles"),
                locale=str(linked.get("locale") or account.get("locale") or "en-US"),
                fp_seed=str(linked.get("fp_seed") or ""),
                fp_platform=str(linked.get("fp_platform") or ""),
                fp_platform_version=str(linked.get("fp_platform_version") or ""),
                fp_brand=str(linked.get("fp_brand") or ""),
                fp_brand_version=str(linked.get("fp_brand_version") or ""),
                fp_hardware_concurrency=int(linked.get("fp_hardware_concurrency") or 0),
                fp_gpu_vendor=str(linked.get("fp_gpu_vendor") or ""),
                fp_gpu_renderer=str(linked.get("fp_gpu_renderer") or ""),
                fp_accept_languages=str(linked.get("fp_accept_languages") or ""),
                fp_disable_spoofing=str(linked.get("fp_disable_spoofing") or ""),
                fp_language_mode=str(linked.get("fp_language_mode") or "auto"),
                fp_timezone_mode=str(linked.get("fp_timezone_mode") or "auto"),
                fp_viewport_mode=str(linked.get("fp_viewport_mode") or "auto"),
                fp_location_mode=str(linked.get("fp_location_mode") or "auto"),
                fp_geolocation_permission=str(linked.get("fp_geolocation_permission") or "allow"),
                fp_webrtc_mode=str(linked.get("fp_webrtc_mode") or "conceal"),
                fp_extra_args=str(linked.get("fp_extra_args") or ""),
                geo_lat=float(linked.get("geo_lat") or 0.0),
                geo_lon=float(linked.get("geo_lon") or 0.0),
                platform=str(linked.get("platform") or ""),
                account_role=str(linked.get("account_role") or "hybrid"),
            )

    prov = str(account.get("provider") or "grok").strip().lower()
    if prov not in VALID_PROVIDERS:
        prov = "grok"
    pdir = str(account.get("profile_dir") or (grok_profiles_dir() / f"{prov}_acc_{account['id']}").resolve())
    Path(pdir).mkdir(parents=True, exist_ok=True)
    return Identity(
        account_id=None,
        profile_dir=pdir,
        identity_mode="native",
        browser_backend="default",
        proxy=str(account.get("proxy") or "").strip(),
        ua="",
        viewport_w=int(account.get("viewport_w") or 1366),
        viewport_h=int(account.get("viewport_h") or 860),
        timezone_id=str(account.get("timezone_id") or "America/Los_Angeles"),
        locale=str(account.get("locale") or "en-US"),
        fp_seed=str(account.get("fp_seed") or f"{prov}-{account['id']}"),
        platform=prov,
    )


# ─────────────────────────── Video Jobs CRUD ───────────────────────────

def create_job(
    account_id: int,
    *,
    provider: str = "",
    mode: str = "text_to_video",
    prompt: str = "",
    image_path: str = "",
    aspect_ratio: str = "",
    duration_seconds: int = 0,
    resolution: str = "",
    video_preset: str = "",
    timeout_seconds: int = 300,
    batch_id: str = "",
) -> dict[str, Any]:
    norm_mode = str(mode or "text_to_video").strip().lower()
    if norm_mode not in VALID_MODES:
        raise ValueError(
            f"不支持的生成模式: {mode}（仅支持 text_to_video / image_to_video / text_to_image / image_to_image）"
        )
    clean_prompt = str(prompt or "").strip()
    clean_image = str(image_path or "").strip()
    if norm_mode in ("text_to_video", "text_to_image") and not clean_prompt:
        raise ValueError("文生视频/文生图片模式必须填写提示词 (prompt)")
    if norm_mode in ("image_to_video", "image_to_image"):
        if not clean_image or not Path(clean_image).is_file():
            raise ValueError("图生视频/图生图片模式必须提供有效的本地参考图 (image_path)")
        clean_image = str(Path(clean_image).resolve())
    elif clean_image:
        if not Path(clean_image).is_file():
            raise ValueError(f"参考图不存在: {clean_image}")
        clean_image = str(Path(clean_image).resolve())

    norm_ratio = normalize_aspect_ratio(aspect_ratio)
    norm_res = str(resolution or "").strip().lower()
    if norm_res not in VALID_RESOLUTIONS:
        raise ValueError(f"不支持的分辨率: {resolution}")
    norm_preset = str(video_preset or "").strip().lower()
    if norm_preset not in VALID_PRESETS:
        raise ValueError(f"不支持的风格模式: {video_preset}")
    dur = max(0, min(30, int(duration_seconds or 0)))
    timeout = max(60, min(1800, int(timeout_seconds or 300)))

    acc = get_account(account_id)
    if acc is None:
        raise ValueError(f"账号不存在: {account_id}")
    acc_provider = normalize_provider(acc.get("provider"))
    if provider:
        req_provider = normalize_provider(provider)
        if req_provider != acc_provider:
            raise ValueError(f"账号 #{account_id} 属于 {acc_provider}，不能提交 {req_provider} 任务")
    if norm_mode in IMAGE_MODES and acc_provider != "gemini":
        raise ValueError("图片生成（文生图/图生图）目前仅支持 Gemini 账号")

    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO grok_video_jobs (
                provider, batch_id, account_id, mode, prompt, image_path,
                aspect_ratio, duration_seconds, resolution, video_preset,
                timeout_seconds, status, stage, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', '排队等待执行', ?, ?)
            """,
            (
                acc_provider,
                str(batch_id or "").strip(),
                int(account_id),
                norm_mode,
                clean_prompt,
                clean_image,
                norm_ratio,
                dur,
                norm_res,
                norm_preset,
                timeout,
                now,
                now,
            ),
        )
        job_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM grok_video_jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(row)  # type: ignore[return-value]


def create_batch_jobs(
    account_id: int,
    items: list[dict[str, Any]],
    *,
    defaults: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    if not items:
        raise ValueError("批量任务列表不能为空")
    if len(items) > 100:
        raise ValueError("单次批量提交最多 100 条任务")
    if get_account(account_id) is None:
        raise ValueError(f"账号不存在: {account_id}")
    d = defaults or {}
    batch_id = f"avb_{uuid.uuid4().hex[:10]}"
    created: list[dict[str, Any]] = []
    for item in items:
        job = create_job(
            int(item.get("account_id") or account_id),
            provider=str(item.get("provider") or d.get("provider") or ""),
            mode=str(item.get("mode") or d.get("mode") or ("image_to_video" if item.get("image_path") else "text_to_video")),
            prompt=str(item.get("prompt") if item.get("prompt") is not None else d.get("prompt") or ""),
            image_path=str(item.get("image_path") if item.get("image_path") is not None else d.get("image_path") or ""),
            aspect_ratio=str(item.get("aspect_ratio") if item.get("aspect_ratio") is not None else d.get("aspect_ratio") or ""),
            duration_seconds=int(item.get("duration_seconds") if item.get("duration_seconds") is not None else d.get("duration_seconds") or 0),
            resolution=str(item.get("resolution") if item.get("resolution") is not None else d.get("resolution") or ""),
            video_preset=str(item.get("video_preset") if item.get("video_preset") is not None else d.get("video_preset") or ""),
            timeout_seconds=int(item.get("timeout_seconds") if item.get("timeout_seconds") is not None else d.get("timeout_seconds") or 300),
            batch_id=batch_id,
        )
        created.append(job)
    return batch_id, created


def list_jobs(
    *,
    provider: str = "",
    account_id: int | None = None,
    status: str = "",
    batch_id: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if provider:
        clauses.append("provider = ?")
        params.append(normalize_provider(provider))
    if account_id is not None:
        clauses.append("account_id = ?")
        params.append(int(account_id))
    if status and status in VALID_JOB_STATUSES:
        clauses.append("status = ?")
        params.append(status)
    if batch_id:
        clauses.append("batch_id = ?")
        params.append(batch_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    lim = max(1, min(500, int(limit or 100)))
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM grok_video_jobs {where} ORDER BY id DESC LIMIT ?",
            [*params, lim],
        ).fetchall()
        return [_row_to_job(r) for r in rows if r is not None]  # type: ignore[misc]


def get_job(job_id: int) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM grok_video_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(row)


def update_job(job_id: int, **fields: Any) -> dict[str, Any] | None:
    allowed = {
        "status", "stage", "error", "output_path", "thumb_path",
        "source_video_url", "file_size", "video_duration", "video_width",
        "video_height", "debug_snapshot", "publish_task_ids",
        "started_at", "finished_at",
    }
    updates: dict[str, Any] = {}
    for k, v in fields.items():
        if k not in allowed or v is None:
            continue
        if k == "publish_task_ids" and isinstance(v, list):
            updates[k] = json.dumps(v, ensure_ascii=False)
        else:
            updates[k] = v
    if not updates:
        return get_job(job_id)
    updates["updated_at"] = utc_now_iso()
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = [*updates.values(), int(job_id)]
    with _connect() as conn:
        conn.execute(f"UPDATE grok_video_jobs SET {cols} WHERE id = ?", vals)
        row = conn.execute("SELECT * FROM grok_video_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(row)


def claim_next_queued_job(exclude_account_ids: set[int] | None = None) -> dict[str, Any] | None:
    """原子领取下一条排队中的任务（同一账号串行执行，不同账号可并行）。"""
    excluded = sorted(int(a) for a in (exclude_account_ids or set()))
    now = utc_now_iso()
    with _connect() as conn:
        if excluded:
            ph = ", ".join("?" for _ in excluded)
            row = conn.execute(
                f"SELECT * FROM grok_video_jobs WHERE status = 'queued' AND account_id NOT IN ({ph}) ORDER BY id ASC LIMIT 1",
                excluded,
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM grok_video_jobs WHERE status = 'queued' ORDER BY id ASC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        job_id = int(row["id"])
        conn.execute(
            """
            UPDATE grok_video_jobs
            SET status = 'running', stage = '正在启动浏览器…', error = '',
                started_at = ?, finished_at = '', updated_at = ?
            WHERE id = ? AND status = 'queued'
            """,
            (now, now, job_id),
        )
        updated = conn.execute("SELECT * FROM grok_video_jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_job(updated)


def cancel_job(job_id: int) -> dict[str, Any] | None:
    now = utc_now_iso()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM grok_video_jobs WHERE id = ?", (int(job_id),)).fetchone()
        if row is None:
            return None
        if row["status"] in ("queued", "running"):
            conn.execute(
                """
                UPDATE grok_video_jobs
                SET status = 'canceled', stage = '已取消', error = '用户手动取消',
                    finished_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, int(job_id)),
            )
        updated = conn.execute("SELECT * FROM grok_video_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(updated)


def retry_job(job_id: int) -> dict[str, Any] | None:
    now = utc_now_iso()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM grok_video_jobs WHERE id = ?", (int(job_id),)).fetchone()
        if row is None:
            return None
        if row["status"] == "running":
            raise ValueError("任务正在执行中，无法重试")
        conn.execute(
            """
            UPDATE grok_video_jobs
            SET status = 'queued', stage = '已重新排队', error = '',
                started_at = '', finished_at = '', updated_at = ?
            WHERE id = ?
            """,
            (now, int(job_id)),
        )
        updated = conn.execute("SELECT * FROM grok_video_jobs WHERE id = ?", (int(job_id),)).fetchone()
        return _row_to_job(updated)


def delete_job(job_id: int, *, delete_files: bool = False) -> bool:
    job = get_job(job_id)
    if job is None:
        return False
    if job["status"] == "running":
        raise ValueError("任务正在执行中，请先取消后再删除")
    with _connect() as conn:
        conn.execute("DELETE FROM grok_video_jobs WHERE id = ?", (int(job_id),))
    if delete_files:
        for p in (job.get("output_path"), job.get("thumb_path")):
            if p and Path(p).is_file():
                try:
                    Path(p).unlink()
                except OSError:
                    pass
    return True


def append_publish_task_id(job_id: int, publish_task_id: int) -> dict[str, Any] | None:
    job = get_job(job_id)
    if job is None:
        return None
    ids = list(job.get("publish_task_ids") or [])
    if int(publish_task_id) not in ids:
        ids.append(int(publish_task_id))
    return update_job(job_id, publish_task_ids=ids)


def recover_interrupted_jobs() -> int:
    """服务重启后将异常中断的 running 任务恢复为 failed，避免僵尸任务。"""
    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            UPDATE grok_video_jobs
            SET status = 'failed', stage = '服务重启中断',
                error = '服务重启导致生成任务中断，可点击重试继续执行',
                finished_at = ?, updated_at = ?
            WHERE status = 'running'
            """,
            (now, now),
        )
        return int(cur.rowcount or 0)
