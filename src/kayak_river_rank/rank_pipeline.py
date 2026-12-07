"""End-to-end orchestration pipeline connecting all eight river ranking modules."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Mapping

from kayak_river_rank.flow_safety_ranker import (
    MISSING_KEY_FIELDS,
    BatchRankRequestItem,
    FlowSafetyRankerService,
    MissingDataRules,
    PolicyRankWeights,
)
from kayak_river_rank.grade_div_mixer import (
    GradeDiversityMixerService,
    RankedGradeCandidate,
)
from kayak_river_rank.kayak_rank_journal import KayakRankJournalService
from kayak_river_rank.paddler_ctx_prep import PaddlerContextPrepService
from kayak_river_rank.rapid_rank_eval import RapidRankEvalService
from kayak_river_rank.rapid_welford_norm import RapidWelfordNormService
from kayak_river_rank.river_policy_vault import RiverPolicyVaultService
from kayak_river_rank.spillway_win_rerank import SpillwayWindowRerankService
from kayak_river_rank.wal_db import RiverRankWalDB


def resolve_project_root() -> Path:
    """Resolve project root relative to package source tree."""
    return Path(__file__).resolve().parents[2]


def compute_batch_fingerprint(
    raw_request: Mapping[str, Any],
    reaches_input: list[dict[str, Any]],
    trip_duration_minutes: int,
    apply_travel_lag: bool,
) -> str:
    """Fingerprint the full dispatch input so same-batch retries can be replayed."""
    payload = {
        "request": dict(raw_request),
        "reaches": reaches_input,
        "trip_duration_minutes": int(trip_duration_minutes),
        "apply_travel_lag": bool(apply_travel_lag),
    }
    serialized = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


class CanyonKayakRankPipeline:
    """Facade wiring all eight river ranking modules with shared SQLite WAL state."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        reaches_path: str | Path | None = None,
    ) -> None:
        root = resolve_project_root()
        resolved_db = Path(
            db_path or os.environ.get("KAYAK_DB_PATH") or (root / "tmp" / "kayak_river_rank.sqlite3")
        )
        resolved_policy = Path(
            policy_path
            or os.environ.get("KAYAK_POLICY_PATH")
            or (root / "configs" / "river_rank_policy.json")
        )
        resolved_reaches = Path(
            reaches_path
            or os.environ.get("KAYAK_REACHES_PATH")
            or (root / "configs" / "canyon_reaches.json")
        )

        self.policy_path = resolved_policy
        self.reaches_path = resolved_reaches
        self.db = RiverRankWalDB(resolved_db)

        self.prep_service = PaddlerContextPrepService(allow_step_up=0)
        self.norm_service = RapidWelfordNormService()
        self.ranker_service = FlowSafetyRankerService()
        self.reranker_service = SpillwayWindowRerankService()
        self.mixer_service = GradeDiversityMixerService()
        self.journal_service = KayakRankJournalService(self.db)
        self.policy_vault = RiverPolicyVaultService(
            db=self.db,
            ranker=self.ranker_service,
            reranker=self.reranker_service,
            journal=self.journal_service,
        )
        self.eval_service = RapidRankEvalService()

        initial_policy = self._load_json_file(resolved_policy)
        self.policy_vault.seed_policy(initial_policy, operator="bootstrap")

    @staticmethod
    def _load_json_file(path: Path) -> dict[str, Any]:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def load_default_reaches(self) -> list[dict[str, Any]]:
        data = self._load_json_file(self.reaches_path)
        return list(data.get("reaches") or [])

    def dispatch_ranking(
        self,
        raw_request: Mapping[str, Any],
        raw_reaches: list[dict[str, Any]] | None = None,
        trip_duration_minutes: int = 0,
        apply_travel_lag: bool = True,
        record_journal: bool = True,
    ) -> dict[str, Any]:
        """Dispatch a ranking batch, replaying the original response for same-batch retries.

        A batch is identified by (request_id, fingerprint of request + reaches + flags).
        The first computed response is persisted in the WAL DB; identical retries return
        the stored response verbatim (``replayed=True``) even if the active policy
        version changed in between. New batches always score against the policy edition
        in effect at dispatch time.
        """
        reaches_input = raw_reaches if raw_reaches is not None else self.load_default_reaches()
        fingerprint = compute_batch_fingerprint(
            raw_request, reaches_input, trip_duration_minutes, apply_travel_lag
        )
        request_id = str(raw_request.get("request_id") or "")

        stored = self.db.get_dispatch_batch(request_id, fingerprint)
        if stored is not None:
            replayed = dict(stored["response"])
            replayed["replayed"] = True
            return replayed

        result = self._compute_dispatch(
            raw_request=dict(raw_request),
            reaches_input=reaches_input,
            trip_duration_minutes=trip_duration_minutes,
            apply_travel_lag=apply_travel_lag,
            record_journal=record_journal,
            batch_fingerprint=fingerprint,
        )

        persisted = self.db.store_dispatch_batch(
            request_id=request_id,
            request_fingerprint=fingerprint,
            policy_version=int(result.get("policy_version") or 0),
            config_hash=str(result.get("config_hash") or ""),
            response=result,
        )
        if _canonical_json(persisted["response"]) != _canonical_json(result):
            # Lost a concurrent first-writer race: the persisted row is the original.
            replayed = dict(persisted["response"])
            replayed["replayed"] = True
            return replayed
        result["replayed"] = False
        return result

    def _compute_dispatch(
        self,
        raw_request: dict[str, Any],
        reaches_input: list[dict[str, Any]],
        trip_duration_minutes: int,
        apply_travel_lag: bool,
        record_journal: bool,
        batch_fingerprint: str,
    ) -> dict[str, Any]:
        """Run full prep -> Welford norm -> safety rank -> spillway filter -> diversity mix -> journal."""
        edition = self.policy_vault.get_active_policy()
        payload = edition.payload
        rules = MissingDataRules.from_policy_payload(payload)
        guard_info = {
            "velocity_missing_never_first": rules.velocity_missing_never_first,
            "applied": False,
            "demoted_reach_id": None,
            "promoted_reach_id": None,
            "unavoidable_first": False,
        }

        prep_result = self.prep_service.prepare_batch(dict(raw_request), reaches_input)
        req = prep_result.request

        if not req.is_valid:
            if record_journal:
                self.journal_service.record_decision(
                    request_id=req.request_id,
                    paddler_id=req.paddler_id,
                    policy_version=edition.version,
                    config_hash=edition.config_hash,
                    selected_ids=[],
                    excluded_ids=[],
                    ood_rejected=[],
                    metrics={"status": "INVALID_REQUEST", "reason": req.rejection_reason},
                )
            return {
                "status": "INVALID_REQUEST",
                "reason": req.rejection_reason,
                "request": asdict(req),
                "policy_version": edition.version,
                "config_hash": edition.config_hash,
                "cache_epoch": edition.cache_epoch,
                "missing_data_rules": rules.to_dict(),
                "missing_excluded_ids": [],
                "missing_exclusions": [],
                "first_rank_guard": guard_info,
                "batch_fingerprint": batch_fingerprint,
                "selected": [],
            }

        # Partition candidates by the versioned missing-data rules: "exclude" modes
        # drop reaches here, "penalize" keeps them scoring with degraded credibility.
        key_missing_by_id: dict[str, tuple[str, ...]] = {}
        missing_exclusions: list[dict[str, Any]] = []
        scoreable: list[Any] = []
        for cand in prep_result.compatible_candidates:
            key_missing = tuple(sorted(f for f in cand.missing_fields if f in MISSING_KEY_FIELDS))
            key_missing_by_id[cand.reach_id] = key_missing
            exclusion_reason = None
            if "flow_velocity_mps" in key_missing and rules.velocity_missing_mode == "exclude":
                exclusion_reason = "MISSING_VELOCITY_EXCLUDED"
            elif "drop_m_per_km" in key_missing and rules.drop_missing_mode == "exclude":
                exclusion_reason = "MISSING_DROP_EXCLUDED"
            if exclusion_reason is not None:
                missing_exclusions.append(
                    {
                        "reach_id": cand.reach_id,
                        "missing_fields": list(key_missing),
                        "reason": exclusion_reason,
                    }
                )
            else:
                scoreable.append(cand)
        missing_excluded_ids = [item["reach_id"] for item in missing_exclusions]

        baseline_raw = payload.get("baseline_feature_stats") or {}
        if baseline_raw:
            snapshot = self.norm_service.load_snapshot(baseline_raw)
        else:
            snapshot = self.norm_service.fit_snapshot(scoreable)

        norm_by_id = {
            c.reach_id: self.norm_service.normalize_reach(c, snapshot) for c in scoreable
        }

        weights = PolicyRankWeights.from_policy_payload(
            payload, config_hash=edition.config_hash, cache_epoch=edition.cache_epoch
        )
        batch_items = [
            BatchRankRequestItem(
                reach=c,
                normalized=norm_by_id[c.reach_id],
                paddler_skill_level=req.skill_level,
                preferred_discharge_cms=req.preferred_discharge_cms,
                valid_mask=True,
            )
            for c in scoreable
        ]
        rank_outcome = self.ranker_service.score_batch(batch_items, weights)

        # Per-reach credibility: which key observations were unmeasured, how much
        # penalty/inflation was applied, and why the recommendation is degraded.
        scores_all_by_id = {s.reach_id: s for s in rank_outcome.scores}
        credibility_by_id: dict[str, dict[str, Any]] = {}
        for cand in scoreable:
            key_missing = key_missing_by_id[cand.reach_id]
            score_obj = scores_all_by_id.get(cand.reach_id)
            notes: list[str] = []
            if "drop_m_per_km" in key_missing and rules.field_counts_against("drop_m_per_km"):
                notes.append("MISSING_DROP_DEGRADED")
            if "flow_velocity_mps" in key_missing and rules.field_counts_against(
                "flow_velocity_mps"
            ):
                notes.append("MISSING_VELOCITY_DEGRADED")
            if not key_missing:
                level = "measured"
            elif "flow_velocity_mps" in key_missing:
                level = "low"
            else:
                level = "degraded"
            credibility_by_id[cand.reach_id] = {
                "level": level,
                "missing_fields": list(key_missing),
                "score_penalty": round(score_obj.missing_penalty, 6) if score_obj else 0.0,
                "zscore_inflation": round(score_obj.zscore_inflation, 6) if score_obj else 0.0,
                "notes": notes,
            }

        safe_by_id = {s.reach_id: s for s in rank_outcome.safe_scores}
        compatible_by_id = {c.reach_id: c for c in scoreable}
        rerank_inputs = [
            (compatible_by_id[rid], score_obj.safety_score)
            for rid, score_obj in safe_by_id.items()
        ]
        rerank_outcome = self.reranker_service.rerank_candidates(
            candidates=rerank_inputs,
            launch_time=req.launch_time_raw,
            policy_payload=payload,
            policy_hash=edition.config_hash,
            cache_epoch=edition.cache_epoch,
            trip_duration_minutes=trip_duration_minutes,
            apply_travel_lag=apply_travel_lag,
        )

        mixer = GradeDiversityMixerService(
            window_size=int(payload.get("sliding_window_size", 3)),
            max_consecutive_same_grade=int(payload.get("max_consecutive_same_grade", 1)),
            max_per_window=int(payload.get("max_per_window", 2)),
        )
        mix_inputs = [
            RankedGradeCandidate(
                reach_id=dec.reach_id,
                river_name=dec.river_name,
                canonical_grade=dec.canonical_grade,
                grade_level=dec.grade_level,
                score=dec.reranked_score,
                metadata={
                    "decay_factor": round(dec.decay_factor, 6),
                    "gauge_age_hours": dec.gauge_age_hours,
                    "free_energy": round(safe_by_id[dec.reach_id].free_energy, 6),
                },
            )
            for dec in rerank_outcome.navigable_decisions
        ]
        mix_result = mixer.mix(
            candidates=mix_inputs,
            top_k=req.top_k,
            grade_weights=payload.get("grade_weights") or {},
            min_floors=payload.get("grade_min_floors") or {},
        )

        # Hard guard: a reach with unmeasured flow velocity must not rank first.
        selected_items = list(mix_result.selected)
        if rules.velocity_missing_never_first and selected_items:
            velocity_missing_ids = {
                rid for rid, fields in key_missing_by_id.items() if "flow_velocity_mps" in fields
            }
            if selected_items[0].reach_id in velocity_missing_ids:
                swap_idx = next(
                    (
                        idx
                        for idx, item in enumerate(selected_items)
                        if idx > 0 and item.reach_id not in velocity_missing_ids
                    ),
                    None,
                )
                if swap_idx is not None:
                    selected_items[0], selected_items[swap_idx] = (
                        selected_items[swap_idx],
                        selected_items[0],
                    )
                    selected_items = [
                        replace(item, rank=idx + 1) for idx, item in enumerate(selected_items)
                    ]
                    guard_info.update(
                        {
                            "applied": True,
                            "demoted_reach_id": selected_items[swap_idx].reach_id,
                            "promoted_reach_id": selected_items[0].reach_id,
                        }
                    )
                    credibility_by_id[selected_items[swap_idx].reach_id]["notes"].append(
                        "MISSING_VELOCITY_NOT_FIRST"
                    )
                else:
                    guard_info["unavoidable_first"] = True
                    credibility_by_id[selected_items[0].reach_id]["notes"].append(
                        "MISSING_VELOCITY_FIRST_UNAVOIDABLE"
                    )

        # Recompute the trailing-grade streak over the final (possibly swapped) order.
        max_consecutive_streak = 0
        run_length = 0
        previous_grade: str | None = None
        for item in selected_items:
            if item.canonical_grade == previous_grade:
                run_length += 1
            else:
                run_length = 1
                previous_grade = item.canonical_grade
            max_consecutive_streak = max(max_consecutive_streak, run_length)

        default_credibility = {
            "level": "measured",
            "missing_fields": [],
            "score_penalty": 0.0,
            "zscore_inflation": 0.0,
            "notes": [],
        }
        selected_dicts: list[dict[str, Any]] = []
        for item in selected_items:
            item_dict = asdict(item)
            item_dict["credibility"] = credibility_by_id.get(item.reach_id, default_credibility)
            selected_dicts.append(item_dict)

        selected_ids = [item.reach_id for item in selected_items]
        excluded_ids = (
            list(prep_result.rejected_for_skill)
            + missing_excluded_ids
            + list(rerank_outcome.excluded_ids)
        )
        ood_rejected = list(rank_outcome.ood_rejected_ids)
        degraded_selected_ids = [
            item.reach_id
            for item in selected_items
            if credibility_by_id.get(item.reach_id, default_credibility)["level"] != "measured"
        ]

        journal_entry = None
        if record_journal:
            rec = self.journal_service.record_decision(
                request_id=req.request_id,
                paddler_id=req.paddler_id,
                policy_version=edition.version,
                config_hash=edition.config_hash,
                selected_ids=selected_ids,
                excluded_ids=excluded_ids,
                ood_rejected=ood_rejected,
                metrics={
                    "max_consecutive_streak": max_consecutive_streak,
                    "quota_conserved": mix_result.quota_plan.conserved,
                    "sentinel_replacements": prep_result.total_sentinel_replacements,
                    "missing_excluded_ids": missing_excluded_ids,
                    "degraded_selected_ids": degraded_selected_ids,
                    "first_rank_guard": guard_info,
                },
            )
            journal_entry = {
                "seq_id": rec.seq_id,
                "entry_hash": rec.entry_hash,
                "prev_hash": rec.prev_hash,
            }

        return {
            "status": "OK",
            "request_id": req.request_id,
            "paddler_id": req.paddler_id,
            "paddler_skill_grade": req.canonical_skill_grade,
            "policy_version": edition.version,
            "config_hash": edition.config_hash,
            "cache_epoch": edition.cache_epoch,
            "sentinel_replacements": prep_result.total_sentinel_replacements,
            "missing_data_rules": rules.to_dict(),
            "missing_excluded_ids": missing_excluded_ids,
            "missing_exclusions": missing_exclusions,
            "first_rank_guard": guard_info,
            "batch_fingerprint": batch_fingerprint,
            "rejected_for_skill": list(prep_result.rejected_for_skill),
            "ood_rejected_ids": ood_rejected,
            "spillway_excluded_ids": list(rerank_outcome.excluded_ids),
            "quota_plan": {
                "total_requested": mix_result.quota_plan.total_requested,
                "total_allocated": mix_result.quota_plan.total_allocated,
                "effective_capacity": mix_result.quota_plan.effective_capacity,
                "quotas": mix_result.quota_plan.quotas,
                "conserved": mix_result.quota_plan.conserved,
            },
            "max_consecutive_streak": max_consecutive_streak,
            "window_violations": mix_result.window_violations,
            "selected": selected_dicts,
            "journal_entry": journal_entry,
        }

    def health_summary(self) -> dict[str, Any]:
        edition = self.policy_vault.get_active_policy()
        return {
            "status": "ok",
            "service": "kayak_river_rank",
            "policy_version": edition.version,
            "config_hash": edition.config_hash,
            "cache_epoch": edition.cache_epoch,
            "caches": {
                "flow_safety_ranker": asdict(self.ranker_service.cache_state()),
                "spillway_win_rerank": asdict(self.reranker_service.cache_state()),
                "kayak_rank_journal": asdict(self.journal_service.cache_state()),
            },
        }
