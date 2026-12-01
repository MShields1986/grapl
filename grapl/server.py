"""
Web UI server (stdlib only): inspect, edit, observe, diff, conform and generate graphs.

The browser holds the document being edited and sends it back on every change; the server
owns all ROS semantics (name resolution, NoDL resolution, lint, diff, codegen) and returns the
analysis the UI renders.  Bind address defaults to localhost: the API can read and write files.
"""

from __future__ import annotations

import importlib.resources as ir
import json
import math
import mimetypes
import threading
import traceback
from argparse import Namespace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

import grapl  # noqa: F401
from grapl.cli import LIVE, load_source, observe_kwargs
from grapl.codegen import plan_generation, write_plan
from grapl.compare import as_dicts, conform, diff_graphs
from grapl.describe import describe_capture
from grapl.model import (
    dump_graph,
    load_graph,
    new_graph,
    normalise,
    save_graph,
    validation_errors,
)
from grapl.observe import observe_live
from grapl.topology import analyse


class ApiError(Exception):
    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


class State:
    def __init__(self, args: Namespace):
        self.args = args
        self.lock = threading.RLock()
        self.ros_lock = threading.Lock()  # one live observation at a time
        self.path: Path | None = (
            args.file.resolve() if getattr(args, "file", None) else None
        )
        if self.path and self.path.exists():
            self.doc = load_graph(self.path)
        else:
            self.doc = new_graph(
                self.path.name.split(".")[0] if self.path else "my_graph"
            )
        self.baseline: dict | None = None
        self.baseline_label = ""
        self.output_dir = Path(args.output_dir).resolve()
        self.workspace = (
            Path(args.workspace).resolve() if getattr(args, "workspace", None) else None
        )
        self._types: list[str] | None = None

    @property
    def origin(self) -> Path | None:
        return self.path

    def snapshot(self) -> dict:
        errors = validation_errors(self.doc)
        return {
            "doc": self.doc,
            "path": str(self.path) if self.path else None,
            "baseline": self.baseline_label,
            "output_dir": str(self.output_dir),
            "workspace": str(self.workspace) if self.workspace else None,
            "errors": errors,
            "analysis": self.safe_analysis(errors),
        }

    def safe_analysis(self, errors=None) -> dict | None:
        errors = validation_errors(self.doc) if errors is None else errors
        if errors:
            return None
        try:
            return analyse(self.doc, self.origin)
        except Exception as exc:
            return {
                "instances": {},
                "topics": {},
                "services": {},
                "actions": {},
                "issues": [
                    {
                        "severity": "error",
                        "code": "analysis-failed",
                        "message": f"{type(exc).__name__}: {exc}",
                        "refs": [],
                    }
                ],
            }

    def require_valid(self) -> None:
        errors = validation_errors(self.doc)
        if errors:
            raise ApiError("graph is invalid: " + "; ".join(errors[:5]))

    def interface_types(self) -> list[str]:
        if self._types is None:
            try:
                from rosidl_runtime_py import get_interfaces

                self._types = sorted(
                    f"{pkg}/{name}"
                    for pkg, names in get_interfaces().items()
                    for name in names
                )
            except Exception:
                self._types = []
        return self._types

    def observe(self, body: dict) -> tuple[dict, dict]:
        args = Namespace(**vars(self.args))
        for key in ("timeout", "discovery_wait", "jobs"):
            if body.get(key) is not None:
                setattr(args, key, type(getattr(args, key))(body[key]))
        if body.get("no_params") is not None:
            args.no_params = bool(body["no_params"])
        with self.ros_lock:
            capture = observe_live(**observe_kwargs(args))
        graph, report = describe_capture(
            capture,
            name=body.get("name") or "observed_graph",
            include_parameters=not args.no_params,
            match_index=bool(body.get("match_index", True)),
            include_infra=bool(getattr(args, "include_hidden", False)),
            workspace=self.workspace,
            reference=self.doc if body.get("use_reference") else None,
            reference_origin=self.origin,
        )
        return graph, {
            "failures": report.failures,
            "gaps": report.gaps,
            "matched": report.matched,
        }

    def load_any(self, source: str) -> tuple[dict, Path | None]:
        if source == LIVE:
            graph, _ = self.observe({})
            return graph, None
        args = Namespace(**vars(self.args))
        graph, origin, _ = load_source(source, args, quiet=True)
        return graph, origin


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


_NONFINITE = {"NaN": math.nan, "Infinity": math.inf, "-Infinity": -math.inf}


def _encode(obj):
    """Make a payload strict-JSON: browsers reject NaN/Infinity (observed parameters have them)."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return "NaN" if math.isnan(obj) else ("Infinity" if obj > 0 else "-Infinity")
    if isinstance(obj, dict):
        return {k: _encode(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_encode(v) for v in obj]
    return obj


def _decode(obj):
    """Inverse of :func:`_encode` for documents coming back from the browser."""
    if isinstance(obj, str) and obj in _NONFINITE:
        return _NONFINITE[obj]
    if isinstance(obj, dict):
        return {k: _decode(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decode(v) for v in obj]
    return obj


def _web_file(name: str) -> bytes | None:
    if not name or "/" in name or name.startswith("."):
        return None
    resource = ir.files("grapl") / "web" / name
    return resource.read_bytes() if resource.is_file() else None


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        server_version = "grapl"

        def log_message(self, fmt, *args):  # quieter default logging
            if not str(args[0]).startswith(("GET /api", "PUT /api")):
                super().log_message(fmt, *args)

        # -- plumbing ----------------------------------------------------------

        def _send(self, status: int, body: bytes, ctype: str):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload, status: int = HTTPStatus.OK):
            self._send(
                status, json.dumps(_encode(payload)).encode(), "application/json"
            )

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            data = _decode(json.loads(self.rfile.read(length)))
            if not isinstance(data, dict):
                raise ApiError("request body must be a JSON object")
            return data

        def _dispatch(self, method: str):
            url = urlparse(self.path)
            if method == "GET" and not url.path.startswith("/api/"):
                name = (
                    "index.html"
                    if url.path in ("/", "/index.html")
                    else url.path.removeprefix("/static/")
                )
                content = _web_file(name)
                if content is None:
                    return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
                return self._send(
                    HTTPStatus.OK,
                    content,
                    mimetypes.guess_type(name)[0] or "application/octet-stream",
                )
            route = getattr(
                self, f'api_{method.lower()}_{url.path[5:].replace("-", "_")}', None
            )
            if route is None:
                return self._json(
                    {"error": f"no route {method} {url.path}"}, HTTPStatus.NOT_FOUND
                )
            try:
                query = {k: v[-1] for k, v in parse_qs(url.query).items()}
                body = self._body() if method in ("POST", "PUT") else {}
                self._json(route(body, query))
            except ApiError as exc:
                self._json({"error": str(exc)}, exc.status)
            except Exception as exc:
                traceback.print_exc()
                self._json(
                    {"error": f"{type(exc).__name__}: {exc}"},
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                )

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

        # -- document ----------------------------------------------------------

        def api_get_state(self, body, query):
            with state.lock:
                return state.snapshot()

        def api_put_doc(self, body, query):
            doc = body.get("doc")
            if not isinstance(doc, dict):
                raise ApiError("doc must be an object")
            with state.lock:
                state.doc = normalise(doc)
                errors = validation_errors(state.doc)
                return {"errors": errors, "analysis": state.safe_analysis(errors)}

        def api_post_new(self, body, query):
            with state.lock:
                state.doc = new_graph(body.get("name") or "my_graph")
                state.path = None
                return state.snapshot()

        def api_post_open(self, body, query):
            path = Path(body.get("path") or "").expanduser()
            if not path.is_file():
                raise ApiError(f"no such file: {path}")
            with state.lock:
                state.doc = load_graph(path)
                state.path = path.resolve()
                return state.snapshot()

        def api_post_save(self, body, query):
            with state.lock:
                if body.get("path"):
                    state.path = Path(body["path"]).expanduser().resolve()
                if not state.path:
                    raise ApiError("no file path; use Save as")
                state.require_valid()
                save_graph(state.doc, state.path)
                return {"path": str(state.path)}

        def api_get_yaml(self, body, query):
            with state.lock:
                return {"text": dump_graph(state.doc)}

        def api_post_parse_yaml(self, body, query):
            try:
                data = yaml.safe_load(body.get("text") or "")
            except yaml.YAMLError as exc:
                raise ApiError(f"YAML error: {exc}")
            return {"data": data}

        def api_post_dump_yaml(self, body, query):
            return {
                "text": yaml.safe_dump(
                    body.get("data"),
                    sort_keys=False,
                    default_flow_style=False,
                    width=100,
                )
            }

        def api_get_types(self, body, query):
            return {"types": state.interface_types()}

        def api_get_nodl_index(self, body, query):
            from grapl.describe import _index_candidates

            return {
                "documents": [
                    {"package": p, "name": n, "interface": i}
                    for p, n, i in _index_candidates()
                ]
            }

        # -- live / compare ----------------------------------------------------

        def api_post_observe(self, body, query):
            graph, report = state.observe(body)
            target = body.get("target", "none")
            with state.lock:
                if target == "working":
                    state.doc, state.path = graph, None
                    state.baseline, state.baseline_label = (
                        json.loads(json.dumps(graph)),
                        "live (at observe time)",
                    )
                elif target == "baseline":
                    state.baseline, state.baseline_label = graph, "live (observed)"
                return {"graph": graph, "report": report, "state": state.snapshot()}

        def api_post_baseline(self, body, query):
            source = body.get("source") or "current"
            with state.lock:
                if source == "current":
                    state.baseline, state.baseline_label = (
                        json.loads(json.dumps(state.doc)),
                        "snapshot of working graph",
                    )
                elif source == "none":
                    state.baseline, state.baseline_label = None, ""
                else:
                    graph, _ = state.load_any(source)
                    state.baseline, state.baseline_label = graph, source
                return {"baseline": state.baseline_label}

        def api_post_diff(self, body, query):
            against = body.get("against") or "baseline"
            state.require_valid()
            if against == "baseline":
                if state.baseline is None:
                    raise ApiError("no baseline set")
                base, base_origin, label = state.baseline, None, state.baseline_label
            else:
                base, base_origin = state.load_any(against)
                label = against
            with state.lock:
                diffs = diff_graphs(
                    base, state.doc, a_origin=base_origin, b_origin=state.origin
                )
            return {"against": label, "differences": as_dicts(diffs)}

        def api_post_conform(self, body, query):
            state.require_valid()
            observed, _ = state.load_any(body.get("source") or LIVE)
            with state.lock:
                diffs = conform(
                    state.doc,
                    observed,
                    spec_origin=state.origin,
                    ignore=body.get("ignore") or [],
                )
            return {"differences": as_dicts(diffs)}

        # -- generation --------------------------------------------------------

        def api_post_generate(self, body, query):
            state.require_valid()
            output_dir = Path(body.get("output_dir") or state.output_dir).expanduser()
            with state.lock:
                plan = plan_generation(
                    state.doc,
                    output_dir=output_dir,
                    workspace=state.workspace,
                    packages=body.get("packages") or None,
                    bringup=body.get("bringup", True),
                    overwrite_unmanaged=bool(body.get("overwrite_unmanaged")),
                )
                written = write_plan(plan) if body.get("write") else []
                state.output_dir = output_dir.resolve()
            result = plan.to_json()
            result["written"] = written
            return result

    return Handler


def serve(args: Namespace) -> int:
    state = State(args)
    if getattr(args, "baseline", None):
        try:
            graph, _ = state.load_any(args.baseline)
            state.baseline, state.baseline_label = graph, args.baseline
        except Exception as exc:
            print(f"warning: could not load baseline {args.baseline}: {exc}")
    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(
        f"grapl UI on http://{args.host}:{args.port}/"
        f'  (graph: {state.path or "new, unsaved"})',
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
