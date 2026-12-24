"""将外部会话通知渲染为结构化纯文本或 Claude 风格暖纸 HTML 卡片。"""

from html import escape
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import logging
import re

logger = logging.getLogger("maibot.plugins.agent_watch.renderer")

AUTO_IMAGE_THRESHOLD = 200
MAX_IMAGE_PAGES = 5

_warned_missing_markdown_it = False
_warned_missing_pygments = False

_ANSI_ESCAPE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_COMPLEX_MD_PATTERNS = (
    re.compile(r"(?m)^[ \t]*(?:```|~~~)"),
    re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S"),
    re.compile(r"(?m)^\|?.+\|.+\n[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*$"),
    re.compile(r"(?m)^[ \t]*(?:[-*+]|\d+\.)[ \t]+\S"),
    re.compile(r"(?m)^[ \t]*>[ \t]+\S"),
)
_TABLE_SEPARATOR = re.compile(r"^[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*$")
_FENCE_LINE = re.compile(r"^[ \t]*(```|~~~)")
_HEADING_LINE = re.compile(r"^[ \t]*#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
_BULLET_LINE = re.compile(r"^([ \t]*)[-*+][ \t]+(.*)$")
_QUOTE_LINE = re.compile(r"^[ \t]*>[ \t]?(.*)$")
_INLINE_TOKEN = re.compile(r"(`+)(.+?)\1|\[([^\]]+)\]\((?:<([^>\n]+)>|([^)\n]+))\)")
_FILE_LINK_WITH_SPACE = re.compile(r"(`+)(.+?)\1|(\[[^\]]+\]\()(file:///[^)>\n]*[ \t][^)>\n]*)(\))", re.IGNORECASE)
_BOLD_STAR = re.compile(r"\*\*(.+?)\*\*")
_BOLD_UNDER = re.compile(r"(?<!\w)__(.+?)__(?!\w)")
_STRIKE_PATTERN = re.compile(r"~~(.+?)~~")
_ITALIC_STAR = re.compile(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)")
_ITALIC_UNDER = re.compile(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)")
_LEADING_STATUS_EMOJI = re.compile(r"^(?:✅|❌|⚠️|⚠|⏳)\s*")

_STATUS_THEME: Dict[str, Tuple[str, str]] = {
    "completed": ("#4A7C59", "#4F5D52"),
    "error": ("#B54A35", "#8F3B2B"),
    "cancelled": ("#B07D3A", "#7D5A2A"),
    "aborted": ("#B07D3A", "#7D5A2A"),
    "ask": ("#B07D3A", "#7D5A2A"),
    "approval": ("#B07D3A", "#7D5A2A"),
}


def clean_markdown_source(value: Any, limit: int = 0) -> str:
    """移除 ANSI 转义序列并统一换行符，保留 Markdown 结构。"""
    if not isinstance(value, str):
        return ""
    cleaned = _ANSI_ESCAPE.sub("", value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if limit > 0 and len(cleaned) > limit:
        return cleaned[:limit]
    return cleaned


def should_render_image(text: str, render_mode: str, threshold: int = AUTO_IMAGE_THRESHOLD) -> bool:
    """根据渲染模式、字数阈值和 Markdown 复杂度决定是否渲染图片。"""
    if not text or render_mode == "text":
        return False
    if render_mode == "image":
        return True
    if len(text) > threshold:
        return True
    return any(pattern.search(text) for pattern in _COMPLEX_MD_PATTERNS)


def workspace_name(cwd: str) -> str:
    """提取工作目录末尾名称，避免暴露完整本机路径。"""
    if not isinstance(cwd, str):
        return ""
    cleaned = cwd.strip().rstrip("/\\")
    if not cleaned:
        return ""
    return Path(cleaned).name or cleaned


def format_duration(seconds: Optional[float]) -> str:
    """将耗时秒数格式化为 1 h 05 m 06 s / 5 m 06 s / 6 s。"""
    if seconds is None or seconds < 0:
        return ""
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours} h {minutes:02d} m {secs:02d} s"
    if minutes > 0:
        return f"{minutes} m {secs:02d} s"
    return f"{secs} s"


def _strip_inline_markdown(text: str) -> str:
    parts: List[str] = []
    pos = 0
    for match in _INLINE_TOKEN.finditer(text):
        segment = text[pos : match.start()]
        parts.append(_strip_inline_non_code(segment))
        if match.group(1) is not None:
            parts.append(match.group(2))
        else:
            label = match.group(3)
            parts.append(_strip_inline_markdown(label))
        pos = match.end()
    parts.append(_strip_inline_non_code(text[pos:]))
    return "".join(parts)


def _strip_inline_non_code(segment: str) -> str:
    if not segment:
        return ""
    segment = _BOLD_STAR.sub(r"\1", segment)
    segment = _BOLD_UNDER.sub(r"\1", segment)
    segment = _STRIKE_PATTERN.sub(r"\1", segment)
    segment = _ITALIC_STAR.sub(r"\1", segment)
    segment = _ITALIC_UNDER.sub(r"\1", segment)
    return segment


def _is_table_row(line: str) -> bool:
    stripped = line.strip()
    return "|" in stripped and len(stripped.replace("|", "").strip()) > 0


def _format_table_row(line: str) -> str:
    cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
    return " · ".join(_strip_inline_markdown(cell) for cell in cells if cell)


def markdown_to_plain_text(value: Any, limit: int) -> str:
    """将 Markdown 清洗为保留换行与层次的结构化纯文本。"""
    if limit <= 0:
        return ""
    source = clean_markdown_source(value)
    if not source:
        return ""

    raw_lines = source.split("\n")
    output: List[str] = []
    in_fence = False
    fence_marker = ""
    fence_buffer: List[str] = []

    def _flush_fence() -> None:
        while fence_buffer and not fence_buffer[0].strip():
            fence_buffer.pop(0)
        while fence_buffer and not fence_buffer[-1].strip():
            fence_buffer.pop()
        output.extend(line.rstrip() for line in fence_buffer)
        fence_buffer.clear()

    index = 0
    total = len(raw_lines)
    while index < total:
        line = raw_lines[index]
        fence = _FENCE_LINE.match(line)
        if in_fence:
            if fence and fence.group(1)[0] == fence_marker[0] and len(line.strip()) >= len(fence_marker):
                in_fence = False
                fence_marker = ""
                _flush_fence()
            else:
                fence_buffer.append(line)
            index += 1
            continue
        if fence:
            in_fence = True
            fence_marker = fence.group(1)
            index += 1
            continue

        if _TABLE_SEPARATOR.match(line):
            index += 1
            continue
        if index + 1 < total and _is_table_row(line) and _TABLE_SEPARATOR.match(raw_lines[index + 1]):
            output.append(_format_table_row(line))
            index += 2
            while index < total and _is_table_row(raw_lines[index]) and not _TABLE_SEPARATOR.match(raw_lines[index]):
                output.append(_format_table_row(raw_lines[index]))
                index += 1
            continue

        heading = _HEADING_LINE.match(line)
        if heading:
            output.append(f"【{_strip_inline_markdown(heading.group(1).strip())}】")
            index += 1
            continue

        bullet = _BULLET_LINE.match(line)
        if bullet:
            indent, content = bullet.group(1), bullet.group(2)
            output.append(f"{indent}• {_strip_inline_markdown(content)}".rstrip())
            index += 1
            continue

        quote = _QUOTE_LINE.match(line)
        if quote:
            output.append(f"｜ {_strip_inline_markdown(quote.group(1))}".rstrip())
            index += 1
            continue

        output.append(_strip_inline_markdown(line).rstrip())
        index += 1

    if in_fence and fence_buffer:
        _flush_fence()

    joined = "\n".join(output)
    joined = re.sub(r"\n{3,}", "\n\n", joined).strip()
    if len(joined) > limit:
        if limit == 1:
            return joined[:1]
        return joined[: limit - 1].rstrip() + "…"
    return joined


def _normalize_file_links_for_markdown(markdown: str) -> str:
    """将含空格的 file:/// 链接目标包在 <...> 中，便于 CommonMark 解析。"""
    lines = markdown.split("\n")
    output: List[str] = []
    in_fence = False
    fence_marker = ""

    def _replace(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return match.group(0)
        return f"{match.group(3)}<{match.group(4)}>{match.group(5)}"

    for line in lines:
        fence = _FENCE_LINE.match(line)
        if in_fence:
            if fence and fence.group(1)[0] == fence_marker[0] and len(line.strip()) >= len(fence_marker):
                in_fence = False
                fence_marker = ""
            output.append(line)
            continue
        if fence:
            in_fence = True
            fence_marker = fence.group(1)
            output.append(line)
            continue
        output.append(_FILE_LINK_WITH_SPACE.sub(_replace, line))
    return "\n".join(output)


def _split_markdown_blocks(markdown: str) -> List[Tuple[str, str]]:
    """按代码块、表格和空行切分 Markdown 块。"""
    lines = markdown.split("\n")
    blocks: List[Tuple[str, str]] = []
    index = 0
    total = len(lines)

    while index < total:
        line = lines[index]
        if not line.strip():
            index += 1
            continue
        fence = _FENCE_LINE.match(line)
        if fence:
            marker = fence.group(1)
            block_lines = [line]
            index += 1
            while index < total:
                current = lines[index]
                block_lines.append(current)
                index += 1
                close = _FENCE_LINE.match(current)
                if close and close.group(1)[0] == marker[0] and len(current.strip()) >= len(marker):
                    break
            blocks.append(("fence", "\n".join(block_lines)))
            continue
        if index + 1 < total and _is_table_row(line) and _TABLE_SEPARATOR.match(lines[index + 1]):
            block_lines = [line, lines[index + 1]]
            index += 2
            while index < total and _is_table_row(lines[index]) and not _TABLE_SEPARATOR.match(lines[index]):
                block_lines.append(lines[index])
                index += 1
            blocks.append(("table", "\n".join(block_lines)))
            continue
        block_lines = [line]
        index += 1
        while index < total and lines[index].strip():
            if _FENCE_LINE.match(lines[index]):
                break
            if index + 1 < total and _is_table_row(lines[index]) and _TABLE_SEPARATOR.match(lines[index + 1]):
                break
            block_lines.append(lines[index])
            index += 1
        blocks.append(("text", "\n".join(block_lines)))
    return blocks


def _split_large_block(kind: str, content: str, page_limit: int) -> List[str]:
    if len(content) <= page_limit:
        return [content]
    lines = content.split("\n")
    if kind == "fence" and len(lines) >= 2:
        opener = lines[0]
        fence_match = _FENCE_LINE.match(opener)
        closer = fence_match.group(1) if fence_match else "```"
        has_closer = len(lines) >= 2 and bool(_FENCE_LINE.match(lines[-1])) and lines[-1].strip().startswith(closer[0])
        body_lines = lines[1:-1] if has_closer else lines[1:]
        overhead = len(opener) + len(closer) + 2
        budget = max(1, page_limit - overhead)
        chunks: List[str] = []
        current: List[str] = []
        current_len = 0
        for body_line in body_lines:
            pieces = [body_line[i : i + budget] for i in range(0, len(body_line), budget)] if len(body_line) > budget else [body_line]
            for piece in pieces:
                added = len(piece) + (1 if current else 0)
                if current and current_len + added > budget:
                    chunks.append("\n".join([opener, *current, closer]))
                    current = [piece]
                    current_len = len(piece)
                else:
                    current.append(piece)
                    current_len += added
        if current:
            chunks.append("\n".join([opener, *current, closer]))
        return chunks or [content[:page_limit]]
    if kind == "table" and len(lines) >= 3:
        header = lines[:2]
        header_text = "\n".join(header)
        rows = lines[2:]
        budget = max(1, page_limit - len(header_text) - 1)
        chunks = []
        current = []
        current_len = 0
        for row in rows:
            added = len(row) + (1 if current else 0)
            if current and current_len + added > budget:
                chunks.append("\n".join([*header, *current]))
                current = [row]
                current_len = len(row)
            else:
                current.append(row)
                current_len += added
        if current:
            chunks.append("\n".join([*header, *current]))
        return chunks or [content[:page_limit]]
    chunks = []
    current = []
    current_len = 0
    for line in lines:
        pieces = [line[i : i + page_limit] for i in range(0, len(line), page_limit)] if len(line) > page_limit else [line]
        for piece in pieces:
            added = len(piece) + (1 if current else 0)
            if current and current_len + added > page_limit:
                chunks.append("\n".join(current))
                current = [piece]
                current_len = len(piece)
            else:
                current.append(piece)
                current_len += added
    if current:
        chunks.append("\n".join(current))
    return chunks or [content[:page_limit]]


def split_markdown_pages(markdown: str, page_limit: int, max_pages: int = MAX_IMAGE_PAGES) -> Tuple[List[str], bool]:
    """按代码块、表格与段落将长 Markdown 切分为多页。"""
    if page_limit <= 0 or not markdown:
        return ([markdown] if markdown else [], False)
    if len(markdown) <= page_limit:
        return ([markdown], False)

    expanded: List[str] = []
    for kind, block in _split_markdown_blocks(markdown):
        expanded.extend(_split_large_block(kind, block, page_limit))

    pages: List[str] = []
    current: List[str] = []
    current_len = 0
    for piece in expanded:
        added = len(piece) + (2 if current else 0)
        if current and current_len + added > page_limit:
            pages.append("\n\n".join(current))
            current = [piece]
            current_len = len(piece)
        else:
            current.append(piece)
            current_len += added
    if current:
        pages.append("\n\n".join(current))

    if len(pages) > max_pages:
        return (pages[:max_pages], True)
    return (pages, False)


def can_render_markdown() -> bool:
    """检查 markdown-it-py 是否可用；缺失时仅告警一次。"""
    global _warned_missing_markdown_it
    try:
        import markdown_it  # noqa: F401
        return True
    except ImportError:
        if not _warned_missing_markdown_it:
            _warned_missing_markdown_it = True
            logger.warning("缺少 markdown-it-py 依赖，暖纸图片渲染将降级为结构化纯文本；请安装 markdown-it-py")
        return False


def _render_markdown_body(markdown: str) -> str:
    global _warned_missing_markdown_it, _warned_missing_pygments
    try:
        from markdown_it import MarkdownIt
    except ImportError:
        if not _warned_missing_markdown_it:
            _warned_missing_markdown_it = True
            logger.warning("缺少 markdown-it-py 依赖，暖纸图片渲染将降级为结构化纯文本；请安装 markdown-it-py")
        return f"<pre><code>{escape(markdown)}</code></pre>"

    try:
        from pygments import highlight
        from pygments.formatters import HtmlFormatter
        from pygments.lexers import TextLexer, get_lexer_by_name
        from pygments.util import ClassNotFound

        formatter = HtmlFormatter(nowrap=True)

        def _highlight(code: str, lang: str, _attrs: str) -> str:
            try:
                lexer = get_lexer_by_name(lang, stripall=False) if lang else TextLexer()
            except ClassNotFound:
                lexer = TextLexer()
            return highlight(code, lexer, formatter)
    except ImportError:
        if not _warned_missing_pygments:
            _warned_missing_pygments = True
            logger.warning("缺少 Pygments 依赖，代码块将以无语法高亮方式渲染")
        _highlight = None  # type: ignore[assignment]

    options: Dict[str, Any] = {"html": False, "breaks": True, "linkify": False}
    if _highlight is not None:
        options["highlight"] = _highlight

    md = MarkdownIt("commonmark", options).enable(["table", "strikethrough"])
    default_validate = md.validateLink

    def _validate_link(url: str) -> bool:
        return url.lower().startswith("file:///") or default_validate(url)

    md.validateLink = _validate_link  # type: ignore[method-assign]
    return md.render(_normalize_file_links_for_markdown(markdown))


def build_paper_html(
    status: str,
    status_label: str,
    source_label: str,
    session_id: str,
    markdown: str,
    prompt: str = "",
    truncated: bool = False,
    max_chars: int = 1700,
    workspace: str = "",
    elapsed_seconds: Optional[float] = None,
    page_index: int = 1,
    total_pages: int = 1,
) -> str:
    """构建 Claude 网页版风格的暖纸 HTML 文档。"""
    del max_chars
    dot_color, status_text_color = _STATUS_THEME.get(status, ("#B07D3A", "#7D5A2A"))
    clean_status = _LEADING_STATUS_EMOJI.sub("", status_label).strip() or status_label
    body_html = _render_markdown_body(markdown)

    workspace_html = ""
    if workspace:
        workspace_html = f'<span class="meta-workspace">{escape(workspace)}</span><span class="meta-sep">·</span>'

    session_html = ""
    if session_id:
        session_html = f'<span class="meta-sep">·</span><span class="meta-session">会话 {escape(session_id)}</span>'

    prompt_html = ""
    if prompt:
        prompt_html = f'<div class="prompt-context">任务：{escape(prompt)}</div>'

    truncated_html = ""
    if truncated:
        truncated_html = (
            f'<div class="truncated-note">内容过长，以上仅展示前 {int(total_pages)} 页摘要，完整输出请返回终端查看。</div>'
        )

    page_suffix = f" · 第 {int(page_index)} / {int(total_pages)} 页" if total_pages > 1 else ""
    duration_text = format_duration(elapsed_seconds)
    duration_html = f'<span class="footer-duration">用时 {escape(duration_text)}</span>' if duration_text else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<style>
  * {{
    box-sizing: border-box;
  }}
  html, body {{
    margin: 0;
    padding: 0;
    background: #FAF9F5;
    color: #1F1E1B;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
  }}
  .paper {{
    width: 500px;
    padding: 30px 32px 26px;
    background: #FAF9F5;
    font-family: Georgia, "Noto Serif CJK SC", "Liberation Serif", serif;
    font-size: 14px;
    line-height: 1.8;
    letter-spacing: 0.01em;
    color: #1F1E1B;
  }}
  .meta-row {{
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: nowrap;
    font-family: "Noto Sans CJK SC", "Noto Sans", sans-serif;
    font-size: 11px;
    line-height: 1.4;
    color: #737067;
  }}
  .meta-left {{
    display: flex;
    align-items: baseline;
    gap: 5px;
    letter-spacing: 0.03em;
    min-width: 0;
    overflow: hidden;
    flex-wrap: nowrap;
  }}
  .meta-workspace {{
    font-weight: 400;
    color: #737067;
    letter-spacing: 0.03em;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    min-width: 0;
  }}
  .meta-source {{
    text-transform: uppercase;
    font-weight: 400;
    letter-spacing: 0.06em;
    color: #737067;
    flex-shrink: 0;
    white-space: nowrap;
  }}
  .meta-sep {{
    color: #BEB8AB;
    flex-shrink: 0;
  }}
  .meta-session {{
    font-family: "Maple Mono NF CN", "Noto Sans Mono CJK SC", monospace;
    font-size: 10.5px;
    letter-spacing: 0.01em;
    color: #737067;
    flex-shrink: 0;
    white-space: nowrap;
  }}
  .meta-status {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: {status_text_color};
    font-weight: 500;
    letter-spacing: 0.02em;
    flex-shrink: 0;
    white-space: nowrap;
  }}
  .status-dot {{
    width: 6.5px;
    height: 6.5px;
    border-radius: 50%;
    background: {dot_color};
    display: inline-block;
    transform: translateY(-0.5px);
  }}
  .prompt-context {{
    margin-top: 8px;
    font-family: "Noto Sans CJK SC", "Noto Sans", sans-serif;
    font-size: 12.5px;
    line-height: 1.55;
    color: #5C5952;
    letter-spacing: 0.01em;
    word-break: break-word;
  }}
  .header-rule {{
    border: none;
    border-top: 1px solid #E6E2D8;
    margin: 14px 0 22px;
  }}
  .md-body {{
    word-break: break-word;
  }}
  .md-body > :first-child {{
    margin-top: 0;
  }}
  .md-body > :last-child {{
    margin-bottom: 0;
  }}
  .md-body h1, .md-body h2, .md-body h3, .md-body h4, .md-body h5, .md-body h6 {{
    font-family: Georgia, "Noto Serif CJK SC", "Liberation Serif", serif;
    color: #1A1915;
    font-weight: 600;
    line-height: 1.4;
    letter-spacing: 0.005em;
    margin: 22px 0 10px;
  }}
  .md-body h1 {{
    font-size: 20px;
  }}
  .md-body h2 {{
    font-size: 17.5px;
  }}
  .md-body h3 {{
    font-size: 15.5px;
  }}
  .md-body h4, .md-body h5, .md-body h6 {{
    font-size: 14.5px;
  }}
  .md-body p {{
    margin: 10px 0;
  }}
  .md-body strong {{
    color: #141311;
    font-weight: 600;
  }}
  .md-body a {{
    color: #7D3B22;
    text-decoration: underline;
    text-decoration-color: #D4A383;
    text-underline-offset: 2px;
  }}
  .md-body a code {{
    color: #7D3B22;
    background: transparent;
    padding: 0;
  }}
  .md-body ul, .md-body ol {{
    margin: 12px 0 14px;
    padding-left: 20px;
  }}
  .md-body li {{
    margin: 6px 0;
    padding-left: 2px;
  }}
  .md-body li::marker {{
    color: #A39E93;
  }}
  .md-body code {{
    font-family: "Maple Mono NF CN", "Noto Sans Mono CJK SC", monospace;
    font-size: 12px;
    background: #EFECE4;
    color: #7D3B22;
    border-radius: 3px;
    padding: 1.5px 4.5px;
    border: none;
    letter-spacing: 0;
  }}
  .md-body pre {{
    margin: 18px 0;
    padding: 14px 16px;
    background: #F3F1E9;
    border: 1px solid #E5E0D5;
    border-radius: 6px;
    overflow: hidden;
    white-space: pre-wrap;
    word-break: break-word;
  }}
  .md-body pre code {{
    display: block;
    background: transparent;
    border: none;
    padding: 0;
    color: #2B2924;
    font-family: "Maple Mono NF CN", "Noto Sans Mono CJK SC", monospace;
    font-size: 11.2px;
    line-height: 1.65;
    white-space: pre-wrap;
    word-break: break-word;
  }}
  .md-body table {{
    width: 100%;
    border-collapse: collapse;
    margin: 20px 0;
    background: transparent;
    border-top: 1.5px solid #C8C2B4;
    border-bottom: 1.5px solid #C8C2B4;
    font-family: "Noto Sans CJK SC", "Noto Sans", sans-serif;
    font-size: 12.2px;
    line-height: 1.5;
  }}
  .md-body th, .md-body td {{
    border: none;
    padding: 8.5px 6px;
    vertical-align: top;
    text-align: left;
    background: transparent;
    word-break: break-word;
  }}
  .md-body th {{
    color: #5C5952;
    font-weight: 600;
    font-size: 11.5px;
    letter-spacing: 0.03em;
    border-bottom: 1px solid #D8D3C8;
    padding-top: 9px;
    padding-bottom: 8px;
  }}
  .md-body td {{
    border-bottom: 1px solid #ECE8DF;
    color: #2B2924;
  }}
  .md-body tbody tr:last-child td {{
    border-bottom: none;
  }}
  .md-body td code {{
    font-size: 11px;
    padding: 1px 4px;
  }}
  .md-body blockquote {{
    margin: 20px 0;
    padding: 2px 0 2px 14px;
    border-left: 2px solid #D4A383;
    background: transparent;
    color: #5C5952;
    font-size: 13px;
    line-height: 1.75;
  }}
  .md-body blockquote p {{
    margin: 0;
  }}
  .md-body hr {{
    border: none;
    border-top: 1px solid #E6E2D8;
    margin: 20px 0;
  }}
  .truncated-note {{
    margin-top: 18px;
    font-family: "Noto Sans CJK SC", "Noto Sans", sans-serif;
    font-size: 11px;
    line-height: 1.5;
    color: #8A8579;
  }}
  .footer {{
    margin-top: 24px;
    padding-top: 12px;
    border-top: 1px solid #ECE8DF;
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    font-family: "Noto Sans CJK SC", "Noto Sans", sans-serif;
    font-size: 10.5px;
    letter-spacing: 0.03em;
    color: #9A9488;
  }}
  .footer-duration {{
    font-family: "Maple Mono NF CN", "Noto Sans Mono CJK SC", monospace;
    font-variant-numeric: tabular-nums;
    font-size: 10.5px;
    color: #827D73;
    letter-spacing: 0.01em;
    white-space: nowrap;
  }}
  .md-body pre code .c,
  .md-body pre code .c1,
  .md-body pre code .cm,
  .md-body pre code .cp,
  .md-body pre code .cs {{ color: #8A8579; font-style: italic; }}
  .md-body pre code .k,
  .md-body pre code .kc,
  .md-body pre code .kd,
  .md-body pre code .kn,
  .md-body pre code .kp,
  .md-body pre code .kr,
  .md-body pre code .kt {{ color: #A9442A; font-weight: 500; }}
  .md-body pre code .ow {{ color: #A9442A; }}
  .md-body pre code .o {{ color: #6E685D; }}
  .md-body pre code .p {{ color: #5C564C; }}
  .md-body pre code .s,
  .md-body pre code .s1,
  .md-body pre code .s2,
  .md-body pre code .sa,
  .md-body pre code .sb,
  .md-body pre code .sc,
  .md-body pre code .sd,
  .md-body pre code .se,
  .md-body pre code .sh,
  .md-body pre code .si,
  .md-body pre code .sx,
  .md-body pre code .sr,
  .md-body pre code .ss {{ color: #3A6B4C; }}
  .md-body pre code .nf,
  .md-body pre code .fm,
  .md-body pre code .nc,
  .md-body pre code .nb,
  .md-body pre code .bp {{ color: #3D5A80; }}
  .md-body pre code .nd {{ color: #8F5B3C; }}
  .md-body pre code .m,
  .md-body pre code .mb,
  .md-body pre code .mf,
  .md-body pre code .mh,
  .md-body pre code .mi,
  .md-body pre code .il,
  .md-body pre code .mo {{ color: #8C5A2B; }}
  .md-body pre code .n,
  .md-body pre code .na,
  .md-body pre code .nv {{ color: #2B2924; }}
  .md-body pre code .err {{ color: #A9442A; background: transparent; }}
</style>
</head>
<body>
  <article class="paper" id="paper">
    <header>
      <div class="meta-row">
        <div class="meta-left">
          {workspace_html}
          <span class="meta-source">{escape(source_label)}</span>
          {session_html}
        </div>
        <span class="meta-status"><span class="status-dot"></span>{escape(clean_status)}</span>
      </div>
      {prompt_html}
    </header>
    <hr class="header-rule" />
    <section class="md-body">
      {body_html}
    </section>
    {truncated_html}
    <footer class="footer">
      <span>麦麦监工 · Agent Watch{page_suffix}</span>
      {duration_html}
    </footer>
  </article>
</body>
</html>"""
