"""Stable, JSON-able execution tracing for markdown-it-py's three rule chains.

The only public entry point is :class:`trace_helper.tracer.Tracer`.
Tracing state lives entirely on a ``Tracer`` instance; importing this package
or parsing with an untraced :class:`markdown_it.MarkdownIt` allocates no global
mutable state.
"""

from trace_helper.tracer import Tracer

__all__ = ["Tracer"]
