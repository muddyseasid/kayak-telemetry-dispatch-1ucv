"""Unit and integration tests for missing-measurement rules, credibility, and batch replay."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kayak_river_rank.flow_safety_ranker import (
    BatchRankRequestItem,
    FlowSafetyRankerService,
    MissingDataRules,
    PolicyRankWeights,
)
from kayak_river_rank.paddler_ctx_prep import PaddlerContextPrepService
from kayak_river_rank.rank_pipeline import CanyonKayakRankPipeline, resolve_project_root
from kayak_river_rank.river_policy_vault.service import PolicyValidationError, validate_policy_payload


def _weights(**overrides) -> PolicyRankWeights:
    rules = MissingDataRules(
        drop_missing_mode=overrides.pop("drop_missing_mode", "penalize"),
        drop_missing_score_penalty=overrides.pop("drop_missing_score_penalty", 12.0),
        velocity_missing_mode=overrides.pop("velocity_missing_mode", "penalize"),
        velocity_missing_score_penalty=overrides.pop("velocity_missing_score_penalty", 18.0),
        missing_zscore_inflation=overrides.pop("missing_zscore_inflation", 0.6),
        velocity_missing_never_first=overrides.pop("velocity_missing_never_first", True),
    )
    return PolicyRankWeights(
        config_hash=overrides.pop("config_hash", "hash_missing_v1"),
        cache_epoch=overrides.pop("cache_epoch", 1),
        temperature=overrides.pop("temperature", 1.25),
        ood_energy_threshold=overrides.pop("ood_energy_threshold", -1.45),
        max_zscore_norm=overrides.pop("max_zscore_norm", 6.5),
        missing_rules=rules,
        **overrides,
    )


def _reach(reach_id: str, **overrides) -> dict:
    base = {
        "reach_id": reach_id,
        "river_name": f"测试河段{reach_id}",
        "gauge_id": f"9{reach_id}",
        "rapid_grade": "Class III",
        "drop_m_per_km": 16.0,
        "flow_velocity_mps": 3.3,
        "discharge_cms": 66.0,
        "optimal_discharge_cms": 65.0,
        "water_temp_c": 12.0,
        "eddy_density": 3.0,
        "line_clarity_score": 0.85,
        "rescue_access_score": 0.83,
        "gauge_observed_at": "2026-12-06T05:50:00Z",
        "spillway_dam_id": "DAM-TEST",
        "travel_lag_minutes": 10,
        "spillway_windows": [],
    }
    base.update(overrides)
    return base


def _request(request_id: str, top_k: int = 5) -> dict:
    return {
        "request_id": request_id,
        "paddler_id": "00601",
        "skill_grade": "Class V",
        "launch_time": "2026-12-06T06:00:00Z",
        "top_k": top_k,
        "preferred_discharge_cms": 65.0,
    }


class TestMissingFieldTracking(unittest.TestCase):
    def setUp(self) -> None:
        self.service = PaddlerContextPrepService(allow_step_up=0)

    def test_missing_key_fields_recorded_on_candidate(self) -> None:
        reach = self.service.prepare_reach(
            _reach("1002", drop_m_per_km=-999, flow_velocity_mps="N/A"),
            paddler_skill_level=5,
        )
        self.assertIn("drop_m_per_km", reach.missing_fields)
        self.assertIn("flow_velocity_mps", reach.missing_fields)
        # Fixed fill values still applied for numeric continuity
        self.assertEqual(reach.drop_m_per_km, 16.0)
        self.assertEqual(reach.flow_velocity_mps, 3.2)

    def test_measured_reach_has_no_missing_fields(self) -> None:
        reach = self.service.prepare_reach(_reach("1001"), paddler_skill_level=5)
        self.assertEqual(reach.missing_fields, ())


class TestMissingAwareScoring(unittest.TestCase):
    def setUp(self) -> None:
        self.service = FlowSafetyRankerService()

    def test_missing_fields_inflate_znorm_into_ood_rejection(self) -> None:
        reach = _reach("3001")
        measured_norm = {"l2_z_norm": 6.2}
        measured = self.service.score_single(reach, measured_norm, 5, 65.0, _weights())
        self.assertFalse(measured.is_ood)
        self.assertEqual(measured.ood_reason, "IN_DISTRIBUTION")
        self.assertEqual(measured.effective_l2_z, 6.2)

        missing_reach = _reach("3001", missing_fields=("drop_m_per_km", "flow_velocity_mps"))
        missing = self.service.score_single(missing_reach, measured_norm, 5, 65.0, _weights())
        self.assertAlmostEqual(missing.effective_l2_z, 6.2 + 1.2, places=12)
        self.assertTrue(missing.is_ood)
        self.assertEqual(missing.ood_reason, "OOD_HYDROLOGY_Z_NORM_EXCEEDED")

    def test_missing_penalty_and_inflation_applied_to_score(self) -> None:
        norm = {"l2_z_norm": 1.0}
        measured = self.service.score_single(_reach("3002"), norm, 5, 65.0, _weights())
        degraded = self.service.score_single(
            _reach("3002", missing_fields=("flow_velocity_mps",)), norm, 5, 65.0, _weights()
        )
        self.assertEqual(degraded.missing_penalty, 18.0)
        self.assertAlmostEqual(degraded.zscore_inflation, 0.6, places=12)
        self.assertLess(degraded.safety_score, measured.safety_score)
        self.assertGreaterEqual(degraded.free_energy, measured.free_energy)

    def test_score_as_is_mode_restores_legacy_fixed_fill_behavior(self) -> None:
        norm = {"l2_z_norm": 1.0}
        legacy_weights = _weights(drop_missing_mode="score_as_is", velocity_missing_mode="score_as_is")
        measured = self.service.score_single(_reach("3003"), norm, 5, 65.0, legacy_weights)
        legacy = self.service.score_single(
            _reach("3003", missing_fields=("drop_m_per_km", "flow_velocity_mps")),
            norm,
            5,
            65.0,
            legacy_weights,
        )
        self.assertEqual(legacy.missing_penalty, 0.0)
        self.assertEqual(legacy.zscore_inflation, 0.0)
        self.assertAlmostEqual(legacy.safety_score, measured.safety_score, places=12)
        self.assertEqual(legacy.is_ood, measured.is_ood)

    def test_batch_invariance_holds_with_missing_fields(self) -> None:
        reach = _reach("3004", missing_fields=("drop_m_per_km",))
        norm = {"l2_z_norm": 1.4}
        weights = _weights()
        single = self.service.score_single(reach, norm, 5, 65.0, weights)

        batch_service = FlowSafetyRankerService()
        outcome = batch_service.score_batch(
            [
                BatchRankRequestItem(_reach("PAD-1"), {"l2_z_norm": 999.0}, 5, 65.0, valid_mask=False),
                BatchRankRequestItem(reach, norm, 5, 65.0, valid_mask=True),
                BatchRankRequestItem(_reach("3005"), {"l2_z_norm": 0.8}, 5, 65.0, valid_mask=True),
            ],
            weights,
        )
        batched = outcome.scores[1]
        self.assertLess(abs(single.safety_score - batched.safety_score), 1e-12)
        self.assertLess(abs(single.free_energy - batched.free_energy), 1e-12)
        self.assertEqual(single.missing_fields, batched.missing_fields)
        self.assertEqual(single.missing_penalty, batched.missing_penalty)


class TestMissingDataRuleValidation(unittest.TestCase):
    def test_invalid_mode_rejected(self) -> None:
        with self.assertRaises(PolicyValidationError):
            validate_policy_payload(
                {
                    "grade_weights": {"Class III": "1.0"},
                    "missing_data_rules": {"drop_missing_mode": "bogus"},
                }
            )

    def test_invalid_penalty_and_inflation_ranges_rejected(self) -> None:
        with self.assertRaises(PolicyValidationError):
            validate_policy_payload(
                {
                    "grade_weights": {"Class III": "1.0"},
                    "missing_data_rules": {"velocity_missing_score_penalty": -5.0},
                }
            )
        with self.assertRaises(PolicyValidationError):
            validate_policy_payload(
                {
                    "grade_weights": {"Class III": "1.0"},
                    "missing_data_rules": {"missing_zscore_inflation": 99.0},
                }
            )

    def test_defaults_filled_for_partial_rule_section(self) -> None:
        cleaned = validate_policy_payload(
            {
                "grade_weights": {"Class III": "1.0"},
                "missing_data_rules": {"drop_missing_mode": "exclude"},
            }
        )
        rules = cleaned["missing_data_rules"]
        self.assertEqual(rules["drop_missing_mode"], "exclude")
        self.assertEqual(rules["velocity_missing_mode"], "penalize")
        self.assertTrue(rules["velocity_missing_never_first"])


class TestMissingDataDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = resolve_project_root()
        self.pipeline = CanyonKayakRankPipeline(
            db_path=Path(self._tmp.name) / "missing.sqlite3",
            policy_path=self.root / "configs" / "river_rank_policy.json",
            reaches_path=self.root / "configs" / "canyon_reaches.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_drop_missing_kept_but_marked_degraded_with_penalty(self) -> None:
        reaches = [
            _reach("1001"),
            _reach("1002", drop_m_per_km=-999),
            _reach("1003", drop_m_per_km=18.0, flow_velocity_mps=3.5),
        ]
        result = self.pipeline.dispatch_ranking(_request("MISS-DROP-1"), raw_reaches=reaches)
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["missing_excluded_ids"], [])

        selected_by_id = {item["reach_id"]: item for item in result["selected"]}
        # The drop-missing reach is still recommendable (not all such reaches are dropped)
        self.assertIn("1002", selected_by_id)
        degraded = selected_by_id["1002"]
        self.assertEqual(degraded["credibility"]["level"], "degraded")
        self.assertEqual(degraded["credibility"]["missing_fields"], ["drop_m_per_km"])
        self.assertEqual(degraded["credibility"]["score_penalty"], 12.0)
        self.assertIn("MISSING_DROP_DEGRADED", degraded["credibility"]["notes"])
        # Its measured twin with identical effective hydrology outranks it
        self.assertLess(
            selected_by_id["1001"]["rank"],
            selected_by_id["1002"]["rank"],
        )
        self.assertEqual(selected_by_id["1001"]["credibility"]["level"], "measured")

    def test_velocity_missing_never_ranked_first(self) -> None:
        # Publish a tiny velocity penalty so the missing-velocity reach tops raw scoring
        self.pipeline.policy_vault.publish_policy(
            expected_version=1,
            updates={"missing_data_rules": {"velocity_missing_score_penalty": 0.5}},
            operator="test-ops",
            change_note="soften velocity penalty for guard test",
        )
        reaches = [
            _reach(
                "2001",
                rapid_grade="Class IV",
                flow_velocity_mps="N/A",
                discharge_cms=65.0,
                line_clarity_score=0.99,
                rescue_access_score=0.99,
            ),
            _reach(
                "2002",
                discharge_cms=120.0,
                optimal_discharge_cms=60.0,
                line_clarity_score=0.30,
                rescue_access_score=0.30,
            ),
            _reach(
                "2003",
                discharge_cms=75.0,
                line_clarity_score=0.60,
                rescue_access_score=0.60,
            ),
        ]
        result = self.pipeline.dispatch_ranking(_request("MISS-VEL-1", top_k=3), raw_reaches=reaches)
        self.assertEqual(result["status"], "OK")
        selected_ids = [item["reach_id"] for item in result["selected"]]
        self.assertIn("2001", selected_ids)
        self.assertNotEqual(selected_ids[0], "2001")

        guard = result["first_rank_guard"]
        self.assertTrue(guard["applied"])
        self.assertEqual(guard["demoted_reach_id"], "2001")
        self.assertFalse(guard["unavoidable_first"])

        demoted = next(item for item in result["selected"] if item["reach_id"] == "2001")
        self.assertEqual(demoted["credibility"]["level"], "low")
        self.assertIn("MISSING_VELOCITY_NOT_FIRST", demoted["credibility"]["notes"])
        self.assertIn("MISSING_VELOCITY_DEGRADED", demoted["credibility"]["notes"])

    def test_exclude_mode_then_rollback_switches_new_batch_behavior(self) -> None:
        reaches = [
            _reach("1001"),
            _reach("1002", drop_m_per_km=-999),
            _reach("1003", drop_m_per_km=18.0, flow_velocity_mps=3.5),
        ]
        before = self.pipeline.dispatch_ranking(_request("MODE-1"), raw_reaches=reaches)
        self.assertIn("1002", [item["reach_id"] for item in before["selected"]])

        pub = self.pipeline.policy_vault.publish_policy(
            expected_version=1,
            updates={"missing_data_rules": {"drop_missing_mode": "exclude"}},
            operator="test-ops",
            change_note="exclude drop-missing reaches",
        )
        excluded = self.pipeline.dispatch_ranking(_request("MODE-2"), raw_reaches=reaches)
        self.assertEqual(excluded["policy_version"], pub.edition.version)
        self.assertIn("1002", excluded["missing_excluded_ids"])
        self.assertNotIn("1002", [item["reach_id"] for item in excluded["selected"]])
        reason = next(e for e in excluded["missing_exclusions"] if e["reach_id"] == "1002")
        self.assertEqual(reason["reason"], "MISSING_DROP_EXCLUDED")

        self.pipeline.policy_vault.rollback_policy(
            expected_version=pub.edition.version,
            target_version=1,
            operator="test-ops",
            change_note="restore penalize mode",
        )
        restored = self.pipeline.dispatch_ranking(_request("MODE-3"), raw_reaches=reaches)
        self.assertEqual(restored["missing_excluded_ids"], [])
        restored_ids = [item["reach_id"] for item in restored["selected"]]
        self.assertIn("1002", restored_ids)
        degraded = next(item for item in restored["selected"] if item["reach_id"] == "1002")
        self.assertEqual(degraded["credibility"]["level"], "degraded")

    def test_same_batch_retry_replays_original_after_version_change(self) -> None:
        reaches = [
            _reach("1001"),
            _reach("1002", drop_m_per_km=-999),
            _reach("1003", drop_m_per_km=18.0, flow_velocity_mps=3.5),
        ]
        request = _request("REPLAY-1")
        original = self.pipeline.dispatch_ranking(request, raw_reaches=reaches)
        self.assertFalse(original["replayed"])
        journal_count_after_first = len(self.pipeline.journal_service.list_records())

        # Switch the missing-data rule version after the original dispatch
        self.pipeline.policy_vault.publish_policy(
            expected_version=1,
            updates={"missing_data_rules": {"drop_missing_mode": "exclude"}},
            operator="test-ops",
            change_note="switch rule version",
        )

        retry = self.pipeline.dispatch_ranking(request, raw_reaches=reaches)
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["policy_version"], original["policy_version"])
        self.assertEqual(retry["config_hash"], original["config_hash"])
        self.assertEqual(retry["selected"], original["selected"])
        self.assertEqual(retry["missing_excluded_ids"], original["missing_excluded_ids"])
        self.assertEqual(retry["journal_entry"], original["journal_entry"])
        # Replay must not duplicate the audited decision
        self.assertEqual(len(self.pipeline.journal_service.list_records()), journal_count_after_first)

        # A new batch (different request_id) uses the version in effect now
        fresh = self.pipeline.dispatch_ranking(_request("REPLAY-2"), raw_reaches=reaches)
        self.assertFalse(fresh["replayed"])
        self.assertEqual(fresh["policy_version"], original["policy_version"] + 1)
        self.assertIn("1002", fresh["missing_excluded_ids"])

    def test_same_request_id_with_changed_payload_is_a_new_batch(self) -> None:
        reaches = [_reach("1001"), _reach("1002", drop_m_per_km=-999), _reach("1003")]
        first = self.pipeline.dispatch_ranking(_request("REPLAY-3", top_k=2), raw_reaches=reaches)
        changed = self.pipeline.dispatch_ranking(_request("REPLAY-3", top_k=3), raw_reaches=reaches)
        self.assertFalse(changed["replayed"])
        self.assertNotEqual(changed["batch_fingerprint"], first["batch_fingerprint"])

    def test_rollback_restores_rule_version_for_anomaly_judgement(self) -> None:
        # Tighten the OOD z-gate so missing inflation alone decides the outcome
        pub = self.pipeline.policy_vault.publish_policy(
            expected_version=1,
            updates={"max_zscore_norm": 1.0},
            operator="test-ops",
            change_note="tighten z gate",
        )
        reaches = [
            _reach("4001"),
            _reach("4002", drop_m_per_km=-999, flow_velocity_mps="N/A"),
            _reach("4003", drop_m_per_km=18.0, flow_velocity_mps=3.5),
        ]
        strict = self.pipeline.dispatch_ranking(_request("OOD-1"), raw_reaches=reaches)
        self.assertIn("4002", strict["ood_rejected_ids"])
        self.assertNotIn("4001", strict["ood_rejected_ids"])

        self.pipeline.policy_vault.rollback_policy(
            expected_version=pub.edition.version,
            target_version=1,
            operator="test-ops",
            change_note="restore default z gate",
        )
        relaxed = self.pipeline.dispatch_ranking(_request("OOD-2"), raw_reaches=reaches)
        self.assertNotIn("4002", relaxed["ood_rejected_ids"])
        self.assertIn("4002", [item["reach_id"] for item in relaxed["selected"]])


if __name__ == "__main__":
    unittest.main()
