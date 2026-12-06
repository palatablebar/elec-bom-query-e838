"""Tarjan SCC cycle analyzer and controlled beam-search rewrite expander."""

from __future__ import annotations

from collections import defaultdict

from ..lexicon_release_ctrl.contracts import EditionSnapshot, SynonymEdgeSpec
from ..package_normalizer.contracts import NormalizedPartQuery
from ..package_normalizer.service import classify_package_family
from .contracts import (
    CycleReport,
    GraphEdge,
    GraphSearchConfig,
    PartAttributeAnnotation,
    RewriteCandidate,
    RewriteNode,
    RewriteTreeResult,
)

DIELECTRIC_STABILITY_RANK: dict[str, int] = {
    "C0G": 4,
    "U2J": 4,
    "X8R": 3,
    "X7R": 3,
    "X7S": 3,
    "X7T": 3,
    "X5R": 2,
    "Z5U": 1,
    "Y5V": 1,
}

# Package families that count as surface-mount for SMD-intent candidate tiering.
SMD_PACKAGE_FAMILIES = frozenset({"SMD_CHIP", "IC_SMD", "SMD_SMALL", "SMD_POWER"})

# Fallback annotation for parts with no declared lexicon annotation: stay unknown.
UNKNOWN_PART_ANNOTATION = PartAttributeAnnotation(part_code="")


def _resolve_part_attributes(specs: tuple[SynonymEdgeSpec, ...]) -> dict[str, PartAttributeAnnotation]:
    """Converge each part's own attribute annotation from declared edges targeting it.

    A declared edge's attributes describe its *target* part. When several declared
    edges annotate the same part, the highest declared edge weight wins with a
    ``(source, relation)`` lexicographic tie-break, so the result is a pure function
    of the edition content and never of any traversal path weight.
    """
    best: dict[str, tuple[tuple[float, str, str], PartAttributeAnnotation]] = {}
    for spec in specs:
        tgt_key = spec.target.strip().upper()
        converge_key = (-spec.weight, spec.source.strip().upper(), spec.relation.strip().upper())
        annotation = PartAttributeAnnotation(
            part_code=tgt_key,
            package=spec.package.strip().upper(),
            temp_grade=spec.temp_grade.strip().upper() or "UNKNOWN",
            voltage_v=spec.voltage_v,
            dielectric=spec.dielectric.strip().upper(),
        )
        existing = best.get(tgt_key)
        if existing is None or converge_key < existing[0]:
            best[tgt_key] = (converge_key, annotation)
    return {part: annotation for part, (_, annotation) in best.items()}


class CompiledSynonymGraph:
    """Immutable adjacency graph compiled from a single lexicon edition."""

    def __init__(self, edition: EditionSnapshot) -> None:
        self.edition_id = edition.edition_id
        self.config_hash = edition.config_hash
        self.adjacency: dict[str, list[GraphEdge]] = defaultdict(list)
        nodes: set[str] = set()
        edge_count = 0

        for spec in edition.payload.synonyms:
            src_key = spec.source.strip().upper()
            tgt_key = spec.target.strip().upper()
            fwd = GraphEdge(
                source=src_key,
                target=tgt_key,
                weight=spec.weight,
                relation=spec.relation,
                package=spec.package,
                temp_grade=spec.temp_grade,
                voltage_v=spec.voltage_v,
                dielectric=spec.dielectric,
                is_reverse_synthesized=False,
            )
            self.adjacency[src_key].append(fwd)
            nodes.add(src_key)
            nodes.add(tgt_key)
            edge_count += 1

            if spec.bidirectional:
                rev = GraphEdge(
                    source=tgt_key,
                    target=src_key,
                    weight=round(spec.weight * 0.98, 6),
                    relation=spec.relation,
                    package=spec.package,
                    temp_grade=spec.temp_grade,
                    voltage_v=spec.voltage_v,
                    dielectric=spec.dielectric,
                    is_reverse_synthesized=True,
                )
                self.adjacency[tgt_key].append(rev)
                edge_count += 1

        for src in self.adjacency:
            self.adjacency[src].sort(key=lambda e: (-e.weight, e.target, e.relation))

        self.nodes = frozenset(nodes)
        self.edge_count = edge_count
        self.part_attributes = _resolve_part_attributes(edition.payload.synonyms)
        self.cycle_report = analyze_graph_cycles(self.nodes, self.adjacency)


def analyze_graph_cycles(
    nodes: frozenset[str],
    adjacency: dict[str, list[GraphEdge]],
) -> CycleReport:
    """Run iterative Tarjan SCC algorithm to detect all synonym cycles deterministically."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[tuple[str, ...]] = []
    cycle_edges = 0

    for root in sorted(nodes):
        if root in indices:
            continue
        call_stack: list[tuple[str, int]] = [(root, 0)]
        indices[root] = index_counter
        lowlink[root] = index_counter
        index_counter += 1
        stack.append(root)
        on_stack.add(root)

        while call_stack:
            node, edge_idx = call_stack[-1]
            edges = adjacency.get(node, [])
            if edge_idx < len(edges):
                call_stack[-1] = (node, edge_idx + 1)
                neighbor = edges[edge_idx].target
                if neighbor not in indices:
                    indices[neighbor] = index_counter
                    lowlink[neighbor] = index_counter
                    index_counter += 1
                    stack.append(neighbor)
                    on_stack.add(neighbor)
                    call_stack.append((neighbor, 0))
                elif neighbor in on_stack:
                    cycle_edges += 1
                    if indices[neighbor] < lowlink[node]:
                        lowlink[node] = indices[neighbor]
            else:
                call_stack.pop()
                if call_stack:
                    parent, _ = call_stack[-1]
                    if lowlink[node] < lowlink[parent]:
                        lowlink[parent] = lowlink[node]
                if lowlink[node] == indices[node]:
                    comp: list[str] = []
                    while True:
                        member = stack.pop()
                        on_stack.remove(member)
                        comp.append(member)
                        if member == node:
                            break
                    has_self_loop = any(e.target == node for e in adjacency.get(node, []))
                    if len(comp) > 1 or has_self_loop:
                        sccs.append(tuple(sorted(comp)))

    sccs.sort()
    return CycleReport(
        scc_cycles=tuple(sccs),
        cycle_edge_count=cycle_edges,
        total_nodes=len(nodes),
        total_edges=sum(len(v) for v in adjacency.values()),
    )


def _passes_electrical_guard(
    annotation: PartAttributeAnnotation,
    query: NormalizedPartQuery,
    config: GraphSearchConfig,
) -> bool:
    """Prevent semantic drift across incompatible voltage, dielectric, or SMD chip footprints.

    The guard evaluates the *arrival part's own* annotation, so reverse-synthesized
    jumps cannot smuggle the departure edge's attributes through. Unknown (missing)
    attributes are not disprovable and therefore pass; cross-package parts are only
    recalled when ``allow_cross_package_recall`` is enabled.
    """
    if query.voltage_v is not None and annotation.voltage_v > 0.0:
        if annotation.voltage_v + 1e-6 < query.voltage_v:
            return False
    if query.dielectric and annotation.dielectric:
        req_rank = DIELECTRIC_STABILITY_RANK.get(query.dielectric, 0)
        cand_rank = DIELECTRIC_STABILITY_RANK.get(annotation.dielectric, 0)
        if req_rank > 0 and cand_rank > 0 and cand_rank < req_rank:
            return False
    if not config.allow_cross_package_recall and query.package_spec and annotation.package:
        if query.package_spec.package_family == "SMD_CHIP" and annotation.package != query.package_spec.canonical_code:
            return False
    return True


def _smd_candidate_tier(package: str) -> int:
    """Tier 0 for surface-mount annotated candidates; through-hole and unknown go to tier 1."""
    if not package:
        return 1
    return 0 if classify_package_family(package) in SMD_PACKAGE_FAMILIES else 1


def expand_rewrite_tree(
    graph: CompiledSynonymGraph,
    query: NormalizedPartQuery,
    config: GraphSearchConfig,
) -> RewriteTreeResult:
    """Execute bounded beam search with path-cycle guards and electrical drift pruning."""
    seeds = [s.upper() for s in query.lookup_seeds]
    tree_nodes: list[RewriteNode] = []
    best_by_part: dict[str, RewriteCandidate] = {}
    cycle_breaks = 0
    pruned_by_beam = 0
    pruned_by_electrical = 0
    node_seq = 0

    frontier: list[RewriteNode] = []
    for seed in seeds:
        is_spec_node = ":" in seed
        node_seq += 1
        root_node = RewriteNode(
            node_id=f"n{node_seq}",
            part_code=seed,
            parent_part="",
            depth=0,
            edge_weight=1.0,
            cumulative_weight=1.0,
            relation="SEED_SPEC" if is_spec_node else "SEED_MPN",
            package=query.package_spec.canonical_code if query.package_spec else "",
            temp_grade=query.temp_spec.grade.value if query.temp_spec else "UNKNOWN",
            voltage_v=query.voltage_v or 0.0,
            dielectric=query.dielectric,
            path=(seed,),
        )
        tree_nodes.append(root_node)
        frontier.append(root_node)
        if not is_spec_node:
            best_by_part[seed] = RewriteCandidate(
                part_code=seed,
                cumulative_weight=1.0,
                best_depth=0,
                relation="DIRECT_MPN",
                package=root_node.package,
                temp_grade=root_node.temp_grade,
                voltage_v=root_node.voltage_v,
                dielectric=root_node.dielectric,
                lineage_path=(seed,),
                is_direct_seed=True,
            )

    for depth in range(1, config.max_hops + 1):
        if not frontier:
            break
        next_candidates: list[RewriteNode] = []
        for parent in frontier:
            edges = graph.adjacency.get(parent.part_code, [])
            for edge in edges:
                # never revisit any ancestor already on this derivation path
                if edge.target in parent.path:
                    cycle_breaks += 1
                    continue
                # restore the arrival part's own annotation (unknown when undeclared),
                # never the departure edge's attributes leaked through a reverse jump
                annotation = graph.part_attributes.get(edge.target, UNKNOWN_PART_ANNOTATION)
                if config.enforce_electrical_guard and not _passes_electrical_guard(annotation, query, config):
                    pruned_by_electrical += 1
                    continue

                decay_factor = config.hop_decay ** (depth - 1)
                cum_w = parent.cumulative_weight * edge.weight * decay_factor
                if cum_w < config.min_cumulative_weight:
                    pruned_by_beam += 1
                    continue

                node_seq += 1
                child = RewriteNode(
                    node_id=f"n{node_seq}",
                    part_code=edge.target,
                    parent_part=parent.part_code,
                    depth=depth,
                    edge_weight=edge.weight,
                    cumulative_weight=cum_w,
                    relation=edge.relation,
                    package=annotation.package,
                    temp_grade=annotation.temp_grade,
                    voltage_v=annotation.voltage_v,
                    dielectric=annotation.dielectric,
                    path=parent.path + (edge.target,),
                )
                next_candidates.append(child)

        # deterministic top-beam truncation per hop prevents combinatorial blowup
        next_candidates.sort(key=lambda n: (-n.cumulative_weight, n.depth, n.part_code, n.path))
        if len(next_candidates) > config.beam_width:
            pruned_by_beam += len(next_candidates) - config.beam_width
            next_candidates = next_candidates[: config.beam_width]

        frontier = []
        for node in next_candidates:
            tree_nodes.append(node)
            frontier.append(node)
            if ":" in node.part_code:
                continue
            existing = best_by_part.get(node.part_code)
            if existing is None or node.cumulative_weight > existing.cumulative_weight:
                best_by_part[node.part_code] = RewriteCandidate(
                    part_code=node.part_code,
                    cumulative_weight=node.cumulative_weight,
                    best_depth=node.depth,
                    relation=node.relation,
                    package=node.package,
                    temp_grade=node.temp_grade,
                    voltage_v=node.voltage_v,
                    dielectric=node.dielectric,
                    lineage_path=node.path,
                    is_direct_seed=False,
                )

    # Under SMD intent, through-hole and unknown-package candidates may be recalled
    # for scarcity coverage but must never rank ahead of surface-mount candidates.
    smd_intent = query.package_spec is not None and query.package_spec.package_family == "SMD_CHIP"

    def _candidate_order_key(candidate: RewriteCandidate) -> tuple:
        tier = _smd_candidate_tier(candidate.package) if smd_intent else 0
        return (tier, -candidate.cumulative_weight, candidate.best_depth, candidate.part_code)

    ordered_candidates = sorted(best_by_part.values(), key=_candidate_order_key)
    if len(ordered_candidates) > config.max_total_candidates:
        pruned_by_beam += len(ordered_candidates) - config.max_total_candidates
        ordered_candidates = ordered_candidates[: config.max_total_candidates]

    return RewriteTreeResult(
        edition_id=graph.edition_id,
        config_hash=graph.config_hash,
        seeds=tuple(seeds),
        tree_nodes=tuple(tree_nodes),
        candidates=tuple(ordered_candidates),
        cycle_breaks=cycle_breaks,
        pruned_by_beam=pruned_by_beam,
        pruned_by_electrical_guard=pruned_by_electrical,
        cache_hit=False,
        cycle_report=graph.cycle_report,
    )
