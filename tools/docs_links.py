#!/usr/bin/env python3
"""Check that each link in a Markdown file of the repository goes to a file that exists.

    python3 tools/docs_links.py [FOLDER]

The check reads each .md file that git holds. It follows only the links to files of the repository: a link to a web
address or to a place in the same file is not checked. It prints each broken link and ends with the exit code 1.
"""
from pathlib import Path
import re
import subprocess
import sys

LINK = re.compile(r"\]\(([^)\s]+)\)|(?:src|href)=\"([^\"]+)\"")


def broken_links(root):
    """(file, link) for each link of a Markdown file that names no file or folder of the repository."""
    files = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "*.md"], capture_output=True, text=True, check=True).stdout
    found = []
    for name in filter(None, files.split("\0")):
        for match in LINK.finditer((root / name).read_text()):
            link = (match.group(1) or match.group(2)).split("#")[0]
            if not link or re.match(r"[a-z][a-z0-9+.-]*:", link):  # a place in this file, or a web or mail address
                continue
            if not ((root / name).parent / link).exists():
                found.append((name, link))
    return found


if __name__ == "__main__":
    broken = broken_links(Path(sys.argv[1] if len(sys.argv) > 1 else "."))
    for name, link in broken:
        print(f"{name}: the link {link} goes to no file")
    print(f"result: {len(broken)} broken links")
    sys.exit(1 if broken else 0)
