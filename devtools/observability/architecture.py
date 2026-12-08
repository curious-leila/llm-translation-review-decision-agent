"""Export the real compiled LangGraph without invoking or persisting a run."""

from __future__ import annotations

import html
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from review_triage.workflow import ReviewTriageWorkflow


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ARTIFACT_DIRECTORY = REPO_ROOT / "artifacts" / "architecture"

RUNTIME_OWNERS: dict[str, str] = {
    "__start__": "RULE",
    "node_00": "RULE",
    "node_01": "SINGLE_LLM",
    "node_02": "SINGLE_LLM",
    "node_03": "AGENT",
    "node_04": "RULE",
    "node_05": "RULE",
    "__end__": "RULE",
}

PRODUCT_ARCHITECTURE_MAPPING: list[dict[str, str]] = [
    {
        "runtime_component": "compiled graph: node_00",
        "product_node": "NODE-00 Input",
        "owner": "RULE",
        "physical_topology": "Visible as one LangGraph node",
    },
    {
        "runtime_component": "compiled graph: node_01",
        "product_node": "NODE-01 Risk",
        "owner": "SINGLE_LLM",
        "physical_topology": "Visible as one LangGraph node",
    },
    {
        "runtime_component": (
            "compiled graph: node_02; four evaluator helpers; Post-Eval Control"
        ),
        "product_node": "NODE-02 independent 4D evaluation + internal Control",
        "owner": "SINGLE_LLM",
        "physical_topology": (
            "One LangGraph node; four evaluators run inside ThreadPoolExecutor"
        ),
    },
    {
        "runtime_component": (
            "compiled graph: node_03; TerminologyEvidenceLoop; optional "
            "Final Terminology helper"
        ),
        "product_node": "NODE-03 Terminology evidence loop (+ NODE-02A helper)",
        "owner": "AGENT",
        "physical_topology": (
            "One LangGraph node; action/tool loop is internal Python control flow"
        ),
    },
    {
        "runtime_component": "compiled graph: node_04",
        "product_node": "NODE-04 Reliability lookup",
        "owner": "RULE",
        "physical_topology": "Visible as one LangGraph node",
    },
    {
        "runtime_component": "compiled graph: node_05",
        "product_node": "NODE-05 Maximum-intervention route",
        "owner": "RULE",
        "physical_topology": "Visible as one LangGraph node",
    },
    {
        "runtime_component": "sampling.node_06_sample_batch",
        "product_node": "NODE-06 Deterministic sampling",
        "owner": "RULE",
        "physical_topology": "Callable/service entry point; not in compiled graph",
    },
    {
        "runtime_component": "human_review.node_07_submit_human_review",
        "product_node": "NODE-07 Structured Human Review",
        "owner": "HUMAN",
        "physical_topology": "Callable/service entry point; not in compiled graph",
    },
    {
        "runtime_component": "memory.node_08_write_memory",
        "product_node": "NODE-08 Governed Memory Gate",
        "owner": "RULE",
        "physical_topology": "Callable/service entry point; not in compiled graph",
    },
]

RUNTIME_DIFFERENCES = [
    (
        "The compiled LangGraph contains node_00 through node_05 only. "
        "NODE-06 through NODE-08 are tested callable/service entry points."
    ),
    (
        "NODE-02 evaluator parallelism is internal ThreadPoolExecutor execution, "
        "so the four evaluator branches are not physical LangGraph branches."
    ),
    (
        "NODE-03's evidence cycle is internal TerminologyEvidenceLoop control flow, "
        "so the compiled graph has no NODE-03 back-edge or subgraph."
    ),
]


class _NeverCallLLM:
    """Construction-only dependency: any model invocation is a hard failure."""

    model_version = "OBSERVABILITY_NO_CALL"
    public_metadata = {
        "provider_name": "disabled",
        "model": "OBSERVABILITY_NO_CALL",
        "api_request_count": 0,
    }

    def invoke_structured(self, **_: Any) -> Any:
        raise RuntimeError("Architecture export must never invoke an LLM")


class _NeverWriteRepository:
    """Construction-only dependency: graph building requires no repository I/O."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(f"Architecture export must never access repository.{name}")


def compiled_runtime_graph() -> Any:
    """Build the production workflow class and return its actual compiled graph."""

    workflow = ReviewTriageWorkflow(
        repository=_NeverWriteRepository(),  # type: ignore[arg-type]
        llm=_NeverCallLLM(),  # type: ignore[arg-type]
    )
    return workflow.graph


def runtime_graph_payload() -> dict[str, Any]:
    """Serialize nodes/edges read directly from ``compiled.get_graph()``."""

    compiled = compiled_runtime_graph()
    drawable = compiled.get_graph()
    nodes = [
        {
            "id": node_id,
            "label": "START" if node_id == "__start__" else (
                "END" if node_id == "__end__" else node_id
            ),
            "owner": RUNTIME_OWNERS.get(node_id, "RULE"),
        }
        for node_id in drawable.nodes
    ]
    edges = [
        {
            "source": edge.source,
            "target": edge.target,
            "label": edge.data,
            "conditional": edge.conditional,
        }
        for edge in drawable.edges
    ]
    return {
        "source": "ReviewTriageWorkflow.graph.get_graph()",
        "compiled_type": type(compiled).__name__,
        "nodes": nodes,
        "edges": edges,
        "product_mapping": PRODUCT_ARCHITECTURE_MAPPING,
        "runtime_differences": RUNTIME_DIFFERENCES,
    }


def _longest_path_layers(nodes: list[str], edges: list[dict[str, Any]]) -> dict[str, int]:
    """Create a generic layered layout from the exported runtime edges."""

    layers = {node: 0 for node in nodes}
    layers["__start__"] = 0
    # The runtime graph is a DAG. Relaxing |V| times derives its longest-path layer.
    for _ in range(len(nodes)):
        changed = False
        for edge in edges:
            source = edge["source"]
            target = edge["target"]
            candidate = layers[source] + 1
            if candidate > layers[target]:
                layers[target] = candidate
                changed = True
        if not changed:
            break
    return layers


def _svg(payload: dict[str, Any]) -> str:
    """Render a local SVG from the nodes/edges obtained from ``get_graph()``."""

    node_ids = [item["id"] for item in payload["nodes"]]
    edges = payload["edges"]
    layers = _longest_path_layers(node_ids, edges)
    grouped: dict[int, list[str]] = defaultdict(list)
    for node_id in node_ids:
        grouped[layers[node_id]].append(node_id)

    width = 1120
    top = 100
    layer_gap = 112
    node_width = 250
    node_height = 66
    positions: dict[str, tuple[float, float]] = {}
    for layer, ids in grouped.items():
        spacing = width / (len(ids) + 1)
        for index, node_id in enumerate(ids, start=1):
            positions[node_id] = (spacing * index, top + layer * layer_gap)

    max_y = max(y for _, y in positions.values())
    height = int(max_y + 230)
    colors = {
        "RULE": ("#e8f2ff", "#2e6ea8"),
        "SINGLE_LLM": ("#efe9ff", "#6d4bb5"),
        "AGENT": ("#fff0df", "#b76717"),
        "HUMAN": ("#e6f7ec", "#347a4b"),
    }
    node_by_id = {item["id"]: item for item in payload["nodes"]}

    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        "<!-- Generated only from ReviewTriageWorkflow.graph.get_graph() nodes/edges. -->",
        "<defs>",
        '<marker id="arrow" markerWidth="10" markerHeight="10" refX="8" '
        'refY="3" orient="auto" markerUnits="strokeWidth">'
        '<path d="M0,0 L0,6 L9,3 z" fill="#607080"/></marker>',
        "</defs>",
        '<rect width="100%" height="100%" fill="#fbfcfe"/>',
        '<text x="40" y="42" font-family="Segoe UI, sans-serif" font-size="24" '
        'font-weight="700" fill="#182638">Runtime LangGraph topology</text>',
        '<text x="40" y="68" font-family="Segoe UI, sans-serif" font-size="13" '
        'fill="#526273">Source: ReviewTriageWorkflow.graph.get_graph()</text>',
    ]

    for edge in edges:
        source_x, source_y = positions[edge["source"]]
        target_x, target_y = positions[edge["target"]]
        source_bottom = source_y + node_height / 2
        target_top = target_y - node_height / 2
        layer_delta = layers[edge["target"]] - layers[edge["source"]]
        is_skip = layer_delta > 1
        if is_skip:
            bend_x = width - 54
            path = (
                f"M {source_x + node_width / 2} {source_y} "
                f"C {bend_x} {source_y}, {bend_x} {target_y}, "
                f"{target_x + node_width / 2} {target_y}"
            )
            label_x = bend_x - 8
            label_y = (source_y + target_y) / 2
            anchor = "end"
        else:
            mid_y = (source_bottom + target_top) / 2
            path = (
                f"M {source_x} {source_bottom} C {source_x} {mid_y}, "
                f"{target_x} {mid_y}, {target_x} {target_top}"
            )
            label_x = source_x + 12
            label_y = mid_y - 7
            anchor = "start"
        dash = ' stroke-dasharray="7 5"' if edge["conditional"] else ""
        parts.append(
            f'<path d="{path}" fill="none" stroke="#607080" stroke-width="2"'
            f'{dash} marker-end="url(#arrow)"/>'
        )
        if edge["label"]:
            parts.append(
                f'<text x="{label_x}" y="{label_y}" text-anchor="{anchor}" '
                'font-family="Segoe UI, sans-serif" font-size="12" fill="#3e4d5c">'
                f'{html.escape(str(edge["label"]))}</text>'
            )

    for node_id in node_ids:
        item = node_by_id[node_id]
        x, y = positions[node_id]
        owner = item["owner"]
        fill, stroke = colors[owner]
        is_terminal = node_id in {"__start__", "__end__"}
        if is_terminal:
            parts.append(
                f'<ellipse cx="{x}" cy="{y}" rx="78" ry="31" fill="{fill}" '
                f'stroke="{stroke}" stroke-width="2"/>'
            )
        else:
            parts.append(
                f'<rect x="{x - node_width / 2}" y="{y - node_height / 2}" '
                f'width="{node_width}" height="{node_height}" rx="12" fill="{fill}" '
                f'stroke="{stroke}" stroke-width="2"/>'
            )
        parts.extend(
            [
                f'<text x="{x}" y="{y - 4}" text-anchor="middle" '
                'font-family="Segoe UI, sans-serif" font-size="16" font-weight="700" '
                f'fill="#182638">{html.escape(item["label"])}</text>',
                f'<text x="{x}" y="{y + 19}" text-anchor="middle" '
                'font-family="Segoe UI, sans-serif" font-size="11" font-weight="600" '
                f'fill="{stroke}">{html.escape(owner)}</text>',
            ]
        )

    note_y = max_y + 92
    parts.extend(
        [
            f'<rect x="40" y="{note_y - 34}" width="1040" height="92" rx="10" '
            'fill="#fff8e8" stroke="#d7a63a"/>',
            f'<text x="62" y="{note_y - 8}" font-family="Segoe UI, sans-serif" '
            'font-size="13" font-weight="700" fill="#6b4b06">Physical topology note</text>',
            f'<text x="62" y="{note_y + 15}" font-family="Segoe UI, sans-serif" '
            'font-size="12" fill="#6b4b06">NODE-02 parallel evaluators and the NODE-03 '
            'evidence loop are internal execution, not physical LangGraph branches/back-edges.</text>',
            f'<text x="62" y="{note_y + 37}" font-family="Segoe UI, sans-serif" '
            'font-size="12" fill="#6b4b06">NODE-06–08 are service entry points outside '
            'this compiled graph. No topology was added for visualization.</text>',
            "</svg>",
        ]
    )
    return "\n".join(parts)


def export_architecture(
    artifact_directory: str | Path = DEFAULT_ARTIFACT_DIRECTORY,
) -> dict[str, Path]:
    """Write official Mermaid plus local JSON/SVG views of the same compiled graph."""

    directory = Path(artifact_directory)
    directory.mkdir(parents=True, exist_ok=True)
    compiled = compiled_runtime_graph()
    drawable = compiled.get_graph()
    payload = runtime_graph_payload()

    mermaid_path = directory / "review_triage_graph.mmd"
    json_path = directory / "review_triage_graph.json"
    svg_path = directory / "review_triage_graph.svg"
    mapping_path = directory / "product_architecture_mapping.json"

    mermaid_path.write_text(drawable.draw_mermaid(), encoding="utf-8", newline="\n")
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    svg_path.write_text(_svg(payload), encoding="utf-8", newline="\n")
    mapping_path.write_text(
        json.dumps(
            {
                "mapping": PRODUCT_ARCHITECTURE_MAPPING,
                "runtime_differences": RUNTIME_DIFFERENCES,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return {
        "mermaid": mermaid_path,
        "json": json_path,
        "svg": svg_path,
        "mapping": mapping_path,
    }


if __name__ == "__main__":
    for artifact_type, path in export_architecture().items():
        print(f"{artifact_type}: {path}")
