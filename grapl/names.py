"""ROS name resolution and remapping, as rcl applies them to a node's endpoint names."""

from __future__ import annotations

import re

from grapl.model import split_fqn

# NoDL's rosName pattern (nodl.schema.yaml#/definitions/rosName).
_NODL_NAME = re.compile(r"^[A-Za-z]$|^[/~A-Za-z][A-Za-z0-9_/]*[A-Za-z0-9_]$")


def resolve_name(name: str, node_fqn: str) -> str:
    """Expand a relative / private / absolute name against a node's fully-qualified name."""
    namespace, _ = split_fqn(node_fqn)
    if name.startswith("/"):
        resolved = name
    elif name == "~":
        resolved = node_fqn
    elif name.startswith("~/"):
        resolved = f"{node_fqn}/{name[2:]}"
    elif namespace == "/":
        resolved = f"/{name}"
    else:
        resolved = f"{namespace}/{name}"
    return resolved.rstrip("/") or "/"


def apply_remappings(
    resolved: str, remappings: dict[str, str] | None, node_fqn: str
) -> str:
    """
    Apply node-local remap rules (``from:=to``) to an already resolved name.

    Both sides of a rule are resolved against the node, as rcl does, so ``chatter:=/x``,
    ``~/out:=y`` and ``/abs:=rel`` all behave as on the command line.  The first matching
    rule wins.
    """
    for frm, to in (remappings or {}).items():
        if resolve_name(frm, node_fqn) == resolved:
            return resolve_name(to, node_fqn)
    return resolved


def effective_name(
    name: str, node_fqn: str, remappings: dict[str, str] | None = None
) -> str:
    return apply_remappings(resolve_name(name, node_fqn), remappings, node_fqn)


def relativise(resolved: str, node_fqn: str) -> str:
    """
    Shortest name that resolves back to ``resolved`` for this node (for generated docs).

    Falls back to the absolute name when the short form is not a valid NoDL name
    (e.g. a relative name starting with ``_``).
    """
    namespace, _ = split_fqn(node_fqn)
    candidates = []
    if resolved.startswith(node_fqn + "/"):
        start = len(node_fqn) + 1
        candidates.append("~/" + resolved[start:])
    prefix = "/" if namespace == "/" else namespace + "/"
    if resolved.startswith(prefix):
        start = len(prefix)
        candidates.append(resolved[start:])
    for name in candidates:
        if _NODL_NAME.match(name):
            return name
    return resolved
