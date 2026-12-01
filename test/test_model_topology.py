"""Graph validation and derived topology / lint."""

from grapl.model import validation_errors
from grapl.topology import analyse, qos_incompatibilities


def codes(analysis, severity=None):
    return {
        i["code"]
        for i in analysis["issues"]
        if severity is None or i["severity"] == severity
    }


def test_demo_is_clean(demo):
    assert validation_errors(demo) == []
    a = analyse(demo)
    assert a["issues"] == []
    assert set(a["topics"]) == {
        "/drivers/lidar/points",
        "/perception/points_out",
        "/perception/obstacles",
        "/planning/planner/status",
    }
    assert (
        a["topics"]["/drivers/lidar/points"]["subscriptions"][0]["node"]
        == "/perception/voxel_filter"
    )
    assert set(a["actions"]) == {"/planning/compute_path_to_pose"}


def test_base_class_entities_are_not_part_of_the_graph(demo):
    a = analyse(demo)
    assert "/rosout" not in a["topics"]
    assert not any(name.endswith("/change_state") for name in a["services"])
    assert a["instances"]["/perception/obstacle_detector"]["base"] == "lifecycle_node"


def test_validation_catches_bad_references(demo):
    demo["instances"]["/x"] = {"node": "nope/missing"}
    demo["instances"]["/perception/voxel_filter"]["container"] = "/nowhere"
    demo["packages"]["demo_drivers"]["nodes"]["lidar_driver"]["interface"][
        "publishers"
    ][0]["qos"] = {"history": "KEEP_LAST"}
    errors = "\n".join(validation_errors(demo))
    assert "unknown node definition" in errors
    assert "unknown container" in errors
    assert "reliability" in errors


def test_qos_incompatibility_rules():
    assert qos_incompatibilities(
        {"reliability": "BEST_EFFORT"}, {"reliability": "RELIABLE"}
    )
    assert not qos_incompatibilities(
        {"reliability": "RELIABLE"}, {"reliability": "BEST_EFFORT"}
    )
    assert qos_incompatibilities(
        {"durability": "VOLATILE"}, {"durability": "TRANSIENT_LOCAL"}
    )
    assert qos_incompatibilities({"deadline_ns": 0}, {"deadline_ns": 100})
    assert not qos_incompatibilities({"deadline_ns": 50}, {"deadline_ns": 100})


def test_lint_reports_graph_problems(demo):
    det = demo["packages"]["demo_perception"]["nodes"]["obstacle_detector"]["interface"]
    det["publishers"][0]["qos"][
        "reliability"
    ] = "BEST_EFFORT"  # planner subscribes RELIABLE
    demo["instances"]["/planning/planner"].pop(
        "remappings"
    )  # planner now listens on /planning/obstacles
    demo["packages"]["demo_drivers"]["nodes"]["lidar_driver"]["interface"][
        "parameters"
    ]["frame_id"].pop("default_value")
    demo["topics"]["/perception/points_out"] = {"type": "std_msgs/msg/String"}
    a = analyse(demo)
    assert {
        "no-publisher",
        "missing-parameter",
        "declared-type-mismatch",
        "type-mismatch",
    } <= codes(a)
    demo["instances"]["/planning/planner"]["remappings"] = {
        "obstacles": "/perception/obstacles"
    }
    assert "qos-incompatible" in codes(analyse(demo), "error")


def test_clients_of_base_class_services_are_not_flagged(demo):
    mission = demo["packages"]["demo_planning"]["nodes"]["mission"]["interface"]
    mission["service_clients"].append(
        {
            "name": "/perception/obstacle_detector/change_state",
            "type": "lifecycle_msgs/srv/ChangeState",
        }
    )
    assert "no-service-server" not in codes(analyse(demo))
