"""
Effective (runtime) interface of each node instance in a graph.

For an instance this:

1. parses its definition's NoDL interface and resolves ``include`` references with
   ``nodl_schema`` (``nodl://`` from the ament index, ``local://`` relative to the graph file);
2. drops every entity that sits behind a ``codegen.cpp`` barrier, using the same provenance
   walk as ``nodl_generator_cpp`` - these are provided by the base class (``rclcpp::Node``,
   ``LifecycleNode``) and are hidden from observations too;
3. drops framework entities ``ros2nodl describe`` hides (``/rosout``, parameter services...);
4. resolves every endpoint name against the instance FQN and applies its remappings.

The result is a NoDL document with absolute names, directly comparable (via
``nodl_conformance.diff``) with what ``ros2nodl`` describes from a running node.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import grapl  # noqa: F401
from nodl_generator_cpp.provenance import build_provenance_map
from grapl.model import definition_base, lookup_definition, split_ref
from grapl.names import effective_name
from nodl_schema.composition import merge_documents
from nodl_schema.loader import resolve_document
from nodl_schema.models import NodlDocument
from nodl_schema.validation import validate as validate_nodl
from ros2nodl.describe._transform import (
    is_hidden_parameter,
    is_hidden_publisher,
    is_hidden_service,
    is_hidden_subscription,
)

TOPIC_SECTIONS = ("publishers", "subscriptions")
SERVICE_SECTIONS = ("service_servers", "service_clients")
ACTION_SECTIONS = ("action_servers", "action_clients")
ENDPOINT_SECTIONS = TOPIC_SECTIONS + SERVICE_SECTIONS + ACTION_SECTIONS
_TYPE_NAMESPACE = {
    "publishers": "msg",
    "subscriptions": "msg",
    "service_servers": "srv",
    "service_clients": "srv",
    "action_servers": "action",
    "action_clients": "action",
}

# Lifecycle infrastructure is not in ros2nodl's hidden list; match it the same way
# (name tail + type).
_LIFECYCLE_INFRA = {
    ("publishers", "transition_event", "lifecycle_msgs/msg/TransitionEvent"),
    ("service_servers", "change_state", "lifecycle_msgs/srv/ChangeState"),
    ("service_servers", "get_state", "lifecycle_msgs/srv/GetState"),
    (
        "service_servers",
        "get_available_states",
        "lifecycle_msgs/srv/GetAvailableStates",
    ),
    (
        "service_servers",
        "get_available_transitions",
        "lifecycle_msgs/srv/GetAvailableTransitions",
    ),
    (
        "service_servers",
        "get_transition_graph",
        "lifecycle_msgs/srv/GetAvailableTransitions",
    ),
}


def normalise_type(type_name: str, section: str) -> str:
    parts = type_name.split("/")
    if len(parts) == 2:
        return f"{parts[0]}/{_TYPE_NAMESPACE[section]}/{parts[1]}"
    return type_name


def is_framework(section: str, name: str, type_name: str) -> bool:
    type_name = normalise_type(type_name, section)
    tail = name.rsplit("/", 1)[-1]
    if (section, tail, type_name) in _LIFECYCLE_INFRA:
        return True
    if section == "publishers":
        return is_hidden_publisher(name, type_name)
    if section == "subscriptions":
        return is_hidden_subscription(name, type_name)
    if section in SERVICE_SECTIONS:
        return is_hidden_service(name, type_name)
    return False


def is_lifecycle_observation(doc: NodlDocument) -> bool:
    return any(
        s.name.rsplit("/", 1)[-1] == "change_state"
        and normalise_type(s.type, "service_servers")
        == "lifecycle_msgs/srv/ChangeState"
        for s in doc.service_servers or []
    )


@dataclass
class InterfaceInfo:
    """A definition's interface with includes resolved and base-class entities removed."""

    doc: NodlDocument | None
    base: str | None
    error: str | None = None


def _resolve_interface_uncached(
    interface_json: str, origin: str | None
) -> InterfaceInfo:
    interface = json.loads(interface_json)
    base = definition_base(interface)
    try:
        validate_nodl(interface)
        doc = NodlDocument.parse_obj(interface)
        tree = resolve_document(doc, Path(origin) if origin else None)
        _, provenance = build_provenance_map(tree)
        merged = merge_documents(tree.flatten())
    except Exception as exc:
        return InterfaceInfo(doc=None, base=base, error=f"{type(exc).__name__}: {exc}")

    fields = {}
    for section in ENDPOINT_SECTIONS:
        kept = [
            e
            for e in getattr(merged, section) or []
            if (section, e.name) not in provenance
            and not is_framework(section, e.name, e.type)
        ]
        fields[section] = kept or None
    params = {
        name: p
        for name, p in (merged.parameters or {}).items()
        if ("parameters", name) not in provenance and not is_hidden_parameter(name)
    }
    result = NodlDocument(
        nodl_version=2,
        description=merged.description,
        parameters=params or None,
        **fields,
    )
    return InterfaceInfo(doc=result, base=base)


@lru_cache(maxsize=4096)
def _resolve_interface_cached(interface_json: str, origin: str | None) -> InterfaceInfo:
    return _resolve_interface_uncached(interface_json, origin)


def resolve_interface(interface: dict, origin: Path | None = None) -> InterfaceInfo:
    key = json.dumps(interface, sort_keys=True)
    return _resolve_interface_cached(key, str(origin) if origin else None)


@dataclass
class InstanceInterface:
    fqn: str
    node_ref: str
    base: str | None
    doc: NodlDocument | None  # absolute, remapped names
    declared: dict[tuple[str, str], str] = field(
        default_factory=dict
    )  # (section, eff name) -> declared name
    error: str | None = None


def instance_interface(
    graph: dict, fqn: str, origin: Path | None = None
) -> InstanceInterface:
    inst = graph["instances"][fqn]
    ref = inst["node"]
    definition = lookup_definition(graph, ref)
    if definition is None:
        return InstanceInterface(
            fqn, ref, None, None, error=f"unknown node definition {ref!r}"
        )
    info = resolve_interface(definition["interface"], origin)
    if info.doc is None:
        return InstanceInterface(fqn, ref, info.base, None, error=info.error)

    remaps = inst.get("remappings") or {}
    declared = {}
    fields = {}
    for section in ENDPOINT_SECTIONS:
        out = []
        for endpoint in getattr(info.doc, section) or []:
            name = effective_name(endpoint.name, fqn, remaps)
            declared[(section, name)] = endpoint.name
            out.append(
                endpoint.copy(
                    update={
                        "name": name,
                        "type": normalise_type(endpoint.type, section),
                    }
                )
            )
        fields[section] = out or None
    doc = NodlDocument(nodl_version=2, parameters=info.doc.parameters, **fields)
    return InstanceInterface(fqn, ref, info.base, doc, declared)


def all_instance_interfaces(
    graph: dict, origin: Path | None = None
) -> dict[str, InstanceInterface]:
    return {
        fqn: instance_interface(graph, fqn, origin)
        for fqn in sorted(graph.get("instances") or {})
    }


def package_of(ref: str) -> str:
    return split_ref(ref)[0]
