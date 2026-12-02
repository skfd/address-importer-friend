"""Fail when a published GitHub Pages tree links to a page it doesn't contain.

    python scripts/check_site_links.py ../<city>-address-import/docs

Checks the files git would publish (tracked plus untracked-but-not-ignored),
so a gitignored local folder neither counts as a page nor as a link target.
Every href/src in those .html files must resolve to one of them. A
root-relative link ("/osm/orphans") counts as broken too: under a project
Pages site it leaves the /<repo>/ subpath. External links are not fetched.
Exit code 1 lists the dead links, grouped.
"""
from __future__ import annotations

import collections
import posixpath
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

_LINK_RE = re.compile(r"""\b(?:href|src)\s*=\s*(["'])([^"']*)\1""")
_SKIP = ("http://", "https://", "//", "mailto:", "javascript:", "data:", "#")


def published_files(root: Path) -> set[str]:
    out = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root, capture_output=True, check=True,
    ).stdout.decode("utf-8")
    return {f for f in out.split("\0") if f}


def dead_links(root: Path) -> dict[str, list[str]]:
    files = published_files(root)
    dirs = {posixpath.dirname(f) for f in files}
    dead: dict[str, list[str]] = collections.defaultdict(list)
    for page in sorted(f for f in files if f.endswith(".html")):
        html = (root / page).read_text(encoding="utf-8", errors="replace")
        here = posixpath.dirname(page)
        for m in _LINK_RE.finditer(html):
            link = m.group(2).strip()
            if not link or link.startswith(_SKIP) or "${" in link or "{{" in link:
                continue
            if link.startswith("/"):
                dead[link].append(page)
                continue
            target = posixpath.normpath(posixpath.join(here, unquote(urlsplit(link).path)))
            if target == ".":
                target = ""
            if target in files:
                continue
            index = posixpath.join(target, "index.html") if target else "index.html"
            if (target in dirs or target == "") and index in files:
                continue
            dead[link].append(page)
    return dead


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    root = Path(argv[0]).resolve()
    dead = dead_links(root)
    if not dead:
        print(f"ok: no dead internal links under {root}")
        return 0
    for link, pages in sorted(dead.items(), key=lambda kv: -len(kv[1])):
        more = f" (+{len(pages) - 2} more)" if len(pages) > 2 else ""
        print(f"{len(pages):5}  {link}  <- {', '.join(pages[:2])}{more}")
    print(f"{len(dead)} dead link(s) under {root}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
