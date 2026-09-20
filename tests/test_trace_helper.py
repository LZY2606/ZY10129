"""Precise tests for the analysis trace_helper: execution phases and the two
key intermediate states, without pinning a full token dump."""

from __future__ import annotations

import json

import pytest

from markdown_it import MarkdownIt
from markdown_it.rules_block.state_block import StateBlock

import trace_helper
from trace_helper import DOCUMENT, Tracer, source_lines


@pytest.fixture()
def tracer() -> Tracer:
    md = MarkdownIt()
    t = Tracer(md)
    yield t
    t.uninstall()


def stages(events, stage):
    return [e for e in events if e["stage"] == stage]


# --------------------------------------------------------------------------- #
# 1. Core / block / inline phase ordering
# --------------------------------------------------------------------------- #
def test_core_phase_order_commonmark(tracer: Tracer) -> None:
    trace = tracer.trace(DOCUMENT, {})
    core_rules = [e["rule"] for e in stages(trace["events"], "core")]
    # the commonmark preset only enables these four core rules
    assert core_rules == ["normalize", "block", "inline", "text_join"]


def test_block_nesting_depths_and_ranges(tracer: Tracer) -> None:
    trace = tracer.trace(DOCUMENT, {})
    events = trace["events"]
    enters = stages(events, "block_enter")
    # root blockquote + nested blockquote + list item tokenize re-entries
    assert [(e["depth"], e["start_line"], e["end_line"]) for e in enters] == [
        (0, 0, 13),
        (1, 2, 6),    # outer blockquote tokenizes lines 2..5
        (2, 5, 6),    # nested blockquote tokenizes line 5
        (1, 7, 13),   # outer list item 1 (blkIndent 2)
        (2, 8, 13),   # nested ordered list item 1
        (2, 9, 13),   # nested ordered list item 2
        (1, 10, 13),  # outer list item 2 ("- two")
    ]
    assert enters[3]["blk_indent"] == 2


def test_reference_definition_emits_no_token_but_populates_env(tracer: Tracer) -> None:
    env: dict = {}
    trace = tracer.trace(DOCUMENT, env)
    ref_events = [
        e for e in stages(trace["events"], "block_rule")
        if e["rule"] == "reference" and not e["silent"]
    ]
    matched = [e for e in ref_events if e["matched"]]
    assert len(matched) == 1 and matched[0]["tokens_added"] == 0
    assert env["references"] == {
        "LABEL": {"title": "T", "href": "/url", "map": [12, 13]}
    }


def test_map_is_half_open_and_covers_lazy_continuation(tracer: Tracer) -> None:
    trace = tracer.trace(DOCUMENT, {})
    lines = trace["lines"]
    snapshot = next(
        e for e in stages(trace["events"], "core_done")
        if e["rule"] == "block"
    )["tokens"]

    heading = next(t for t in snapshot if t["type"] == "heading_open")
    assert heading["map"] == [0, 1]
    assert lines[heading["map"][0]].startswith("# ")
    # end line is exclusive: heading covers only line 0; line 1 is blank
    assert heading["map"][1] - heading["map"][0] == 1
    assert lines[1] == ""
    # slicing with the pair gives exactly the heading source line(s)
    assert len(lines[heading["map"][0]:heading["map"][1]]) == 1

    outer_quote = next(t for t in snapshot if t["type"] == "blockquote_open")
    outer_para = next(t for t in snapshot if t["type"] == "paragraph_open")
    assert outer_quote["map"] == [2, 6]
    # the lazy line (3) belongs to the paragraph whose map is [2, 4)
    assert outer_para["map"] == [2, 4]
    joined = "\n".join(lines[2:4]).replace(">", "").lstrip()
    assert "lazy" in joined
    inline = next(
        t for t in snapshot if t["type"] == "inline" and t["map"] == [2, 4]
    )
    assert inline["content"].startswith("Outer ") and "lazy" in inline["content"]


def test_level_on_open_close_and_hidden_paragraphs(tracer: Tracer) -> None:
    trace = tracer.trace(DOCUMENT, {})
    tokens = next(
        e for e in stages(trace["events"], "core_done")
        if e["rule"] == "text_join"
    )["tokens"]

    # tight list: the item paragraphs are hidden but keep their nesting level
    hidden_pairs = [
        t for t in tokens if t["type"] in ("paragraph_open", "paragraph_close")
        and t["hidden"]
    ]
    assert len(hidden_pairs) == 8
    opens = [t for t in hidden_pairs if t["type"] == "paragraph_open"]
    assert {t["level"] for t in opens} == {2, 4}

    ul = next(t for t in tokens if t["type"] == "bullet_list_open")
    li = next(t for t in tokens if t["type"] == "list_item_open")
    assert ul["level"] == 0 and li["level"] == 1
    closes = [t for t in tokens if t["type"] == "bullet_list_close"]
    assert closes[0]["level"] == 0


# --------------------------------------------------------------------------- #
# 2. Key intermediate state A: entity -> text_special merged by text_join
# --------------------------------------------------------------------------- #
def test_entity_intermediate_text_special_then_text() -> None:
    # no token snapshots: otherwise the tracer's post-text_join summary event
    # would hold the same live children we are trying to inspect mid-stream
    md = Tracer(MarkdownIt(), token_snapshots=()).md
    # Record plain scalars right after the "inline" core rule: text_join then
    # renames text_special -> text and merges text nodes *in place*.
    captured: list[tuple[str, str, str]] = []

    def grab(core_state: object) -> None:
        state = core_state  # type: ignore[assignment]
        captured.extend(
            (child.type, child.content, child.markup + "|" + child.info)
            for child in (state.tokens[1].children or [])
        )

    md.core.ruler.after("inline", "_grab_children", grab)
    md.parse(DOCUMENT, {})
    md.core.ruler.disable(["_grab_children"])
    special = [c for c in captured if c[0] == "text_special"]
    assert len(special) == 1
    assert special[0][1] == "&"
    assert special[0][2] == "&amp;|entity"

    # final stream: text_special was renamed text and merged into neighbours
    tokens = MarkdownIt().parse(DOCUMENT, {})
    heading_children = tokens[1].children
    assert all(t.type != "text_special" for t in heading_children)
    merged = next(t for t in heading_children if t.content == " & ref")
    assert merged.type == "text"


def test_backticks_suppress_entity_parsing() -> None:
    tokens = MarkdownIt().parse("`x &amp; y`\n", {})
    code = tokens[1].children[0]
    assert code.type == "code_inline"
    # entities are literal inside a code span; the text is not re-parsed
    assert code.content == "x &amp; y"
    assert code.markup == "`"


# --------------------------------------------------------------------------- #
# 3. Key intermediate state B: delimiter pairing around emphasis
# --------------------------------------------------------------------------- #
def test_delimiter_pairing_intermediate(tracer: Tracer) -> None:
    trace = tracer.trace(DOCUMENT, {})
    inline2 = stages(trace["events"], "inline2")
    # ruler2 order is stable
    first_run = [e["rule"] for e in inline2[:3]]
    assert first_run == ["balance_pairs", "emphasis", "fragments_join"]

    # find the inline2 run for the blockquote paragraph (6 star delimiters)
    run = next(e for e in inline2 if len(e["before"]["delimiters"]) == 6)
    before = run["before"]["delimiters"]
    after = run["after"]["delimiters"]

    # before balance_pairs every opener has end == -1
    assert [d["end"] for d in before] == [-1] * 6
    assert [d["token"] for d in before] == [1, 3, 4, 6, 7, 8]

    # after balance_pairs: outer opener (token 1) pairs with token 8 (end 5);
    # the two adjacent inner openers (3,4) pair with closers (7,6)
    assert after[0]["end"] == 5 and after[0]["token"] == 1
    assert after[1]["end"] == 4 and after[1]["token"] == 3
    assert after[2]["end"] == 3 and after[2]["token"] == 4

    # token_stream on the balance_pairs event is pre-emphasis; use the
    # fragments_join event for the same src to see the final stream
    final = next(
        e for e in inline2
        if e["rule"] == "fragments_join" and e["src"] == run["src"]
    )["token_stream"]
    types = [t["type"] for t in final]
    assert "em_open" in types and "strong_open" in types
    em_open = next(t for t in final if t["type"] == "em_open")
    strong_open = next(t for t in final if t["type"] == "strong_open")
    assert em_open["markup"] == "*" and strong_open["markup"] == "**"


def test_inline_tokens_have_no_source_map() -> None:
    tokens = MarkdownIt().parse(DOCUMENT, {})
    inline_tokens = [
        child for token in tokens if token.children for child in token.children
    ]
    assert inline_tokens and all(child.map is None for child in inline_tokens)
    # only the block-level inline container carries line range
    containers = [t for t in tokens if t.type == "inline"]
    assert all(t.map is not None for t in containers)


# --------------------------------------------------------------------------- #
# 4. Three minimal plugins: before / at / token-only
# --------------------------------------------------------------------------- #
def test_plugin_before_inserts_block_rule_and_alt_chain() -> None:
    md = MarkdownIt().use(trace_helper.callout_before_plugin)
    names = md.block.ruler.get_active_rules()
    assert names.index("trace_callout") == names.index("paragraph") - 1
    # alt chain membership: callout participates in paragraph termination
    paragraph_chain = [
        r.name for r in md.block.ruler.__rules__ if "paragraph" in r.alt
    ]
    assert "trace_callout" in paragraph_chain

    src = "text\n@@!\n"
    # silent probe from the paragraph rule: callout terminates the paragraph
    tokens = md.parse(src, {})
    assert any(t.type == "callout_open" for t in tokens)
    para = next(t for t in tokens if t.type == "paragraph_open")
    assert para.map == [0, 1]
    callout = next(t for t in tokens if t.type == "callout_open")
    assert callout.map == [1, 2]
    rendered = md.render(src, {})
    assert '<div class="callout">' in rendered


def test_plugin_at_replaces_entity_rule_in_place() -> None:
    md = MarkdownIt().use(trace_helper.custom_entity_plugin)
    rules = md.block.ruler  # unrelated ruler untouched
    assert all(r.name != "trace_callout" for r in rules.__rules__)
    # text_join runs after inline parsing and merges adjacent text nodes, so
    # disable it to inspect the intermediate text_special tokens
    md.core.ruler.disable(["text_join"])
    tokens = md.parse("a &custom; b &amp; c\n", {})
    children = tokens[1].children
    star = next(t for t in children if t.markup == "&custom;")
    assert star.type == "text_special" and star.content == "★"
    assert any(
        t.type == "text_special" and t.content == "&" and t.markup == "&amp;"
        for t in children
    )
    # position/enabled flag preserved, alt reset to [] (irrelevant for inline)
    entity_rule = next(r for r in md.inline.ruler.__rules__ if r.name == "entity")
    assert entity_rule.enabled and entity_rule.alt == []


def test_plugin_token_only_mutates_existing_tokens() -> None:
    md = MarkdownIt().use(trace_helper.annotate_code_plugin)
    assert "trace_annotate_code" in md.core.ruler.get_active_rules()
    tokens = md.parse("x `hi` y\n", {})
    code = next(c for t in tokens if t.children for c in t.children if c.type == "code_inline")
    assert code.meta == {"annotated": True}
    assert code.attrs["data-code"] == "hi"
    # parse output of a plain instance is unchanged
    plain = MarkdownIt().parse("x `hi` y\n", {})
    plain_code = next(c for t in plain if t.children for c in t.children if c.type == "code_inline")
    assert plain_code.meta == {}


# --------------------------------------------------------------------------- #
# 5. Ruler cache semantics + instance isolation
# --------------------------------------------------------------------------- #
def test_ruler_cache_invalidation_and_alt_chains() -> None:
    md = MarkdownIt()
    md.block.ruler.getRules("")
    assert md.block.ruler.__cache__ is not None

    def noop(state, startLine, endLine, silent):
        return False

    # before/after/at/enable/disable all invalidate -> recompile on next getRules
    md.block.ruler.after("paragraph", "noop", noop)
    assert md.block.ruler.__cache__ is None
    assert "noop" in [r.__name__ for r in md.block.ruler.getRules("")]
    cache = md.block.ruler.__cache__
    assert cache is not None

    # a rule with no alt only appears in the default chain
    assert any(getattr(r, "__name__", "") == "noop" for r in cache[""])
    assert all(
        getattr(r, "__name__", "") != "noop"
        for r in cache.get("paragraph", [])
    )

    # enableOnly rebuilds enabled set, cache invalidated
    md.block.ruler.enableOnly(["paragraph"])
    assert md.block.ruler.__cache__ is None
    assert md.block.ruler.get_active_rules() == ["paragraph"]


def test_plugin_registration_does_not_pollute_other_instance() -> None:
    md_a = MarkdownIt().use(trace_helper.custom_entity_plugin)
    md_b = MarkdownIt()
    entity_a = next(r for r in md_a.inline.ruler.__rules__ if r.name == "entity")
    entity_b = next(r for r in md_b.inline.ruler.__rules__ if r.name == "entity")
    assert entity_a.fn is not entity_b.fn
    out_b = md_b.render("a &custom; b\n", {})
    assert "★" not in out_b  # ampersand is HTML-escaped, never decoded
    assert "custom;" in out_b


# --------------------------------------------------------------------------- #
# 6. Rule raising + nested parse: env/state/cache residue
# --------------------------------------------------------------------------- #
def test_rule_exception_leaves_parser_and_cache_usable() -> None:
    md = MarkdownIt()
    md.core.ruler.getRules("")  # force compile

    def boom(state):
        raise RuntimeError("boom")

    md.core.ruler.after("block", "boom", boom)
    env: dict = {}
    with pytest.raises(RuntimeError):
        md.parse(DOCUMENT, env)
    # partial env mutation from earlier rules survives; cache object is intact
    assert "references" in env
    assert md.core.ruler.__cache__ is not None

    md.core.ruler.disable(["boom"])
    tokens = md.parse(DOCUMENT, {})
    assert len(tokens) == 37


def test_nested_parse_uses_fresh_state_and_shared_env() -> None:
    md = MarkdownIt()
    nested_seen: dict = {}

    def nested_rule(state: StateBlock, startLine: int, endLine: int, silent: bool) -> bool:
        pos = state.bMarks[startLine] + state.tShift[startLine]
        maximum = state.eMarks[startLine]
        if silent or state.src[pos:maximum] != ":::":
            return False
        state.line = startLine + 1
        token = state.push("nested_open", "div", 1)
        token.map = [startLine, state.line]
        inner = state.push("inline", "", 0)
        inner.map = [startLine, state.line]
        inner.children = []
        sub_env = dict(state.env)
        sub_tokens = state.md.parse("[label][label]", sub_env)
        sub_inline = next(t for t in sub_tokens if t.type == "inline")
        nested_seen["sub_types"] = [c.type for c in sub_inline.children]
        nested_seen["env_shared"] = sub_env["references"] is state.env["references"]
        state.push("nested_close", "div", -1)
        return True

    md.block.ruler.before(
        "paragraph", "nested", nested_rule, {"alt": ["paragraph"]}
    )
    nested_doc = "# H\n\n:::\n"
    env = {"references": {"LABEL": {"href": "/url", "title": "T", "map": []}}}
    tokens = md.parse(nested_doc, env)
    assert nested_seen["env_shared"] is True
    assert nested_seen["sub_types"] == ["link_open", "text", "link_close"]
    # outer block parse still produced a well-formed stream
    assert any(t.type == "nested_open" for t in tokens)
    # no trace/global residue: another instance parses normally
    assert len(MarkdownIt().parse(DOCUMENT, {})) == 37


# --------------------------------------------------------------------------- #
# 7. Renderer rule override consumes tokens; no global state when untraced
# --------------------------------------------------------------------------- #
def test_render_rule_consumes_tokens_without_reparse() -> None:
    md = MarkdownIt()
    seen: list[int] = []

    def render_strong(self, tokens, idx, options, env):
        seen.append(idx)
        return "<b>" + self.renderInline(tokens[idx + 1:idx + 2] and [], options, env) or "<b></b>"

    # simpler deterministic override: replace tag but keep token content
    def render_em(self, tokens, idx, options, env):
        token = tokens[idx]
        if token.nesting == -1:
            return "</i>"
        return "<i>"

    md.add_render_rule("em_open", render_em)
    md.add_render_rule("em_close", render_em)

    src = "a *x* b\n"
    tokens_parse = md.parse(src, {})
    html = md.render(src, {})
    assert "<i>x</i>" in html and "<em>" not in html
    # rendering did not alter the token stream (no re-parse, no level changes)
    assert md.parse(src, {})[1].children[1].type == "em_open"
    assert [t.type for t in tokens_parse[1].children][:4] == [
        "text", "em_open", "text", "em_close"
    ]

    # a rule for a token type that never occurs is silently never called
    md.add_render_rule("nonexistent_type", lambda *a: "z")
    assert "z" not in md.render(src, {})


def test_no_global_state_without_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    plain = MarkdownIt()
    before_core = [r.fn for r in plain.core.ruler.__rules__]
    before_block = [r.fn for r in plain.block.ruler.__rules__]
    t = Tracer(plain)
    t.uninstall()
    # Rule.fn was never replaced; wrapping lived only in getRules output
    assert [r.fn for r in plain.core.ruler.__rules__] == before_core
    assert [r.fn for r in plain.block.ruler.__rules__] == before_block
    assert plain.core.ruler.getRules("") and plain.block.ruler.getRules("")


def test_trace_json_is_stable_and_address_free(tracer: Tracer) -> None:
    a = tracer.to_json(DOCUMENT, {})
    b = tracer.to_json(DOCUMENT, {})
    assert a == b
    assert "0x" not in a and "object at" not in a
    payload = json.loads(a)
    assert payload["lines"] == source_lines(DOCUMENT)
    # rule names, token indices and source lines only
    assert set(payload) == {"src", "lines", "active_rules", "events"}
    assert all("rule" in e or e["stage"].startswith(("parse", "block_", "inline_"))
               for e in payload["events"])


def test_uninstall_restores_components() -> None:
    md = MarkdownIt()
    core_before = [r.fn for r in md.core.ruler.__rules__]
    block_before = [r.fn for r in md.block.ruler.__rules__]
    inline_before = [r.fn for r in md.inline.ruler.__rules__]
    tracer = Tracer(md)
    tracer.uninstall()
    assert [r.fn for r in md.core.ruler.__rules__] == core_before
    assert [r.fn for r in md.block.ruler.__rules__] == block_before
    assert [r.fn for r in md.inline.ruler.__rules__] == inline_before
    # cache still functional and the parser gives the expected stream
    assert len(md.parse(DOCUMENT, {})) == 37
