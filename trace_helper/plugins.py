"""Three minimal plugins used in the analysis to probe each extension point.

* :func:`plugin_insert_before_rule` -- ruler.before: a new core rule that
  mutates *state before block parsing* (one extra source line).
* :func:`plugin_replace_rule` -- ruler.at: swaps the ``emphasis`` inline rule
  for a no-op, showing that ``at`` also resets the rule's ``alt`` options.
* :func:`plugin_token_only` -- parser-agnostic: post-processes the token stream
  inside the ``text_join`` slot; it never sees state or source.

The plugins deliberately tag ``token.meta`` / ``env`` so the tests can assert
*which phase's state changed*, rather than comparing rendered HTML.
"""

from __future__ import annotations

from typing import Any

from markdown_it import MarkdownIt

_MARK_LINE = "[inserted-by-trace-plugin]\n"


def plugin_insert_before_rule(md: MarkdownIt) -> None:
    """Insert a core rule before ``block``.

    It rewrites ``StateCore.src`` and bumps an ``env`` counter, so the block
    State built by the following ``block`` rule sees an extra line and all
    block maps shift by one.
    """

    def _prepend_line(state: Any) -> None:
        state.src = _MARK_LINE + state.src
        state.env["insert_count"] = state.env.get("insert_count", 0) + 1

    md.core.ruler.before("block", "trace_prepend_line", _prepend_line)


def plugin_replace_rule(md: MarkdownIt) -> None:
    """Replace the inline ``emphasis`` tokenizer with a rule that never fires.

    ``*``/``_`` then fall through to the text rule: em/strong open/close
    tokens are never produced.  ``Ruler.at`` keeps the rule name/position but
    installs a fresh (empty) ``alt`` list.
    """

    def _disabled_emphasis(state: Any, silent: bool) -> bool:
        return False

    md.inline.ruler.at("emphasis", _disabled_emphasis)


def plugin_token_only(md: MarkdownIt) -> None:
    """Core rule after ``text_join`` that edits tokens, not state/source.

    Appending a marker to every text token proves the plugin consumes the final
    token stream; it cannot influence delimiter pairing (already finished) or
    block maps (already assigned).
    """

    def _annotate_text(state: Any) -> None:
        for block_token in state.tokens:
            if block_token.type != "inline":
                continue
            for child in block_token.children or []:
                if child.type in ("text", "code_inline"):
                    child.meta["touched_by"] = "token_only"

    md.core.ruler.after("text_join", "trace_annotate_text", _annotate_text)
