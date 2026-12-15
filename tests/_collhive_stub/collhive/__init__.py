"""A minimal stand-in for CollHive's `collhive` Python shim, for the unit tests only.

The real shim lives in CollHive's backend and is not available to this repository's CI. It offers
the same names and decorator signatures as used by service definitions: `tool` (usable as `@tool`
and `@tool(read_only=..., destructive=...)`), `forget_user` and `ToolError`.
"""


class ToolError(Exception):
    """A failure the model should see and may act on."""


def tool(fn=None, *, read_only=False, destructive=False):
    def mark(target):
        target.__collhive_tool__ = (read_only, destructive)
        return target

    return mark(fn) if fn is not None else mark


def forget_user(fn):
    fn.__collhive_hook__ = "forget_user"
    return fn
