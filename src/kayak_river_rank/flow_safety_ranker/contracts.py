"""Data contracts for flow safety ranking, OOD free-energy gating, and cache state."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Hydrology fields whose absence (sentinel fallback) must influence anomaly
# gating, ranking destination, and per-reach credibility reporting.
MISSING_KEY_FIELDS: tuple[str, ...] = ("drop_m_per_km", "flow_velocity_mps")

# How the system treats a reach missing a key field:
#   "penalize"    -> keep recommendable with score penalty + OOD z-inflation
#   "exclude"     -> drop from the candidate pool before scoring
#   "score_as_is" -> legacy behavior: fixed fill value scored as if measured
MISSING_FIELD_MODES: frozenset[str] = frozenset({"penalize", "exclude", "score_as_is"})


@dataclass(frozen=True)
class MissingDataRules:
    """Policy-versioned rules governing reaches with unmeasured key hydrology fields."""

    drop_missing_mode: str = "penalize"
    drop_missing_score_penalty: float = 12.0
    velocity_missing_mode: str = "penalize"
    velocity_missing_score_penalty: float = 18.0
    missing_zscore_inflation: float = 0.6
    velocity_missing_never_first: bool = True

    @classmethod
    def from_policy_payload(cls, payload: dict[str, Any]) -> "MissingDataRules":
        raw = payload.get("missing_data_rules") or {}
        return cls(
            drop_missing_mode=str(raw.get("drop_missing_mode", "penalize")),
            drop_missing_score_penalty=float(raw.get("drop_missing_score_penalty", 12.0)),
            velocity_missing_mode=str(raw.get("velocity_missing_mode", "penalize")),
            velocity_missing_score_penalty=float(raw.get("velocity_missing_score_penalty", 18.0)),
            missing_zscore_inflation=float(raw.get("missing_zscore_inflation", 0.6)),
            velocity_missing_never_first=bool(raw.get("velocity_missing_never_first", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "drop_missing_mode": self.drop_missing_mode,
            "drop_missing_score_penalty": self.drop_missing_score_penalty,
            "velocity_missing_mode": self.velocity_missing_mode,
            "velocity_missing_score_penalty": self.velocity_missing_score_penalty,
            "missing_zscore_inflation": self.missing_zscore_inflation,
            "velocity_missing_never_first": self.velocity_missing_never_first,
        }

    def field_counts_against(self, field_name: str) -> bool:
        """Return True if a missing key field should be penalized/inflated (not legacy)."""
        if field_name == "drop_m_per_km":
            return self.drop_missing_mode != "score_as_is"
        if field_name == "flow_velocity_mps":
            return self.velocity_missing_mode != "score_as_is"
        return False

    def penalty_for(self, field_name: str) -> float:
        """Score penalty applied when the given key field is unmeasured."""
        if not self.field_counts_against(field_name):
            return 0.0
        if field_name == "drop_m_per_km":
            return self.drop_missing_score_penalty
        if field_name == "flow_velocity_mps":
            return self.velocity_missing_score_penalty
        return 0.0


@dataclass(frozen=True)
class PolicyRankWeights:
    """Ranking weights and OOD thresholds bound to a policy config_hash."""

    config_hash: str
    cache_epoch: int
    temperature: float = 1.25
    ood_energy_threshold: float = -1.45
    max_zscore_norm: float = 6.5
    hydrology_fit: float = 1.4
    skill_alignment: float = 1.8
    line_clarity: float = 0.9
    rescue_access: float = 0.7
    hazard_penalty: float = 1.6
    missing_rules: MissingDataRules = field(default_factory=MissingDataRules)

    @classmethod
    def from_policy_payload(
        cls,
        payload: dict[str, Any],
        config_hash: str,
        cache_epoch: int,
    ) -> "PolicyRankWeights":
        lw = payload.get("logit_weights") or {}
        return cls(
            config_hash=config_hash,
            cache_epoch=int(cache_epoch),
            temperature=max(0.05, float(payload.get("temperature", 1.25))),
            ood_energy_threshold=float(payload.get("ood_energy_threshold", -1.45)),
            max_zscore_norm=float(payload.get("max_zscore_norm", 6.5)),
            hydrology_fit=float(lw.get("hydrology_fit", 1.4)),
            skill_alignment=float(lw.get("skill_alignment", 1.8)),
            line_clarity=float(lw.get("line_clarity", 0.9)),
            rescue_access=float(lw.get("rescue_access", 0.7)),
            hazard_penalty=float(lw.get("hazard_penalty", 1.6)),
            missing_rules=MissingDataRules.from_policy_payload(payload),
        )


@dataclass(frozen=True)
class BatchRankRequestItem:
    """Single slot in a masked scoring batch (valid_mask=False denotes padding)."""

    reach: Any
    normalized: Any
    paddler_skill_level: int
    preferred_discharge_cms: float
    valid_mask: bool = True


@dataclass(frozen=True)
class FlowSafetyScore:
    """Calibrated per-reach safety ranking score and Helmholtz OOD assessment."""

    reach_id: str
    canonical_grade: str
    raw_logits: tuple[float, ...]
    calibrated_probs: tuple[float, ...]
    safety_score: float
    free_energy: float
    is_ood: bool
    ood_reason: str
    valid_mask: bool
    policy_hash: str
    cache_epoch: int
    cache_hit: bool = False
    missing_fields: tuple[str, ...] = ()
    missing_penalty: float = 0.0
    zscore_inflation: float = 0.0
    effective_l2_z: float = 0.0


@dataclass(frozen=True)
class RankBatchOutcome:
    """Batch scoring output separating safe ranked candidates from OOD rejections."""

    policy_hash: str
    cache_epoch: int
    scores: tuple[FlowSafetyScore, ...]
    safe_scores: tuple[FlowSafetyScore, ...]
    ood_rejected_ids: tuple[str, ...]
    masked_padding_count: int


@dataclass(frozen=True)
class RankCacheState:
    """Observable cache diagnostics for policy invalidation verification."""

    active_policy_hash: str
    active_cache_epoch: int
    entry_count: int
    hits: int
    misses: int
    invalidations: int
    history: tuple[str, ...] = field(default_factory=tuple)
