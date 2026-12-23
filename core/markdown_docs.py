"""Render bundled Markdown help documents as self-contained HTML pages."""
from __future__ import annotations

import html
import re
from urllib.parse import urlsplit

_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
_HR_RE = re.compile(
    r"^[ \t]{0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$"
)
_UL_RE = re.compile(r"^[ \t]{0,3}[-*+][ \t]+(.+)$")
_OL_RE = re.compile(r"^[ \t]{0,3}(\d{1,9})[.)][ \t]+(.+)$")
_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_BQ_RE = re.compile(r"^[ \t]{0,3}>[ \t]?(.*)$")
_SEP_CELL_RE = re.compile(r"^:?-{3,}:?$")
_ALLOWED_SCHEMES = {"http", "https", "mailto"}

_PAGE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #eef2f7;
  --panel: #ffffff;
  --text: #1f2937;
  --muted: #64748b;
  --border: #d5deea;
  --soft: #f4f7fb;
  --accent: #0369a1;
  --code-bg: #f1f5f9;
  --pre-bg: #0f172a;
  --pre-text: #e2e8f0;
  --quote-bg: rgba(14, 165, 233, 0.09);
  --quote-border: #0ea5e9;
}
* { box-sizing: border-box; }
html { background: var(--bg); }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
    "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif;
  font-size: 15px;
  line-height: 1.78;
}
.doc-header {
  position: sticky;
  top: 0;
  z-index: 10;
  border-bottom: 1px solid var(--border);
  background: rgba(255, 255, 255, 0.92);
  backdrop-filter: blur(10px);
}
.doc-header-inner {
  max-width: 1040px;
  margin: 0 auto;
  padding: 12px 24px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}
.doc-file {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  color: var(--muted);
  font-size: 13px;
}
.doc-file::before {
  content: "";
  width: 9px;
  height: 9px;
  flex: none;
  border-radius: 50%;
  background: #10b981;
  box-shadow: 0 0 0 4px rgba(16, 185, 129, 0.14);
}
.doc-filename {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.doc-download {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
  padding: 7px 13px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: var(--panel);
  color: var(--accent);
  font-size: 13px;
  font-weight: 600;
  text-decoration: none;
}
.doc-download:hover { border-color: var(--accent); }
.doc-body {
  max-width: 1040px;
  margin: 24px auto 56px;
  padding: 34px 44px 48px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 14px;
  box-shadow: 0 14px 40px rgba(15, 23, 42, 0.08);
}
h1, h2, h3, h4, h5, h6 {
  margin: 1.55em 0 0.7em;
  line-height: 1.35;
  font-weight: 700;
  color: var(--text);
}
h1 { margin-top: 0; padding-bottom: 0.45em; font-size: 1.85em; border-bottom: 2px solid var(--border); }
h2 { padding-bottom: 0.35em; font-size: 1.45em; border-bottom: 1px solid var(--border); }
h3 { font-size: 1.18em; }
h4 { font-size: 1.05em; }
p { margin: 0.8em 0; }
ul, ol { margin: 0.8em 0; padding-left: 1.7em; }
li { margin: 0.35em 0; }
li > p { margin: 0.35em 0; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
strong { font-weight: 700; }
code {
  padding: 0.16em 0.4em;
  border-radius: 5px;
  background: var(--code-bg);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
  font-size: 0.9em;
  overflow-wrap: anywhere;
}
pre {
  margin: 1em 0;
  padding: 16px 18px;
  border-radius: 10px;
  background: var(--pre-bg);
  color: var(--pre-text);
  overflow-x: auto;
  line-height: 1.6;
}
pre code {
  padding: 0;
  border-radius: 0;
  background: transparent;
  color: inherit;
  font-size: 0.88em;
  white-space: pre;
  overflow-wrap: normal;
}
blockquote {
  margin: 1em 0;
  padding: 0.65em 1em;
  border-left: 4px solid var(--quote-border);
  border-radius: 0 8px 8px 0;
  background: var(--quote-bg);
}
blockquote > :first-child { margin-top: 0; }
blockquote > :last-child { margin-bottom: 0; }
hr { margin: 2em 0; border: 0; border-top: 1px solid var(--border); }
.table-wrap { margin: 1em 0; overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 0.94em; }
th, td { padding: 8px 11px; border: 1px solid var(--border); text-align: left; vertical-align: top; }
th { background: var(--soft); font-weight: 700; }
tbody tr:nth-child(even) td { background: var(--soft); }
.align-center { text-align: center; }
.align-right { text-align: right; }
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b1220;
    --panel: #111a2e;
    --text: #dbe4f0;
    --muted: #94a3b8;
    --border: #26344f;
    --soft: #17233a;
    --accent: #7dd3fc;
    --code-bg: #1b2840;
    --pre-bg: #070c16;
    --pre-text: #dbe4f0;
    --quote-bg: rgba(56, 189, 248, 0.1);
    --quote-border: #38bdf8;
  }
  .doc-header { background: rgba(11, 18, 32, 0.9); }
  .doc-body { box-shadow: 0 14px 40px rgba(0, 0, 0, 0.35); }
}
@media (max-width: 720px) {
  .doc-header-inner { padding: 10px 14px; }
  .doc-body { margin: 14px 10px 32px; padding: 22px 18px 30px; border-radius: 10px; }
  h1 { font-size: 1.55em; }
  h2 { font-size: 1.28em; }
}
@media print {
  .doc-header { position: static; background: #fff; }
  .doc-download { display: none; }
  .doc-body { max-width: none; margin: 0; padding: 0; border: 0; box-shadow: none; }
}
"""


def _split_table_row(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def _is_table_separator(line: str) -> bool:
    if "-" not in line or "|" not in line:
        return False
    cells = _split_table_row(line)
    return bool(cells) and all(_SEP_CELL_RE.fullmatch(cell) for cell in cells)


def _alignment(cell: str) -> str:
    if cell.startswith(":") and cell.endswith(":"):
        return "center"
    if cell.endswith(":"):
        return "right"
    if cell.startswith(":"):
        return "left"
    return ""


def _is_table_start(lines: list[str], index: int) -> bool:
    return (
        index + 1 < len(lines)
        and "|" in lines[index]
        and _is_table_separator(lines[index + 1])
    )


def _plain_text(text: str) -> str:
    text = _CODE_RE.sub(lambda match: match.group(1), text)
    text = re.sub(r"!?\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = text.replace("**", "").replace("__", "")
    return re.sub(r"\s+", " ", text).strip()


def _slugify(text: str, used: dict[str, int]) -> str:
    slug = _plain_text(text).lower()
    slug = re.sub(r"[^\w\s-]", "", slug, flags=re.UNICODE)
    slug = re.sub(r"[\s_-]+", "-", slug).strip("-")
    if not slug:
        return ""
    count = used.get(slug, 0)
    used[slug] = count + 1
    return slug if count == 0 else f"{slug}-{count}"


def _safe_href(raw: str) -> str | None:
    url = raw.strip()
    if not url or url.startswith("//"):
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        return None
    scheme = urlsplit(url).scheme.lower()
    if scheme and scheme not in _ALLOWED_SCHEMES:
        return None
    return url


def _inline(text: str) -> str:
    tokens: list[str] = []

    def stash(fragment: str) -> str:
        tokens.append(fragment)
        return f"\x00N{len(tokens) - 1}\x00"

    def link_html(match: re.Match[str]) -> str:
        label = match.group(1)
        href = _safe_href(match.group(2))
        if href is None:
            return match.group(0)
        label_html = _BOLD_RE.sub(r"<strong>\1</strong>", html.escape(label, quote=False))
        return stash(
            f'<a href="{html.escape(href, quote=True)}" target="_blank" '
            f'rel="noopener noreferrer">{label_html}</a>'
        )

    result = _CODE_RE.sub(
        lambda match: stash(f"<code>{html.escape(match.group(1), quote=False)}</code>"),
        text,
    )
    result = _LINK_RE.sub(link_html, result)
    result = html.escape(result, quote=False)
    result = _BOLD_RE.sub(r"<strong>\1</strong>", result)
    for index in range(len(tokens) - 1, -1, -1):
        result = result.replace(f"\x00N{index}\x00", tokens[index])
    return result


def _starts_block(lines: list[str], index: int) -> bool:
    line = lines[index]
    return bool(
        _FENCE_RE.match(line)
        or _HEADING_RE.match(line)
        or _HR_RE.match(line)
        or _BQ_RE.match(line)
        or _UL_RE.match(line)
        or _OL_RE.match(line)
        or _is_table_start(lines, index)
    )


def _render_blocks(lines: list[str], used_ids: dict[str, int]) -> str:
    output: list[str] = []
    index = 0
    total = len(lines)

    while index < total:
        line = lines[index]
        if not line.strip():
            index += 1
            continue

        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            info = fence.group(2).strip()
            language = re.sub(r"[^A-Za-z0-9_+#.-]", "", info.split()[0]) if info else ""
            close_re = re.compile(
                r"^[ \t]{0,3}" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}[ \t]*$"
            )
            code_lines: list[str] = []
            index += 1
            while index < total and not close_re.match(lines[index]):
                code_lines.append(lines[index])
                index += 1
            if index < total:
                index += 1
            class_attr = f' class="language-{language}"' if language else ""
            code_html = html.escape("\n".join(code_lines), quote=False)
            output.append(f"<pre><code{class_attr}>{code_html}</code></pre>")
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            heading_text = heading.group(2).strip()
            slug = _slugify(heading_text, used_ids)
            id_attr = f' id="{slug}"' if slug else ""
            output.append(f"<h{level}{id_attr}>{_inline(heading_text)}</h{level}>")
            index += 1
            continue

        if _HR_RE.match(line):
            output.append("<hr>")
            index += 1
            continue

        if _is_table_start(lines, index):
            header = _split_table_row(lines[index])
            separator = _split_table_row(lines[index + 1])
            width = len(header)
            alignments = [
                _alignment(separator[column]) if column < len(separator) else ""
                for column in range(width)
            ]

            def cell_attr(alignment: str) -> str:
                return f' class="align-{alignment}"' if alignment else ""

            head_cells = "".join(
                f"<th{cell_attr(alignments[column])}>{_inline(cell)}</th>"
                for column, cell in enumerate(header)
            )
            index += 2
            body_rows: list[str] = []
            while index < total and lines[index].strip() and "|" in lines[index]:
                cells = _split_table_row(lines[index])
                if len(cells) < width:
                    cells.extend([""] * (width - len(cells)))
                cells = cells[:width]
                row_html = "".join(
                    f"<td{cell_attr(alignments[column])}>{_inline(cell)}</td>"
                    for column, cell in enumerate(cells)
                )
                body_rows.append(f"<tr>{row_html}</tr>")
                index += 1
            body_html = f"<tbody>{''.join(body_rows)}</tbody>" if body_rows else ""
            output.append(
                "<div class=\"table-wrap\"><table>"
                f"<thead><tr>{head_cells}</tr></thead>{body_html}</table></div>"
            )
            continue

        if _BQ_RE.match(line):
            quote_lines: list[str] = []
            while index < total:
                quote = _BQ_RE.match(lines[index])
                if not quote:
                    break
                quote_lines.append(quote.group(1))
                index += 1
            output.append(f"<blockquote>{_render_blocks(quote_lines, used_ids)}</blockquote>")
            continue

        ordered = _OL_RE.match(line)
        unordered = None if ordered else _UL_RE.match(line)
        if ordered or unordered:
            items: list[str] = []
            start_number = 1
            if ordered:
                start_number = int(ordered.group(1))
                pattern = _OL_RE
                while index < total:
                    match = pattern.match(lines[index])
                    if not match:
                        break
                    items.append(match.group(2).strip())
                    index += 1
            else:
                pattern = _UL_RE
                while index < total:
                    match = pattern.match(lines[index])
                    if not match:
                        break
                    items.append(match.group(1).strip())
                    index += 1
            list_html = "".join(f"<li>{_inline(item)}</li>" for item in items)
            if ordered:
                start_attr = f' start="{start_number}"' if start_number != 1 else ""
                output.append(f"<ol{start_attr}>{list_html}</ol>")
            else:
                output.append(f"<ul>{list_html}</ul>")
            continue

        paragraph_lines = [line.strip()]
        index += 1
        while index < total and lines[index].strip() and not _starts_block(lines, index):
            paragraph_lines.append(lines[index].strip())
            index += 1
        output.append(f"<p>{_inline(' '.join(paragraph_lines))}</p>")

    return "".join(output)


def render_markdown(source: str) -> str:
    normalized = source.replace("\r\n", "\n").replace("\r", "\n")
    return _render_blocks(normalized.split("\n"), {})


def render_markdown_page(filename: str, source: str, *, download_url: str) -> str:
    title = ""
    for line in source.splitlines():
        heading = _HEADING_RE.match(line)
        if heading and len(heading.group(1)) == 1:
            title = _plain_text(heading.group(2))
            break
    page_title = title or filename
    body = render_markdown(source)
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(page_title)}</title>\n"
        f"<style>{_PAGE_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        '<header class="doc-header"><div class="doc-header-inner">'
        f'<div class="doc-file"><span class="doc-filename">{html.escape(filename)}</span></div>'
        f'<a class="doc-download" href="{html.escape(download_url, quote=True)}">下载原始文件</a>'
        "</div></header>\n"
        f'<main class="doc-body">\n{body}\n</main>\n'
        "</body>\n"
        "</html>\n"
    )
