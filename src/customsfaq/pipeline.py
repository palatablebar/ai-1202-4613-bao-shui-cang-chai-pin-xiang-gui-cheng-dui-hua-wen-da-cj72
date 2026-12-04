"""保税仓拆拼箱规程对话问答主业务编排管道：串联 7 个独立子包并维护四维版本同步。"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from customsfaq.db_store import CustomsRagLedger
from customsfaq.dialog_rewriter.service import BondedClauseLexiconService
from customsfaq.clause_corpus.service import BondedClauseCatalogConflictError, BondedClauseCatalogService
from customsfaq.clearance_acl.service import BondedClauseRestrictionService
from customsfaq.passage_retriever.service import BondedClauseRecallService
from customsfaq.doc_freshness.service import BondedClauseTelemetryService
from customsfaq.grounded_synthesizer.service import BondedClauseRankerService
from customsfaq.session_ledger.service import BondedClauseAuditService, BondedClauseStaleReceiptError


class CustomsQaPipeline:
    """负责保税仓拆拼箱规程对话问答的在线检索、暂存发布、回滚、禁售更新与回执核验。"""

    def __init__(self, store: CustomsRagLedger) -> None:
        self.cst_store = store
        self.cst_lock = threading.RLock()
        conn = store.connection
        self.cst_lexicon = BondedClauseLexiconService(conn)
        self.cst_catalog = BondedClauseCatalogService(conn)
        self.cst_restriction = BondedClauseRestrictionService(conn)
        self.cst_recall = BondedClauseRecallService()
        self.cst_telemetry = BondedClauseTelemetryService(conn)
        self.cst_ranker = BondedClauseRankerService(conn)
        self.cst_audit = BondedClauseAuditService(conn)

    def read_cst_status(self) -> Dict[str, Any]:
        """汇总数据库模式、表记录数、四维世代与熔断状态。"""
        with self.cst_lock:
            editions = self.cst_audit.read_cst_editions()
            return {
                "service": "customsfaq",
                "title": "保税仓拆拼箱规程对话问答",
                "mode": "dialog_rag",
                "db_path": str(self.cst_store.cst_db_path),
                "journal_mode": self.cst_store.read_cst_journal_mode(),
                "editions": editions.serialize_cst_editions(),
                "active_schema": self.cst_telemetry.active_cst_schema(),
                "breaker_tripped": self.cst_ranker.is_cst_breaker_tripped(),
                "counts": self.cst_store.fetch_cst_counts(),
            }

    def execute_cst_query(
        self,
        query_text: str,
        at: str = "2026-12-02T10:00:00Z",
        zone: str = "",
        limit: int = 5,
        user_id: Optional[str] = None,
        subject_id: str = "",
        layer: str = "",
        history: Optional[Sequence[str]] = None,
        export_receipt_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """执行从词典解析、禁售过滤、双路召回、双时点遥测到重排与回执签发的完整链路。"""
        with self.cst_lock:
            parsed = self.cst_lexicon.parse_cst_request(
                query_text,
                at,
                history,
            )
            items = self.cst_catalog.list_cst_items()
            cat_gen = self.cst_catalog.current_cst_cat_gen()
            visibility = self.cst_restriction.evaluate_cst_items(
                items,
                at,
                user_id,
            )
            recall_res = self.cst_recall.retrieve_cst_candidates(
                parsed,
                items,
                visibility,
                zone,
            )
            bundle = self.cst_telemetry.resolve_cst_bundle(items, at)
            plan = self.cst_ranker.rank_cst_candidates(
                recall_res,
                items,
                bundle,
                limit,
                subject_id,
                layer,
                at,
                cst_zone=zone,
                cst_visible_ids=visibility.cst_visible_ids,
                cst_query_seed=query_text,
            )
            slip = self.cst_audit.issue_cst_receipt(
                parsed,
                visibility,
                plan,
                cat_gen,
                bundle.cst_tel_gen,
                at,
                export_receipt_path,
            )
            plan_data = plan.serialize_cst_plan()
            return {
                "service": "customsfaq",
                "evaluated_at": at,
                "outcome_code": plan_data["outcome_code"],
                "cited_passages": plan_data["cited_passages"],
                "quota_allocation": plan_data["quota_allocation"],
                "experiment_arm": plan_data["experiment_arm"],
                "breaker_tripped": plan_data["breaker_tripped"],
                "breaker_reason": plan_data["breaker_reason"],
                "breaker_trigger": plan_data["breaker_trigger"],
                "circuit_collapsed_clauses": plan_data["circuit_collapsed_clauses"],
                "answer_policy": plan_data["answer_policy"],
                "pending_verification": plan_data["pending_verification"],
                "grounded_answer": plan_data["grounded_answer"],
                "query_analysis": parsed.serialize_cst_query(),
                "visibility": visibility.serialize_cst_visibility(),
                "recall": recall_res.serialize_cst_recall(),
                "telemetry": bundle.serialize_cst_bundle(),
                "receipt": slip.serialize_cst_receipt(),
            }

    def upsert_cst_lexicon_rule(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.cst_lock:
            return self.cst_lexicon.upsert_cst_rule(payload, at)

    def list_cst_lexicon_rules(self) -> List[Dict[str, Any]]:
        with self.cst_lock:
            return [r.serialize_cst_rule() for r in self.cst_lexicon.list_cst_rules()]

    def stage_cst_catalog_batch(
        self,
        batch_id: str,
        rows: Sequence[Dict[str, Any]],
        at: str,
    ) -> Dict[str, Any]:
        with self.cst_lock:
            summary = self.cst_catalog.stage_cst_batch(batch_id, rows, at)
            return summary.serialize_cst_stage()

    def publish_cst_catalog_batch(
        self,
        batch_id: str,
        expected_generation: int,
        at: str,
    ) -> Dict[str, Any]:
        with self.cst_lock:
            edition = self.cst_catalog.publish_cst_batch(batch_id, expected_generation, at)
            return edition.serialize_cst_edition()

    def restore_cst_catalog_generation(
        self,
        target_generation: int,
        expected_generation: int,
        at: str,
    ) -> Dict[str, Any]:
        with self.cst_lock:
            edition = self.cst_catalog.restore_cst_generation(target_generation, expected_generation, at)
            return edition.serialize_cst_edition()

    def list_cst_catalog_items(self) -> List[Dict[str, Any]]:
        with self.cst_lock:
            return [it.serialize_cst_item() for it in self.cst_catalog.list_cst_items()]

    def set_cst_restriction(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.cst_lock:
            return self.cst_restriction.set_cst_restriction(payload, at)

    def upsert_cst_grant(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.cst_lock:
            return self.cst_restriction.upsert_cst_grant(payload, at)

    def ingest_cst_telemetry(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.cst_lock:
            return self.cst_telemetry.ingest_cst_point(payload, at)

    def trip_cst_breaker(self, reason: str, at: str) -> Dict[str, Any]:
        with self.cst_lock:
            return self.cst_ranker.trip_cst_breaker(reason, at)

    def reset_cst_breaker(self, at: str) -> Dict[str, Any]:
        with self.cst_lock:
            return self.cst_ranker.reset_cst_breaker(at)

    def verify_cst_receipt(self, receipt_id: str) -> Dict[str, Any]:
        with self.cst_lock:
            chk = self.cst_audit.verify_cst_receipt(receipt_id)
            return chk.serialize_cst_check()

    def submit_cst_feedback(self, receipt_id: str, note: str, at: str) -> Dict[str, Any]:
        with self.cst_lock:
            return self.cst_audit.submit_cst_feedback(receipt_id, note, at)

    def run_cst_revision_demo(self) -> Dict[str, Any]:
        """一键演练公告修订期完整叙事：基线答复 → 信任骤降熔断 → 备选适用条件 → 条款级回执失效。"""
        with self.cst_lock:
            base = self.execute_cst_query(
                query_text="拼箱掏箱单 拆箱申报时限",
                at="2026-12-02T10:00:00Z",
                zone="洋山保税区",
                user_id="broker-01",
                history=["保税仓拼箱分拨核注清单怎么报"],
            )
            late = self.execute_cst_query(
                query_text="拼箱掏箱单 拆箱申报时限",
                at="2026-12-02T20:05:00Z",
                zone="洋山保税区",
                user_id="broker-01",
                history=["保税仓拼箱分拨核注清单怎么报"],
            )
            alt_wrong_zone = self.execute_cst_query(
                query_text="跨区转关 铅封核验",
                at="2026-12-02T10:00:00Z",
                zone="洋山保税区",
                user_id="broker-01",
            )
            alt_matched_zone = self.execute_cst_query(
                query_text="跨区转关 铅封核验",
                at="2026-12-02T10:00:00Z",
                zone="前海保税区",
                user_id="broker-01",
            )
            rid_preferred = base["receipt"]["receipt_id"]
            rid_alternative = alt_matched_zone["receipt"]["receipt_id"]
            backfill = self.ingest_cst_telemetry(
                {
                    "item_id": "CST-1301",
                    "value": 0.12,
                    "unit": "score",
                    "schema_ver": "v2",
                    "sampled_at": "2026-12-02T19:50:00Z",
                    "ingested_at": "2026-12-02T20:10:00Z",
                },
                "2026-12-02T20:10:00Z",
            )
            chk_preferred = self.verify_cst_receipt(rid_preferred)
            chk_alternative = self.verify_cst_receipt(rid_alternative)

            def _brief_answer(res: Dict[str, Any]) -> Dict[str, Any]:
                return {
                    "at": res["evaluated_at"],
                    "outcome_code": res["outcome_code"],
                    "breaker_tripped": res["breaker_tripped"],
                    "breaker_trigger": res.get("breaker_trigger", ""),
                    "breaker_reason": res["breaker_reason"],
                    "experiment_arm": res["experiment_arm"],
                    "answer_policy": res.get("answer_policy", ""),
                    "cited_ids": [e["clause_id"] for e in res["cited_passages"]],
                    "disposition_classes": {
                        e["clause_id"]: e["disposition_class"] for e in res["cited_passages"]
                    },
                    "condition_gaps": {
                        e["clause_id"]: e["applicability"]["condition_gaps"] for e in res["cited_passages"]
                    },
                    "pending": [
                        {"clause_id": p["clause_id"], "reason_code": p["reason_code"]}
                        for p in res["pending_verification"]
                    ],
                    "grounded_answer_excerpt": res["grounded_answer"][:220],
                }

            return {
                "scenario": "customs_announcement_revision_trust_circuit",
                "narrative": "首选条文信任骤降→衰减排序→双时点截断→熔断引文-only→低信任补录条款级回执失效",
                "baseline_10h": _brief_answer(base),
                "revision_late_20h05": _brief_answer(late),
                "alternative_wrong_zone": _brief_answer(alt_wrong_zone),
                "alternative_matched_zone": _brief_answer(alt_matched_zone),
                "backfill_low_trust": backfill,
                "receipt_invalidation": {
                    "preferred_receipt_id": rid_preferred,
                    "preferred_receipt_item_ids": base["receipt"]["item_ids"],
                    "preferred_check": chk_preferred,
                    "alternative_receipt_id": rid_alternative,
                    "alternative_receipt_item_ids": alt_matched_zone["receipt"]["item_ids"],
                    "alternative_check": chk_alternative,
                },
            }


BondedClausePipelineConflictError = BondedClauseCatalogConflictError
BondedClausePipelineStaleReceiptError = BondedClauseStaleReceiptError
