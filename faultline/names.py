"""Function identifiers.

gograph names functions the way go/types does:   (*example.com/m/pkg.T).Method
Go stack traces print them differently:           example.com/m/pkg.(*T).Method
Both are mapped to one canonical key so that panics can be matched to graph nodes.
"""
import re

_TYPES_METHOD = re.compile(r"^\((\*?)(?P<pkg>.+)\.(?P<type>[^.]+)\)\.(?P<name>.+)$")
_TRACE_METHOD = re.compile(r"^(?P<pkg>.+?)\.\((\*?)(?P<type>[^)]+)\)\.(?P<name>[^(]+)")
_TRACE_FUNC = re.compile(r"^(?P<pkg>.+/[^.]+|[^./]+)\.(?P<name>[^(]+)")


def canonical(func_id: str) -> str:
    """Canonical key: pkg.Type.Method or pkg.Func, without pointer stars."""
    m = _TYPES_METHOD.match(func_id)
    if m:
        return f"{m['pkg']}.{m['type']}.{m['name']}"
    return func_id


def canonical_from_trace(frame: str) -> str | None:
    """Key for a stack trace line such as
    'example.com/m/internal/server.(*Server).dispatch(0xc0000, ...)'."""
    frame = frame.strip()
    m = _TRACE_METHOD.match(frame)
    if m:
        return f"{m['pkg']}.{m['type'].lstrip('*')}.{m['name']}"
    m = _TRACE_FUNC.match(frame)
    if m:
        name = m["name"].split(".func")[0]  # closures: pkg.F.func1 -> pkg.F
        return f"{m['pkg']}.{name}"
    return None


def short(func_id: str) -> str:
    """Readable name: (*store.DB).Get, server.cmdTTL."""
    m = _TYPES_METHOD.match(func_id)
    if m:
        star = "*" if func_id.startswith("(*") else ""
        return f"({star}{m['pkg'].rsplit('/', 1)[-1]}.{m['type']}).{m['name']}"
    pkg, _, rest = func_id.rpartition("/")
    return rest if pkg else func_id
