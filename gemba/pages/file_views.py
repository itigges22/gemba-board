"""How the Code page shows a file that is not plain text: a picture, a PDF, a Word document or a slide deck.

The page shows a picture and a PDF from the bytes of the file (project_routes.py, code_raw). The board changes a
Word document and a slide deck to simple HTML here: the text with its headings, without the layout and the pictures.
"""
import html
import io
from pathlib import PurePosixPath
import re
from xml.etree import ElementTree
import zipfile

# The ending of a file name, the kind of view and the media type that the browser gets.
KINDS = {
    ".png": ("image", "image/png"), ".jpg": ("image", "image/jpeg"), ".jpeg": ("image", "image/jpeg"),
    ".gif": ("image", "image/gif"), ".webp": ("image", "image/webp"), ".avif": ("image", "image/avif"),
    ".bmp": ("image", "image/bmp"), ".ico": ("image", "image/x-icon"), ".svg": ("image", "image/svg+xml"),
    ".pdf": ("pdf", "application/pdf"),
    ".docx": ("document", ""), ".pptx": ("document", ""),
}
PART_LIMIT = 20 * 1024 * 1024  # the board reads a part of a document up to this size when it is unpacked
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
DRAWING = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
CANNOT_READ = "<p>The board cannot read this document.</p>"


def kind_of(path):
    """("image" | "pdf" | "document" | "text", the media type or "") for the name of a file."""
    return KINDS.get(PurePosixPath(path).suffix.lower(), ("text", ""))


def part(archive, name):
    """One XML part of a document. A part that is too large when it is unpacked is refused."""
    if archive.getinfo(name).file_size > PART_LIMIT:
        raise ValueError("part too large")
    return ElementTree.fromstring(archive.read(name))


def word_html(archive):
    """Each paragraph of a Word document. A paragraph with a heading style is a heading."""
    out = []
    for paragraph in part(archive, "word/document.xml").iter(WORD + "p"):
        text = html.escape("".join(run.text or "" for run in paragraph.iter(WORD + "t")))
        style = paragraph.find(f"{WORD}pPr/{WORD}pStyle")
        name = style.get(WORD + "val", "") if style is not None else ""
        if not text.strip():
            continue
        level = re.fullmatch(r"Heading([1-6])", name)
        if level or name == "Title":
            tag = f"h{min(int(level.group(1)) + 1, 5)}" if level else "h2"
            out.append(f"<{tag}>{text}</{tag}>")
        else:
            out.append(f"<p>{text}</p>")
    return "".join(out)


def slides_html(archive):
    """The text of each slide of a slide deck, in the order of the slides."""
    numbers = sorted(int(found.group(1)) for found in (re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)
                                                         for name in archive.namelist()) if found)
    out = []
    for number in numbers:
        out.append(f"<h3>Slide {number}</h3>")
        for paragraph in part(archive, f"ppt/slides/slide{number}.xml").iter(DRAWING + "p"):
            text = html.escape("".join(run.text or "" for run in paragraph.iter(DRAWING + "t")))
            if text.strip():
                out.append(f"<p>{text}</p>")
    return "".join(out)


def document_html(path, data):
    """A Word document or a slide deck as safe HTML: all text of the file is escaped."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return (word_html if path.lower().endswith(".docx") else slides_html)(archive) or "<p>The document has no text.</p>"
    except (zipfile.BadZipFile, KeyError, ValueError, ElementTree.ParseError):
        return CANNOT_READ
