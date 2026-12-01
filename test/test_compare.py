"""Graph diff and conformance."""

import copy

from grapl.compare import conform, conform_failed, diff_graphs, render


def test_identical_graphs_have_no_diff(demo):
    assert diff_graphs(demo, copy.deepcopy(demo)) == []


def test_diff_reports_structure_and_interface_changes(demo):
    b = copy.deepcopy(demo)
    planner = b["packages"]["demo_planning"]["nodes"]["planner"]["interface"]
    planner["subscriptions"].append(
        {
            "name": "odom",
            "type": "nav_msgs/msg/Odometry",
            "qos": {"history": "KEEP_LAST", "depth": 10, "reliability": "RELIABLE"},
        }
    )
    planner["publishers"][0]["qos"]["depth"] = 5
    b["instances"]["/perception/voxel_filter"]["parameters"]["voxel_size"] = 0.2
    del b["instances"]["/planning/mission"]
    b["containers"]["/perception/container"]["executable"] = "component_container"
    diffs = diff_graphs(demo, b)
    text = render(diffs)
    assert ("removed", "node", "/planning/mission") in {
        (d.kind, d.scope, d.name) for d in diffs
    }
    assert any(
        d.scope == "topic" and d.kind == "added" and d.name == "/planning/odom"
        for d in diffs
    )
    assert any(
        d.scope == "node"
        and d.name == "/planning/planner"
        and "depth: expected 1, got 5" in d.detail
        for d in diffs
    )
    assert "parameter voxel_size: 0.1 -> 0.2" in text
    assert "executable: component_container_mt -> component_container" in text


def test_conform_spec_against_itself_passes(demo):
    assert conform(demo, copy.deepcopy(demo)) == []


def test_conform_reports_missing_extra_and_drift(demo):
    observed = copy.deepcopy(demo)
    del observed["instances"]["/planning/mission"]
    observed["instances"]["/rviz"] = {"node": "demo_planning/mission"}
    observed["instances"]["/perception/voxel_filter"].pop("container")
    observed["instances"]["/perception/voxel_filter"]["remappings"] = {
        "points_in": "/elsewhere"
    }
    diffs = conform(demo, observed)
    kinds = {(d.kind, d.name) for d in diffs}
    assert ("missing", "/planning/mission") in kinds
    assert ("extra", "/rviz") in kinds
    assert ("placement", "/perception/voxel_filter") in kinds
    assert ("type_mismatch", "/perception/voxel_filter") not in kinds
    assert any(d.kind == "missing" and d.section == "subscriptions" for d in diffs)
    assert conform_failed(diffs)
    assert ("extra", "/rviz") not in {
        (d.kind, d.name) for d in conform(demo, observed, ignore=["/rviz"])
    }
