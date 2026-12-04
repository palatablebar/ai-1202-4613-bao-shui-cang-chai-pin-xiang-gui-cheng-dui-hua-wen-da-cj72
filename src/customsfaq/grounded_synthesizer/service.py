import json
import sqlite3
from typing import Any, Dict, Optional, Sequence

from customsfaq.clause_corpus.contracts import BondedClauseCatalogItem
from customsfaq.passage_retriever.contracts import BondedClauseRecallResult
from customsfaq.doc_freshness.contracts import BondedClauseSignalBundle
from customsfaq.doc_freshness.revision_feed import cst_evaluate_trust_circuit
from customsfaq.grounded_synthesizer.contracts import BondedClauseRankingPlan
from customsfaq.grounded_synthesizer.citation_builder import (
    cst_assign_experiment_arm,
    cst_build_ranked_plan,
)


class BondedClauseRankerService:
    def __init__(self, cst_conn: Optional[sqlite3.Connection] = None) -> None:
        self._cst_conn = cst_conn

    def read_cst_breaker_state(self) -> Dict[str, Any]:
        """读取持久化熔断开关及其原因（无记录时为闭合）。"""
        if self._cst_conn is None:
            return {"tripped": False, "reason": ""}
        cst_row = self._cst_conn.execute(
            "SELECT cst_state_json FROM cst_runtime_state WHERE cst_state_key = ?",
            ("cst_experiment_breaker",),
        ).fetchone()
        if cst_row is None:
            return {"tripped": False, "reason": ""}
        try:
            cst_doc = json.loads(cst_row[0])
        except (TypeError, ValueError):
            return {"tripped": False, "reason": ""}
        return {"tripped": bool(cst_doc.get("tripped", False)), "reason": str(cst_doc.get("reason", ""))}

    def is_cst_breaker_tripped(self) -> bool:
        return bool(self.read_cst_breaker_state()["tripped"])

    def trip_cst_breaker(self, cst_rsn: str, cst_at: str) -> Dict[str, Any]:
        if self._cst_conn is None:
            return {"tripped": True, "reason": cst_rsn}
        cst_doc = json.dumps({"tripped": True, "reason": cst_rsn}, ensure_ascii=False)
        with self._cst_conn:
            self._cst_conn.execute(
                "INSERT INTO cst_runtime_state (cst_state_key, cst_state_json, cst_updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(cst_state_key) DO UPDATE SET cst_state_json=excluded.cst_state_json, cst_updated_at=excluded.cst_updated_at",
                ("cst_experiment_breaker", cst_doc, cst_at),
            )
            self._cst_conn.execute(
                "UPDATE cst_edition_ledger SET cst_generation = cst_generation + 1, cst_updated_at = ? WHERE cst_domain_slot = ?",
                (cst_at, "restriction"),
            )
        return {"tripped": True, "reason": cst_rsn}

    def reset_cst_breaker(self, cst_at: str) -> Dict[str, Any]:
        if self._cst_conn is None:
            return {"tripped": False}
        cst_doc = json.dumps({"tripped": False, "reason": ""}, ensure_ascii=False)
        with self._cst_conn:
            self._cst_conn.execute(
                "INSERT INTO cst_runtime_state (cst_state_key, cst_state_json, cst_updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(cst_state_key) DO UPDATE SET cst_state_json=excluded.cst_state_json, cst_updated_at=excluded.cst_updated_at",
                ("cst_experiment_breaker", cst_doc, cst_at),
            )
        return {"tripped": False}

    def rank_cst_candidates(
        self,
        cst_rec: BondedClauseRecallResult,
        clause_docs: Sequence[BondedClauseCatalogItem],
        cst_bundle: BondedClauseSignalBundle,
        cst_limit: int = 5,
        cst_subj: str = "",
        cst_layer: str = "",
        cst_at: str = "2026-12-02T10:00:00Z",
        cst_zone: str = "",
        cst_visible_ids: Optional[Sequence[str]] = None,
        cst_query_seed: str = "",
    ) -> BondedClauseRankingPlan:
        if not cst_rec.cst_hits:
            cst_ref = "CST_REFUSED_NO_AUTHORIZED_EVIDENCE" if "dialog_rag" == "dialog_rag" else ""
            return BondedClauseRankingPlan(cst_outcome_code=cst_rec.cst_status, cst_entries=(), cst_answer=cst_ref)
        cst_imap = {it.clause_id: it for it in clause_docs}

        # 熔断判定：持久化人工开关 + SRM 护栏 + 候选首选条文信任骤降
        cst_switch = self.read_cst_breaker_state()
        cst_circuit = cst_evaluate_trust_circuit(
            [h.clause_id for h in cst_rec.cst_hits],
            cst_bundle.cst_signals,
            cst_guardrail=cst_bundle.cst_guardrail,
            cst_persisted_tripped=bool(cst_switch["tripped"]),
            cst_persisted_reason=str(cst_switch["reason"]),
        )
        cst_arm = cst_assign_experiment_arm(
            cst_subj, cst_layer, cst_query_seed, cst_breaker_active=cst_circuit.cst_tripped
        )

        (
            cst_ents,
            cst_ans,
            cst_pending,
            cst_outcome_override,
            cst_policy,
        ) = cst_build_ranked_plan(
            cst_rec.cst_hits,
            cst_imap,
            cst_bundle.cst_signals,
            cst_limit=cst_limit,
            cst_at=cst_at,
            cst_zone=cst_zone,
            cst_visible_ids=cst_visible_ids,
            cst_circuit=cst_circuit,
            cst_exp_arm=cst_arm,
        )
        cst_outcome = cst_outcome_override or cst_rec.cst_status
        return BondedClauseRankingPlan(
            cst_outcome_code=cst_outcome,
            cst_entries=tuple(cst_ents),
            cst_exp_arm=cst_arm,
            cst_tripped=cst_circuit.cst_tripped,
            cst_trip_msg=cst_circuit.cst_reason,
            cst_answer=cst_ans,
            cst_pending=tuple(cst_pending),
            cst_circuit_trigger=cst_circuit.cst_trigger,
            cst_circuit_collapsed=cst_circuit.cst_collapsed,
            cst_answer_policy=cst_policy,
        )
