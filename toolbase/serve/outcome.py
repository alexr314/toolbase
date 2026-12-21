"""Whether a forwarded tool call succeeded, for a caller that needs more
than the text.

The forwarder answers a failed call with text (``Tool unavailable: ...``,
``<tool> failed after 1.2s: ...``) so that an agent reads what went wrong.
A program reading the same answer cannot tell that text from a result. A
harness that relays a call for a script wraps it in ``capture_outcome()``
and reads ``ok`` afterwards::

    with capture_outcome() as outcome:
        text = proxy_tool.execute(**arguments)
    is_error = outcome.ok is False

``ok`` is ``True`` for a call the toolkit answered without an error,
``False`` for one that failed or never reached it (the same judgement the
trace records as a call's ``ok``), and ``None`` when no forwarder ran in
the block. A context variable: it reaches ``asyncio.to_thread`` and code
called from the block.
"""
from __future__ import annotations

import contextlib
import contextvars
from typing import Iterator, Optional

# How a failed tool reads as text: orchestral's ``BaseTool.format_error``
# and an MCP ``isError`` result as its client renders it.
FAILED_TEXT = ("Error: ", "[MCP Error]")


class Outcome:
    def __init__(self) -> None:
        self.ok: Optional[bool] = None
        self.error: Optional[str] = None


_OUTCOME: "contextvars.ContextVar[Optional[Outcome]]" = \
    contextvars.ContextVar("toolbase_serve_outcome", default=None)


@contextlib.contextmanager
def capture_outcome() -> Iterator[Outcome]:
    outcome = Outcome()
    token = _OUTCOME.set(outcome)
    try:
        yield outcome
    finally:
        _OUTCOME.reset(token)


def text_failed(text: object) -> bool:
    """A result that reads as a failure."""
    return isinstance(text, str) and text.startswith(FAILED_TEXT)


def failed(error: object) -> None:
    """Record that the call in progress failed. A failure stays one."""
    outcome = _OUTCOME.get()
    if outcome is not None:
        outcome.ok = False
        if outcome.error is None:
            outcome.error = str(error)[:2048]


def finished(result: object) -> None:
    """Record how the call in progress ended, from what it returned: a
    failure if one was noted or the text reads as one, a success otherwise."""
    outcome = _OUTCOME.get()
    if outcome is None:
        return
    if outcome.ok is False:
        return
    if text_failed(result):
        outcome.ok, outcome.error = False, str(result)[:2048]
    else:
        outcome.ok = True
