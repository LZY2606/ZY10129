"""Execution tracer for the core / block / inline ruler chains.

Design goals
------------

* **No global mutable state.**  Everything collected lives on a ``Tracer``.
  Parsing with an ordinary ``MarkdownIt`` (or after :meth:`Tracer.detach`) does
  not touch this module at all.
* **Stable, address-free JSON.**  Events refer to tokens by stream/children
  index and to source by 0-based line/offset, never by ``id()`` or repr.
* **Observe, do not reimplement.**  Rules are wrapped, not replaced: the
  wrapper records state around the original function and forwards its result
  unchanged.  A bug here can therefore never alter the token stream.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable

from markdown_it import MarkdownIt
from markdown_it.token import Token

_CoreRule = Callable[..., Any]
_BlockRule = Callable[..., Any]
_InlineRule = Callable[..., Any]
_Inline2Rule = Callable[..., Any]

_MAX_CONTENT = 80


def _clip(text: str) -> tuple[str, bool]:
    if len(text) <= _MAX_CONTENT:
        return text, False
    return text[:_MAX_CONTENT] + "\u2026", True


def _jsonable(value: Any) -> Any:
    """Best-effort conversion of arbitrary ``meta`` payloads for json.dumps."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return repr(value)


def token_brief(token: Token) -> dict[str, Any]:
    """Deterministic projection of one token (no addresses)."""
    content, clipped = _clip(token.content)
    brief: dict[str, Any] = {
        "type": token.type,
        "tag": token.tag,
        "nesting": token.nesting,
        "level": token.level,
        "map": list(token.map) if token.map is not None else None,
        "markup": token.markup,
        "hidden": token.hidden,
        "block": token.block,
        "content": content,
    }
    if clipped:
        brief["content_truncated"] = True
    if token.info:
        brief["info"] = token.info
    if token.meta:
        brief["meta"] = _jsonable(token.meta)
    if token.attrs:
        brief["attrs"] = dict(token.attrs)
    return brief


def stream_brief(tokens: list[Token]) -> list[dict[str, Any]]:
    """Token summaries annotated with their flat index in ``tokens``."""
    return [
        {**token_brief(token), "index": index}
        for index, token in enumerate(tokens)
    ]


def _env_brief(env: dict[str, Any]) -> dict[str, Any]:
    brief: dict[str, Any] = {"keys": sorted(env)}
    if "references" in env:
        brief["references"] = {
            label: {
                key: value for key, value in ref.items() if key != "map"
            }
            | ({"map": list(ref["map"])} if "map" in ref else {})
            for label, ref in sorted(env["references"].items())
        }
    return brief


@dataclass(slots=True)
class _Wrapping:
    """Bookkeeping for a single wrapped ruler chain."""

    ruler: Any
    original: dict[str, Any]


class Tracer:
    """Wrap a :class:`MarkdownIt` instance and record one parse's execution.

    Usage::

        tracer = Tracer(md)
        tokens = md.parse(src)          # or md.render(src)
        tracer.to_jsonl("trace.jsonl")  # stable event stream
        tracer.detach()                 # md is byte-for-byte restored

    An instance traces exactly one parse.  Reusing it (or constructing a new
    one) keeps events isolated because nothing is stored at module scope.
    """

    def __init__(self, md: MarkdownIt) -> None:
        self.md = md
        self.events: list[dict[str, Any]] = []
        self._wrap_count = 0
        self._inline_depth = 0
        # id(children-list) -> (block token index, nesting depth)
        self._child_ctx: dict[int, tuple[int, int]] = {}

        self._core_wrap = _Wrapping(md.core.ruler, {})
        self._block_wrap = _Wrapping(md.block.ruler, {})
        self._inline_wrap = _Wrapping(md.inline.ruler, {})
        self._inline2_wrap = _Wrapping(md.inline.ruler2, {})

        self._orig_inline_parse = md.inline.parse
        self._orig_inline_tokenize = md.inline.tokenize

        self._install()

    # ------------------------------------------------------------------ #
    # installation / teardown
    # ------------------------------------------------------------------ #

    def _wrap_chain(self, wrapping: _Wrapping, factory: Callable[[str, Any], Any]) -> None:
        ruler = wrapping.ruler
        for rule in ruler.__rules__:
            wrapping.original[rule.name] = rule.fn
            rule.fn = factory(rule.name, rule.fn)
        ruler.__cache__ = None

    def _install(self) -> None:
        self._wrap_chain(self._core_wrap, self._make_core)
        self._wrap_chain(self._block_wrap, self._make_block)
        self._wrap_chain(self._inline_wrap, self._make_inline)
        self._wrap_chain(self._inline2_wrap, self._make_inline2)

        md = self.md
        md.inline.parse = self._inline_parse  # type: ignore[method-assign]
        md.inline.tokenize = self._inline_tokenize  # type: ignore[method-assign]

    def detach(self) -> None:
        """Restore every wrapped rule and monkey-patched method.

        After this call the parser behaves identically to an untraced one;
        no tracer reference remains reachable from ``md``.
        """
        for wrapping in (
            self._core_wrap,
            self._block_wrap,
            self._inline_wrap,
            self._inline2_wrap,
        ):
            ruler = wrapping.ruler
            for rule in ruler.__rules__:
                rule.fn = wrapping.original[rule.name]
            ruler.__cache__ = None
        self.md.inline.parse = self._orig_inline_parse  # type: ignore[method-assign]
        self.md.inline.tokenize = self._orig_inline_tokenize  # type: ignore[method-assign]

    # ------------------------------------------------------------------ #
    # event helpers
    # ------------------------------------------------------------------ #

    def _emit(self, event: dict[str, Any]) -> None:
        event["seq"] = len(self.events)
        self.events.append(event)

    @staticmethod
    def _delimiter_brief(state: Any) -> list[dict[str, Any]]:
        return [
            {
                "marker": chr(delim.marker),
                "length": delim.length,
                "token": delim.token,
                "end": delim.end,
                "open": delim.open,
                "close": delim.close,
            }
            for delim in state.delimiters
        ]

    @staticmethod
    def _pending_brief(state: Any) -> dict[str, Any]:
        return {"length": len(state.pending), "level": state.pendingLevel}

    # ------------------------------------------------------------------ #
    # core chain
    # ------------------------------------------------------------------ #

    def _make_core(self, name: str, original: _CoreRule) -> _CoreRule:
        def wrapper(state: Any) -> None:
            before = len(state.tokens)
            original(state)
            event: dict[str, Any] = {
                "chain": "core",
                "rule": name,
                "tokens_before": before,
                "tokens_after": len(state.tokens),
                "src_lines": state.src.count("\n") + (0 if state.src.endswith("\n") else 1),
                "env": _env_brief(state.env),
            }
            if name == "normalize":
                event["normalized_src"] = state.src
            if state.tokens:
                event["block_tokens"] = stream_brief(state.tokens)
            if name in ("block", "inline"):
                # Map every inline container's children list to its block index.
                # Block rules already allocate the (empty) children list, so the
                # mapping exists *before* the inline core rule invokes
                # md.inline.parse; nested link tokenization reuses the same list.
                for index, token in enumerate(state.tokens):
                    if token.type == "inline" and token.children is not None:
                        self._child_ctx.setdefault(
                            id(token.children), (index, self._inline_depth)
                        )
            self._emit(event)

        return wrapper

    # ------------------------------------------------------------------ #
    # block chain
    # ------------------------------------------------------------------ #

    def _make_block(self, name: str, original: _BlockRule) -> _BlockRule:
        def wrapper(
            state: Any, start_line: int, end_line: int, silent: bool
        ) -> bool:
            line_before = state.line
            level_before = state.level
            tokens_before = len(state.tokens)
            matched = original(state, start_line, end_line, silent)
            event: dict[str, Any] = {
                "chain": "block" if not silent else "block_probe",
                "rule": name,
                "matched": bool(matched),
                "silent": silent,
                "start_line": start_line,
                "end_line_hint": end_line,
                "line_before": line_before,
                "line_after": state.line,
                "level_before": level_before,
                "level_after": state.level,
                "parent_type": state.parentType,
            }
            if matched and not silent:
                appended = state.tokens[tokens_before:]
                event["appended"] = [
                    {
                        **token_brief(token),
                        "index": tokens_before + offset,
                    }
                    for offset, token in enumerate(appended)
                ]
            self._emit(event)
            return matched

        return wrapper

    # ------------------------------------------------------------------ #
    # inline chain (ruler: tokenize, ruler2: post-processing)
    # ------------------------------------------------------------------ #

    def _make_inline(self, name: str, original: _InlineRule) -> _InlineRule:
        def wrapper(state: Any, silent: bool) -> bool:
            pos_before = state.pos
            matched = original(state, silent)
            if not matched:
                return False
            block_index, _ = self._child_ctx.get(
                id(state.tokens), (-1, self._inline_depth)
            )
            self._emit(
                {
                    "chain": "inline",
                    "rule": name,
                    "silent": silent,
                    "block_index": block_index,
                    "depth": self._inline_depth,
                    "pos_before": pos_before,
                    "pos_after": state.pos,
                    "level": state.level,
                    "pending": self._pending_brief(state),
                    "token_count": len(state.tokens),
                }
            )
            return True

        return wrapper

    def _make_inline2(self, name: str, original: _Inline2Rule) -> _Inline2Rule:
        def wrapper(state: Any) -> None:
            before = len(state.tokens)
            original(state)
            block_index, _ = self._child_ctx.get(
                id(state.tokens), (-1, self._inline_depth)
            )
            event: dict[str, Any] = {
                "chain": "inline2",
                "rule": name,
                "block_index": block_index,
                "tokens_before": before,
                "tokens_after": len(state.tokens),
            }
            if name in ("balance_pairs", "emphasis", "strikethrough"):
                event["delimiters"] = self._delimiter_brief(state)
            if name in ("fragments_join", "emphasis", "strikethrough"):
                event["tokens"] = stream_brief(state.tokens)
            self._emit(event)

        return wrapper

    # ------------------------------------------------------------------ #
    # ParserInline method wrappers (milestones around ruler / ruler2)
    # ------------------------------------------------------------------ #

    def _inline_tokenize(self, state: Any) -> None:
        """Milestones: pending+d delimiters after ruler, before ruler2.

        ``state.tokens`` is the (possibly nested link's) children list, so the
        same id->block-index map resolves its provenance.
        """
        block_index, _ = self._child_ctx.get(
            id(state.tokens), (-1, self._inline_depth)
        )
        self._inline_depth += 1
        try:
            self._orig_inline_tokenize(state)
        finally:
            self._inline_depth -= 1
        self._emit(
            {
                "chain": "inline_tokenized",
                "block_index": block_index,
                "depth": self._inline_depth + 1,
                "pending_flushed": not state.pending,
                "pos": state.pos,
                "delimiters": self._delimiter_brief(state),
                "tokens": stream_brief(state.tokens),
            }
        )

    def _inline_parse(
        self, src: str, md: MarkdownIt, env: dict[str, Any], tokens: list[Token]
    ) -> list[Token]:
        block_index, _ = self._child_ctx.get(id(tokens), (-1, self._inline_depth))
        self._emit(
            {
                "chain": "inline_start",
                "block_index": block_index,
                "depth": self._inline_depth,
                "src": src,
                "src_newlines": [index for index, ch in enumerate(src) if ch == "\n"],
            }
        )
        result = self._orig_inline_parse(src, md, env, tokens)
        self._emit(
            {
                "chain": "inline_done",
                "block_index": block_index,
                "depth": self._inline_depth,
                "children": stream_brief(tokens),
            }
        )
        return result

    # ------------------------------------------------------------------ #
    # output / convenience queries
    # ------------------------------------------------------------------ #

    def filter(self, chain: str) -> list[dict[str, Any]]:
        """Return events belonging to one chain (``core``/``block``/...)."""
        return [event for event in self.events if event["chain"] == chain]

    def core_state(self, rule: str) -> dict[str, Any]:
        """The post-rule core event (snapshot) for ``rule``.

        The two milestone snapshots used in the analysis are
        ``core_state("block")`` and ``core_state("text_join")``.
        """
        matches = [
            event for event in self.events
            if event["chain"] == "core" and event["rule"] == rule
        ]
        if not matches:
            raise KeyError(f"core rule {rule!r} did not run")
        return matches[-1]

    def to_jsonl(self) -> str:
        """Stable JSON Lines text: ``sort_keys`` + fixed separators."""
        return "\n".join(
            json.dumps(event, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            for event in self.events
        )

    def dump_jsonl(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self.to_jsonl() + "\n")
