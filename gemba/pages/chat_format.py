"""The factory lead's answer as HTML: the small part of Markdown that the lead writes.

Headings, bold, italic, rule lines, inline code, links, bullet and numbered lists, tables and code blocks. Everything else stays text.
The text is escaped first, so the lead's answer cannot add its own HTML. The board ships no Markdown library,
and the agents' deploy swaps only the board's wheel, so this file does the work with the standard library.
"""
import html
import re

BULLET = re.compile(r"\s*[-*•] (.*)")
NUMBERED = re.compile(r"\s*\d+[.)] (.*)")
HEADING = re.compile(r"#{1,6} (.*)")
TABLE_RULE = re.compile(r"\|?[\s:|-]+\|?")


def inline(text):
    """Bold, italic, inline code and https links in one escaped line. A picture shows as its text: the page loads no
    picture from another site."""
    text = re.sub(r"!\[([^\]]*)\]\([^)\s]*\)", r"\1", text)
    parts = re.split(r"(`[^`]+`|\[[^\]]+\]\(https?://[^\s)]+\))", text)
    return "".join(inline_part(part) for part in parts)


def emphasis(text):
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", text)
    return re.sub(r"(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])", r"<em>\1</em>", text)


def inline_part(text):
    """Keep code and link destinations literal while formatting ordinary text."""
    if text.startswith("`"):
        return "<code>" + text[1:-1] + "</code>"
    link = re.fullmatch(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", text)
    if link:
        return f'<a href="{link[2]}">{emphasis(link[1])}</a>'
    return emphasis(text)


def paragraph_line(line):
    return (line.strip() and not line.startswith("```") and not HEADING.fullmatch(line)
            and not line.lstrip().startswith("|") and not BULLET.fullmatch(line)
            and not NUMBERED.fullmatch(line) and not rule_line(line))


def rule_line(line):
    """Only a line containing one of the three supported rule markers is a rule."""
    return line.strip() in {"---", "***", "___"}


def cells(line):
    return [inline(c.strip()) for c in line.strip().strip("|").split("|")]


def formatted(text):
    """The answer as HTML, block by block. It is safe because the text is escaped first; the template marks it |safe."""
    lines = html.escape(text or "").splitlines()
    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
        elif line.startswith("```"):
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("```")), len(lines))
            out.append("<pre>" + "\n".join(lines[i + 1:end]) + "</pre>")
            i = end + 1
        elif rule_line(line):
            out.append("<hr>")
            i += 1
        elif HEADING.fullmatch(line):
            out.append(f"<h3>{inline(HEADING.fullmatch(line)[1])}</h3>")
            i += 1
        elif line.lstrip().startswith("|"):
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                if not TABLE_RULE.fullmatch(lines[i].strip()):
                    rows.append(cells(lines[i]))
                i += 1
            head, *body = rows
            out.append("<table><thead><tr>" + "".join(f"<th>{c}</th>" for c in head) + "</tr></thead><tbody>"
                       + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in body)
                       + "</tbody></table>")
        elif BULLET.fullmatch(line) or NUMBERED.fullmatch(line):
            pattern, tag = (BULLET, "ul") if BULLET.fullmatch(line) else (NUMBERED, "ol")
            items = []
            while i < len(lines) and pattern.fullmatch(lines[i]):
                items.append(f"<li>{inline(pattern.fullmatch(lines[i])[1])}</li>")
                i += 1
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
        else:
            paragraph = []
            while i < len(lines) and paragraph_line(lines[i]):
                paragraph.append(inline(lines[i]))
                i += 1
            out.append("<p>" + "<br>".join(paragraph) + "</p>")
    return "".join(out)
