from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


@dataclass(frozen=True)
class BondedClauseRankedEntry:
    clause_id: str
    clause_title: str
    bonded_zone: str
    cst_score: float
    cst_prob: float
    cst_sig_val: float
    cst_sig_src: str
    cst_fb_reason: str
    cst_dec_reason: str
    cst_ood: bool = False
    cst_exp_arm: str = ""
    cst_quote: str = ""
    cst_qstart: int = -1
    cst_qend: int = -1
    cst_members: Tuple[str, ...] = field(default_factory=tuple)
    # 信任度随时间衰减后的排序分量
    cst_trust_value: float = 0.0
    cst_decay_factor: float = 1.0
    cst_effective_trust: float = 0.0
    cst_relevance_score: float = 0.0
    # 适用条件核对结果
    cst_applicable: bool = True
    cst_condition_gaps: Tuple[str, ...] = field(default_factory=tuple)
    cst_zone_match: bool = True
    cst_window_valid: bool = True
    cst_citation_verified: bool = False
    # direct=可直接采用的处置依据；conditional_supplement=可补足但条件待接；
    # held_pending=信任骤降/熔断隔离，留待核实
    cst_disposition_class: str = "direct"

    def serialize_cst_entry(self) -> Dict[str, Any]:
        cst_out: Dict[str, Any] = {
            "clause_id": self.clause_id,
            "title": self.clause_title,
            "bonded_zone": self.bonded_zone,
            "final_score": round(self.cst_score, 6),
            "calibrated_prob": round(self.cst_prob, 6),
            "relevance_score": round(self.cst_relevance_score, 6),
            "signal": {
                "value": round(self.cst_sig_val, 6),
                "unit": "score",
                "source": self.cst_sig_src,
                "fallback_reason": self.cst_fb_reason,
                "decay_factor": round(self.cst_decay_factor, 6),
                "effective_trust": round(self.cst_effective_trust, 6),
            },
            "trust": {
                "canonical_value": round(self.cst_trust_value, 6),
                "decay_factor": round(self.cst_decay_factor, 6),
                "effective_trust": round(self.cst_effective_trust, 6),
                "source": self.cst_sig_src,
            },
            "decision_reason": self.cst_dec_reason,
            "ood_rejected": self.cst_ood,
            "disposition_class": self.cst_disposition_class,
            "citation_verified": self.cst_citation_verified,
            "applicability": {
                "applicable": self.cst_applicable,
                "zone_match": self.cst_zone_match,
                "window_valid": self.cst_window_valid,
                "condition_gaps": list(self.cst_condition_gaps),
            },
        }
        if self.cst_exp_arm:
            cst_out["assigned_arm"] = self.cst_exp_arm
        if self.cst_quote:
            cst_out["citation"] = {
                "quote": self.cst_quote,
                "start": self.cst_qstart,
                "end": self.cst_qend,
                "verifiable": self.cst_citation_verified,
            }
        if self.cst_members:
            cst_out["cluster_members"] = list(self.cst_members)
        return cst_out


@dataclass(frozen=True)
class BondedClausePendingItem:
    """熔断或适用条件存疑时，不进入可执行答复、转人工核实的条文事项。"""

    clause_id: str
    clause_title: str
    cst_reason_code: str
    cst_detail: str
    cst_disposition_class: str = "held_pending"
    cst_quote: str = ""
    cst_qstart: int = -1
    cst_qend: int = -1
    cst_condition_gaps: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_cst_pending(self) -> Dict[str, Any]:
        cst_out: Dict[str, Any] = {
            "clause_id": self.clause_id,
            "title": self.clause_title,
            "reason_code": self.cst_reason_code,
            "detail": self.cst_detail,
            "disposition_class": self.cst_disposition_class,
            "condition_gaps": list(self.cst_condition_gaps),
        }
        if self.cst_quote:
            cst_out["citation"] = {
                "quote": self.cst_quote,
                "start": self.cst_qstart,
                "end": self.cst_qend,
            }
        return cst_out


@dataclass(frozen=True)
class BondedClauseRankingPlan:
    cst_outcome_code: str
    cst_entries: Tuple[BondedClauseRankedEntry, ...] = field(default_factory=tuple)
    cst_quotas: Dict[str, int] = field(default_factory=dict)
    cst_exp_arm: str = ""
    cst_tripped: bool = False
    cst_trip_msg: str = ""
    cst_answer: str = ""
    cst_pending: Tuple[BondedClausePendingItem, ...] = field(default_factory=tuple)
    cst_circuit_trigger: str = ""
    cst_circuit_collapsed: Tuple[str, ...] = field(default_factory=tuple)
    cst_answer_policy: str = "FULL_GROUNDED"

    def serialize_cst_plan(self) -> Dict[str, Any]:
        return {
            "outcome_code": self.cst_outcome_code,
            "cited_passages": [e.serialize_cst_entry() for e in self.cst_entries],
            "quota_allocation": dict(self.cst_quotas),
            "experiment_arm": self.cst_exp_arm,
            "breaker_tripped": self.cst_tripped,
            "breaker_reason": self.cst_trip_msg,
            "breaker_trigger": self.cst_circuit_trigger,
            "circuit_collapsed_clauses": list(self.cst_circuit_collapsed),
            "answer_policy": self.cst_answer_policy,
            "pending_verification": [p.serialize_cst_pending() for p in self.cst_pending],
            "grounded_answer": self.cst_answer,
        }
