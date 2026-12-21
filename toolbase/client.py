"""Call the tools a harness serves, from a script: ``from toolbase.client import call``.

The implementation is ``toolbase/_client/toolbase_client.py``, which uses the
standard library only so that a script under any Python can import it as
``toolbase_client`` (``tb call --client-path`` prints the directory to put on
PYTHONPATH). See that module for how the endpoint is found.
"""
from ._client.toolbase_client import (  # noqa: F401
    NotAvailable, ORIGIN_META, Result, ToolError, call, call_tool, describe, tools,
)

__all__ = ["call", "call_tool", "tools", "describe", "Result", "ToolError", "NotAvailable", "ORIGIN_META"]
