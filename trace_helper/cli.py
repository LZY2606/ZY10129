"""Command line: trace ``sample.md`` (or a given path) and emit stable JSONL.

Examples::

    python -m trace_helper                  # trace trace_helper/sample.md
    python -m trace_helper path/to/doc.md -o trace.jsonl
    python -m trace_helper --chain core    # only show core events
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from markdown_it import MarkdownIt

from trace_helper.tracer import Tracer

_DEFAULT_SAMPLE = Path(__file__).with_name("sample.md")


def build_trace(path: Path, chain: str | None = None) -> list[dict]:
    md = MarkdownIt("commonmark")
    tracer = Tracer(md)
    md.parse(path.read_text(encoding="utf-8"))
    events = tracer.events
    tracer.detach()
    if chain:
        events = tracer.filter(chain)
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path", nargs="?", type=Path, default=_DEFAULT_SAMPLE,
        help="Markdown file (defaults to trace_helper/sample.md)",
    )
    parser.add_argument("-o", "--output", type=Path, default=None)
    parser.add_argument(
        "--chain", default=None,
        help="filter to one chain: core|block|inline|inline2|...",
    )
    args = parser.parse_args(argv)

    events = build_trace(args.path, args.chain)
    text = "\n".join(
        json.dumps(event, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        for event in events
    )
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
