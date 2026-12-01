"""Describe observations (rosgraph_msgs/Node) as graph documents."""

from rcl_interfaces.msg import ParameterDescriptor, ParameterValue
from grapl.describe import describe_capture, match_definition
from grapl.observe import Capture
from grapl.resolve import instance_interface
from rosgraph_msgs.msg import InterfaceType, Node, QoSProfile, Service, Topic


def topic(name, type_name, depth=5, reliability=2):
    qos = QoSProfile(
        history=1, depth=depth, reliability=reliability, durability=2, liveliness=1
    )
    return Topic(name=name, type=InterfaceType(name=type_name), qos=qos)


def service(name, type_name):
    return Service(name=name, request_type=InterfaceType(name=type_name))


def voxel_filter_msg():
    return Node(
        name="/perception/voxel_filter",
        parameters=[ParameterDescriptor(name="voxel_size", type=3)],
        parameter_values=[ParameterValue(type=3, double_value=0.1)],
        subscriptions=[topic("/drivers/lidar/points", "sensor_msgs/msg/PointCloud2")],
        publishers=[
            topic("/perception/points_out", "sensor_msgs/msg/PointCloud2"),
            topic("/rosout", "rcl_interfaces/msg/Log", 1, 1),
        ],
    )


def test_observation_becomes_relative_definition():
    graph, report = describe_capture(Capture(nodes=[voxel_filter_msg()]))
    definition = graph["packages"]["observed"]["nodes"]["voxel_filter"]["interface"]
    assert definition["include"] == [{"ref": "nodl://rclcpp/node"}]
    assert [p["name"] for p in definition["publishers"]] == [
        "points_out"
    ]  # /rosout dropped, name relativised
    assert definition["subscriptions"][0]["name"] == "/drivers/lidar/points"
    assert graph["instances"] == {
        "/perception/voxel_filter": {"node": "observed/voxel_filter"}
    }


def test_lifecycle_and_container_detection():
    detector = Node(
        name="/perception/detector",
        service_servers=[
            service(
                "/perception/detector/change_state", "lifecycle_msgs/srv/ChangeState"
            )
        ],
        publishers=[
            topic(
                "/perception/detector/transition_event",
                "lifecycle_msgs/msg/TransitionEvent",
                1,
                1,
            )
        ],
    )
    container = Node(name="/perception/container")
    capture = Capture(
        nodes=[detector, container],
        containers={"/perception/container": ["/perception/detector"]},
    )
    graph, _ = describe_capture(capture)
    definition = graph["packages"]["observed"]["nodes"]["detector"]["interface"]
    assert definition == {
        "nodl_version": 2,
        "include": [{"ref": "nodl://rclcpp_lifecycle/lifecycle_node"}],
    }
    assert (
        graph["instances"]["/perception/detector"]["container"]
        == "/perception/container"
    )
    assert "/perception/container" not in graph["instances"]


def test_remappings_are_inferred(demo):
    graph, _ = describe_capture(Capture(nodes=[voxel_filter_msg()]))
    actual = instance_interface(graph, "/perception/voxel_filter").doc
    interface = demo["packages"]["demo_perception"]["nodes"]["voxel_filter"][
        "interface"
    ]
    remaps = match_definition(
        "demo_perception",
        "voxel_filter",
        interface,
        "/perception/voxel_filter",
        actual,
        allow_remaps=True,
    )
    assert remaps == {"points_in": "/drivers/lidar/points"}
    assert (
        match_definition(
            "demo_perception",
            "voxel_filter",
            interface,
            "/perception/voxel_filter",
            actual,
            allow_remaps=False,
        )
        is None
    )


def test_reference_reuses_conforming_definitions(demo):
    graph, report = describe_capture(
        Capture(nodes=[voxel_filter_msg()]), reference=demo
    )
    assert (
        graph["instances"]["/perception/voxel_filter"]["node"]
        == "demo_perception/voxel_filter"
    )
    assert graph["instances"]["/perception/voxel_filter"]["remappings"] == {
        "points_in": "/drivers/lidar/points"
    }
    assert graph["instances"]["/perception/voxel_filter"]["parameters"] == {
        "voxel_size": 0.1
    }


def test_tf_listener_helper_nodes_are_infrastructure():
    helper = Node(name="/transform_listener_impl_5835c98d1318")
    graph, _ = describe_capture(Capture(nodes=[voxel_filter_msg(), helper]))
    assert list(graph["instances"]) == ["/perception/voxel_filter"]
    graph, _ = describe_capture(Capture(nodes=[helper]), include_infra=True)
    assert "/transform_listener_impl_5835c98d1318" in graph["instances"]
