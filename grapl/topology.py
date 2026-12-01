"""Derived graph topology (topics / services / actions) and graph-level lint."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path

from grapl.model import lookup_definition, split_ref
from grapl.resolve import (
    ENDPOINT_SECTIONS,
    is_framework,
    InstanceInterface,
    all_instance_interfaces,
    normalise_type,
)


@dataclass
class Issue:
    severity: str  # error | warning | info
    code: str
    message: str
    refs: list[str] = field(default_factory=list)  # 'node:<fqn>' / 'topic:<name>' / ...

    def __str__(self) -> str:
        return f"[{self.severity}] {self.code}: {self.message}"


def _v(value):
    return value.value if isinstance(value, Enum) else value


def qos_dict(qos) -> dict | None:
    if qos is None:
        return None
    return {k: _v(v) for k, v in qos.dict(exclude_none=True).items()}


def qos_incompatibilities(pub: dict | None, sub: dict | None) -> list[str]:
    """Reasons a publisher QoS cannot match a subscription QoS (empty when compatible/unknown)."""
    if not pub or not sub:
        return []
    reasons = []
    if pub.get("reliability") == "BEST_EFFORT" and sub.get("reliability") == "RELIABLE":
        reasons.append("BEST_EFFORT publisher cannot serve a RELIABLE subscription")
    if (
        pub.get("durability") == "VOLATILE"
        and sub.get("durability") == "TRANSIENT_LOCAL"
    ):
        reasons.append("VOLATILE publisher cannot serve a TRANSIENT_LOCAL subscription")
    if (
        pub.get("liveliness") == "AUTOMATIC"
        and sub.get("liveliness") == "MANUAL_BY_TOPIC"
    ):
        reasons.append(
            "AUTOMATIC liveliness publisher cannot serve a MANUAL_BY_TOPIC subscription"
        )
    for key in ("deadline_ns", "liveliness_lease_duration_ns"):
        offered = pub.get(key) or 0
        requested = sub.get(key) or 0
        if requested and (not offered or offered > requested):
            label = key.replace("_ns", "")
            reasons.append(
                f'{label}: offered {offered or "infinite"} ns > requested {requested} ns'
            )
    return reasons


def _endpoint_json(inst: InstanceInterface, section: str, endpoint) -> dict:
    out = {
        "name": endpoint.name,
        "declared": inst.declared.get((section, endpoint.name), endpoint.name),
        "type": endpoint.type,
    }
    if getattr(endpoint, "qos", None) is not None:
        out["qos"] = qos_dict(endpoint.qos)
    if endpoint.description:
        out["description"] = endpoint.description
    return out


def analyse(graph: dict, origin: Path | None = None) -> dict:
    """Return a JSON-able analysis: resolved instances, topics, services, actions, issues."""
    interfaces = all_instance_interfaces(graph, origin)
    issues: list[Issue] = []
    instances = {}
    topics: dict[str, dict] = {}
    services: dict[str, dict] = {}
    actions: dict[str, dict] = {}

    def topic(name):
        return topics.setdefault(
            name, {"types": [], "publishers": [], "subscriptions": []}
        )

    for fqn, iface in interfaces.items():
        inst = graph["instances"][fqn]
        pkg_name, _ = split_ref(iface.node_ref)
        pkg = (graph.get("packages") or {}).get(pkg_name) or {}
        entry = {
            "node": iface.node_ref,
            "package": pkg_name,
            "external": bool(pkg.get("external")),
            "base": iface.base,
            "container": inst.get("container"),
            "error": iface.error,
            "endpoints": {s: [] for s in ENDPOINT_SECTIONS},
            "parameters": {},
        }
        instances[fqn] = entry
        if iface.error:
            issues.append(
                Issue(
                    "error",
                    "invalid-interface",
                    f"{fqn}: {iface.error}",
                    [f"node:{fqn}"],
                )
            )
            continue
        doc = iface.doc
        for section in ENDPOINT_SECTIONS:
            for endpoint in getattr(doc, section) or []:
                ej = _endpoint_json(iface, section, endpoint)
                entry["endpoints"][section].append(ej)
                ref = {"node": fqn, "qos": ej.get("qos"), "type": endpoint.type}
                if section in ("publishers", "subscriptions"):
                    t = topic(endpoint.name)
                    t[section].append(ref)
                    if endpoint.type not in t["types"]:
                        t["types"].append(endpoint.type)
                elif section in ("service_servers", "service_clients"):
                    s = services.setdefault(
                        endpoint.name, {"types": [], "servers": [], "clients": []}
                    )
                    s["servers" if section == "service_servers" else "clients"].append(
                        ref
                    )
                    if endpoint.type not in s["types"]:
                        s["types"].append(endpoint.type)
                else:
                    a = actions.setdefault(
                        endpoint.name, {"types": [], "servers": [], "clients": []}
                    )
                    a["servers" if section == "action_servers" else "clients"].append(
                        ref
                    )
                    if endpoint.type not in a["types"]:
                        a["types"].append(endpoint.type)
        for pname, param in (doc.parameters or {}).items():
            entry["parameters"][pname] = json.loads(
                param.json(by_alias=True, exclude_none=True)
            )
        _check_parameters(graph, fqn, entry["parameters"], issues)

    for name, decl in (graph.get("topics") or {}).items():
        t = topic(name)
        t["declared"] = decl
        if decl.get("type"):
            declared_type = normalise_type(decl["type"], "publishers")
            others = [x for x in t["types"] if x != declared_type]
            if others:
                issues.append(
                    Issue(
                        "error",
                        "declared-type-mismatch",
                        f"topic {name} is declared {declared_type} "
                        f'but used as {", ".join(others)}',
                        [f"topic:{name}"],
                    )
                )
            if declared_type not in t["types"]:
                t["types"].insert(0, declared_type)

    for name, t in sorted(topics.items()):
        if len(t["types"]) > 1:
            issues.append(
                Issue(
                    "error",
                    "type-mismatch",
                    f'topic {name} has types {", ".join(t["types"])}',
                    [f"topic:{name}"],
                )
            )
        if t["subscriptions"] and not t["publishers"]:
            subs = ", ".join(s["node"] for s in t["subscriptions"])
            issues.append(
                Issue(
                    "warning",
                    "no-publisher",
                    f"topic {name} is subscribed ({subs}) but never published",
                    [f"topic:{name}"],
                )
            )
        if t["publishers"] and not t["subscriptions"]:
            issues.append(
                Issue(
                    "info",
                    "no-subscriber",
                    f"topic {name} is published but has no subscriber in the graph",
                    [f"topic:{name}"],
                )
            )
        incompatible = []
        for pub in t["publishers"]:
            for sub in t["subscriptions"]:
                for reason in qos_incompatibilities(pub.get("qos"), sub.get("qos")):
                    incompatible.append(
                        {
                            "publisher": pub["node"],
                            "subscription": sub["node"],
                            "reason": reason,
                        }
                    )
                    issues.append(
                        Issue(
                            "error",
                            "qos-incompatible",
                            f'topic {name}: {pub["node"]} -> {sub["node"]}: {reason}',
                            [
                                f"topic:{name}",
                                f'node:{pub["node"]}',
                                f'node:{sub["node"]}',
                            ],
                        )
                    )
        t["incompatible"] = incompatible

    for kind, table in (("service", services), ("action", actions)):
        for name, s in sorted(table.items()):
            if len(s["types"]) > 1:
                issues.append(
                    Issue(
                        "error",
                        "type-mismatch",
                        f'{kind} {name} has types {", ".join(s["types"])}',
                        [f"{kind}:{name}"],
                    )
                )
            # Servers provided by a base class (lifecycle, parameter services) are not part
            # of the graph, so clients calling them are expected to have no listed server.
            implied = kind == "service" and any(
                is_framework("service_servers", name, t) for t in s["types"]
            )
            if s["clients"] and not s["servers"] and not implied:
                clients = ", ".join(c["node"] for c in s["clients"])
                issues.append(
                    Issue(
                        "warning",
                        f"no-{kind}-server",
                        f"{kind} {name} is called ({clients}) but has no server",
                        [f"{kind}:{name}"],
                    )
                )
            if len(s["servers"]) > 1:
                servers = ", ".join(c["node"] for c in s["servers"])
                issues.append(
                    Issue(
                        "error",
                        f"duplicate-{kind}-server",
                        f"{kind} {name} has several servers: {servers}",
                        [f"{kind}:{name}"],
                    )
                )

    _check_structure(graph, issues)
    severity_rank = {"error": 0, "warning": 1, "info": 2}
    issues.sort(key=lambda i: (severity_rank.get(i.severity, 3), i.code, i.message))
    return {
        "instances": instances,
        "topics": topics,
        "services": services,
        "actions": actions,
        "issues": [asdict(i) for i in issues],
    }


def _check_parameters(
    graph: dict, fqn: str, declared: dict, issues: list[Issue]
) -> None:
    overrides = graph["instances"][fqn].get("parameters") or {}
    for pname, param in declared.items():
        if "default_value" not in param and pname not in overrides:
            issues.append(
                Issue(
                    "error",
                    "missing-parameter",
                    f"{fqn}: parameter {pname} has no default and no instance value",
                    [f"node:{fqn}"],
                )
            )
    for pname in overrides:
        if pname not in declared and pname != "use_sim_time":
            issues.append(
                Issue(
                    "warning",
                    "unknown-parameter",
                    f"{fqn}: sets undeclared parameter {pname}",
                    [f"node:{fqn}"],
                )
            )


def _check_structure(graph: dict, issues: list[Issue]) -> None:
    used = {inst["node"] for inst in (graph.get("instances") or {}).values()}
    for pkg_name, pkg in (graph.get("packages") or {}).items():
        for node_name, definition in (pkg.get("nodes") or {}).items():
            ref = f"{pkg_name}/{node_name}"
            if ref not in used:
                issues.append(
                    Issue(
                        "info",
                        "unused-definition",
                        f"node definition {ref} has no instance",
                        [f"definition:{ref}"],
                    )
                )
            if (
                pkg.get("external")
                and not definition.get("executable")
                and not definition.get("plugin")
            ):
                if ref in used:
                    issues.append(
                        Issue(
                            "info",
                            "not-launchable",
                            f"{ref} is external with no executable/plugin; its instances "
                            "are left out of the launch file",
                            [f"definition:{ref}"],
                        )
                    )
    for fqn, inst in (graph.get("instances") or {}).items():
        definition = lookup_definition(graph, inst["node"])
        if definition is None:
            continue
        pkg = graph["packages"][split_ref(inst["node"])[0]]
        if (
            inst.get("container")
            and pkg.get("external")
            and not definition.get("plugin")
        ):
            issues.append(
                Issue(
                    "info",
                    "no-plugin",
                    f'{fqn} is placed in a container but {inst["node"]} has no plugin class',
                    [f"node:{fqn}"],
                )
            )
    members = {}
    for fqn, inst in (graph.get("instances") or {}).items():
        if inst.get("container"):
            members.setdefault(inst["container"], []).append(fqn)
    for cname in graph.get("containers") or {}:
        if cname not in members:
            issues.append(
                Issue(
                    "info",
                    "empty-container",
                    f"container {cname} has no components",
                    [f"container:{cname}"],
                )
            )
