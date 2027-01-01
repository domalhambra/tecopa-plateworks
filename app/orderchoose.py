"""Choose an order's size from its preview, writing only top-level `size`,
`orientation` and `gap` into order.toml and keeping every other line."""
from __future__ import annotations

import json
import os
import re

from app import order as od
from app.order import OrderError
from app.tables import require

_KEY_RE = re.compile(r"\s*(size|orientation|gap)\s*=")


def choose(folder: str, key: str) -> str:
    """Write the preview's lines for size `key` into order.toml. Return a report."""
    folder = os.path.abspath(os.path.expanduser(folder))
    od.refuse_inside_repo(folder)
    path = os.path.join(folder, "work", "preview", "preview.json")
    require(os.path.isfile(path),
            "Run the preview first: work/preview/preview.json is missing.", OrderError)
    with open(path, encoding="utf-8") as f:
        sizes: list[dict[str, object]] = json.load(f).get("sizes", [])
    entry = next((e for e in sizes if e.get("key") == key), None)
    require(entry is not None, f"The preview has no size '{key}'. It has "
            f"{', '.join(str(e.get('key', '?')) for e in sizes)}.", OrderError)
    assert entry is not None
    why = " ".join(str(entry.get("why", "")).split()).rstrip(".")
    require(entry.get("offered"), f"{key} is not offered: {why}.", OrderError)

    new_lines = [f'size = "{entry["key"]}"', f'orientation = "{entry["orientation"]}"']
    if int(str(entry.get("panels", 1))) > 1:
        new_lines.append(f'gap = {float(str(entry["gap"])):g}')
    toml = os.path.join(folder, "order.toml")
    with open(toml, encoding="utf-8") as f:
        before = f.read()
    lines = before.splitlines()
    cut = next((i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines))
    head = [line for line in lines[:cut] if not _KEY_RE.match(line)]
    tmp = toml + ".choose-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(head + new_lines + lines[cut:]) + "\n")
    os.replace(tmp, toml)
    try:
        od.load(folder)
    except OrderError:
        with open(toml, "w", encoding="utf-8") as f:
            f.write(before)
        raise
    return (f"Chose {entry['key']}, {entry['orientation']}. order.toml now has:\n"
            + "\n".join(f"    {line}" for line in new_lines) + "\n")
