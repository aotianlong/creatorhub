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

VALID_MODES = frozenset({"text_to_video", "image_to_video"})
VALID_ASPECT_RATIOS = frozenset({"", "16:9", "9:16", "1:1", "3:2", "2:3"})
VALID_RESOLUTIONS = frozenset({"", "480p", "720p"})
VALID_PRESETS = frozenset({"", "normal", "fun", "custom", "spicy"})
VALID_JOB_STATUSES = frozenset({"queued", "running", "done", "failed", "canceled"})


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
                name TEXT NOT NULL,
                proxy TEXT NOT NULL DEFAULT '',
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
        conn.commit()
    finally:
        conn.close()


def init_store() -> Path:
    path = grok_db_path()
    resolved = str(path.resolve())
    with _STORE_LOCK:
        _init_schema(path)
        _INITIALIZED_PATHS.add(resolved)
    return path


def _row_to_account(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["profile_exists"] = bool(d.get("profile_dir") and Path(d["profile_dir"]).exists())
    return d


def _row_to_job(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    try:
        parsed_ids = json.loads(d.get("publish_task_ids") or "[]")
        d["publish_task_ids"] = parsed_ids if isinstance(parsed_ids, list) else []
    except Exception:
        d["publish_task_ids"] = []
    d["output_exists"] = bool(d.get("output_path") and Path(d["output_path"]).is_file())
    d["image_exists"] = bool(d.get("image_path") and Path(d["image_path"]).is_file())
    d["thumb_exists"] = bool(d.get("thumb_path") and Path(d["thumb_path"]).is_file())
    d["video_url"] = f"/api/grok/jobs/{d['id']}/video" if d["output_exists"] else ""
    d["image_url"] = f"/api/grok/jobs/{d['id']}/image" if d["image_exists"] else ""
    d["thumb_url"] = f"/api/grok/jobs/{d['id']}/thumb" if d["thumb_exists"] else ""
    return d


# ─────────────────────────── Accounts CRUD ───────────────────────────

def create_account(
    name: str,
    *,
    proxy: str = "",
    timezone_id: str = "America/Los_Angeles",
    locale: str = "en-US",
    note: str = "",
) -> dict[str, Any]:
    clean_name = str(name or "").strip() or f"Grok-{uuid.uuid4().hex[:6]}"
    fp_seed = uuid.uuid4().hex
    rnd = random.Random(f"grok-identity|{fp_seed}")
    ua = rnd.choice(UA_POOL)
    vw, vh = rnd.choice(VIEWPORTS)
    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO grok_accounts (
                name, proxy, profile_dir, ua, viewport_w, viewport_h,
                timezone_id, locale, fp_seed, status, note, last_login_at,
                created_at, updated_at
            ) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, 'pending', ?, '', ?, ?)
            """,
            (
                clean_name,
                str(proxy or "").strip(),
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
        pdir = str((grok_profiles_dir() / f"acc_{acc_id}").resolve())
        Path(pdir).mkdir(parents=True, exist_ok=True)
        conn.execute(
            "UPDATE grok_accounts SET profile_dir = ?, updated_at = ? WHERE id = ?",
            (pdir, now, acc_id),
        )
        row = conn.execute("SELECT * FROM grok_accounts WHERE id = ?", (acc_id,)).fetchone()
        return _row_to_account(row)  # type: ignore[return-value]


def list_accounts() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM grok_accounts ORDER BY id ASC").fetchall()
        return [_row_to_account(r) for r in rows if r is not None]  # type: ignore[misc]


def get_account(account_id: int) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM grok_accounts WHERE id = ?", (int(account_id),)).fetchone()
        return _row_to_account(row)


def update_account(account_id: int, **fields: Any) -> dict[str, Any] | None:
    allowed = {"name", "proxy", "timezone_id", "locale", "status", "note", "last_login_at"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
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
    if remove_profile and acc.get("profile_dir"):
        shutil.rmtree(acc["profile_dir"], ignore_errors=True)
    return True


def build_grok_identity(account: dict[str, Any]) -> Identity:
    """将 GrokAccount 转为 CreatorHub BrowserManager 使用的独立 Identity。

    account_id 固定为 None，使 Identity.key 派生自 profile_dir 哈希，绝不与
    上游 DouyinAccount 整数 ID 在 BrowserManager 缓存池中冲突。
    """
    pdir = str(account.get("profile_dir") or (grok_profiles_dir() / f"acc_{account['id']}").resolve())
    Path(pdir).mkdir(parents=True, exist_ok=True)
    return Identity(
        account_id=None,
        profile_dir=pdir,
        proxy=str(account.get("proxy") or "").strip(),
        ua=str(account.get("ua") or UA_POOL[0]),
        viewport_w=int(account.get("viewport_w") or 1366),
        viewport_h=int(account.get("viewport_h") or 860),
        timezone_id=str(account.get("timezone_id") or "America/Los_Angeles"),
        locale=str(account.get("locale") or "en-US"),
        fp_seed=str(account.get("fp_seed") or f"grok-{account['id']}"),
        platform="grok",
    )


# ─────────────────────────── Video Jobs CRUD ───────────────────────────

def create_job(
    account_id: int,
    *,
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
        raise ValueError(f"不支持的生成模式: {mode}（仅支持 text_to_video / image_to_video）")
    clean_prompt = str(prompt or "").strip()
    clean_image = str(image_path or "").strip()
    if norm_mode == "text_to_video" and not clean_prompt:
        raise ValueError("文生视频模式必须填写提示词 (prompt)")
    if norm_mode == "image_to_video":
        if not clean_image or not Path(clean_image).is_file():
            raise ValueError("图生视频模式必须提供有效的本地参考图 (image_path)")
        clean_image = str(Path(clean_image).resolve())
    elif clean_image:
        if not Path(clean_image).is_file():
            raise ValueError(f"参考图不存在: {clean_image}")
        clean_image = str(Path(clean_image).resolve())

    norm_ratio = str(aspect_ratio or "").strip()
    if norm_ratio not in VALID_ASPECT_RATIOS:
        raise ValueError(f"不支持的画幅比例: {aspect_ratio}")
    norm_res = str(resolution or "").strip().lower()
    if norm_res not in VALID_RESOLUTIONS:
        raise ValueError(f"不支持的分辨率: {resolution}")
    norm_preset = str(video_preset or "").strip().lower()
    if norm_preset not in VALID_PRESETS:
        raise ValueError(f"不支持的风格模式: {video_preset}")
    dur = max(0, min(30, int(duration_seconds or 0)))
    timeout = max(60, min(1800, int(timeout_seconds or 300)))

    if get_account(account_id) is None:
        raise ValueError(f"Grok 账号不存在: {account_id}")

    now = utc_now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO grok_video_jobs (
                batch_id, account_id, mode, prompt, image_path,
                aspect_ratio, duration_seconds, resolution, video_preset,
                timeout_seconds, status, stage, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', '排队等待执行', ?, ?)
            """,
            (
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
        raise ValueError(f"Grok 账号不存在: {account_id}")
    d = defaults or {}
    batch_id = f"gb_{uuid.uuid4().hex[:10]}"
    created: list[dict[str, Any]] = []
    for item in items:
        job = create_job(
            int(item.get("account_id") or account_id),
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
    account_id: int | None = None,
    status: str = "",
    batch_id: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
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
