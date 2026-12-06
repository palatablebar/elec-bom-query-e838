"""Unit tests for M3 bom_synonym_graph covering  cycles,  beam/drift guards, and  cache."""

from __future__ import annotations

import unittest

from elec_bom_query.bom_synonym_graph import BomSynonymGraphService, GraphSearchConfig
from elec_bom_query.lexicon_release_ctrl import EditionPayload, EditionSnapshot, SynonymEdgeSpec
from elec_bom_query.package_normalizer import PackageNormalizerService
from elec_bom_query.part_tokenizer import PartTokenizerService


def _make_edition(edition_id: str, config_hash: str, synonyms: list[SynonymEdgeSpec]) -> EditionSnapshot:
    return EditionSnapshot(
        edition_version=1,
        edition_id=edition_id,
        description="test",
        config_hash=config_hash,
        payload=EditionPayload(synonyms=tuple(synonyms)),
        created_at_utc="2026-06-01T00:00:00Z",
    )


class TestBomSynonymGraph(unittest.TestCase):
    def setUp(self) -> None:
        self.tok = PartTokenizerService()
        self.norm = PackageNormalizerService()

    def test_tarjan_scc_cycle_detection_and_loop_termination(self) -> None:
        """Bidirectional 3-cycle STM32 <-> GD32 <-> APM32 terminates without infinite loops."""
        ed = _make_edition(
            "ed-cyc-1",
            "hash-cyc-1",
            [
                SynonymEdgeSpec("STM32F103C8T6", "GD32F103C8T6", 0.93, bidirectional=True, package="LQFP-48"),
                SynonymEdgeSpec("GD32F103C8T6", "APM32F103C8T6", 0.90, bidirectional=True, package="LQFP-48"),
                SynonymEdgeSpec("APM32F103C8T6", "STM32F103C8T6", 0.88, bidirectional=False, package="LQFP-48"),
            ],
        )
        svc = BomSynonymGraphService(GraphSearchConfig(beam_width=6, max_hops=4))
        q = self.norm.normalize(self.tok.tokenize("STM32F103C8T6 LQFP48"))
        res = svc.expand(q, ed)

        self.assertGreaterEqual(len(res.cycle_report.scc_cycles), 1)
        self.assertIn(("APM32F103C8T6", "GD32F103C8T6", "STM32F103C8T6"), res.cycle_report.scc_cycles)
        self.assertGreater(res.cycle_breaks, 0)
        parts = [c.part_code for c in res.candidates]
        self.assertEqual(len(parts), len(set(parts)))
        self.assertIn("GD32F103C8T6", parts)
        self.assertIn("APM32F103C8T6", parts)

    def test_beam_width_and_max_candidates_prevent_fanout_explosion(self) -> None:
        """Dense fan-out graph is strictly bounded by beam_width and max_total_candidates."""
        edges = [
            SynonymEdgeSpec("MCU32HUB01", f"ALT_MCU_{i:02d}", 0.95 - i * 0.02, bidirectional=False)
            for i in range(15)
        ]
        for i in range(6):
            for j in range(5):
                edges.append(
                    SynonymEdgeSpec(f"ALT_MCU_{i:02d}", f"LEAF_MCU_{i}_{j}", 0.90 - j * 0.03, bidirectional=False)
                )
        ed = _make_edition("ed-fanout", "hash-fanout", edges)
        svc = BomSynonymGraphService(GraphSearchConfig(beam_width=3, max_hops=2, max_total_candidates=5))
        q = self.norm.normalize(self.tok.tokenize("MCU32HUB01"))
        res = svc.expand(q, ed)

        self.assertLessEqual(len(res.candidates), 5)
        self.assertGreater(res.pruned_by_beam, 0)

    def test_electrical_guard_blocks_voltage_and_dielectric_downgrade(self) -> None:
        """50V X7R request prunes 25V Y5V synonym branch to prevent silent electrical drift."""
        ed = _make_edition(
            "ed-guard",
            "hash-guard",
            [
                SynonymEdgeSpec(
                    "CAP:0805:100nF:50V:X7R", "CL21B104KBCNNNC", 0.95,
                    package="0805", voltage_v=50.0, dielectric="X7R",
                ),
                SynonymEdgeSpec(
                    "CL21B104KBCNNNC", "CL21F104ZACNNNC", 0.80,
                    package="0805", voltage_v=25.0, dielectric="Y5V",
                ),
                SynonymEdgeSpec(
                    "CL21B104KBCNNNC", "C0805C104K5RACTU", 0.92,
                    package="0805", voltage_v=50.0, dielectric="X7R",
                ),
            ],
        )
        svc = BomSynonymGraphService(GraphSearchConfig(enforce_electrical_guard=True))
        q = self.norm.normalize(self.tok.tokenize("0805 100nF 50V X7R"))
        res = svc.expand(q, ed)
        parts = [c.part_code for c in res.candidates]
        self.assertIn("CL21B104KBCNNNC", parts)
        self.assertIn("C0805C104K5RACTU", parts)
        self.assertNotIn("CL21F104ZACNNNC", parts)
        self.assertGreaterEqual(res.pruned_by_electrical_guard, 1)

    def test_cache_invalidation_on_config_hash_change(self) -> None:
        """Publishing a new config_hash flushes stale rewrite cache immediately."""
        ed1 = _make_edition(
            "ed-v1", "hash-v1",
            [SynonymEdgeSpec("LM358DR", "LM358ADR", 0.90, bidirectional=True)],
        )
        ed2 = _make_edition(
            "ed-v2", "hash-v2",
            [SynonymEdgeSpec("LM358DR", "LM2904DR", 0.94, bidirectional=True)],
        )
        svc = BomSynonymGraphService()
        q = self.norm.normalize(self.tok.tokenize("LM358DR"))

        r1 = svc.expand(q, ed1)
        r1_cached = svc.expand(q, ed1)
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r1_cached.cache_hit)
        self.assertIn("LM358ADR", [c.part_code for c in r1_cached.candidates])

        r2 = svc.expand(q, ed2)
        self.assertFalse(r2.cache_hit)
        self.assertIn("LM2904DR", [c.part_code for c in r2.candidates])
        self.assertNotIn("LM358ADR", [c.part_code for c in r2.candidates])
        tel = svc.cache_telemetry()
        self.assertEqual(tel.invalidations, 1)
        self.assertEqual(tel.bound_config_hash, "hash-v2")

    def test_self_loop_detected_in_cycle_report(self) -> None:
        ed = _make_edition("ed-self", "hash-self", [SynonymEdgeSpec("AO3400A", "AO3400A", 0.99)])
        svc = BomSynonymGraphService()
        rep = svc.audit_cycles(ed)
        self.assertIn(("AO3400A",), rep.scc_cycles)

    def test_min_cumulative_weight_prunes_weak_long_paths(self) -> None:
        ed = _make_edition(
            "ed-weak",
            "hash-weak",
            [
                SynonymEdgeSpec("P100A", "P200B", 0.50),
                SynonymEdgeSpec("P200B", "P300C", 0.40),
            ],
        )
        svc = BomSynonymGraphService(GraphSearchConfig(min_cumulative_weight=0.35, max_hops=3))
        q = self.norm.normalize(self.tok.tokenize("P100A"))
        res = svc.expand(q, ed)
        parts = [c.part_code for c in res.candidates]
        self.assertIn("P200B", parts)
        self.assertNotIn("P300C", parts)

    def test_empty_seeds_returns_empty_candidates(self) -> None:
        ed = _make_edition("ed-empty", "hash-empty", [])
        svc = BomSynonymGraphService()
        q = self.norm.normalize(self.tok.tokenize("完全无关文本"))
        res = svc.expand(q, ed)
        self.assertEqual(res.candidates, ())

    def test_reverse_jump_restores_arrival_part_own_annotation(self) -> None:
        """Reverse jump into a through-hole part restores its own TO-220 annotation, not the departure edge's 0805."""
        ed = _make_edition(
            "ed-rev-ann",
            "hash-rev-ann",
            [
                # Declared edge annotates its target THTPLUG1 as a through-hole part
                SynonymEdgeSpec("PLUGSRC1", "THTPLUG1", 0.70, package="TO-220", temp_grade="COMMERCIAL", voltage_v=25.0),
                # Declared edge annotates its target SMDPEER1 as 0805; the synthesized
                # reverse edge SMDPEER1 -> THTPLUG1 still carries the 0805 departure attributes
                SynonymEdgeSpec(
                    "THTPLUG1", "SMDPEER1", 0.95, bidirectional=True,
                    package="0805", temp_grade="INDUSTRIAL", voltage_v=50.0,
                ),
            ],
        )
        svc = BomSynonymGraphService()
        q = self.norm.normalize(self.tok.tokenize("SMDPEER1"))
        res = svc.expand(q, ed)
        by_part = {c.part_code: c for c in res.candidates}
        self.assertIn("THTPLUG1", by_part)
        self.assertEqual(by_part["THTPLUG1"].package, "TO-220")
        self.assertEqual(by_part["THTPLUG1"].temp_grade, "COMMERCIAL")
        self.assertEqual(by_part["THTPLUG1"].voltage_v, 25.0)

    def test_reverse_jump_without_own_annotation_stays_unknown(self) -> None:
        """Arrival part with no declared annotation keeps unknown attributes instead of inheriting the edge's."""
        ed = _make_edition(
            "ed-rev-unknown",
            "hash-rev-unknown",
            [
                SynonymEdgeSpec(
                    "LONEPLUG1", "SMDPEER2", 0.95, bidirectional=True,
                    package="0805", temp_grade="INDUSTRIAL", voltage_v=50.0, dielectric="X7R",
                ),
            ],
        )
        svc = BomSynonymGraphService()
        q = self.norm.normalize(self.tok.tokenize("SMDPEER2"))
        res = svc.expand(q, ed)
        by_part = {c.part_code: c for c in res.candidates}
        self.assertIn("LONEPLUG1", by_part)
        self.assertEqual(by_part["LONEPLUG1"].package, "")
        self.assertEqual(by_part["LONEPLUG1"].temp_grade, "UNKNOWN")
        self.assertEqual(by_part["LONEPLUG1"].voltage_v, 0.0)
        self.assertEqual(by_part["LONEPLUG1"].dielectric, "")

    def test_guard_applies_arrival_annotation_on_reverse_jump(self) -> None:
        """50V X7R request prunes a reverse-arrival whose own annotation is 25V Y5V despite the 50V X7R edge."""
        ed = _make_edition(
            "ed-rev-guard",
            "hash-rev-guard",
            [
                SynonymEdgeSpec(
                    "LOWVCAP1", "HIVCAP1", 0.95, bidirectional=True,
                    package="0805", voltage_v=50.0, dielectric="X7R",
                ),
                SynonymEdgeSpec("SRCVCAP1", "LOWVCAP1", 0.80, package="0805", voltage_v=25.0, dielectric="Y5V"),
            ],
        )
        svc = BomSynonymGraphService(GraphSearchConfig(enforce_electrical_guard=True))
        q = self.norm.normalize(self.tok.tokenize("HIVCAP1 0805 50V X7R"))
        res = svc.expand(q, ed)
        parts = [c.part_code for c in res.candidates]
        self.assertNotIn("LOWVCAP1", parts)
        self.assertGreaterEqual(res.pruned_by_electrical_guard, 1)

    def test_multi_path_hit_converges_by_part_not_path_weight(self) -> None:
        """Conflicting annotations converge to the part's own (heaviest declared edge), not the winning path's edge."""
        ed = _make_edition(
            "ed-converge",
            "hash-converge",
            [
                # Heavier declared edge annotates SAMEX1 as 0805 ...
                SynonymEdgeSpec("SRCA1", "SAMEX1", 0.90, package="0805", temp_grade="INDUSTRIAL", voltage_v=50.0),
                # ... but the heavier *path* reaches SAMEX1 through the lighter 0603 edge
                SynonymEdgeSpec("SRCB1", "SAMEX1", 0.70, package="0603", temp_grade="COMMERCIAL", voltage_v=25.0),
                SynonymEdgeSpec("HUBQ1", "SRCA1", 0.50),
                SynonymEdgeSpec("HUBQ1", "SRCB1", 0.99),
            ],
        )
        svc = BomSynonymGraphService()
        q = self.norm.normalize(self.tok.tokenize("HUBQ1"))
        res = svc.expand(q, ed)
        samex = [c for c in res.candidates if c.part_code == "SAMEX1"]
        self.assertEqual(len(samex), 1)
        # The surviving lineage is the heavier path (via SRCB1) ...
        self.assertEqual(list(samex[0].lineage_path), ["HUBQ1", "SRCB1", "SAMEX1"])
        # ... yet the annotation converges to the part's own heaviest declared edge (0805)
        self.assertEqual(samex[0].package, "0805")
        self.assertEqual(samex[0].temp_grade, "INDUSTRIAL")
        self.assertEqual(samex[0].voltage_v, 50.0)

    def test_cross_package_recall_keeps_scarce_parts_but_smd_ranks_first(self) -> None:
        """Relaxed recall keeps through-hole/unknown parts; SMD intent forbids them ahead of SMD candidates."""
        edges = [
            SynonymEdgeSpec("SEEDSMD01", "SMDOK1", 0.80, bidirectional=True, package="0805", temp_grade="INDUSTRIAL", voltage_v=50.0),
            SynonymEdgeSpec("SEEDSMD01", "THTHEAVY1", 0.97, bidirectional=True, package="TO-220", temp_grade="INDUSTRIAL", voltage_v=50.0),
            SynonymEdgeSpec("SEEDSMD01", "MYSTERY1", 0.99, bidirectional=True),
        ]
        ed = _make_edition("ed-recall", "hash-recall", edges)
        q = self.norm.normalize(self.tok.tokenize("SEEDSMD01 0805 50V"))

        relaxed = BomSynonymGraphService(GraphSearchConfig(allow_cross_package_recall=True))
        res = relaxed.expand(q, ed)
        parts = [c.part_code for c in res.candidates]
        # scarce through-hole and unknown-package parts are recalled ...
        self.assertIn("THTHEAVY1", parts)
        self.assertIn("MYSTERY1", parts)
        self.assertIn("SMDOK1", parts)
        # ... but never ahead of the SMD candidate despite higher path weights
        self.assertEqual(parts[0], "SEEDSMD01")
        self.assertEqual(parts[1], "SMDOK1")
        self.assertLess(parts.index("SMDOK1"), parts.index("THTHEAVY1"))
        self.assertLess(parts.index("SMDOK1"), parts.index("MYSTERY1"))

        # default strict config still prunes the annotated cross-package part
        strict = BomSynonymGraphService()
        res_strict = strict.expand(q, ed)
        parts_strict = [c.part_code for c in res_strict.candidates]
        self.assertIn("SMDOK1", parts_strict)
        self.assertNotIn("THTHEAVY1", parts_strict)
        self.assertLess(parts_strict.index("SMDOK1"), parts_strict.index("MYSTERY1"))

    def test_annotation_refresh_on_edition_update_reorders_tree(self) -> None:
        """New edition invalidates old annotations; candidate ordering follows the new annotation."""
        ed1 = _make_edition(
            "ed-ann-v1",
            "hash-ann-v1",
            [
                SynonymEdgeSpec("HUB01", "PARTX1", 0.90, bidirectional=True, package="0805", temp_grade="INDUSTRIAL", voltage_v=50.0),
                SynonymEdgeSpec("HUB01", "SMDALT1", 0.85, bidirectional=True, package="0805", temp_grade="INDUSTRIAL", voltage_v=50.0),
            ],
        )
        ed2 = _make_edition(
            "ed-ann-v2",
            "hash-ann-v2",
            [
                # dictionary update re-annotates PARTX1 as a through-hole part
                SynonymEdgeSpec("HUB01", "PARTX1", 0.90, bidirectional=True, package="TO-220", temp_grade="COMMERCIAL", voltage_v=50.0),
                SynonymEdgeSpec("HUB01", "SMDALT1", 0.85, bidirectional=True, package="0805", temp_grade="INDUSTRIAL", voltage_v=50.0),
            ],
        )
        svc = BomSynonymGraphService(GraphSearchConfig(allow_cross_package_recall=True))
        q = self.norm.normalize(self.tok.tokenize("HUB01 0805 50V"))

        r1 = svc.expand(q, ed1)
        by_part_v1 = {c.part_code: c for c in r1.candidates}
        self.assertEqual(by_part_v1["PARTX1"].package, "0805")
        self.assertEqual([c.part_code for c in r1.candidates][:2], ["HUB01", "PARTX1"])

        r2 = svc.expand(q, ed2)
        self.assertFalse(r2.cache_hit)
        by_part_v2 = {c.part_code: c for c in r2.candidates}
        # old 0805 annotation is invalidated; the new TO-220 annotation takes effect
        self.assertEqual(by_part_v2["PARTX1"].package, "TO-220")
        self.assertEqual(by_part_v2["PARTX1"].temp_grade, "COMMERCIAL")
        # ordering follows the new annotation: the SMD candidate jumps ahead of PARTX1
        parts_v2 = [c.part_code for c in r2.candidates]
        self.assertLess(parts_v2.index("SMDALT1"), parts_v2.index("PARTX1"))

        # re-running the same query is idempotent: single cached hit, identical order
        r2_again = svc.expand(q, ed2)
        self.assertTrue(r2_again.cache_hit)
        self.assertEqual(
            [c.part_code for c in r2_again.candidates],
            [c.part_code for c in r2.candidates],
        )


if __name__ == "__main__":
    unittest.main()
