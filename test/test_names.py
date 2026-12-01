"""ROS name resolution and remapping."""

from grapl.names import apply_remappings, effective_name, relativise, resolve_name


def test_resolve_name_forms():
    assert resolve_name("/abs/x", "/ns/node") == "/abs/x"
    assert resolve_name("rel", "/ns/node") == "/ns/rel"
    assert resolve_name("~/priv", "/ns/node") == "/ns/node/priv"
    assert resolve_name("rel", "/node") == "/rel"
    assert resolve_name("a/b", "/x/y/node") == "/x/y/a/b"


def test_remapping_both_sides_resolved():
    remaps = {"points_in": "/drivers/lidar/points", "~/out": "filtered"}
    assert (
        apply_remappings("/perception/points_in", remaps, "/perception/f")
        == "/drivers/lidar/points"
    )
    assert effective_name("~/out", "/perception/f", remaps) == "/perception/filtered"
    assert effective_name("other", "/perception/f", remaps) == "/perception/other"


def test_relativise_round_trips():
    for name in ("/ns/node/x", "/ns/x", "/other/x", "/x"):
        assert resolve_name(relativise(name, "/ns/node"), "/ns/node") == name
    assert relativise("/ns/node/x", "/ns/node") == "~/x"
    assert relativise("/ns/x", "/ns/node") == "x"
    assert relativise("/x", "/node") == "x"


def test_relativise_keeps_absolute_when_short_form_is_invalid():
    assert relativise("/_hidden/cmd", "/controller") == "/_hidden/cmd"
