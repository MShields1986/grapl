"""
Graph-level conformance (spec vs observation) and semantic diff (graph vs graph).

Per-node comparison is delegated to ``nodl_conformance.diff`` on the instances' effective
interfaces (see :mod:`grapl.resolve`), so the node-level semantics - name/type identity,
QoS policy matching, parameter type and read-only checks, ``unverifiable`` handling - are
exactly nodl's.  This module adds the graph-level structure around it: node presence,
container placement, packages, definitions, instance configuration and topics.
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import grapl  # noqa: F401
from nodl_conformance import diff as nodl_diff
from grapl.model import DEFAULT_CONTAINER_EXECUTABLE, DEFAULT_CONTAINER_PACKAGE
from grapl.resolve import all_instance_interfaces, resolve_interface
from grapl.topology import analyse

_TYPE_IN_DETAIL = re.compile(r"type '([^']+)'")


@dataclass(frozen=True)
class GraphDifference:
    # conform: missing|extra|type_mismatch|qos_mismatch|property_mismatch|placement|
    #          unverifiable|invalid
    kind: str
    #           diff:    added|removed|changed (+ the nodl kinds mapped onto those)
    scope: str  # node | container | package | definition | topic | service | action
    name: str
    detail: str = ""
    section: str = ""

    def __str__(self) -> str:
        where = f" {self.section}" if self.section else ""
        return f"[{self.kind}] {self.scope} {self.name}{where}: {self.detail}".rstrip(
            ": "
        )


def as_dicts(diffs: list[GraphDifference]) -> list[dict]:
    return [asdict(d) for d in diffs]


# ---------------------------------------------------------------------------
# Conformance
# ---------------------------------------------------------------------------


def conform(
    spec: dict,
    observed: dict,
    *,
    spec_origin: Path | None = None,
    ignore: list[str] | None = None,
) -> list[GraphDifference]:
    """Check an observed graph (from :func:`describe_capture`) against a spec graph."""
    ignore = ignore or []

    def ignored(fqn: str) -> bool:
        return any(fnmatch.fnmatchcase(fqn, p) for p in ignore)

    out: list[GraphDifference] = []
    spec_inst = spec.get("instances") or {}
    obs_inst = observed.get("instances") or {}
    spec_cont = spec.get("containers") or {}
    obs_cont = observed.get("containers") or {}

    for fqn in sorted(set(spec_inst) - set(obs_inst)):
        if not ignored(fqn):
            out.append(
                GraphDifference(
                    "missing",
                    "node",
                    fqn,
                    f'declared instance of {spec_inst[fqn]["node"]} is not running',
                )
            )
    for fqn in sorted(set(obs_inst) - set(spec_inst)):
        if not ignored(fqn) and fqn not in spec_cont:
            out.append(
                GraphDifference(
                    "extra", "node", fqn, "running node is not declared in the graph"
                )
            )
    for cname in sorted(set(spec_cont) - set(obs_cont)):
        if not ignored(cname):
            out.append(
                GraphDifference(
                    "missing", "container", cname, "declared container is not running"
                )
            )
    for cname in sorted(set(obs_cont) - set(spec_cont)):
        if not ignored(cname) and cname not in spec_inst:
            out.append(
                GraphDifference(
                    "extra",
                    "container",
                    cname,
                    "running container is not declared in the graph",
                )
            )

    expected = all_instance_interfaces(spec, spec_origin)
    actual = all_instance_interfaces(observed)
    for fqn in sorted(set(spec_inst) & set(obs_inst)):
        if ignored(fqn):
            continue
        want = spec_inst[fqn].get("container")
        got = obs_inst[fqn].get("container")
        if want != got and (want in obs_cont or got):
            out.append(
                GraphDifference(
                    "placement",
                    "node",
                    fqn,
                    f'expected in container {want or "(standalone)"}, '
                    f'found in {got or "(standalone)"}',
                )
            )
        exp, act = expected[fqn], actual[fqn]
        if exp.error or act.error:
            out.append(GraphDifference("invalid", "node", fqn, exp.error or act.error))
            continue
        for d in nodl_diff(exp.doc, act.doc, node_fqn=fqn):
            out.append(
                GraphDifference(d.kind, "node", fqn, f"{d.name}: {d.detail}", d.section)
            )

    spec_topics = analyse(spec, spec_origin)["topics"]
    obs_topics = analyse(observed)["topics"]
    for name, decl in sorted((spec.get("topics") or {}).items()):
        if decl.get("type") and name in obs_topics:
            observed_types = obs_topics[name]["types"]
            if observed_types and spec_topics[name]["types"][0] not in observed_types:
                out.append(
                    GraphDifference(
                        "type_mismatch",
                        "topic",
                        name,
                        f'declared {decl["type"]}, observed {", ".join(observed_types)}',
                    )
                )
    return out


def conform_failed(diffs: list[GraphDifference], strict: bool = False) -> bool:
    return any(strict or d.kind != "unverifiable" for d in diffs)


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------

_KIND_MAP = {"missing": "removed", "extra": "added"}


def _nodl_to_diff(d, scope: str, name: str) -> GraphDifference:
    kind = _KIND_MAP.get(d.kind, "changed")
    detail = d.detail
    match = _TYPE_IN_DETAIL.search(detail)
    if d.kind in _KIND_MAP and match:
        detail = match.group(1)
    elif d.kind == "unverifiable":
        detail = f"(unverifiable) {detail}"
    return GraphDifference(kind, scope, name, f"{d.name} {detail}".strip(), d.section)


def _jsonish(value) -> str:
    return json.dumps(value, sort_keys=True)


def diff_graphs(
    a: dict,
    b: dict,
    *,
    a_origin: Path | None = None,
    b_origin: Path | None = None,
) -> list[GraphDifference]:
    """Semantic differences going from graph ``a`` to graph ``b``."""
    out: list[GraphDifference] = []

    a_pk, b_pk = a.get("packages") or {}, b.get("packages") or {}
    for p in sorted(set(b_pk) - set(a_pk)):
        out.append(
            GraphDifference(
                "added", "package", p, "external" if b_pk[p].get("external") else ""
            )
        )
    for p in sorted(set(a_pk) - set(b_pk)):
        out.append(GraphDifference("removed", "package", p))
    for p in sorted(set(a_pk) & set(b_pk)):
        if bool(a_pk[p].get("external")) != bool(b_pk[p].get("external")):
            out.append(
                GraphDifference(
                    "changed",
                    "package",
                    p,
                    f'external: {bool(a_pk[p].get("external"))} -> '
                    f'{bool(b_pk[p].get("external"))}',
                )
            )

    a_defs = {
        f"{p}/{n}": d
        for p, pkg in a_pk.items()
        for n, d in (pkg.get("nodes") or {}).items()
    }
    b_defs = {
        f"{p}/{n}": d
        for p, pkg in b_pk.items()
        for n, d in (pkg.get("nodes") or {}).items()
    }
    for ref in sorted(set(b_defs) - set(a_defs)):
        out.append(GraphDifference("added", "definition", ref))
    for ref in sorted(set(a_defs) - set(b_defs)):
        out.append(GraphDifference("removed", "definition", ref))
    for ref in sorted(set(a_defs) & set(b_defs)):
        if _jsonish(a_defs[ref]) == _jsonish(b_defs[ref]):
            continue
        ia = resolve_interface(a_defs[ref]["interface"], a_origin)
        ib = resolve_interface(b_defs[ref]["interface"], b_origin)
        if ia.base != ib.base:
            out.append(
                GraphDifference(
                    "changed", "definition", ref, f"base: {ia.base} -> {ib.base}"
                )
            )
        if ia.doc is not None and ib.doc is not None:
            # Definitions are compared unresolved against a neutral node name.
            for d in nodl_diff(ia.doc, ib.doc, node_fqn="/definition"):
                gd = _nodl_to_diff(d, "definition", ref)
                out.append(
                    GraphDifference(
                        gd.kind,
                        gd.scope,
                        gd.name,
                        gd.detail.replace("/definition/", "~/"),
                        gd.section,
                    )
                )
        for key in ("executable", "plugin", "description"):
            if a_defs[ref].get(key) != b_defs[ref].get(key):
                out.append(
                    GraphDifference(
                        "changed",
                        "definition",
                        ref,
                        f"{key}: {a_defs[ref].get(key)!r} -> {b_defs[ref].get(key)!r}",
                    )
                )

    a_in, b_in = a.get("instances") or {}, b.get("instances") or {}
    for fqn in sorted(set(b_in) - set(a_in)):
        out.append(GraphDifference("added", "node", fqn, b_in[fqn]["node"]))
    for fqn in sorted(set(a_in) - set(b_in)):
        out.append(GraphDifference("removed", "node", fqn, a_in[fqn]["node"]))
    ea = all_instance_interfaces(a, a_origin)
    eb = all_instance_interfaces(b, b_origin)
    for fqn in sorted(set(a_in) & set(b_in)):
        x, y = a_in[fqn], b_in[fqn]
        if x["node"] != y["node"]:
            out.append(
                GraphDifference(
                    "changed", "node", fqn, f'definition: {x["node"]} -> {y["node"]}'
                )
            )
        if x.get("container") != y.get("container"):
            out.append(
                GraphDifference(
                    "changed",
                    "node",
                    fqn,
                    f'container: {x.get("container") or "(standalone)"} -> '
                    f'{y.get("container") or "(standalone)"}',
                )
            )
        for key in ("remappings", "parameters"):
            xa, ya = x.get(key) or {}, y.get(key) or {}
            for k in sorted(set(xa) | set(ya)):
                if _jsonish(xa.get(k)) != _jsonish(ya.get(k)):
                    out.append(
                        GraphDifference(
                            "changed",
                            "node",
                            fqn,
                            f"{key[:-1]} {k}: {xa.get(k)!r} -> {ya.get(k)!r}",
                        )
                    )
        if ea[fqn].doc is not None and eb[fqn].doc is not None:
            for d in nodl_diff(ea[fqn].doc, eb[fqn].doc, node_fqn=fqn):
                out.append(_nodl_to_diff(d, "node", fqn))

    a_c, b_c = a.get("containers") or {}, b.get("containers") or {}
    for c in sorted(set(b_c) - set(a_c)):
        out.append(GraphDifference("added", "container", c))
    for c in sorted(set(a_c) - set(b_c)):
        out.append(GraphDifference("removed", "container", c))
    for c in sorted(set(a_c) & set(b_c)):
        for key, default in (
            ("package", DEFAULT_CONTAINER_PACKAGE),
            ("executable", DEFAULT_CONTAINER_EXECUTABLE),
        ):
            va, vb = a_c[c].get(key, default), b_c[c].get(key, default)
            if va != vb:
                out.append(
                    GraphDifference("changed", "container", c, f"{key}: {va} -> {vb}")
                )

    ta, tb = analyse(a, a_origin), analyse(b, b_origin)
    for kind in ("topics", "services", "actions"):
        scope = kind[:-1]
        xa, xb = ta[kind], tb[kind]
        for n in sorted(set(xb) - set(xa)):
            out.append(GraphDifference("added", scope, n, ", ".join(xb[n]["types"])))
        for n in sorted(set(xa) - set(xb)):
            out.append(GraphDifference("removed", scope, n, ", ".join(xa[n]["types"])))
        for n in sorted(set(xa) & set(xb)):
            if xa[n]["types"] != xb[n]["types"]:
                out.append(
                    GraphDifference(
                        "changed",
                        scope,
                        n,
                        f'type: {", ".join(xa[n]["types"])} -> {", ".join(xb[n]["types"])}',
                    )
                )
    return out


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_SCOPE_ORDER = [
    "package",
    "definition",
    "node",
    "container",
    "topic",
    "service",
    "action",
]
_SYMBOL = {
    "added": "+",
    "extra": "+",
    "removed": "-",
    "missing": "-",
    "changed": "~",
    "unverifiable": "?",
}
_COLOUR = {
    "+": "\033[32m",
    "-": "\033[31m",
    "~": "\033[33m",
    "!": "\033[31m",
    "?": "\033[2m",
}


def render(diffs: list[GraphDifference], colour: bool = False) -> str:
    """Group differences by scope and name, one line per difference, diff-style symbols."""
    if not diffs:
        return "no differences\n"
    by_scope: dict[str, dict[str, list[GraphDifference]]] = {}
    for d in diffs:
        by_scope.setdefault(d.scope, {}).setdefault(d.name, []).append(d)
    lines = []
    for scope in sorted(
        by_scope, key=lambda s: _SCOPE_ORDER.index(s) if s in _SCOPE_ORDER else 99
    ):
        lines.append(f"{scope}s:")
        for name, items in by_scope[scope].items():
            if (
                len(items) == 1
                and not items[0].section
                and items[0].kind in ("added", "removed", "missing", "extra")
            ):
                d = items[0]
                lines.append(
                    _line(
                        d.kind,
                        2,
                        name + (f"  ({d.detail})" if d.detail else ""),
                        colour,
                    )
                )
                continue
            lines.append(_line("changed", 2, name, colour))
            for d in items:
                lines.append(
                    _line(
                        d.kind,
                        6,
                        f'{d.section + " " if d.section else ""}{d.detail}',
                        colour,
                    )
                )
    return "\n".join(lines) + "\n"


def _line(kind: str, indent: int, text: str, colour: bool) -> str:
    symbol = _SYMBOL.get(kind, "!")
    line = f'{" " * indent}{symbol} {text}'
    if kind not in ("added", "removed", "changed", "missing", "extra"):
        line += f"   [{kind}]"
    return f'{_COLOUR.get(symbol, "")}{line}\033[0m' if colour else line
