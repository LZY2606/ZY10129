"""Stable JSON execution tracer for markdown-it-py core/block/inline stages.

The tracer installs temporary wrappers on *one* ``MarkdownIt`` instance:

* every function returned by ``ruler.getRules(...)`` (including the named alt
  chains used for silent paragraph/list/blockquote termination probes) is
  substituted with an event-recording wrapper - ``Rule.fn`` and ``alt`` lists
  themselves are never modified;
* the ``core.process`` / ``block.tokenize`` / ``inline.tokenize`` /
  ``inline.parse`` methods are wrapped to record stage entry/exit.

Recorded stages, in execution order:

* ``parse_start`` / ``parse_end`` - one core parse (including nested parses)
* ``core`` / ``core_done`` - a core ruler rule
* ``block_enter`` / ``block_exit`` - a block ``tokenize`` nesting level
* ``block_rule`` - one block ruler rule attempt (silent probe or generating)
* ``inline_enter`` / ``inline_exit`` - an inline tokenize (includes the
  recursive tokenize calls used for link labels)
* ``inline_rule`` - one inline ruler rule attempt
* ``inline2`` - one ruler2 post-processing rule (balance_pairs, emphasis, ...)

Nothing is stored in module globals while tracing and an ordinary parse on an
untraced instance (or after :meth:`Tracer.uninstall`) touches no tracer state.
The serialized output contains only rule names, token indices, source lines
and plain data - never object addresses.
"""

from __future__ import annotations

import copy
import json
import types
from collections.abc import Callable, MutableMapping, Sequence
from typing import TYPE_CHECKING, Any

from markdown_it import MarkdownIt
from markdown_it.token import Token

if TYPE_CHECKING:
    from markdown_it.rules_block.state_block import StateBlock
    from markdown_it.rules_core.state_core import StateCore
    from markdown_it.rules_inline.state_inline import StateInline

#: Short analysis document covering lazy continuation, nested quotes, lists,
#: emphasis, backticks, entities and a reference link/definition.
DOCUMENT = """# Title `code` &amp; ref

> Outer *em **strong***
>lazy `x &amp; y` [label]
>
>> Inner quote

- one *a*
  1. nested `c`
  2. [label][label]
- two

[label]: /url "T"
"""


def source_lines(src: str) -> list[str]:
    """Return the logical source lines used by ``Token.map`` indices."""
    lines = src.split("\n")
    # A final newline produces a trailing "" that is not a block line
    # (StateBlock appends a fake sentinel but counts bMarks minus one).
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return lines


def token_summary(token: Token, idx: int | None = None) -> dict[str, Any]:
    """JSON-safe view of one token: data only, no addresses."""
    summary: dict[str, Any] = {
        "type": token.type,
        "tag": token.tag,
        "nesting": token.nesting,
        "level": token.level,
        "block": token.block,
        "hidden": token.hidden,
    }
    if idx is not None:
        summary["idx"] = idx
    if token.map is not None:
        summary["map"] = list(token.map)
    if token.markup:
        summary["markup"] = token.markup
    if token.info:
        summary["info"] = token.info
    if token.content:
        summary["content"] = token.content
    if token.attrs:
        summary["attrs"] = dict(token.attrs)
    if token.meta:
        summary["meta"] = _jsonable(token.meta)
    if token.children is not None:
        summary["children"] = len(token.children)
    return summary


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return repr(value)


def _summarize_tokens(tokens: Sequence[Token]) -> list[dict[str, Any]]:
    return [token_summary(token, idx) for idx, token in enumerate(tokens)]


def _delimiter_snapshot(state: StateInline) -> list[dict[str, Any]]:
    return [
        {
            "marker": chr(delim.marker),
            "open": delim.open,
            "close": delim.close,
            "end": delim.end,
            "token": delim.token,
            "length": delim.length,
        }
        for delim in state.delimiters
    ]


class Tracer:
    """Instrument *one* MarkdownIt instance and collect execution events.

    :param md: the parser instance to instrument
    :param record_silent: also record lookahead (``silent=True``) rule
        attempts.  Defaults to True because the silent probes are exactly how
        paragraph/list/blockquote alt-chains drive the state.
    :param token_snapshots: core rule names whose ``core_done`` event carries
        a full block-token summary.  Defaults capture the state right after
        block tokenization and after inline post-processing.
    """

    def __init__(
        self,
        md: MarkdownIt,
        *,
        record_silent: bool = True,
        token_snapshots: Sequence[str] = ("block", "text_join"),
    ) -> None:
        self.md = md
        self.record_silent = record_silent
        self.token_snapshots = tuple(token_snapshots)
        self.events: list[dict[str, Any]] = []
        self._run_seq = 0
        self._block_depth = -1
        self._inline_depth = -1
        self._installed = False
        self._bound_get_rules: list[tuple[Any, Any]] = []
        self.install()

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def install(self) -> None:
        if self._installed:
            return
        self._wrap_core_process()
        self._wrap_block()
        self._wrap_inline()
        self._installed = True

    def uninstall(self) -> None:
        """Restore every wrapped component on the instrumented instance."""
        if not self._installed:
            return
        for ruler, original in self._bound_get_rules:
            ruler.getRules = original  # type: ignore[method-assign]
        self.md.core.process = types.MethodType(
            self._orig_process.__func__, self.md.core
        )
        self.md.block.tokenize = types.MethodType(
            self._orig_block_tokenize.__func__, self.md.block
        )
        self.md.inline.tokenize = types.MethodType(
            self._orig_inline_tokenize.__func__, self.md.inline
        )
        self.md.inline.parse = types.MethodType(
            self._orig_inline_parse.__func__, self.md.inline
        )
        self._bound_get_rules = []
        self._installed = False

    # ------------------------------------------------------------------ #
    # generic rule-chain wrapping: substitute wrappers in getRules output
    # without touching Rule.fn / Rule.alt (so cached alt chains stay valid)
    # ------------------------------------------------------------------ #
    def _wrap_ruler(
        self,
        ruler: Any,
        wrap: Callable[[str, Any], Any],
    ) -> dict[Any, Any]:
        name_by_fn: dict[Any, str] = {
            rule.fn: rule.name for rule in ruler.__rules__
        }
        mapping: dict[Any, Any] = {
            fn: wrap(name, fn) for fn, name in name_by_fn.items()
        }
        original_get_rules = ruler.getRules

        def get_rules(chain_name: str = "") -> list[Any]:
            chain: list[Any] = []
            for fn in original_get_rules(chain_name):
                if fn not in mapping:
                    # a rule registered after this tracer was installed
                    name = next(
                        (
                            rule.name
                            for rule in ruler.__rules__
                            if rule.fn is fn
                        ),
                        getattr(fn, "__name__", "plugin_rule"),
                    )
                    mapping[fn] = wrap(name, fn)
                    name_by_fn[fn] = name
                chain.append(mapping[fn])
            return chain

        ruler.getRules = get_rules  # type: ignore[method-assign]
        self._bound_get_rules.append((ruler, original_get_rules))
        return mapping

    @staticmethod
    def _env_summary(env: MutableMapping[str, Any]) -> dict[str, Any]:
        summary: dict[str, Any] = {"keys": sorted(env.keys())}
        if "references" in env:
            refs = env["references"]
            summary["references"] = {
                label: {
                    "href": ref["href"],
                    "title": ref["title"],
                    "map": list(ref["map"]),
                }
                for label, ref in refs.items()
            }
        return summary

    # ------------------------------------------------------------------ #
    # core stage
    # ------------------------------------------------------------------ #
    def _wrap_core_process(self) -> None:
        self._wrap_ruler(self.md.core.ruler, self._wrap_core_rule)
        self._orig_process = self.md.core.process

        def process(state: StateCore) -> None:
            self._run_seq += 1
            run_id = self._run_seq
            self.events.append(
                {
                    "stage": "parse_start",
                    "run": run_id,
                    "inline_mode": state.inlineMode,
                    "env_keys": sorted(state.env.keys()),
                }
            )
            for wrapped in self.md.core.ruler.getRules(""):
                wrapped(state)
            self.events.append(
                {
                    "stage": "parse_end",
                    "run": run_id,
                    "tokens": len(state.tokens),
                    "env": self._env_summary(state.env),
                }
            )

        self.md.core.process = process  # type: ignore[method-assign]

    def _wrap_core_rule(self, name: str, original: Any) -> Any:
        def wrapped(state: StateCore) -> None:
            self.events.append(
                {"stage": "core", "rule": name, "tokens_before": len(state.tokens)}
            )
            original(state)
            event: dict[str, Any] = {
                "stage": "core_done",
                "rule": name,
                "tokens_after": len(state.tokens),
            }
            if name in self.token_snapshots:
                event["tokens"] = _summarize_tokens(state.tokens)
            self.events.append(event)

        wrapped._trace_original = original  # type: ignore[attr-defined]
        return wrapped

    # ------------------------------------------------------------------ #
    # block stage
    # ------------------------------------------------------------------ #
    def _wrap_block(self) -> None:
        self._wrap_ruler(self.md.block.ruler, self._wrap_block_rule)
        self._orig_block_tokenize = self.md.block.tokenize

        def tokenize(state: StateBlock, startLine: int, endLine: int) -> None:
            # the original loop body but wrapped rules come from getRules
            self._block_depth += 1
            depth = self._block_depth
            self.events.append(
                {
                    "stage": "block_enter",
                    "depth": depth,
                    "start_line": startLine,
                    "end_line": endLine,
                    "blk_indent": state.blkIndent,
                }
            )
            rules = self.md.block.ruler.getRules("")
            line = startLine
            max_nesting = state.md.options.maxNesting
            has_empty_lines = False
            while line < endLine:
                state.line = line = state.skipEmptyLines(line)
                if line >= endLine:
                    break
                if state.sCount[line] < state.blkIndent:
                    break
                if state.level >= max_nesting:
                    state.line = endLine
                    break
                for rule in rules:
                    if rule(state, line, endLine, False):
                        break
                state.tight = not has_empty_lines
                line = state.line
                if (line - 1) < endLine and state.isEmpty(line - 1):
                    has_empty_lines = True
                if line < endLine and state.isEmpty(line):
                    has_empty_lines = True
                    line += 1
                    state.line = line
            self.events.append(
                {
                    "stage": "block_exit",
                    "depth": depth,
                    "state_line": state.line,
                    "tokens": len(state.tokens),
                }
            )
            self._block_depth -= 1

        self.md.block.tokenize = tokenize  # type: ignore[method-assign]

    def _wrap_block_rule(self, name: str, original: Any) -> Any:
        def wrapped(
            state: StateBlock, startLine: int, endLine: int, silent: bool
        ) -> bool:
            if silent and not self.record_silent:
                return original(state, startLine, endLine, silent)
            event: dict[str, Any] = {
                "stage": "block_rule",
                "rule": name,
                "line": startLine,
                "end_line": endLine,
                "silent": silent,
                "blk_indent": state.blkIndent,
                "parent": state.parentType,
            }
            before = len(state.tokens)
            matched = original(state, startLine, endLine, silent)
            event["matched"] = matched
            event["tokens_added"] = len(state.tokens) - before
            if matched and not silent:
                event["state_line_after"] = state.line
                event["added"] = _summarize_tokens(state.tokens[before:])
            self.events.append(event)
            return matched

        wrapped._trace_original = original  # type: ignore[attr-defined]
        return wrapped

    # ------------------------------------------------------------------ #
    # inline stage
    # ------------------------------------------------------------------ #
    def _wrap_inline(self) -> None:
        self._wrap_ruler(self.md.inline.ruler, self._wrap_inline_rule)
        self._orig_inline_tokenize = self.md.inline.tokenize
        self._orig_inline_parse = self.md.inline.parse

        def tokenize(state: StateInline) -> None:
            self._inline_depth += 1
            depth = self._inline_depth
            self.events.append(
                {
                    "stage": "inline_enter",
                    "depth": depth,
                    "pos": state.pos,
                    "pos_max": state.posMax,
                    "src": state.src,
                }
            )
            rules = self.md.inline.ruler.getRules("")
            end = state.posMax
            max_nesting = state.md.options["maxNesting"]
            ok = False
            while state.pos < end:
                ok = False
                if state.level < max_nesting:
                    for rule in rules:
                        ok = rule(state, False)
                        if ok:
                            break
                if ok:
                    if state.pos >= end:
                        break
                    continue
                state.append_pending(state.src[state.pos])
                state.pos += 1
            if state.pending:
                state.pushPending()
            self.events.append(
                {
                    "stage": "inline_exit",
                    "depth": depth,
                    "tokens": len(state.tokens),
                    "pending": state.pending,
                }
            )
            self._inline_depth -= 1

        self.md.inline.tokenize = tokenize  # type: ignore[method-assign]

        def parse(src: str, _md: MarkdownIt, env: dict[str, Any], tokens: list[Token]) -> list[Token]:
            from markdown_it.rules_inline.state_inline import StateInline

            state = StateInline(src, _md, env, tokens)
            tokenize(state)
            enabled_rules2 = [
                rule.fn for rule in _md.inline.ruler2.__rules__ if rule.enabled
            ]
            names = {
                rule.fn: rule.name
                for rule in _md.inline.ruler2.__rules__
                if rule.enabled
            }
            for rule2 in enabled_rules2:
                before = {
                    "tokens": len(state.tokens),
                    "delimiters": _delimiter_snapshot(state),
                }
                rule2(state)
                self.events.append(
                    {
                        "stage": "inline2",
                        "rule": names.get(rule2, getattr(rule2, "__name__", "?")),
                        "src": src,
                        "before": before,
                        "after": {
                            "tokens": len(state.tokens),
                            "delimiters": _delimiter_snapshot(state),
                        },
                        "token_stream": _summarize_tokens(state.tokens),
                    }
                )
            return state.tokens

        self.md.inline.parse = parse  # type: ignore[method-assign]

    def _wrap_inline_rule(self, name: str, original: Any) -> Any:
        def wrapped(state: StateInline, silent: bool) -> bool:
            if silent and not self.record_silent:
                return original(state, silent)
            event: dict[str, Any] = {
                "stage": "inline_rule",
                "rule": name,
                "pos": state.pos,
                "silent": silent,
            }
            before = len(state.tokens)
            matched = original(state, silent)
            event["matched"] = matched
            if matched and not silent:
                event["pos_after"] = state.pos
                event["tokens_added"] = len(state.tokens) - before
                event["pending"] = state.pending
                added = state.tokens[before:]
                if added:
                    event["added"] = _summarize_tokens(added)
            self.events.append(event)
            return matched

        wrapped._trace_original = original  # type: ignore[attr-defined]
        return wrapped

    # ------------------------------------------------------------------ #
    # output
    # ------------------------------------------------------------------ #
    def trace(self, src: str, env: MutableMapping[str, Any] | None = None) -> dict[str, Any]:
        """Parse *src* and return a stable trace dictionary (deep-copied)."""
        parse_env: MutableMapping[str, Any] = {} if env is None else env
        self.events = []
        self._run_seq = 0
        self.md.parse(src, parse_env)
        return {
            "src": src,
            "lines": source_lines(src),
            "active_rules": self.md.get_active_rules(),
            "events": copy.deepcopy(self.events),
        }

    def to_json(self, src: str, env: MutableMapping[str, Any] | None = None) -> str:
        """Stable JSON string (sorted keys, no addresses)."""
        return json.dumps(
            self.trace(src, env),
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
            default=_jsonable,
        )


# ====================================================================== #
# Three minimal plugins used by the analysis document and tests
# ====================================================================== #
def callout_before_plugin(md: MarkdownIt) -> None:
    """Insert a *new* block rule immediately before ``paragraph``.

    A line equal to ``@@!`` becomes ``callout_open/inline/callout_close``.
    Because it sits before ``paragraph`` in the default chain it changes the
    block state (``state.line`` advances and tokens are emitted), and because
    it is registered with alt chains it also terminates a paragraph that
    reaches it by lazy continuation.
    """

    def callout(state: StateBlock, startLine: int, endLine: int, silent: bool) -> bool:
        pos = state.bMarks[startLine] + state.tShift[startLine]
        maximum = state.eMarks[startLine]
        if state.src[pos:maximum] != "@@!":
            return False
        if silent:
            return True
        state.line = startLine + 1
        opening = state.push("callout_open", "div", 1)
        opening.map = [startLine, state.line]
        inline = state.push("inline", "", 0)
        inline.content = ""
        inline.map = [startLine, state.line]
        inline.children = []
        state.push("callout_close", "div", -1)
        return True

    md.block.ruler.before(
        "paragraph",
        "trace_callout",
        callout,
        {"alt": ["paragraph", "blockquote", "list"]},
    )
    md.add_render_rule("callout_open", _render_callout_open)
    md.add_render_rule("callout_close", _render_callout_close)


def _render_callout_open(self: Any, tokens: Sequence[Token], idx: int, options: Any, env: Any) -> str:
    return '<div class="callout">'


def _render_callout_close(self: Any, tokens: Sequence[Token], idx: int, options: Any, env: Any) -> str:
    return "</div>\n"


def custom_entity_plugin(md: MarkdownIt) -> None:
    """Replace the existing ``entity`` inline rule via ``ruler.at``.

    The wrapped rule adds ``&custom;`` and delegates everything else to the
    original entity rule.  ``at`` swaps the function in place (keeping
    position and enabled flag) but resets ``alt`` to ``[]``; that is
    invisible for inline rules because inline tokenize only requests the
    default ``""`` chain.
    """
    entity_rule = next(r for r in md.inline.ruler.__rules__ if r.name == "entity")
    original = entity_rule.fn

    def entity_plus(state: StateInline, silent: bool) -> bool:
        if state.src[state.pos : state.pos + 8] == "&custom;":
            if not silent:
                token = state.push("text_special", "", 0)
                token.content = "★"
                token.markup = "&custom;"
                token.info = "entity"
            state.pos += 8
            return True
        return original(state, silent)

    md.inline.ruler.at("entity", entity_plus)


def annotate_code_plugin(md: MarkdownIt) -> None:
    """Token-only plugin: core rule inserted after ``inline``.

    It performs no parsing and moves no state cursor; it annotates already
    built ``code_inline`` tokens (``meta`` and an attribute), demonstrating a
    rule that changes the token stream in core post-processing.
    """

    def annotate(state: StateCore) -> None:
        for token in state.tokens:
            if token.type != "inline" or token.children is None:
                continue
            for child in token.children:
                if child.type == "code_inline":
                    child.meta["annotated"] = True
                    child.attrSet("data-code", child.content)

    md.core.ruler.after("inline", "trace_annotate_code", annotate)


# ====================================================================== #
# Command line: print the stable JSON trace of DOCUMENT
# ====================================================================== #
def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-silent", action="store_true", help="skip silent probes")
    args = parser.parse_args()
    tracer = Tracer(MarkdownIt(), record_silent=not args.no_silent)
    print(tracer.to_json(DOCUMENT, {}))


if __name__ == "__main__":
    main()
