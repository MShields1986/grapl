# grapl

Whole-graph tooling on top of [NoDL](https://docs.ros.org/en/rolling/p/ros2nodl/).
`ros2 nodl` describes and checks **one node**; `ros2 grapl` does the same for **the whole
ROS graph**. It also generates packages from a graph and comes with a web editor.

Everything node-level is delegated to nodl:

| nodl piece                         | used for                                                           |
|------------------------------------|--------------------------------------------------------------------|
| `nodl_observe` (`observe` binary)  | observing every running node (run in parallel)                     |
| `ros2nodl.describe.node_to_nodl`   | turning each observation into a NoDL document                      |
| `nodl_schema`                      | validation, `include` resolution (`nodl://`, `local://`), merging   |
| `nodl_conformance.diff`            | per-node comparison inside `conform` and `diff`                    |
| `nodl_generator_cpp`               | the generated `<Node>Base` classes (via `nodl_generate_cpp` CMake)  |
| `ament_nodl`                       | registering generated NoDL docs in the ament index                 |

## The graph document

A `*.graph.yaml` (see `examples/demo.graph.yaml`) has:

- **`packages`**: ROS packages and the node *definitions* they provide. Each definition's
  `interface` is a plain NoDL v2 document. Its base class is chosen by including
  `nodl://rclcpp/node` or `nodl://rclcpp_lifecycle/lifecycle_node`. A package marked
  `external: true` exists elsewhere and is never generated.
- **`instances`**: the nodes that run. The key is the fully-qualified name; each entry gives
  `node: <package>/<definition>` plus `remappings`, `parameters` and an optional `container`.
- **`containers`**: component containers (`rclcpp_components` executable).
- **`topics`**: optional; pins a topic's type/description. Topics, services and actions are
  otherwise *derived*: each instance's endpoint names are resolved against its FQN and its
  remappings applied, exactly as rcl does.
- **`layout`**: editor positions only.

Entities inherited from the base class (`/rosout`, parameter services, lifecycle services)
are not part of the graph. They are found with the same provenance walk
`nodl_generator_cpp` uses, so they never show up as differences.

## CLI

```shell
ros2 grapl observe -o capture.yaml           # raw rosgraph_msgs/Graph + container membership
ros2 grapl describe -o live.graph.yaml       # graph document from the live graph
ros2 grapl describe --from capture.yaml --match-index --workspace src
ros2 grapl conform --file my.graph.yaml      # exit 1 if the running graph differs
ros2 grapl diff my.graph.yaml                # my.graph.yaml -> live (B defaults to `live`)
ros2 grapl diff old.graph.yaml new.graph.yaml
ros2 grapl validate my.graph.yaml            # schema + lint
ros2 grapl generate my.graph.yaml -o src/my_stack --workspace src --dry-run --diff
ros2 grapl serve my.graph.yaml --workspace src --output-dir src/my_stack
```

The same verbs are available as the `grapl` script when `ros2cli` is not wanted.

- **describe**: unmatched nodes go to an external `observed` package. Endpoint names are
  written relative to the node where that is exact. With `--match-index`, a node that
  conforms to a NoDL document in the ament index (e.g. a package this tool generated)
  becomes an instance of that definition. Remappings are inferred from unambiguous
  section/type pairings and confirmed with nodl's diff; differing parameter values become
  instance overrides. `--reference graph.yaml` does the same against an existing graph.
- **conform**: missing/extra nodes and containers, container placement, declared topic
  types, then nodl's per-node checks (types, QoS, parameters, read-only). `unverifiable`
  results only fail with `--strict`. `--ignore '/rviz*'` skips nodes.
- **lint** (`validate`, and live in the UI): topic type mismatches, declared-type
  mismatches, QoS incompatibility per publisher/subscriber pair (reliability, durability,
  deadline, liveliness, lease), subscriptions with no publisher, clients with no server,
  duplicate servers, required parameters without a value, undeclared parameter overrides.

## Code generation

For every non-external package:

| file                                   | owner      | on regeneration                                                         |
|----------------------------------------|------------|-------------------------------------------------------------------------|
| `nodl/<node>.nodl.yaml`                | generated  | rewritten from the graph                                                |
| `<node>Base` (build dir)               | nodl       | `nodl_generate_cpp` regenerates it every build                          |
| `include/<pkg>/<node>_impl.hpp`        | **you**    | only the `grapl:overrides` / `grapl:includes` regions change  |
| `src/<node>_impl.cpp`                  | **you**    | stubs for new callbacks are inserted above the `grapl:stubs` line  |
| `CMakeLists.txt`, `package.xml`        | generated  | rewritten, keeping the `grapl:user` block                          |

Each node is an `rclcpp_components` component (plugin `<pkg>::<NodeName>`) and also gets a
standalone `<node>_node` executable. The override declarations come from the pure virtuals
of the base class nodl actually generates, so they can't drift from nodl's naming.

A callback that leaves the interface while you still have a definition for it is kept as a
plain "orphaned" declaration. Its message header and package dependency are kept too, so
the package still builds until you delete it. Existing packages that this tool did not
generate are never written (unless `--overwrite-unmanaged`).

A bringup package (`<graph>_bringup`, or `bringup_package`) gets
`launch/<graph>.launch.py`, with standalone `Node`s and `ComposableNodeContainer`s, and an
installed copy of the graph, so `ros2 grapl conform --file $(ros2 pkg prefix
<graph>_bringup)/share/<graph>_bringup/graph/<graph>.graph.yaml` checks a deployment against
what it was generated from.

Generated C++/CMake/XML/Python passes the default ament linters (cpplint, uncrustify,
lint_cmake, xmllint, flake8, pep257).

## Web UI

`ros2 grapl serve` (localhost:8085 by default):

- graph canvas: instances coloured by package with package boundaries, container boxes, topics,
  services/actions; QoS/type problems in red; drag to move, wheel to zoom, TB/LR layout
- editing: shift-drag node→topic (publish), topic→node (subscribe), node→node or node→empty
  (new topic); double-click for a new node; inspector forms for packages, definitions
  (endpoints, QoS presets and policies, parameters, base class, raw NoDL YAML), instances
  (remappings, parameter values, container, resolved interface), containers and topics
- **group by** package / container / namespace: nodes are drawn as blocks (node count and topics in /
  out); double-click a block, or press Expand in its inspector, to open it into its nodes. **bundle
  topics** replaces topic bubbles between blocks with direct arrows, thicker the more topics they
  carry (hover for the list): the package building-block view. Topics used only inside a block are
  hidden. Service/action calls do not affect the layout order and back edges curve around the side
- large graphs: **focus** (only what is within two hops of the selection), **topic ns** (merge a
  namespace's topics/services into one item, e.g. `/camera/*`; per-namespace toggles in the sidebar),
  **hide fan-out >N** (drop `/tf`-style topics connected to everything); long layers wrap into rows
- defaults: graphs with more than one package open grouped by package with bundled topics; graphs
  over 60 nodes also start with focus, topic grouping and fan-out hiding (single-package ones group
  by container)
- **Observe live…** opens the running graph (optionally matched to installed definitions)
- **Diff** against a baseline (snapshot, file, capture or live), **Conform** against live
- **Generate**: preview every file (new / modified / merged, with diffs), then write
- YAML tab for the whole document; undo/redo; `#node:/fqn` URLs select items

## Typical loops

From scratch: `serve new.graph.yaml` → add packages, nodes, topics → Generate → `colcon build`
→ implement the stubs → `ros2 launch <graph>_bringup <graph>.launch.py` → `ros2 grapl conform`.

From a running system: Observe live (index matching on, `--workspace src`) → edit → Diff
shows exactly what you changed → Generate updates the managed packages in place. Nodes from
external/unknown packages can be edited and diffed, but code is only generated for
packages this tool manages (move a node into a non-external package to scaffold it).

## Notes and limitations

- C++ only (nodl currently ships only `nodl_generator_cpp`).
- `local://` includes inside definitions are resolved for analysis but not for generation.
- The executable of an observed container is not observable; it defaults to
  `component_container` unless a reference graph says otherwise.
- Remapping inference only pairs endpoints that are unambiguous by section and type.
- Upstream `ros2 nodl conform` (2.0.3) reports base-class entities (`/rosout`, parameter
  services) as missing for any document that includes `nodl://rclcpp/node`; `ros2 grapl
  conform` strips them on both sides.
