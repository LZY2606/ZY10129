"""Precise tests for trace_helper: execution phases, two milestones, plugins.

These tests deliberately assert on small, exact projections of the trace
(rule order, a handful of token indices and source lines) instead of pinning
the whole token dump.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from markdown_it import MarkdownIt

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trace_helper import Tracer
from trace_helper.plugins import (
    plugin_insert_before_rule,
    plugin_replace_rule,
    plugin_token_only,
)

SAMPLE = Path(__file__).resolve().parent.parent / "trace_helper" / "sample.md"


@pytest.fixture()
def src() -> str:
    return SAMPLE.read_text(encoding="utf-8")


@pytest.fixture()
def traced(src: str):
    md = MarkdownIt("commonmark")
    tracer = Tracer(md)
    tokens = md.parse(src)
    return md, tracer, tokens


def test_core_phase_order(traced):
    md, tracer, tokens = traced
    core = [(e["rule"]) for e in tracer.filter("core")]
    assert core == ["normalize", "block", "inline", "text_join"]
    # only four rules fire under the commonmark preset (linkify/etc disabled)
    assert len(core) == len(set(e["seq"] for e in tracer.filter("core")))
    # events are globally ordered
    seqs = [e["seq"] for e in tracer.events]
    assert seqs == sorted(seqs)


def test_milestone_one_block_tokens_and_reference_env(traced):
    """Milestone 1: after the block rule, references exist in env and the
    block stream has the nested quote structure with half-open maps."""
    md, tracer, tokens = traced
    after_block = tracer.core_state("block")

    # the reference definition produces no token but lands in env
    assert after_block["env"]["keys"] == ["references"]
    assert after_block["env"]["references"] == {
        "EX": {
            "href": "https://example.com",
            "title": "Example",
            "map": [2, 3],
        }
    }

    bt = {t["index"]: t for t in after_block["block_tokens"]}
    # half-open: heading occupies source line 0 only
    assert bt[0]["type"] == "heading_open" and bt[0]["map"] == [0, 1]
    assert bt[1]["type"] == "inline" and bt[1]["map"] == [0, 1]
    # nested quote; lazy line 6 is absorbed, map end is exclusive (7)
    assert bt[3]["type"] == "blockquote_open" and bt[3]["map"] == [4, 7]
    assert bt[7]["type"] == "blockquote_open" and bt[7]["map"] == [5, 7]
    assert bt[8]["type"] == "paragraph_open" and bt[8]["map"] == [5, 7]
    # tight list: paragraph open/close hidden, inline itself is not
    assert bt[15]["type"] == "paragraph_open" and bt[15]["hidden"] is True
    assert bt[16]["type"] == "inline" and bt[16]["hidden"] is False


def test_milestone_two_emphasis_pairing_and_join(traced):
    """Milestone 2: for the nested-quote paragraph (block index 9), the ruler
    leaves four '*' delimiter text tokens, balance_pairs links them, emphasis
    rewrites tokens, and fragments_join re-levels and merges text."""
    md, tracer, tokens = traced

    tokenized = [
        e for e in tracer.filter("inline_tokenized") if e["block_index"] == 9
    ]
    assert len(tokenized) == 1
    delims = [(d["marker"], d["token"], d["open"], d["close"]) for d in tokenized[0]["delimiters"]]
    assert delims == [
        ("*", 1, True, False),
        ("*", 2, True, False),
        ("*", 4, False, True),
        ("*", 5, False, True),
    ]
    pre_types = [t["type"] for t in tokenized[0]["tokens"]]
    assert pre_types[1] == "text" and pre_types[2] == "text"  # markers as text

    pairs = [
        e for e in tracer.filter("inline2")
        if e["block_index"] == 9 and e["rule"] == "balance_pairs"
    ]
    ends = {d["token"]: d["end"] for d in pairs[0]["delimiters"]}
    assert ends == {1: 3, 2: 2, 4: -1, 5: -1}

    join = [
        e for e in tracer.filter("inline2")
        if e["block_index"] == 9 and e["rule"] == "fragments_join"
    ]
    final = [(t["type"], t["level"]) for t in join[0]["tokens"]]
    assert final == [
        ("text", 0),
        ("strong_open", 0),
        ("text", 1),
        ("strong_close", 0),
        ("text", 0),
        ("softbreak", 0),
        ("text", 0),
    ]


def test_inline_tokens_have_no_map_but_inherit_container_range(traced):
    """Source-range limit: inline tokens carry no map; their range can only be
    approximated via the enclosing block inline token, and list markers / the
    lazy continuation split are not locatable from token data alone."""
    md, tracer, tokens = traced
    inline_block = tokens[21]
    assert inline_block.type == "inline" and inline_block.map == [9, 11]
    em_open = next(t for t in inline_block.children if t.type == "em_open")
    assert em_open.map is None
    # not even the raw content preserves where line 10 began:
    joined = "".join(t.content for t in inline_block.children)
    assert "second *em* item\nwrapped lazy line" != joined
    assert "\n" not in joined  # softbreak token replaced the newline
    softbreak = next(t for t in inline_block.children if t.type == "softbreak")
    assert softbreak.markup == "" and softbreak.map is None


def test_entity_becomes_text_special_before_text_join(traced):
    md, tracer, tokens = traced
    # immediately after inline parsing (milestone) the entity is text_special
    done = [e for e in tracer.filter("inline_done") if e["block_index"] == 5][0]
    kinds = [(t["type"], t["content"]) for t in done["children"]]
    assert ("text_special", "&") in kinds
    # core text_join later converts it and merges neighbours
    para_inline = tokens[5]
    assert [t.type for t in para_inline.children] == ["text", "code_inline", "text"]
    assert para_inline.children[2].content == " & line"


def test_json_is_stable_and_address_free(traced):
    md, tracer, tokens = traced
    first = tracer.to_jsonl()
    # deterministic across a fresh tracer over the same input
    md2 = MarkdownIt("commonmark")
    t2 = Tracer(md2)
    md2.parse(SAMPLE.read_text(encoding="utf-8"))
    second = t2.to_jsonl()
    t2.detach()
    assert first == second
    for line in first.splitlines():
        event = json.loads(line)  # every line is valid JSON
        assert "0x" not in line and " object at 0x" not in line
        assert "seq" in event


def test_detach_restores_parser_and_no_global_state(src: str):
    md = MarkdownIt("commonmark")
    baseline = md.parse(src)
    tracer = Tracer(md)
    md.parse(src)
    tracer.detach()
    assert md.parse(src) == baseline
    # a second, untouched instance shares neither rules nor events
    other = MarkdownIt("commonmark")
    assert other.core.ruler is not md.core.ruler
    assert [t.as_dict() for t in other.parse(src)] == [
        t.as_dict() for t in baseline
    ]


def test_plugin_insert_before_rule_shifts_block_maps(src: str):
    md = MarkdownIt("commonmark")
    md.use(plugin_insert_before_rule)
    tracer = Tracer(md)
    env: dict = {}
    tokens = md.parse(src, env)
    tracer.detach()
    assert env["insert_count"] == 1
    # the inserted line is parsed itself (paragraph at lines [0,1])...
    assert tokens[0].type == "paragraph_open" and tokens[0].map == [0, 1]
    assert tokens[1].content == "[inserted-by-trace-plugin]"
    # ...and every original block map shifted by exactly one source line
    assert tokens[3].type == "heading_open" and tokens[3].map == [1, 2]
    assert tokens[6].type == "blockquote_open" and tokens[6].map == [5, 8]


def test_plugin_replace_rule_disables_emphasis(src: str):
    md = MarkdownIt("commonmark")
    md.use(plugin_replace_rule)
    tracer = Tracer(md)
    tokens = md.parse(src)
    tracer.detach()
    types = {
        t.type
        for inline in tokens
        if inline.type == "inline"
        for t in inline.children or []
    }
    assert "em_open" not in types and "strong_open" not in types
    # '*' survives as literal text
    heading = tokens[1]
    assert any("*em*" in t.content for t in heading.children if t.type == "text")


def test_plugin_token_only_runs_after_pairing(src: str):
    md = MarkdownIt("commonmark")
    md.use(plugin_token_only)
    tracer = Tracer(md)
    tokens = md.parse(src)
    tracer.detach()
    text_token = next(
        t
        for tok in tokens if tok.type == "inline"
        for t in tok.children or []
        if t.type == "text" and t.content == "em"
    )
    assert text_token.meta == {"touched_by": "token_only"}


def test_plugins_do_not_pollute_another_instance(src: str):
    clean = MarkdownIt("commonmark")
    MarkdownIt("commonmark").use(plugin_replace_rule)  # thrown away
    tokens = clean.parse(src)
    assert any(
        t.type == "em_open"
        for tok in tokens if tok.type == "inline"
        for t in tok.children or []
    )


def test_rule_exception_leaves_no_partial_global_state(src: str):
    md = MarkdownIt("commonmark")

    def boom(state):
        if state.env.pop("blow_up", False):
            raise RuntimeError("boom from rule")

    md.core.ruler.before("block", "boom", boom)
    with pytest.raises(RuntimeError, match="boom"):
        md.parse(src, {"blow_up": True})
    # states are per-parse and unreachable after the exception; the ruler cache
    # itself was never touched by running a rule, and a fresh parse still works
    assert "boom" in md.core.ruler.get_active_rules()
    env: dict = {}
    tokens = md.parse("still works\n", env)
    assert tokens[1].type == "inline" and env == {}


def test_nested_parse_inside_rule_restores_inline_state():
    """Re-entering md.inline.tokenize on a sub-range (as the link rule does for
    link text) must balance level and leave no stray tokens/delimiters behind.
    """
    md = MarkdownIt("commonmark")

    def spy_nested(state, silent):
        if state.src[state.pos] != "[":
            return False
        saved_pos = state.pos
        saved_max = state.posMax
        saved_level = state.level
        count_before = len(state.tokens)
        delims_before = len(state.delimiters)
        # nested tokenize of a single-character sub-range
        state.pos += 1
        state.posMax = saved_pos + 2
        md.inline.tokenize(state)
        # balanced nesting: level is back to the outer value
        del state.tokens[count_before:]
        state.pending = ""
        assert state.level == saved_level
        assert len(state.delimiters) == delims_before
        state.pos, state.posMax = saved_pos, saved_max
        return False  # let the real link rule handle the construct

    md.inline.ruler.before("link", "spy_nested", spy_nested)
    tokens = md.parse("[x](http://a) and *em* tail\n")
    children = tokens[1].children
    assert any(t.type == "link_open" for t in children)
    assert any(t.type == "em_open" for t in children)
    # the sub-tokenize demo tokenised the link label 'x' twice; the real link
    # rule keeps its own nested output, here only state hygiene is asserted


def test_nested_md_parse_uses_fresh_state_and_env():
    """A core rule re-entering MarkdownIt.parse gets an independent
    StateCore/env; an env guard prevents recursion and nothing leaks back."""
    md = MarkdownIt("commonmark")

    def nested_parse(state):
        if state.env.get("_guarded"):
            return
        state.env["_guarded"] = True
        inner_tokens = md.parse("inner text\n", {"_guarded": True})
        state.env["inner_inline_blocks"] = sum(
            1 for tok in inner_tokens if tok.type == "inline"
        )

    md.core.ruler.before("block", "nested_parse", nested_parse)
    env: dict = {}
    tokens = md.parse("outer\n", env)
    assert env["inner_inline_blocks"] == 1
    assert [t.type for t in tokens] == [
        "paragraph_open", "inline", "paragraph_close",
    ]


def test_render_rule_consumes_tokens_without_reparsing(src: str):
    md = MarkdownIt("commonmark")
    calls = []

    def render_em_open(self, tokens, idx, options, env):
        calls.append((idx, tokens[idx].type))
        # mutate the already-parsed token: no source/state is available here
        tokens[idx].attrSet("data-traced", "yes")
        return self.renderToken(tokens, idx, options, env)

    md.add_render_rule("em_open", render_em_open)
    html = md.render(src)
    assert ('<em data-traced="yes">em</em>') in html
    # registered against a token type that never occurs: never called
    md.add_render_rule("does_not_exist", lambda *a: "")
    md.render(src)
    assert all(t[1] == "em_open" for t in calls)
