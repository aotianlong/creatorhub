"""Markdown / 富文本 / 微头条正文清洗与格式转换工具。

零外部重依赖实现，将 Markdown 转换为适合今日头条 ProseMirror 富文本编辑器的干净语义化 HTML，
并提供微头条话题拼接与字数估算、文章标题长度校验等纯函数工具。
"""
from __future__ import annotations

import html
import re
from typing import Iterable

MAX_ARTICLE_TITLE_LEN = 30
MIN_ARTICLE_TITLE_LEN = 2
MAX_WEITOUTIAO_LEN = 2000

_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_ITALIC_RE = re.compile(r"\*\*\*(.+?)\*\*\*|___(.+?)___")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)|(?<!_)_(?!_)(.+?)(?<!_)_(?!_)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*$")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_UL_RE = re.compile(r"^\s*[-*+]\s+(.+)$")
_OL_RE = re.compile(r"^\s*\d+[.)]\s+(.+)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_FENCE_RE = re.compile(r"^\s*```")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def normalize_topics(topics: str | Iterable[str] | None) -> list[str]:
    """将逗号/换行/空格分隔或列表形式的话题规范化为去重后的纯话题名列表（不含 #）。"""
    if topics is None:
        return []
    raw_items: list[str] = []
    if isinstance(topics, str):
        raw_items = re.split(r"[,，;；\r\n]+", topics)
    else:
        for item in topics:
            raw_items.extend(re.split(r"[,，;；\r\n]+", str(item or "")))
    out: list[str] = []
    seen: set[str] = set()
    for part in raw_items:
        # 兼容 "#话题1# #话题2#" 或空格分隔
        for sub in re.split(r"\s+", part.strip()):
            cleaned = sub.strip().strip("#").strip()
            if not cleaned:
                continue
            key = cleaned.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(cleaned[:30])
            if len(out) >= 10:
                return out
    return out


def build_weitoutiao_text(content: str, topics: str | Iterable[str] | None = None) -> str:
    """组装微头条正文与 #话题#，避免重复追加正文中已存在的话题。"""
    body = str(content or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    tags = normalize_topics(topics)
    if not tags:
        return body
    existing_lower = body.casefold()
    to_append: list[str] = []
    for tag in tags:
        token = f"#{tag}#"
        if token.casefold() in existing_lower or f"#{tag}".casefold() in existing_lower:
            continue
        to_append.append(token)
    if not to_append:
        return body
    suffix = " ".join(to_append)
    if not body:
        return suffix
    return f"{body}\n\n{suffix}"


def clean_article_title(title: str, *, strict: bool = False) -> str:
    """清理头条文章标题（去首尾空白与换行，按需校验 2~30 字规范）。"""
    cleaned = " ".join(str(title or "").replace("\r", " ").replace("\n", " ").split()).strip()
    if strict:
        if len(cleaned) < MIN_ARTICLE_TITLE_LEN:
            raise ValueError(f"头条文章标题至少需要 {MIN_ARTICLE_TITLE_LEN} 个字")
        if len(cleaned) > MAX_ARTICLE_TITLE_LEN:
            raise ValueError(f"头条文章标题最多 {MAX_ARTICLE_TITLE_LEN} 个字（当前 {len(cleaned)} 字）")
    return cleaned[:MAX_ARTICLE_TITLE_LEN]


def _render_inline(text: str) -> str:
    """渲染 Markdown 行内语法为安全 HTML。"""
    # 保护行内代码不被后续正则改写
    code_tokens: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"<code>{html.escape(match.group(1))}</code>")
        return f"\x00CODE{idx}\x00"

    escaped = _INLINE_CODE_RE.sub(_stash_code, text)
    escaped = html.escape(escaped)

    # 链接 [label](https://...) -> 纯文本或 <a>
    escaped = _LINK_RE.sub(
        lambda m: f'<a href="{m.group(2)}" target="_blank" rel="noopener noreferrer">{m.group(1)}</a>',
        escaped,
    )
    # 粗斜体 / 加粗 / 斜体 / 删除线
    escaped = _BOLD_ITALIC_RE.sub(
        lambda m: f"<strong><em>{m.group(1) or m.group(2)}</em></strong>",
        escaped,
    )
    escaped = _BOLD_RE.sub(
        lambda m: f"<strong>{m.group(1) or m.group(2)}</strong>",
        escaped,
    )
    escaped = _ITALIC_RE.sub(
        lambda m: f"<em>{m.group(1) or m.group(2)}</em>",
        escaped,
    )
    escaped = _STRIKE_RE.sub(lambda m: f"<s>{m.group(1)}</s>", escaped)

    for idx, code_html in enumerate(code_tokens):
        escaped = escaped.replace(f"\x00CODE{idx}\x00", code_html)
    return escaped


def markdown_to_toutiao_html(md_text: str) -> str:
    """将 Markdown 文本转换为适合今日头条 ProseMirror 编辑器的干净 HTML。"""
    text = str(md_text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    blocks: list[str] = []
    para_buf: list[str] = []
    ul_buf: list[str] = []
    ol_buf: list[str] = []
    quote_buf: list[str] = []
    code_buf: list[str] = []
    in_code = False

    def _flush_para() -> None:
        if not para_buf:
            return
        rendered = "<br>".join(_render_inline(line) for line in para_buf)
        blocks.append(f"<p>{rendered}</p>")
        para_buf.clear()

    def _flush_ul() -> None:
        if not ul_buf:
            return
        items = "".join(f"<li>{_render_inline(item)}</li>" for item in ul_buf)
        blocks.append(f"<ul>{items}</ul>")
        ul_buf.clear()

    def _flush_ol() -> None:
        if not ol_buf:
            return
        items = "".join(f"<li>{_render_inline(item)}</li>" for item in ol_buf)
        blocks.append(f"<ol>{items}</ol>")
        ol_buf.clear()

    def _flush_quote() -> None:
        if not quote_buf:
            return
        rendered = "<br>".join(_render_inline(line) for line in quote_buf)
        blocks.append(f"<blockquote><p>{rendered}</p></blockquote>")
        quote_buf.clear()

    def _flush_all() -> None:
        _flush_para()
        _flush_ul()
        _flush_ol()
        _flush_quote()

    for raw_line in lines:
        if _FENCE_RE.match(raw_line):
            if in_code:
                code_text = html.escape("\n".join(code_buf))
                blocks.append(f"<pre><code>{code_text}</code></pre>")
                code_buf.clear()
                in_code = False
            else:
                _flush_all()
                in_code = True
            continue
        if in_code:
            code_buf.append(raw_line)
            continue

        stripped = raw_line.strip()
        if not stripped:
            _flush_all()
            continue

        # 独立图片行（网络图保留 img，本地占位跳过由上传器处理）
        img_match = _IMAGE_RE.fullmatch(stripped)
        if img_match:
            _flush_all()
            alt_text = html.escape(img_match.group(1))
            src = img_match.group(2).strip()
            if src.startswith(("http://", "https://")):
                blocks.append(f'<p><img src="{html.escape(src)}" alt="{alt_text}" /></p>')
            continue

        if _HR_RE.match(raw_line):
            _flush_all()
            blocks.append("<hr />")
            continue

        h_match = _HEADING_RE.match(stripped)
        if h_match:
            _flush_all()
            level = len(h_match.group(1))
            # 头条正文内部通常用 h1/h2/h3 作为小节标题（映射到 h1~h3 更贴合头条样式）
            tag = "h1" if level == 1 else ("h2" if level == 2 else "h3")
            blocks.append(f"<{tag}>{_render_inline(h_match.group(2))}</{tag}>")
            continue

        q_match = _QUOTE_RE.match(raw_line)
        if q_match:
            _flush_para()
            _flush_ul()
            _flush_ol()
            quote_buf.append(q_match.group(1))
            continue

        ul_match = _UL_RE.match(raw_line)
        if ul_match:
            _flush_para()
            _flush_ol()
            _flush_quote()
            ul_buf.append(ul_match.group(1))
            continue

        ol_match = _OL_RE.match(raw_line)
        if ol_match:
            _flush_para()
            _flush_ul()
            _flush_quote()
            ol_buf.append(ol_match.group(1))
            continue

        _flush_ul()
        _flush_ol()
        _flush_quote()
        para_buf.append(stripped)

    if in_code and code_buf:
        blocks.append(f"<pre><code>{html.escape(chr(10).join(code_buf))}</code></pre>")
    _flush_all()
    return "\n".join(blocks)


def plain_text_to_toutiao_html(text: str) -> str:
    """将纯文本按空行/换行切分为语义化 <p> 段落。"""
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", normalized) if p.strip()]
    out: list[str] = []
    for p in paragraphs:
        inner = "<br>".join(html.escape(line) for line in p.split("\n"))
        out.append(f"<p>{inner}</p>")
    return "\n".join(out)


def html_to_plain_text(raw_html: str) -> str:
    """将 HTML 还原为纯文本（用于剪贴板 text/plain 回退及字数统计）。"""
    text = str(raw_html or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(?:p|div|h[1-6]|li|blockquote|pre|tr)>", "\n", text)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [line.rstrip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def prepare_article_payload(content: str, content_format: str = "markdown") -> tuple[str, str]:
    """根据内容格式生成 (html_content, plain_text) 二元组。"""
    fmt = str(content_format or "markdown").strip().lower()
    raw = str(content or "").strip()
    if not raw:
        return "", ""
    if fmt == "html":
        return raw, html_to_plain_text(raw)
    if fmt == "plain":
        return plain_text_to_toutiao_html(raw), raw
    rendered = markdown_to_toutiao_html(raw)
    return rendered, html_to_plain_text(rendered)
