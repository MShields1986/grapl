"""
Command line: ``ros2 grapl <verb>`` (and the standalone ``grapl`` script).

Verbs mirror ``ros2 nodl`` but for the whole graph:

  observe   capture the running graph (rosgraph_msgs/Graph + containers) to YAML
  describe  produce a graph document from the running graph or a capture
  conform   check the running graph (or a capture) against a graph document
  diff      semantic diff between two graphs (documents, captures, or `live`)
  validate  validate graph documents and report lint (types, QoS compatibility, ...)
  generate  generate packages / launch from a graph document using nodl_generator_cpp
  serve     web UI to inspect, edit, diff and generate graphs
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

import grapl  # noqa: F401

LIVE = "live"


def _eprint(*args):
    print(*args, file=sys.stderr)


# ---------------------------------------------------------------------------
# Shared option groups
# ---------------------------------------------------------------------------


def add_observe_args(parser: argparse.ArgumentParser) -> None:
    g = parser.add_argument_group("live observation")
    g.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        metavar="SEC",
        help="Per-node observation timeout (default: %(default)s).",
    )
    g.add_argument(
        "--discovery-wait",
        type=float,
        default=2.0,
        metavar="SEC",
        help="Discovery settle time before listing nodes (default: %(default)s).",
    )
    g.add_argument(
        "--no-params", action="store_true", help="Skip parameter collection."
    )
    g.add_argument(
        "--include-hidden",
        action="store_true",
        help="Include hidden nodes (names starting with _).",
    )
    g.add_argument(
        "--node",
        dest="include",
        action="append",
        metavar="PATTERN",
        help="Only observe nodes matching this fnmatch pattern (repeatable).",
    )
    g.add_argument(
        "--exclude",
        action="append",
        metavar="PATTERN",
        help="Skip nodes matching this fnmatch pattern (repeatable).",
    )
    g.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=8,
        help="Parallel node observations (default: %(default)s).",
    )


def observe_kwargs(args) -> dict:
    return {
        "timeout": args.timeout,
        "discovery_wait": args.discovery_wait,
        "include_parameters": not args.no_params,
        "include_hidden": args.include_hidden,
        "include": args.include,
        "exclude": args.exclude,
        "jobs": args.jobs,
    }


def _progress(verbose: bool):
    if not verbose:
        return None
    return lambda fqn, ok: _eprint(f"  observed {fqn}" if ok else f"  FAILED   {fqn}")


def is_capture_file(path: Path) -> bool:
    try:
        data = yaml.safe_load(path.read_text())
    except Exception:
        return False
    if not isinstance(data, dict) or "graph_version" in data:
        return False
    # Captures carry a ``graph`` section; a bare rosgraph_msgs/Graph has ``nodes``.
    return "grapl_capture" in data or "graph" in data or "nodes" in data


def load_source(
    source: str, args, *, describe_kwargs: dict | None = None, quiet: bool = False
):
    """Return (graph, origin path or None, report or None) for a graph file, capture or `live`."""
    from grapl.describe import describe_capture
    from grapl.model import load_graph
    from grapl.observe import load_capture, observe_live

    describe_kwargs = describe_kwargs or {}
    if source == LIVE:
        if not quiet:
            _eprint("observing live graph...")
        capture = observe_live(
            **observe_kwargs(args), progress=_progress(getattr(args, "verbose", False))
        )
        graph, report = describe_capture(
            capture,
            include_parameters=not args.no_params,
            include_infra=getattr(args, "include_hidden", False),
            **describe_kwargs,
        )
        return graph, None, report
    path = Path(source)
    if is_capture_file(path):
        graph, report = describe_capture(
            load_capture(path),
            include_parameters=not getattr(args, "no_params", False),
            include_infra=getattr(args, "include_hidden", False),
            **describe_kwargs,
        )
        return graph, None, report
    return load_graph(path), path.resolve(), None


def _print_report(report, verbose: bool = False) -> None:
    if report is None:
        return
    for fqn, why in sorted(report.failures.items()):
        _eprint(f"warning: could not observe {fqn}: {why}")
    if verbose:
        for gap in report.gaps:
            _eprint(f"gap: {gap}")
        for fqn, ref in sorted(report.matched.items()):
            _eprint(f"matched {fqn} -> {ref}")
    elif report.gaps:
        _eprint(
            f"note: {len(report.gaps)} field(s) could not be recovered exactly (use -v to list)"
        )


# ---------------------------------------------------------------------------
# Verbs
# ---------------------------------------------------------------------------


class Verb:
    name = ""
    summary = ""

    def add_arguments(self, parser):
        pass

    def main(self, args) -> int:
        raise NotImplementedError


class ObserveVerb(Verb):
    name = "observe"
    summary = "Capture the running graph (rosgraph_msgs/Graph + container membership) to YAML."

    def add_arguments(self, parser):
        parser.add_argument(
            "-o",
            "--output",
            type=Path,
            help="Write the capture here (default: stdout).",
        )
        parser.add_argument("-v", "--verbose", action="store_true")
        add_observe_args(parser)

    def main(self, args) -> int:
        from grapl.observe import observe_live, save_capture

        capture = observe_live(**observe_kwargs(args), progress=_progress(args.verbose))
        for fqn, why in sorted(capture.failures.items()):
            _eprint(f"warning: could not observe {fqn}: {why}")
        text = save_capture(capture, args.output)
        if not args.output:
            sys.stdout.write(text)
        else:
            _eprint(
                f"wrote {args.output}: {len(capture.nodes)} nodes, "
                f"{len(capture.containers)} containers"
            )
        return 0


class DescribeVerb(Verb):
    name = "describe"
    summary = "Create a graph document from the running graph or a capture."

    def add_arguments(self, parser):
        parser.add_argument(
            "--from",
            dest="from_file",
            metavar="FILE",
            help="Describe a capture (from `observe`) instead of the live graph.",
        )
        parser.add_argument(
            "-o",
            "--output",
            type=Path,
            help="Write YAML/JSON (by extension) instead of stdout.",
        )
        parser.add_argument(
            "--name",
            default="observed_graph",
            help="Graph name (default: %(default)s).",
        )
        parser.add_argument(
            "--reference",
            type=Path,
            metavar="GRAPH",
            help="Reuse definitions/instances from this graph for nodes that conform to it.",
        )
        parser.add_argument(
            "--match-index",
            action="store_true",
            help="Match nodes against NoDL documents registered in the ament index.",
        )
        parser.add_argument(
            "--workspace",
            type=Path,
            metavar="SRC",
            help="Source tree; index matches managed by grapl there stay editable.",
        )
        parser.add_argument(
            "--absolute-names",
            action="store_true",
            help="Keep observed absolute names instead of node-relative ones.",
        )
        parser.add_argument("-v", "--verbose", action="store_true")
        add_observe_args(parser)

    def main(self, args) -> int:
        from grapl.model import dump_graph, load_graph

        kwargs = {
            "name": args.name,
            "relative_names": not args.absolute_names,
            "match_index": args.match_index,
            "workspace": args.workspace,
        }
        if args.reference:
            kwargs["reference"] = load_graph(args.reference)
            kwargs["reference_origin"] = args.reference.resolve()
        graph, _, report = load_source(
            args.from_file or LIVE, args, describe_kwargs=kwargs
        )
        _print_report(report, args.verbose)
        fmt = "json" if args.output and args.output.suffix == ".json" else "yaml"
        text = dump_graph(graph, fmt)
        if args.output:
            args.output.write_text(text)
            _eprint(
                f'wrote {args.output}: {len(graph["instances"])} nodes, '
                f'{len(graph["containers"])} containers'
            )
        else:
            sys.stdout.write(text)
        return 0


class ConformVerb(Verb):
    name = "conform"
    summary = "Check the running graph (or a capture) against a graph document."

    def add_arguments(self, parser):
        parser.add_argument(
            "--file",
            type=Path,
            required=True,
            metavar="GRAPH",
            help="Graph document declaring the expected graph.",
        )
        parser.add_argument(
            "--from",
            dest="from_file",
            metavar="FILE",
            help="Check a capture instead of the live graph.",
        )
        parser.add_argument(
            "--ignore",
            action="append",
            default=[],
            metavar="PATTERN",
            help="Ignore nodes/containers matching this fnmatch pattern.",
        )
        parser.add_argument(
            "--strict",
            action="store_true",
            help="Fail on unverifiable differences too.",
        )
        parser.add_argument(
            "--json", action="store_true", help="Print differences as JSON."
        )
        parser.add_argument("-v", "--verbose", action="store_true")
        add_observe_args(parser)

    def main(self, args) -> int:
        from grapl.compare import as_dicts, conform, conform_failed, render
        from grapl.model import load_graph

        spec = load_graph(args.file)
        observed, _, report = load_source(args.from_file or LIVE, args)
        _print_report(report, args.verbose)
        diffs = conform(
            spec, observed, spec_origin=args.file.resolve(), ignore=args.ignore
        )
        if args.json:
            print(json.dumps(as_dicts(diffs), indent=2))
        else:
            sys.stdout.write(render(diffs, colour=sys.stdout.isatty()))
        failed = conform_failed(diffs, args.strict)
        if not args.json:
            print(f"{args.file}: " + ("does NOT conform" if failed else "conforms"))
        return int(failed)


class DiffVerb(Verb):
    name = "diff"
    summary = (
        "Semantic diff between two graphs: documents, captures, or `live` (default B)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "a", metavar="A", help="Graph document, capture file, or `live`."
        )
        parser.add_argument(
            "b",
            metavar="B",
            nargs="?",
            default=LIVE,
            help="Graph document, capture file, or `live` (default).",
        )
        parser.add_argument(
            "--json", action="store_true", help="Print differences as JSON."
        )
        parser.add_argument(
            "--exit-code", action="store_true", help="Exit 1 when the graphs differ."
        )
        parser.add_argument("-v", "--verbose", action="store_true")
        add_observe_args(parser)

    def main(self, args) -> int:
        from grapl.compare import as_dicts, diff_graphs, render

        a, a_origin, ra = load_source(args.a, args)
        b, b_origin, rb = load_source(args.b, args)
        _print_report(ra, args.verbose)
        _print_report(rb, args.verbose)
        diffs = diff_graphs(a, b, a_origin=a_origin, b_origin=b_origin)
        if args.json:
            print(json.dumps(as_dicts(diffs), indent=2))
        else:
            sys.stdout.write(render(diffs, colour=sys.stdout.isatty()))
        return int(bool(diffs) and args.exit_code)


class ValidateVerb(Verb):
    name = "validate"
    summary = "Validate graph documents and lint them (types, QoS, dangling endpoints)."

    def add_arguments(self, parser):
        parser.add_argument("files", nargs="+", type=Path)
        parser.add_argument(
            "--no-lint", action="store_true", help="Schema/NoDL validation only."
        )
        parser.add_argument(
            "--strict", action="store_true", help="Fail on warnings too."
        )

    def main(self, args) -> int:
        from grapl.model import validation_errors
        from grapl.topology import analyse

        rc = 0
        for path in args.files:
            try:
                doc = yaml.safe_load(path.read_text())
            except Exception as exc:
                print(f"{path}: {exc}")
                rc = 1
                continue
            errors = validation_errors(doc)
            if errors:
                print(f"{path}: INVALID")
                for e in errors:
                    print(f"  {e}")
                rc = 1
                continue
            if args.no_lint:
                print(f"{path}: ok")
                continue
            issues = analyse(doc, path.resolve())["issues"]
            bad = [
                i
                for i in issues
                if i["severity"] == "error"
                or (args.strict and i["severity"] == "warning")
            ]
            print(f'{path}: {"FAILED" if bad else "ok"} ({len(issues)} issue(s))')
            for i in issues:
                print(f'  [{i["severity"]}] {i["code"]}: {i["message"]}')
            rc |= int(bool(bad))
        return rc


class GenerateVerb(Verb):
    name = "generate"
    summary = (
        "Generate packages (NoDL docs, node scaffolds, CMake, launch) from a graph."
    )

    def add_arguments(self, parser):
        parser.add_argument("file", type=Path, metavar="GRAPH")
        parser.add_argument(
            "-o",
            "--output-dir",
            type=Path,
            default=Path("."),
            help="Where new packages are created (default: cwd).",
        )
        parser.add_argument(
            "--workspace",
            type=Path,
            metavar="SRC",
            help="Source tree searched for existing packages, updated in place.",
        )
        parser.add_argument(
            "--package",
            action="append",
            metavar="NAME",
            help="Only generate these packages (repeatable).",
        )
        parser.add_argument(
            "--no-bringup",
            action="store_true",
            help="Do not generate the bringup (launch) package.",
        )
        parser.add_argument(
            "--overwrite-unmanaged",
            action="store_true",
            help="Also write into existing packages not generated by grapl.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would change without writing.",
        )
        parser.add_argument(
            "--diff", action="store_true", help="Print unified diffs of changed files."
        )

    def main(self, args) -> int:
        from grapl.codegen import plan_generation, write_plan
        from grapl.model import load_graph

        graph = load_graph(args.file)
        plan = plan_generation(
            graph,
            output_dir=args.output_dir,
            workspace=args.workspace,
            packages=args.package,
            bringup=not args.no_bringup,
            overwrite_unmanaged=args.overwrite_unmanaged,
        )
        for w in plan.warnings:
            _eprint(f"warning: {w}")
        for f in plan.files:
            notes = f'  ({"; ".join(f.notes)})' if f.notes else ""
            print(f"{f.status:>9}  {f.owner:<9} {f.rel}{notes}")
            if args.diff and f.status != "unchanged":
                sys.stdout.write(f.diff())
        if args.dry_run:
            print(f"dry run: {len(plan.changed())} file(s) would change")
            return 0
        written = write_plan(plan)
        print(f"wrote {len(written)} file(s)")
        return 0


class ServeVerb(Verb):
    name = "serve"
    summary = "Serve the web UI for inspecting, editing, diffing and generating graphs."

    def add_arguments(self, parser):
        parser.add_argument(
            "file",
            nargs="?",
            type=Path,
            metavar="GRAPH",
            help="Graph document to open (created on save if missing).",
        )
        parser.add_argument("--host", default="127.0.0.1")
        parser.add_argument("--port", type=int, default=8085)
        parser.add_argument(
            "--output-dir",
            type=Path,
            default=Path("."),
            help="Default directory for generated packages.",
        )
        parser.add_argument(
            "--workspace",
            type=Path,
            metavar="SRC",
            help="Source tree with existing packages (updated in place).",
        )
        parser.add_argument(
            "--baseline",
            metavar="SOURCE",
            help="Initial diff baseline: graph file, capture, or `live`.",
        )
        add_observe_args(parser)

    def main(self, args) -> int:
        from grapl.server import serve

        return serve(args)


VERBS = [
    ObserveVerb,
    DescribeVerb,
    ConformVerb,
    DiffVerb,
    ValidateVerb,
    GenerateVerb,
    ServeVerb,
]


def build_parser(
    parser: argparse.ArgumentParser | None = None,
) -> argparse.ArgumentParser:
    parser = parser or argparse.ArgumentParser(
        prog="grapl",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="verb", metavar="VERB")
    for cls in VERBS:
        verb = cls()
        p = sub.add_parser(verb.name, help=verb.summary, description=verb.summary)
        verb.add_arguments(p)
        p.set_defaults(_verb=verb)
    return parser


def run(args, parser) -> int:
    verb = getattr(args, "_verb", None)
    if verb is None:
        parser.print_help()
        return 0
    try:
        return verb.main(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # user-facing errors; tracebacks are noise here
        if getattr(args, "verbose", False):
            raise
        _eprint(f"{verb.name}: {type(exc).__name__}: {exc}")
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run(args, parser)


if __name__ == "__main__":
    sys.exit(main())
