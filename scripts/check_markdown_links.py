#!/usr/bin/env python3
"""Check repository-local Markdown targets without a network dependency."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit


def slug(text):
    text = re.sub(r"[^\w\s-]", "", text.lower().replace("`", ""))
    return re.sub(r"\s", "-", text.strip())


def check(root):
    names = subprocess.check_output(
        ['git', '-C', str(root), 'ls-files', '--cached', '--others', '--exclude-standard'], text=True,
    ).splitlines()
    errors = []
    for name in sorted(set(names)):
        source = root / name
        if source.suffix.lower() != '.md' or not source.is_file():
            continue
        for number, line in enumerate(source.read_text().splitlines(), 1):
            for match in re.finditer(r'\[[^\]]*\]\(([^)]+)\)', line):
                link = match.group(1).strip().strip('<>')
                parsed = urlsplit(link)
                if parsed.scheme or parsed.netloc:
                    continue
                target = source.parent / unquote(parsed.path) if parsed.path else source
                if not target.exists():
                    errors.append(f'{name}:{number}: missing {link}')
                elif parsed.fragment and target.is_file() and target.suffix.lower() == '.md':
                    headings = {slug(m.group(1)) for m in re.finditer(r'^#{1,6}\s+(.+)$', target.read_text(), re.M)}
                    anchors = set(re.findall(r'<a\s+id=[\"\x27]([^\"\x27]+)', target.read_text()))
                    if unquote(parsed.fragment) not in headings | anchors:
                        errors.append(f'{name}:{number}: missing heading {link}')
    return errors


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    errors = check(args.root.resolve())
    print('\n'.join(errors) if errors else 'Local Markdown links passed.')
    sys.exit(bool(errors))
