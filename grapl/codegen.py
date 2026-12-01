"""
Generate ROS 2 packages for the graph's (non-external) packages.

Code generation is layered on nodl's own generator:

* ``nodl/<node>.nodl.yaml`` is written from the graph; the package's CMake calls
  ``nodl_generate_cpp(<node> ...)`` so ``nodl_generator_cpp`` emits the abstract
  ``<Node>Base`` class (endpoints, QoS, parameters via generate_parameter_library) at every
  build - it is never checked in and never goes stale.
* ``include/<pkg>/<node>_impl.hpp`` / ``src/<node>_impl.cpp`` hold the user's concrete class.
  They are created once.  On regeneration the override declarations between the
  ``<grapl:overrides>`` markers are rewritten from the pure virtuals of the freshly
  generated base class, stubs for new callbacks are inserted above the
  ``grapl:stubs`` marker, and callbacks that left the interface but still have a
  definition are kept as plain (non-override) "orphaned" declarations so the package still
  builds.
* ``CMakeLists.txt`` and ``package.xml`` are regenerated, preserving the ``grapl:user`` block.
* A bringup package gets ``launch/<graph>.launch.py`` (standalone nodes and component
  containers) and an installed copy of the graph for ``ros2 grapl conform``.
"""

from __future__ import annotations

import datetime
import difflib
import json
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

import jinja2
import yaml

import grapl  # noqa: F401
from grapl.model import (
    BASE_NODE_REF,
    DEFAULT_CONTAINER_EXECUTABLE,
    DEFAULT_CONTAINER_PACKAGE,
    definition_base,
    dump_graph,
    lookup_definition,
    split_fqn,
    split_ref,
)
from grapl.workspace import find_packages, is_managed

OVERRIDES_BEGIN = "// <grapl:overrides>"
OVERRIDES_END = "// </grapl:overrides>"
INCLUDES_BEGIN = "// <grapl:includes>"
INCLUDES_END = "// </grapl:includes>"
_ROS_TYPE_IN_CPP = re.compile(r"\b([a-z][a-z0-9_]*)::(msg|srv|action)::([A-Z]\w*)")
STUBS_MARKER = "// grapl:stubs"
USER_BEGIN = {"cmake": "# <grapl:user>", "xml": "<!-- <grapl:user> -->"}
USER_END = {"cmake": "# </grapl:user>", "xml": "<!-- </grapl:user> -->"}
_PURE_VIRTUAL = re.compile(
    r"^\s*virtual\s+(?P<ret>[^()]+?)\s+(?P<name>\w+)\((?P<args>.*)\)\s*=\s*0;\s*$"
)
_MAX_LINE = 100


@dataclass
class PlannedFile:
    path: str  # absolute
    rel: str  # relative to the output root, for display
    status: str  # new | modified | unchanged | merged
    owner: str  # generated | user
    content: str
    old: str | None = None
    notes: list[str] = field(default_factory=list)

    def diff(self) -> str:
        if self.status == "unchanged":
            return ""
        old = (self.old or "").splitlines(keepends=True)
        new = self.content.splitlines(keepends=True)
        return "".join(difflib.unified_diff(old, new, f"a/{self.rel}", f"b/{self.rel}"))


@dataclass
class Plan:
    files: list[PlannedFile] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    packages: dict[str, str] = field(default_factory=dict)  # name -> directory

    def changed(self) -> list[PlannedFile]:
        return [f for f in self.files if f.status != "unchanged"]

    def to_json(self, with_content: bool = True) -> dict:
        files = []
        for f in self.files:
            d = asdict(f)
            d["diff"] = f.diff()
            d.pop("old")
            if not with_content:
                d.pop("content")
            files.append(d)
        return {"files": files, "warnings": self.warnings, "packages": self.packages}


@dataclass
class Callback:
    ret: str
    name: str
    args: list[str]

    def declaration(self, indent: str, suffix: str) -> str:
        one = f"{indent}{self.ret} {self.name}({', '.join(self.args)}){suffix};"
        if len(one) <= _MAX_LINE:
            return one
        return (
            f"{indent}{self.ret} {self.name}(\n"
            + _wrap_args(self.args, indent + "  ")
            + f"){suffix};"
        )

    def definition(self, cls: str) -> str:
        head = f'{self.ret} {cls}::{self.name}({", ".join(self.args)})'
        if len(head) > _MAX_LINE:
            head = (
                f"{self.ret} {cls}::{self.name}(\n" + _wrap_args(self.args, "  ") + ")"
            )
        body = [f"  (void){_arg_name(a)};" for a in self.args if _arg_name(a)]
        if self.name.endswith("_accepted"):
            body.append(
                "  // TODO(grapl): execute the goal. Do not block here; hand off to a thread."
            )
        else:
            body.append(f"  // TODO(grapl): implement {self.name}")
        if self.ret.endswith("GoalResponse"):
            body.append("  return rclcpp_action::GoalResponse::ACCEPT_AND_EXECUTE;")
        elif self.ret.endswith("CancelResponse"):
            body.append("  return rclcpp_action::CancelResponse::ACCEPT;")
        elif self.ret != "void":
            body.append("  return {};")
        return head + "\n{\n" + "\n".join(body) + "\n}\n"


def _wrap_args(args: list[str], indent: str) -> str:
    """One argument per line; an argument too long for a line puts its name on the next."""
    lines = []
    for i, arg in enumerate(args):
        tail = "," if i < len(args) - 1 else ") override;"
        if len(indent + arg + tail) > _MAX_LINE and " " in arg:
            type_part, name = arg.rsplit(" ", 1)
            lines.append(f"{indent}{type_part}\n{indent}{name}")
        else:
            lines.append(indent + arg)
    return ",\n".join(lines)


def _split_args(args: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in args:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def _arg_name(arg: str) -> str:
    m = re.search(r"(\w+)\s*$", arg)
    return m.group(1) if m else ""


def pure_virtuals(base_header: str) -> list[Callback]:
    out = []
    for line in base_header.splitlines():
        m = _PURE_VIRTUAL.match(line)
        if m:
            out.append(
                Callback(
                    m.group("ret").strip(),
                    m.group("name"),
                    _split_args(m.group("args")),
                )
            )
    return out


def pascal(name: str) -> str:
    return "".join(w.capitalize() for w in name.split("_") if w)


def _env() -> jinja2.Environment:
    return jinja2.Environment(
        loader=jinja2.PackageLoader("grapl", "templates"),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        undefined=jinja2.StrictUndefined,
    )


def _maintainer(pkg: dict) -> tuple[str, str]:
    text = (pkg.get("maintainer") or "").strip()
    m = re.match(r"^(.*?)\s*<([^>]+)>$", text)
    if m:
        return m.group(1) or m.group(2), m.group(2)
    return (text or "TODO"), "todo@example.com"


def _preserve_block(old: str | None, new: str, style: str) -> str:
    if not old:
        return new
    begin, end = USER_BEGIN[style], USER_END[style]
    o1, o2 = old.find(begin), old.find(end)
    n1, n2 = new.find(begin), new.find(end)
    if min(o1, o2, n1, n2) < 0:
        return new
    return new[:n1] + old[o1:o2] + new[n2:]


def nodl_text(interface: dict, pkg: str, node: str, graph_name: str) -> str:
    header = (
        f"# NoDL interface of {pkg}/{node}.\n"
        f"# Generated by grapl from graph '{graph_name}' - edit the graph, not this file.\n"
    )
    return header + yaml.safe_dump(
        interface, sort_keys=False, default_flow_style=False, width=100
    )


@dataclass
class _NodeGen:
    name: str
    cls: str
    base_class: str
    plugin: str
    executable: str
    callbacks: list[Callback]
    deps: list[str]
    lifecycle: bool
    has_parameters: bool
    extra_deps: list[str] = field(
        default_factory=list
    )  # packages only orphaned callbacks still use


def _generate_base(
    interface: dict, node: str, tmp: Path
) -> tuple[str, list[str], list[str]]:
    """Run nodl_generator_cpp on the interface: (base header, ros deps, warnings)."""
    from nodl_generator_cpp.generate import cmake_deps, generate_cpp

    path = tmp / f"{node}.nodl.yaml"
    path.write_text(yaml.safe_dump(interface, sort_keys=False))
    files = generate_cpp(path, node)
    header = next(f.content for f in files if f.filename == f"{node}.hpp")
    deps = cmake_deps(path, node).ros_deps
    return header, deps, []


class _Planner:
    def __init__(self, graph, output_dir, workspace, overwrite_unmanaged):
        self.graph = graph
        self.output_dir = Path(output_dir).resolve()
        self.existing = find_packages(workspace) if workspace else {}
        self.existing.update(
            {
                k: v
                for k, v in find_packages(self.output_dir).items()
                if k not in self.existing
            }
        )
        self.overwrite_unmanaged = overwrite_unmanaged
        self.plan = Plan()
        self.env = _env()
        self.year = datetime.date.today().year

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.output_dir))
        except ValueError:
            return str(path)

    def add(
        self,
        path: Path,
        content: str,
        owner: str = "generated",
        notes=None,
        status=None,
    ) -> PlannedFile:
        old = path.read_text() if path.is_file() else None
        if status is None:
            status = (
                "new"
                if old is None
                else ("unchanged" if old == content else "modified")
            )
        pf = PlannedFile(
            str(path), self.rel(path), status, owner, content, old, list(notes or [])
        )
        self.plan.files.append(pf)
        return pf

    def package_dir(self, name: str) -> Path | None:
        if name in self.existing:
            path = self.existing[name]
            if not is_managed(path) and not self.overwrite_unmanaged:
                self.plan.warnings.append(
                    f"{name}: package exists at {path} but was not generated by grapl; "
                    "skipped "
                    "(set the package external, or allow overwriting unmanaged packages)"
                )
                return None
            return path
        return self.output_dir / name

    # -- node packages ---------------------------------------------------------

    def node_package(self, pkg_name: str, pkg: dict) -> None:
        nodes = pkg.get("nodes") or {}
        if not nodes:
            return
        pkg_dir = self.package_dir(pkg_name)
        if pkg_dir is None:
            return
        self.plan.packages[pkg_name] = str(pkg_dir)
        maintainer, email = _maintainer(pkg)
        gens: list[_NodeGen] = []
        deps: set[str] = {"rclcpp", "rclcpp_components"}
        with tempfile.TemporaryDirectory() as tmp:
            for node_name in sorted(nodes):
                definition = nodes[node_name]
                interface = json.loads(json.dumps(definition["interface"]))
                if definition.get("description") and not interface.get("description"):
                    interface["description"] = definition["description"]
                if definition_base(interface) is None:
                    interface.setdefault("include", []).insert(
                        0, {"ref": BASE_NODE_REF}
                    )
                    self.plan.warnings.append(
                        f"{pkg_name}/{node_name}: no base-class include; using {BASE_NODE_REF}"
                    )
                if any(
                    str(i.get("ref", "")).startswith("local://")
                    for i in interface.get("include") or []
                ):
                    self.plan.warnings.append(
                        f"{pkg_name}/{node_name}: local:// includes are not supported "
                        "by the generator"
                    )
                try:
                    header, node_deps, _ = _generate_base(
                        interface, node_name, Path(tmp)
                    )
                except Exception as exc:
                    self.plan.warnings.append(
                        f"{pkg_name}/{node_name}: nodl_generator_cpp failed: {exc}"
                    )
                    continue
                deps.update(node_deps)
                lifecycle = definition_base(interface) == "lifecycle_node"
                if lifecycle:
                    deps.add("rclcpp_lifecycle")
                gens.append(
                    _NodeGen(
                        name=node_name,
                        cls=pascal(node_name),
                        base_class=pascal(node_name) + "Base",
                        plugin=f"{pkg_name}::{pascal(node_name)}",
                        executable=f"{node_name}_node",
                        callbacks=pure_virtuals(header),
                        deps=node_deps,
                        lifecycle=lifecycle,
                        has_parameters=bool(interface.get("parameters")),
                    )
                )
                self.add(
                    pkg_dir / "nodl" / f"{node_name}.nodl.yaml",
                    nodl_text(interface, pkg_name, node_name, self.graph["name"]),
                )
                self.impl_files(pkg_name, pkg_dir, gens[-1], maintainer)
                deps.update(gens[-1].extra_deps)
        if any(g.has_parameters for g in gens):
            deps.add("generate_parameter_library")
        ctx = {
            "package": pkg_name,
            "description": (
                pkg.get("description")
                or f"{pkg_name} nodes generated from NoDL by grapl"
            ),
            "maintainer": maintainer,
            "email": email,
            "graph_name": self.graph["name"],
            "deps": sorted(deps),
            "nodes": gens,
        }
        for fname, style in (("CMakeLists.txt", "cmake"), ("package.xml", "xml")):
            path = pkg_dir / fname
            content = self.env.get_template(f"pkg/{fname}.j2").render(ctx)
            content = _preserve_block(
                path.read_text() if path.is_file() else None, content, style
            )
            self.add(path, content)

    def impl_files(
        self, pkg_name: str, pkg_dir: Path, gen: _NodeGen, holder: str
    ) -> None:
        hpp = pkg_dir / "include" / pkg_name / f"{gen.name}_impl.hpp"
        cpp = pkg_dir / "src" / f"{gen.name}_impl.cpp"
        ctx = {
            "package": pkg_name,
            "node": gen,
            "guard": f"{pkg_name.upper()}__{gen.name.upper()}_IMPL_HPP_",
            "year": self.year,
            "holder": holder if holder != "TODO" else "the package authors",
            "overrides": self.overrides_block(gen, []),
            "stubs": "".join("\n" + cb.definition(gen.cls) for cb in gen.callbacks),
            "stubs_marker": STUBS_MARKER,
        }
        old_cpp = cpp.read_text() if cpp.is_file() else None
        if old_cpp is None:
            self.add(
                cpp, self.env.get_template("pkg/impl.cpp.j2").render(ctx), owner="user"
            )
        else:
            defined = set(re.findall(rf"\b{gen.cls}::(\w+)\s*\(", old_cpp))
            missing = [cb for cb in gen.callbacks if cb.name not in defined]
            content, notes = old_cpp, []
            if missing:
                stubs = "".join(cb.definition(gen.cls) + "\n" for cb in missing)
                if STUBS_MARKER in old_cpp:
                    idx = old_cpp.index(STUBS_MARKER)
                    line_start = old_cpp.rfind("\n", 0, idx) + 1
                    content = old_cpp[:line_start] + stubs + old_cpp[line_start:]
                    notes.append("added stubs: " + ", ".join(cb.name for cb in missing))
                else:
                    notes.append(
                        "stub marker missing; add these by hand: "
                        + ", ".join(cb.name for cb in missing)
                    )
            self.add(
                cpp,
                content,
                owner="user",
                notes=notes,
                status="merged" if content != old_cpp else "unchanged",
            )

        old_hpp = hpp.read_text() if hpp.is_file() else None
        if old_hpp is None:
            self.add(
                hpp, self.env.get_template("pkg/impl.hpp.j2").render(ctx), owner="user"
            )
            return
        b, e = old_hpp.find(OVERRIDES_BEGIN), old_hpp.find(OVERRIDES_END)
        if b < 0 or e < 0:
            self.add(
                hpp,
                old_hpp,
                owner="user",
                notes=["override markers missing; header not updated"],
                status="unchanged",
            )
            return
        line_start = old_hpp.rfind("\n", 0, b) + 1
        line_end = old_hpp.find("\n", e)
        line_end = len(old_hpp) if line_end < 0 else line_end
        old_region = old_hpp[line_start:line_end]
        cpp_text = next(
            (f.content for f in self.plan.files if f.path == str(cpp)), old_cpp or ""
        )
        defined = set(re.findall(rf"\b{gen.cls}::(\w+)\s*\(", cpp_text))
        current = {cb.name for cb in gen.callbacks}
        orphans = []
        for decl in _region_declarations(old_region):
            name = re.search(r"(\w+)\s*\(", decl).group(1)
            if name not in current and name in defined:
                orphans.append(re.sub(r"\s*override\s*;", ";", decl))
        region = self.overrides_block(gen, orphans)
        content = old_hpp[:line_start] + region + old_hpp[line_end:]
        content = self.orphan_includes(content, gen, orphans)
        notes = (
            [
                "orphaned (left in place): "
                + ", ".join(re.search(r"(\w+)\s*[(]", o).group(1) for o in orphans)
            ]
            if orphans
            else []
        )
        self.add(
            hpp,
            content,
            owner="user",
            notes=notes,
            status="merged" if content != old_hpp else "unchanged",
        )

    @staticmethod
    def orphan_includes(header: str, gen: _NodeGen, orphans: list[str]) -> str:
        """Keep orphaned callbacks compiling: include their types and depend on their packages."""
        from nodl_generator_cpp.ros_to_cpp import ros_type_to_header

        includes, pkgs = set(), set()
        for decl in orphans:
            for pkg, kind, name in _ROS_TYPE_IN_CPP.findall(decl):
                if pkg in ("rclcpp", "rclcpp_action"):
                    continue
                includes.add(ros_type_to_header(f"{pkg}/{kind}/{name}"))
                pkgs.add(pkg)
            if "rclcpp_action::" in decl:
                includes.add("rclcpp_action/rclcpp_action.hpp")
                pkgs.add("rclcpp_action")
        new_extra = sorted(pkgs - set(gen.deps))
        gen.extra_deps = new_extra
        b, e = header.find(INCLUDES_BEGIN), header.find(INCLUDES_END)
        if b < 0 or e < 0:
            return header
        line_start = header.rfind("\n", 0, b) + 1
        line_end = header.find("\n", e)
        lines = (
            [INCLUDES_BEGIN]
            + [
                f"#include <{h}>  // used by orphaned callbacks"
                for h in sorted(includes)
            ]
            + [INCLUDES_END]
        )
        return header[:line_start] + "\n".join(lines) + header[line_end:]

    @staticmethod
    def overrides_block(gen: _NodeGen, orphans: list[str]) -> str:
        lines = [
            f"  {OVERRIDES_BEGIN}",
            "  // Managed by grapl: rewritten from the NoDL interface when it changes.",
        ]
        lines += [cb.declaration("  ", " override") for cb in gen.callbacks]
        if not gen.callbacks:
            lines.append("  // (the interface has no callbacks)")
        if orphans:
            lines.append(
                "  // Orphaned: no longer in the NoDL interface; delete with the definitions."
            )
            lines += orphans
        lines.append(f"  {OVERRIDES_END}")
        return "\n".join(lines)

    # -- bringup ---------------------------------------------------------------

    def bringup(self, generated: dict[str, dict]) -> None:
        instances = self.graph.get("instances") or {}
        if not instances:
            return
        name = self.graph.get("bringup_package") or f'{self.graph["name"]}_bringup'
        pkg_dir = self.package_dir(name)
        if pkg_dir is None:
            return
        self.plan.packages[name] = str(pkg_dir)
        standalone, containers, skipped, exec_deps = [], {}, [], set()
        for cname, cont in sorted((self.graph.get("containers") or {}).items()):
            ns, short = split_fqn(cname)
            containers[cname] = {
                "name": short,
                "namespace": ns,
                "package": cont.get("package", DEFAULT_CONTAINER_PACKAGE),
                "executable": cont.get("executable", DEFAULT_CONTAINER_EXECUTABLE),
                "nodes": [],
            }
            exec_deps.add(containers[cname]["package"])
        for fqn, inst in sorted(instances.items()):
            pkg_name, node_name = split_ref(inst["node"])
            definition = lookup_definition(self.graph, inst["node"]) or {}
            if pkg_name in generated:
                executable, plugin = (
                    f"{node_name}_node",
                    f"{pkg_name}::{pascal(node_name)}",
                )
            else:
                executable, plugin = definition.get("executable"), definition.get(
                    "plugin"
                )
            ns, short = split_fqn(fqn)
            entry = {
                "fqn": fqn,
                "package": pkg_name,
                "name": short,
                "namespace": ns,
                "executable": executable,
                "plugin": plugin,
                "remappings": list((inst.get("remappings") or {}).items()),
                "parameters": inst.get("parameters") or {},
            }
            container = inst.get("container")
            if container and plugin and container in containers:
                containers[container]["nodes"].append(entry)
            elif not container and executable:
                standalone.append(entry)
            else:
                skipped.append(
                    (fqn, "no plugin class" if container else "no executable")
                )
                continue
            exec_deps.add(pkg_name)
        ctx = {
            "package": name,
            "graph": self.graph,
            "graph_name": self.graph["name"],
            "description": (
                f"Launch and graph description for '{self.graph['name']}' "
                "(generated by grapl)"
            ),
            "maintainer": "TODO",
            "email": "todo@example.com",
            "standalone": standalone,
            "containers": list(containers.values()),
            "skipped": skipped,
            "exec_deps": sorted(exec_deps | {"launch", "launch_ros"}),
            "pyrepr": _pyrepr,
            "pyarg": _pyarg,
        }
        for fname, style in (("CMakeLists.txt", "cmake"), ("package.xml", "xml")):
            path = pkg_dir / fname
            content = self.env.get_template(f"bringup/{fname}.j2").render(ctx)
            content = _preserve_block(
                path.read_text() if path.is_file() else None, content, style
            )
            self.add(path, content)
        self.add(
            pkg_dir / "launch" / f'{self.graph["name"]}.launch.py',
            self.env.get_template("bringup/launch.py.j2").render(ctx),
        )
        self.add(
            pkg_dir / "graph" / f'{self.graph["name"]}.graph.yaml',
            dump_graph({k: v for k, v in self.graph.items() if k != "layout"}),
        )
        for fqn, why in skipped:
            self.plan.warnings.append(f"launch: {fqn} left out ({why})")


def _region_declarations(region: str) -> list[str]:
    """Return the declarations (possibly multi-line) between the override markers."""
    text = "\n".join(
        line for line in region.splitlines() if not line.strip().startswith("//")
    )
    return [d.strip("\n") + ";" for d in text.split(";") if d.strip()]


def _pyrepr(value) -> str:
    """Python literal for generated launch files (``repr``: single-quoted, as ROS 2 Python is)."""
    return repr(value)


def _pyarg(name: str, value, indent: int, wrap=None) -> str:
    """
    Format ``name=<literal>,`` for a launch file, one element per line past 99 columns.

    ``wrap`` puts the literal inside a list (``parameters=[{...}]``).
    """
    literal = repr(value)
    one = f"{name}={'[' + literal + ']' if wrap else literal},"
    if indent + len(one) <= 99 or not isinstance(value, (list, dict)) or not value:
        return one
    pad = " " * (indent + (8 if wrap else 4))
    if isinstance(value, dict):
        items = [f"{pad}{k!r}: {v!r}," for k, v in value.items()]
        opener, closer = "{", "}"
    else:
        items = [f"{pad}{v!r}," for v in value]
        opener, closer = "[", "]"
    if wrap:
        inner = " " * (indent + 4)
        return "\n".join(
            [
                f"{name}=[",
                f"{inner}{opener}",
                *items,
                f"{inner}{closer}",
                " " * indent + "],",
            ]
        )
    return "\n".join([f"{name}={opener}", *items, " " * indent + f"{closer},"])


def plan_generation(
    graph: dict,
    *,
    output_dir: Path | str,
    workspace: Path | str | None = None,
    packages: list[str] | None = None,
    bringup: bool = True,
    overwrite_unmanaged: bool = False,
) -> Plan:
    planner = _Planner(graph, output_dir, workspace, overwrite_unmanaged)
    generated = {}
    for pkg_name, pkg in sorted((graph.get("packages") or {}).items()):
        if pkg.get("external"):
            continue
        generated[pkg_name] = pkg
        if packages and pkg_name not in packages:
            continue
        planner.node_package(pkg_name, pkg)
    if bringup:
        planner.bringup(generated)
    return planner.plan


def write_plan(plan: Plan) -> list[str]:
    written = []
    for f in plan.changed():
        path = Path(f.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f.content)
        written.append(f.path)
    return written
