"""
Graph document: loading, validation, serialisation and small accessors.

A graph document is kept as plain JSON-compatible dicts so it round-trips through the
web editor unchanged.  NoDL interfaces inside it are validated with ``nodl_schema`` and
parsed into ``NodlDocument`` models only where semantics are needed.
"""

from __future__ import annotations

import copy
import importlib.resources as ir
import json
from pathlib import Path
from typing import Any

import yaml
from jsonschema.validators import Draft7Validator

import grapl  # noqa: F401  (warning filter)
from nodl_schema import validate as validate_nodl

GRAPH_VERSION = 1
DEFAULT_CONTAINER_PACKAGE = "rclcpp_components"
DEFAULT_CONTAINER_EXECUTABLE = "component_container"
BASE_NODE_REF = "nodl://rclcpp/node"
BASE_LIFECYCLE_REF = "nodl://rclcpp_lifecycle/lifecycle_node"
BASE_REFS = {"node": BASE_NODE_REF, "lifecycle_node": BASE_LIFECYCLE_REF}

_validator: Draft7Validator | None = None


class GraphError(Exception):
    """A graph document is invalid or inconsistent."""


def _schema_validator() -> Draft7Validator:
    global _validator
    if _validator is None:
        text = (ir.files("grapl") / "schema" / "graph.schema.yaml").read_text(
            encoding="utf-8"
        )
        _validator = Draft7Validator(yaml.safe_load(text))
    return _validator


def new_graph(name: str = "my_graph") -> dict:
    return {
        "graph_version": GRAPH_VERSION,
        "name": name,
        "description": "",
        "packages": {},
        "instances": {},
        "containers": {},
        "topics": {},
    }


def normalise(doc: dict) -> dict:
    """Return a copy with every optional top-level mapping present."""
    doc = copy.deepcopy(doc)
    for key in ("packages", "instances", "containers", "topics"):
        if doc.get(key) is None:
            doc[key] = {}
    for pkg in doc["packages"].values():
        if pkg.get("nodes") is None:
            pkg["nodes"] = {}
    return doc


def validation_errors(doc: Any) -> list[str]:
    """Return human-readable validation errors (empty when the document is valid)."""
    if not isinstance(doc, dict):
        return ["graph document must be a mapping"]
    errors = []
    for err in sorted(
        _schema_validator().iter_errors(doc), key=lambda e: list(e.absolute_path)
    ):
        where = ".".join(str(p) for p in err.absolute_path) or "<root>"
        errors.append(f"{where}: {err.message}")
    if errors:
        return errors

    doc = normalise(doc)
    for pkg_name, pkg in doc["packages"].items():
        for node_name, node in pkg["nodes"].items():
            where = f"packages.{pkg_name}.nodes.{node_name}.interface"
            try:
                validate_nodl(node["interface"])
            except Exception as exc:  # jsonschema.ValidationError
                path = ".".join(str(p) for p in getattr(exc, "absolute_path", []))
                msg = getattr(exc, "message", str(exc))
                errors.append(f'{where}{"." + path if path else ""}: {msg}')
    for fqn, inst in doc["instances"].items():
        if lookup_definition(doc, inst["node"]) is None:
            errors.append(
                f'instances.{fqn}.node: unknown node definition {inst["node"]!r}'
            )
        container = inst.get("container")
        if container and container not in doc["containers"]:
            errors.append(f"instances.{fqn}.container: unknown container {container!r}")
        if fqn in doc["containers"]:
            errors.append(f"instances.{fqn}: name is also used by a container")
    return errors


def validate_graph(doc: Any) -> dict:
    errors = validation_errors(doc)
    if errors:
        raise GraphError("invalid graph document:\n  " + "\n  ".join(errors))
    return normalise(doc)


def parse_graph(text: str) -> dict:
    data = yaml.safe_load(text)
    return validate_graph(data)


def load_graph(path: Path | str) -> dict:
    return parse_graph(Path(path).read_text())


def _strip_empty(doc: dict) -> dict:
    out = {}
    for key, value in doc.items():
        if (
            key in ("packages", "instances", "containers", "topics", "layout")
            and not value
        ):
            continue
        out[key] = value
    return out


class _Dumper(yaml.SafeDumper):
    pass


def _str_presenter(dumper, data):
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _str_presenter)


def dump_graph(doc: dict, fmt: str = "yaml") -> str:
    doc = _strip_empty(normalise(doc))
    if fmt == "json":
        return json.dumps(doc, indent=2) + "\n"
    return yaml.dump(
        doc, Dumper=_Dumper, sort_keys=False, default_flow_style=False, width=100
    )


def save_graph(doc: dict, path: Path | str) -> None:
    path = Path(path)
    fmt = "json" if path.suffix == ".json" else "yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_graph(doc, fmt))


# ---------------------------------------------------------------------------
# Accessors
# ---------------------------------------------------------------------------


def split_ref(ref: str) -> tuple[str, str]:
    pkg, _, node = ref.partition("/")
    return pkg, node


def lookup_definition(doc: dict, ref: str) -> dict | None:
    pkg, node = split_ref(ref)
    return ((doc.get("packages") or {}).get(pkg) or {}).get("nodes", {}).get(node)


def definition_base(interface: dict) -> str | None:
    """Return ``node`` / ``lifecycle_node`` / None for an interface's base-class include."""
    refs = [inc.get("ref") for inc in interface.get("include") or []]
    if BASE_LIFECYCLE_REF in refs:
        return "lifecycle_node"
    if BASE_NODE_REF in refs:
        return "node"
    return None


def split_fqn(fqn: str) -> tuple[str, str]:
    """``/a/b/name`` -> (``/a/b``, ``name``); ``/name`` -> (``/``, ``name``)."""
    namespace, _, name = fqn.rpartition("/")
    return namespace or "/", name


def container_of(doc: dict, fqn: str) -> str | None:
    return ((doc.get("instances") or {}).get(fqn) or {}).get("container")
