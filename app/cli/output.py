"""CLI 输出：默认人类可读表格，--json 输出原始 JSON；进度信息走 stderr。"""
from __future__ import annotations

import json
import sys
import unicodedata
from typing import Any, Iterable, Sequence

MAX_CELL_WIDTH = 40


def progress(message: str) -> None:
    """进度/提示信息输出到 stderr，避免污染可管道化的 stdout。"""
    print(f"[creatorhub] {message}", file=sys.stderr, flush=True)


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _clip(text: str, limit: int = MAX_CELL_WIDTH) -> str:
    if _display_width(text) <= limit:
        return text
    out: list[str] = []
    width = 0
    for ch in text:
        step = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if width + step > limit - 1:
            break
        out.append(ch)
        width += step
    return "".join(out) + "…"


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, dict)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    return _clip(text.replace("\r", " ").replace("\n", " "))


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def render_table(rows: Sequence[dict[str, Any]], columns: Sequence[tuple[str, str]]) -> str:
    headers = [title for title, _ in columns]
    body = [[_cell(row.get(key)) for _, key in columns] for row in rows]
    widths = [_display_width(title) for title in headers]
    for line in body:
        for idx, value in enumerate(line):
            widths[idx] = max(widths[idx], _display_width(value))
    lines = ["  ".join(_pad(title, widths[idx]) for idx, title in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * widths[idx] for idx in range(len(headers))))
    for line in body:
        lines.append("  ".join(_pad(value, widths[idx]) for idx, value in enumerate(line)).rstrip())
    return "\n".join(lines)


def emit(
    data: Any,
    *,
    columns: Sequence[tuple[str, str]] | None = None,
    json_mode: bool = False,
) -> None:
    """统一输出入口：表格仅用于 list[dict]；其余情况输出 JSON。"""
    if json_mode or columns is None or not isinstance(data, list):
        print_json(data)
        return
    if not data:
        print("（无数据）")
        return
    print(render_table(data, columns))


def emit_list(
    raw: Any,
    rows: Sequence[dict[str, Any]],
    *,
    columns: Sequence[tuple[str, str]],
    json_mode: bool = False,
) -> None:
    """列表命令统一输出：--json 保留服务端原始结构，否则渲染精简表格。"""
    if json_mode:
        print_json(raw)
    else:
        emit(rows, columns=columns)


def iter_items(data: Any, *fallback_keys: str) -> list[dict[str, Any]]:
    """兼容返回 list 或分页对象（{"items": [...]}）的接口。"""
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in (*fallback_keys, "items", "contents", "rows"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def split_csv(value: str) -> list[str]:
    """把逗号/顿号分隔的输入拆成去重列表（支持中文逗号）。"""
    parts: Iterable[str] = []
    for chunk in str(value or "").replace("，", ",").split(","):
        item = chunk.strip().lstrip("#").strip()
        if item:
            parts.append(item)
    return list(dict.fromkeys(parts))
