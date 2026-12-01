"""
Turn an observation (:class:`Capture`) into a graph document.

Each observed node is converted with ``ros2nodl.describe.node_to_nodl`` - the same transform
``ros2 nodl describe`` uses - then:

* lifecycle nodes are recognised and given the ``rclcpp_lifecycle`` base include (their
  lifecycle services are dropped, as the base class provides them), other nodes get
  ``nodl://rclcpp/node``;
* endpoint names are written relative to the node (``~/x``, ``x``) where that is exact, so the
  definition is reusable and generated code is namespace-agnostic;
* nodes hosted by a component container are attached to it, and the container nodes become
  ``containers`` entries;
* optionally, an instance is matched to an existing definition - from a reference graph
  (same FQN) or from NoDL documents registered in the ament index - when that definition
  conforms exactly.  Unmatched nodes get a definition in the external ``observed`` package.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import grapl  # noqa: F401
from nodl_conformance import diff as nodl_diff
from grapl.model import BASE_REFS, new_graph, split_fqn
from grapl.names import effective_name, relativise
from grapl.observe import INFRA_NODE, Capture
from grapl.resolve import (
    ENDPOINT_SECTIONS,
    instance_interface,
    is_framework,
    is_lifecycle_observation,
    normalise_type,
    resolve_interface,
)
from grapl.workspace import managed_packages
from nodl_schema.models import NodlDocument

OBSERVED_PACKAGE = "observed"
_BLOCKING = {"missing", "extra", "type_mismatch", "qos_mismatch", "property_mismatch"}


@dataclass
class DescribeReport:
    gaps: list[str] = field(default_factory=list)
    matched: dict[str, str] = field(default_factory=dict)  # fqn -> pkg/node
    failures: dict[str, str] = field(default_factory=dict)


def _identifier(text: str) -> str:
    ident = re.sub(r"[^A-Za-z0-9_]", "_", text).strip("_") or "node"
    return ident if not ident[0].isdigit() else f"n_{ident}"


def observed_interface(doc: NodlDocument, fqn: str, relative: bool = True) -> dict:
    """Build the NoDL interface of an observed node (framework stripped, base include added)."""
    lifecycle = is_lifecycle_observation(doc)
    data = json.loads(doc.json(exclude_none=True))
    out = {
        "nodl_version": 2,
        "include": [{"ref": BASE_REFS["lifecycle_node" if lifecycle else "node"]}],
    }
    for section in ENDPOINT_SECTIONS:
        endpoints = []
        for endpoint in data.get(section) or []:
            if is_framework(section, endpoint["name"], endpoint["type"]):
                continue
            if relative:
                endpoint["name"] = relativise(endpoint["name"], fqn)
            endpoints.append(endpoint)
        if endpoints:
            out[section] = sorted(endpoints, key=lambda e: e["name"])
    if data.get("parameters"):
        out["parameters"] = dict(sorted(data["parameters"].items()))
    return out


def _conforms(
    expected_graph: dict, fqn: str, actual_doc: NodlDocument, origin=None
) -> bool:
    expected = instance_interface(expected_graph, fqn, origin)
    if expected.doc is None:
        return False
    return not any(
        d.kind in _BLOCKING for d in nodl_diff(expected.doc, actual_doc, node_fqn=fqn)
    )


def _probe(pkg: str, node: str, interface: dict, fqn: str, remaps: dict) -> dict:
    inst = {"node": f"{pkg}/{node}"}
    if remaps:
        inst["remappings"] = remaps
    return {
        "packages": {pkg: {"nodes": {node: {"interface": interface}}}},
        "instances": {fqn: inst},
    }


def infer_remappings(
    interface: dict, fqn: str, actual_doc: NodlDocument, origin=None
) -> dict | None:
    """
    Remappings that make ``interface`` (instantiated as ``fqn``) produce the observed names.

    Endpoints are paired by section and type; an unmatched declared endpoint is remapped onto
    the observed endpoint only when that pairing is unambiguous (one each of that type).
    Returns None when no consistent remapping exists.
    """
    info = resolve_interface(interface, origin)
    if info.doc is None:
        return None
    remaps: dict[str, str] = {}
    for section in ENDPOINT_SECTIONS:
        declared = [
            (e.name, effective_name(e.name, fqn), normalise_type(e.type, section))
            for e in getattr(info.doc, section) or []
        ]
        observed = {
            (e.name, normalise_type(e.type, section))
            for e in getattr(actual_doc, section) or []
        }
        exact = {(eff, typ) for _, eff, typ in declared} & observed
        loose_decl = [(d, typ) for d, eff, typ in declared if (eff, typ) not in exact]
        loose_obs = [o for o in observed if o not in exact]
        for typ in {t for _, t in loose_decl} | {t for _, t in loose_obs}:
            want = [d for d, t in loose_decl if t == typ]
            got = [n for n, t in loose_obs if t == typ]
            if len(want) != 1 or len(got) != 1:
                return None
            target = relativise(got[0], fqn)
            if remaps.get(want[0], target) != target:
                return None
            remaps[want[0]] = target
    return remaps


def _parameter_overrides(
    definition_interface: dict, observed_interface_dict: dict
) -> dict:
    declared = definition_interface.get("parameters") or {}
    observed = observed_interface_dict.get("parameters") or {}
    out = {}
    for name, param in observed.items():
        if (
            name in declared
            and "default_value" in param
            and param["default_value"] != declared[name].get("default_value")
        ):
            out[name] = param["default_value"]
    return out


def match_definition(
    pkg: str,
    node: str,
    interface: dict,
    fqn: str,
    actual_doc: NodlDocument,
    *,
    allow_remaps: bool,
    origin=None,
):
    """Return the remappings making ``fqn`` an instance of ``pkg/node`` (None if none do)."""
    if resolve_interface(interface, origin).doc is None:
        return None
    if _conforms(_probe(pkg, node, interface, fqn, {}), fqn, actual_doc, origin):
        return {}
    if not allow_remaps:
        return None
    remaps = infer_remappings(interface, fqn, actual_doc, origin)
    if remaps and _conforms(
        _probe(pkg, node, interface, fqn, remaps), fqn, actual_doc, origin
    ):
        return remaps
    return None


def _index_candidates() -> list[tuple[str, str, dict]]:
    """(package, name, interface) for every NoDL document registered in the ament index."""
    import yaml
    from ament_index_python import resources

    out = []
    for key, prefix in sorted(resources.get_resources("nodl").items()):
        pkg, _, name = key.partition("__")
        if not name:
            continue
        try:
            content, _ = resources.get_resource("nodl", key)
            interface = yaml.safe_load(content)
        except Exception:
            continue
        if not isinstance(interface, dict) or (interface.get("codegen") or {}).get(
            "cpp"
        ):
            continue  # base-class documents (rclcpp, rclcpp_lifecycle) are not node definitions
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            continue
        out.append((pkg, name, interface))
    return out


def describe_capture(
    capture: Capture,
    *,
    name: str = "observed_graph",
    include_parameters: bool = True,
    relative_names: bool = True,
    reference: dict | None = None,
    reference_origin: Path | None = None,
    match_index: bool = False,
    workspace: Path | None = None,
    include_infra: bool = False,
) -> tuple[dict, DescribeReport]:
    from ros2nodl.describe import DescribeOptions, node_to_nodl

    report = DescribeReport(failures=dict(capture.failures))
    graph = new_graph(name)
    graph["description"] = "Observed from a running ROS graph by grapl."

    def infra(fqn: str) -> bool:
        return not include_infra and bool(INFRA_NODE.match(split_fqn(fqn)[1]))

    member_of = {
        m: c
        for c, members in capture.containers.items()
        for m in members
        if not infra(m)
    }
    for cname in sorted(capture.containers):
        # The container executable is not observable; take it from the reference when known.
        graph["containers"][cname] = dict(
            ((reference or {}).get("containers") or {}).get(cname) or {}
        )

    candidates = _index_candidates() if match_index else []
    managed = managed_packages(workspace) if workspace else {}
    used_names: set[str] = set()

    for msg in sorted(capture.nodes, key=lambda n: n.name):
        fqn = msg.name
        if fqn in capture.containers or infra(fqn):
            continue
        result = node_to_nodl(
            msg,
            DescribeOptions(include_parameters=include_parameters, keep_hidden=False),
        )
        report.gaps.extend(f"{fqn}: {g.path}: {g.reason}" for g in result.gaps)
        interface = observed_interface(result.doc, fqn, relative_names)
        actual = instance_interface(
            {
                "packages": {"_": {"nodes": {"_": {"interface": interface}}}},
                "instances": {fqn: {"node": "_/_"}},
            },
            fqn,
        ).doc

        instance = None
        if (
            reference
            and fqn in (reference.get("instances") or {})
            and actual is not None
        ):
            ref_inst = json.loads(json.dumps(reference["instances"][fqn]))
            pkg_name, node_name = ref_inst["node"].split("/")
            ref_pkg = (reference.get("packages") or {}).get(pkg_name) or {}
            ref_def = (ref_pkg.get("nodes") or {}).get(node_name)
            if ref_def is not None:
                probe_graph = json.loads(json.dumps(reference))
                probe_graph["instances"] = {
                    fqn: {k: v for k, v in ref_inst.items() if k != "container"}
                }
                if _conforms(probe_graph, fqn, actual, reference_origin):
                    pkg = graph["packages"].setdefault(
                        pkg_name,
                        {k: v for k, v in ref_pkg.items() if k != "nodes"}
                        | {"nodes": {}},
                    )
                    pkg["nodes"][node_name] = json.loads(json.dumps(ref_def))
                    ref_inst.pop("container", None)
                    instance = ref_inst
                    report.matched[fqn] = ref_inst["node"] + " (reference)"
        if instance is None and candidates and actual is not None:
            _, base_name = split_fqn(fqn)
            ordered = sorted(candidates, key=lambda c: c[1] != base_name)
            for pkg_name, node_name, cand in ordered:
                remaps = match_definition(
                    pkg_name,
                    node_name,
                    cand,
                    fqn,
                    actual,
                    allow_remaps=node_name == base_name,
                )
                if remaps is None:
                    continue
                pkg = graph["packages"].setdefault(
                    pkg_name, {"external": pkg_name not in managed, "nodes": {}}
                )
                pkg["nodes"][node_name] = {"interface": cand}
                if cand.get("description"):
                    pkg["nodes"][node_name]["description"] = cand["description"]
                instance = {"node": f"{pkg_name}/{node_name}"}
                if remaps:
                    instance["remappings"] = remaps
                overrides = _parameter_overrides(cand, interface)
                if overrides:
                    instance["parameters"] = overrides
                report.matched[fqn] = instance["node"] + (
                    f" (remapped: {remaps})" if remaps else ""
                )
                break
        if instance is None:
            namespace, base_name = split_fqn(fqn)
            def_name = _identifier(base_name)
            if def_name in used_names:
                def_name = _identifier(fqn)
            while def_name in used_names:
                def_name += "_"
            used_names.add(def_name)
            pkg = graph["packages"].setdefault(
                OBSERVED_PACKAGE,
                {
                    "description": "Nodes observed at runtime whose source package is unknown.",
                    "external": True,
                    "nodes": {},
                },
            )
            pkg["nodes"][def_name] = {
                "description": f"Observed from {fqn}",
                "interface": interface,
            }
            instance = {"node": f"{OBSERVED_PACKAGE}/{def_name}"}
        if fqn in member_of:
            instance["container"] = member_of[fqn]
        graph["instances"][fqn] = instance

    # Container members that were listed but not observed still belong to the graph's shape.
    for member, cname in member_of.items():
        if member not in graph["instances"]:
            report.failures.setdefault(
                member, f"listed by container {cname} but not observed"
            )
    return graph, report
