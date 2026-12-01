"""
Observe a running ROS graph.

Every node is observed with nodl's own ``nodl_observe/observe`` executable (the backend of
``ros2 nodl describe``), several in parallel, each publishing its ``rosgraph_msgs/Node`` on a
private latched topic.  Component containers are found by their
``_container/list_nodes`` service and asked which components they host.

The raw result is a :class:`Capture`: a ``rosgraph_msgs/Graph`` plus container membership,
which can be saved to YAML (``ros2 grapl observe -o``) and described later.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import yaml

import grapl  # noqa: F401

LIST_NODES_TYPE = "composition_interfaces/srv/ListNodes"
_OWN_NODE_PREFIX = "_grapl_observer"
_ALWAYS_SKIP = {"/nodl_observe"}
# Infrastructure nodes treated like hidden nodes: the launch process's own node and the
# helper nodes tf2's TransformListener creates for its spin thread.
INFRA_NODE = re.compile(r"^(launch_ros_\d+|transform_listener_impl_[0-9a-f]+)$")


class ObserveError(Exception):
    pass


@dataclass
class Capture:
    nodes: list  # rosgraph_msgs/msg/Node
    containers: dict[str, list[str]] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)

    def graph_msg(self):
        from rosgraph_msgs.msg import Graph

        return Graph(nodes=list(self.nodes))


def _latched_qos():
    from rclpy.qos import DurabilityPolicy, HistoryPolicy, QoSProfile, ReliabilityPolicy

    return QoSProfile(
        depth=1,
        history=HistoryPolicy.KEEP_LAST,
        reliability=ReliabilityPolicy.RELIABLE,
        durability=DurabilityPolicy.TRANSIENT_LOCAL,
    )


def _fqn(name: str, namespace: str) -> str:
    return f'{namespace.rstrip("/")}/{name}'


def _selected(fqn: str, include: list[str] | None, exclude: list[str] | None) -> bool:
    if include and not any(fnmatch.fnmatchcase(fqn, p) for p in include):
        return False
    return not (exclude and any(fnmatch.fnmatchcase(fqn, p) for p in exclude))


def _kill(process: subprocess.Popen) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, 15)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, 9)
            process.wait()


def observe_live(
    *,
    timeout: float = 5.0,
    discovery_wait: float = 2.0,
    include_parameters: bool = True,
    include_hidden: bool = False,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    jobs: int = 8,
    progress=None,
) -> Capture:
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from ros2nodl.describe._source import observe_binary
    from rosgraph_msgs.msg import Node as NodeMsg

    binary = observe_binary()
    if binary is None:
        raise ObserveError(
            "nodl_observe `observe` executable not found; is nodl_observe installed and sourced?"
        )

    context = rclpy.Context()
    rclpy.init(context=context)
    try:
        node = rclpy.create_node(
            f"{_OWN_NODE_PREFIX}_{os.getpid()}",
            context=context,
            start_parameter_services=False,
        )
        executor = SingleThreadedExecutor(context=context)
        executor.add_node(node)

        def spin_for(seconds: float) -> None:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                executor.spin_once(
                    timeout_sec=min(0.05, max(0.0, end - time.monotonic()))
                )

        spin_for(discovery_wait)
        own = node.get_fully_qualified_name()
        fqns = []
        for name, namespace in node.get_node_names_and_namespaces():
            fqn = _fqn(name, namespace)
            if fqn == own or fqn in _ALWAYS_SKIP or name.startswith(_OWN_NODE_PREFIX):
                continue
            if (name.startswith("_") or INFRA_NODE.match(name)) and not include_hidden:
                continue
            if not _selected(fqn, include, exclude):
                continue
            if fqn not in fqns:
                fqns.append(fqn)
        fqns.sort()

        containers = _discover_containers(node, executor, fqns, timeout)

        received: dict[str, object] = {}
        failures: dict[str, str] = {}
        pending = list(fqns)
        running: dict[str, tuple[subprocess.Popen, float]] = {}
        subscriptions = {}
        while pending or running:
            while pending and len(running) < max(1, jobs):
                fqn = pending.pop(0)
                topic = f"/_grapl/observed_{uuid.uuid4().hex}"
                subscriptions[fqn] = node.create_subscription(
                    NodeMsg,
                    topic,
                    lambda msg, f=fqn: received.setdefault(f, msg),
                    _latched_qos(),
                )
                command = [
                    binary,
                    fqn,
                    "--timeout",
                    repr(float(timeout)),
                    "--topic",
                    topic,
                    "--spin-seconds",
                    "3.0",
                ]
                if not include_parameters:
                    command.append("--no-parameters")
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                running[fqn] = (process, time.monotonic() + timeout + 6.0)
            executor.spin_once(timeout_sec=0.05)
            for fqn in list(running):
                process, deadline = running[fqn]
                exited = process.poll() is not None
                if fqn in received or exited or time.monotonic() > deadline:
                    if fqn not in received and exited:
                        spin_for(0.3)  # let a just-published latched sample arrive
                    _kill(process)
                    if fqn not in received:
                        err = (
                            process.stderr.read() if process.stderr else ""
                        ) or "timed out"
                        failures[fqn] = (
                            err.strip().splitlines()[-1] if err.strip() else "timed out"
                        )
                    if process.stderr:
                        process.stderr.close()
                    node.destroy_subscription(subscriptions.pop(fqn))
                    del running[fqn]
                    if progress:
                        progress(fqn, fqn in received)

        nodes = [received[f] for f in fqns if f in received]
        return Capture(nodes=nodes, containers=containers, failures=failures)
    finally:
        try:
            for proc, _ in locals().get("running", {}).values():
                _kill(proc)
        finally:
            rclpy.shutdown(context=context)


def _discover_containers(
    node, executor, fqns: list[str], timeout: float
) -> dict[str, list[str]]:
    from composition_interfaces.srv import ListNodes

    containers: dict[str, list[str]] = {}
    clients = {}
    for fqn in fqns:
        namespace, _, name = fqn.rpartition("/")
        try:
            services = node.get_service_names_and_types_by_node(name, namespace or "/")
        except Exception:
            continue
        for service, types in services:
            if service == f"{fqn}/_container/list_nodes" and LIST_NODES_TYPE in types:
                clients[fqn] = node.create_client(ListNodes, service)
    futures = {}
    for fqn, client in clients.items():
        if client.wait_for_service(timeout_sec=min(timeout, 2.0)):
            futures[fqn] = client.call_async(ListNodes.Request())
        else:
            containers[fqn] = []
    end = time.monotonic() + timeout
    while (
        futures
        and time.monotonic() < end
        and not all(f.done() for f in futures.values())
    ):
        executor.spin_once(timeout_sec=0.05)
    for fqn, future in futures.items():
        result = future.result() if future.done() else None
        containers[fqn] = sorted(result.full_node_names) if result else []
    for client in clients.values():
        node.destroy_client(client)
    return containers


# ---------------------------------------------------------------------------
# Capture files
# ---------------------------------------------------------------------------


def capture_to_dict(capture: Capture) -> dict:
    from rosidl_runtime_py.convert import message_to_ordereddict

    def plain(obj):
        if isinstance(obj, dict):
            return {k: plain(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [plain(v) for v in obj]
        if hasattr(obj, "tolist"):
            return obj.tolist()
        if isinstance(obj, (bytes, bytearray)):
            return list(obj)
        return obj

    return {
        "grapl_capture": 1,
        "containers": capture.containers,
        "failures": capture.failures,
        "graph": plain(message_to_ordereddict(capture.graph_msg())),
    }


def save_capture(capture: Capture, path: Path | str | None) -> str:
    text = yaml.safe_dump(capture_to_dict(capture), sort_keys=False, width=120)
    if path:
        Path(path).write_text(text)
    return text


def load_capture(path: Path | str) -> Capture:
    from rosgraph_msgs.msg import Graph, Node
    from rosidl_runtime_py.set_message import set_message_fields

    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise ObserveError(f"{path}: not a capture file")
    if "graph" in data:
        graph = Graph()
        set_message_fields(graph, data["graph"])
        return Capture(
            nodes=list(graph.nodes),
            containers={
                k: list(v or []) for k, v in (data.get("containers") or {}).items()
            },
            failures=dict(data.get("failures") or {}),
        )
    if "nodes" in data:  # bare rosgraph_msgs/Graph
        graph = Graph()
        set_message_fields(graph, data)
        return Capture(nodes=list(graph.nodes))
    if "name" in data:  # a single rosgraph_msgs/Node
        node = Node()
        set_message_fields(node, data)
        return Capture(nodes=[node])
    raise ObserveError(
        f"{path}: expected a grapl capture, rosgraph_msgs/Graph or rosgraph_msgs/Node"
    )
