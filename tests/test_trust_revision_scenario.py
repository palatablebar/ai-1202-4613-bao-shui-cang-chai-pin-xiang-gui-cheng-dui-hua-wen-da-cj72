"""海关公告修订期信任衰减 / 熔断引文-only / 条款级回执失效场景验收。

对应任务陈述：
- 答复必须附可核验逐字引文（字符偏移可回溯到条文正文）；
- 排序反映信任度随采样时间衰减，晚于查询时刻采样或入库的读数不参与；
- 首选条文信任骤降触发熔断，熔断时只给引文能证实的处置，存疑事项留待核实；
- 低信任读数补录生效后，引用该条文的旧回执失效，引用其他条文的回执照常核验。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

from customsfaq.db_store import CustomsRagLedger
from customsfaq.seed_loader import load_cst_baseline_seed
from customsfaq.pipeline import CustomsQaPipeline
from customsfaq.http_app import create_cst_http_server
from customsfaq.clause_corpus.service import BondedClauseCatalogService
from customsfaq.clearance_acl.service import BondedClauseRestrictionService
from customsfaq.passage_retriever.contracts import BondedClauseRecallHit
from customsfaq.doc_freshness.contracts import BondedClauseResolvedSignal, BondedClauseTelemetryPoint
from customsfaq.doc_freshness.revision_feed import (
    cst_compute_srm_guardrail,
    cst_time_decay,
)
from customsfaq.grounded_synthesizer.citation_builder import cst_build_ranked_plan

NORMAL_Q: Dict[str, Any] = {
    "query_text": "拼箱掏箱单 拆箱申报时限",
    "at": "2026-12-02T10:00:00Z",
    "zone": "洋山保税区",
    "user_id": "broker-01",
    "history": ["保税仓拼箱分拨核注清单怎么报"],
}
TRANSIT_Q = {
    "query_text": "跨区转关 铅封核验",
    "at": "2026-12-02T10:00:00Z",
    "zone": "前海保税区",
    "user_id": "broker-01",
}


class TestTrustRevisionScenario(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "customsfaq_trust.sqlite3"
        self.store = CustomsRagLedger(self.db_path)
        load_cst_baseline_seed(self.store.connection)
        self.pipe = CustomsQaPipeline(self.store)
        self.cat = BondedClauseCatalogService(self.store.connection)
        self.rest = BondedClauseRestrictionService(self.store.connection)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _quote_verified(self, entry: Dict[str, Any], items_by_id: Dict[str, Any]) -> bool:
        c = entry.get("citation")
        if not c:
            return False
        passage = str(items_by_id[entry["clause_id"]].cst_meta.get("passage", ""))
        return bool(passage) and passage[c["start"]:c["end"]] == c["quote"]

    def test_seed_persists_passage_tenant_roles(self) -> None:
        """种子正文与租户/角色必须落入条文元数据，引文才能逐字核验、密级才能生效。"""
        items = {it.clause_id: it for it in self.cat.list_cst_items()}
        self.assertIn("二十四小时", items["CST-1301"].cst_meta["passage"])
        self.assertEqual(items["CST-1303"].cst_meta["tenant"], "customs_internal")
        self.assertIn("supervisor", items["CST-1303"].cst_meta["roles"])
        vis = self.rest.evaluate_cst_items(list(items.values()), "2026-12-02T10:00:00Z", "broker-01")
        self.assertIn("CST-1301", vis.cst_visible_ids)
        self.assertNotIn("CST-1303", vis.cst_visible_ids)
        blocked = {b.clause_id: b.cst_block_reason for b in vis.cst_blocked}
        self.assertEqual(blocked["CST-1303"], "CST_TENANT_FORBIDDEN")

    def test_baseline_answer_has_verifiable_quote_and_preferred_clause_first(self) -> None:
        res = self.pipe.execute_cst_query(**NORMAL_Q)
        items = {it.clause_id: it for it in self.cat.list_cst_items()}
        ids = [e["clause_id"] for e in res["cited_passages"]]
        self.assertEqual(ids[0], "CST-1301")
        top = res["cited_passages"][0]
        self.assertEqual(top["clause_id"], "CST-1301")
        self.assertTrue(self._quote_verified(top, items))
        self.assertIn("二十四小时", top["citation"]["quote"])
        self.assertTrue(all(self._quote_verified(e, items) for e in res["cited_passages"]))
        self.assertIn("二十四小时", res["grounded_answer"])
        self.assertFalse(res["breaker_tripped"])

    def test_decay_factor_decreases_with_age(self) -> None:
        fresh = cst_time_decay("2026-12-02T20:00:00Z", "2026-12-02T20:00:00Z")
        one_half_life = cst_time_decay("2026-12-01T20:00:00Z", "2026-12-02T20:00:00Z", cst_hl_h=24.0)
        old = cst_time_decay("2026-12-01T06:00:00Z", "2026-12-02T21:00:00Z")
        self.assertAlmostEqual(fresh, 1.0, places=6)
        self.assertAlmostEqual(one_half_life, 0.5, places=6)
        self.assertLess(old, 0.5)

    def test_point_in_time_cutoff_keeps_future_low_reading_out(self) -> None:
        items = self.cat.list_cst_items()
        early = self.pipe.cst_telemetry.resolve_cst_bundle(items, "2026-12-02T10:00:00Z")
        late = self.pipe.cst_telemetry.resolve_cst_bundle(items, "2026-12-02T21:00:00Z")
        self.assertAlmostEqual(early.cst_signals["CST-1301"].cst_canon_val, 0.97, places=6)
        self.assertAlmostEqual(late.cst_signals["CST-1301"].cst_canon_val, 0.15, places=6)
        # 恰在入库时刻之前：20:00 查询时 20:02 入库的低读数仍被双时点截断
        boundary = self.pipe.cst_telemetry.resolve_cst_bundle(items, "2026-12-02T20:00:00Z")
        self.assertAlmostEqual(boundary.cst_signals["CST-1301"].cst_canon_val, 0.97, places=6)

    def test_ranking_reflects_decayed_trust_when_relevance_tied(self) -> None:
        """相关性完全相同时，更新且高信任的条文排在衰减严重的旧读数之前。"""
        doc_a = self.cat.list_cst_items()[0]
        doc_b = self.cat.list_cst_items()[1]
        h_old = BondedClauseRecallHit(
            clause_id=doc_a.clause_id, cst_bm25=1.0, cst_sec_raw=1.0, cst_rrf=0.02,
            cst_ips=1.0, cst_matched=("拆箱",), cst_ch_note="t",
        )
        h_new = BondedClauseRecallHit(
            clause_id=doc_b.clause_id, cst_bm25=1.0, cst_sec_raw=1.0, cst_rrf=0.02,
            cst_ips=1.0, cst_matched=("拆箱",), cst_ch_note="t",
        )
        sig_old = BondedClauseResolvedSignal(
            clause_id=doc_a.clause_id, cst_canon_val=0.95, cst_obs_unit="score",
            cst_zscore=0.0, cst_src_kind="telemetry_live", cst_schema_ver="v2", cst_decay=0.2)
        sig_new = BondedClauseResolvedSignal(
            clause_id=doc_b.clause_id, cst_canon_val=0.95, cst_obs_unit="score",
            cst_zscore=0.0, cst_src_kind="telemetry_live", cst_schema_ver="v2", cst_decay=0.95)
        entries, _ans, pending, outcome, policy = cst_build_ranked_plan(
            [h_old, h_new],
            {doc_a.clause_id: doc_a, doc_b.clause_id: doc_b},
            {doc_a.clause_id: sig_old, doc_b.clause_id: sig_new},
            5, "2026-12-02T21:00:00Z",
        )
        self.assertEqual([e.clause_id for e in entries][0], doc_b.clause_id)
        self.assertEqual(pending, [])
        self.assertEqual(outcome, "")
        self.assertEqual(policy, "FULL_GROUNDED")

    def test_late_trust_collapse_breaker_gives_citation_only_and_pending(self) -> None:
        res = self.pipe.execute_cst_query(**{**NORMAL_Q, "at": "2026-12-02T21:00:00Z"})
        self.assertEqual(res["outcome_code"], "CST_BREAKER_CITATION_ONLY")
        self.assertTrue(res["breaker_tripped"])
        self.assertEqual(res["breaker_trigger"], "clause_trust_collapse")
        self.assertIn("CST-1301", res["circuit_collapsed_clauses"])
        self.assertEqual(res["experiment_arm"], "control")
        # 熔断时可执行答复只保留引文可证实且条件接得上的 CST-1302
        self.assertEqual([e["clause_id"] for e in res["cited_passages"]], ["CST-1302"])
        safe = res["cited_passages"][0]
        self.assertEqual(safe["disposition_class"], "direct")
        items = {it.clause_id: it for it in self.cat.list_cst_items()}
        self.assertTrue(self._quote_verified(safe, items))
        self.assertIn("两小时", safe["citation"]["quote"])
        # 首选条文的骤降处置不进入答复正文，转入待核实且仍附可核验引文
        self.assertNotIn("二十四小时", res["grounded_answer"])
        pend = {p["clause_id"]: p for p in res["pending_verification"]}
        self.assertIn("CST-1301", pend)
        self.assertEqual(pend["CST-1301"]["reason_code"], "CST_CLAUSE_TRUST_COLLAPSED")
        pc = pend["CST-1301"]["citation"]
        passage_1301 = items["CST-1301"].cst_meta["passage"]
        self.assertEqual(passage_1301[pc["start"]:pc["end"]], pc["quote"])
        self.assertIn("二十四小时", pc["quote"])
        # 回执只绑定熔断后实际采纳的条文
        self.assertEqual(res["receipt"]["item_ids"], ["CST-1302"])

    def test_zone_mismatch_alternative_is_flagged_but_supplementable(self) -> None:
        wrong_zone = self.pipe.execute_cst_query(**{**TRANSIT_Q, "zone": "洋山保税区"})
        self.assertEqual(wrong_zone["outcome_code"], "CST_OK")
        entry = wrong_zone["cited_passages"][0]
        self.assertEqual(entry["clause_id"], "CST-1305")
        self.assertEqual(entry["disposition_class"], "conditional_supplement")
        self.assertIn("CST_COND_ZONE_MISMATCH", entry["applicability"]["condition_gaps"])
        pend = {p["clause_id"]: p for p in wrong_zone["pending_verification"]}
        self.assertEqual(pend["CST-1305"]["reason_code"], "CST_APPLICABILITY_CONDITION_MISMATCH")
        self.assertTrue(entry["citation"]["verifiable"])

        right_zone = self.pipe.execute_cst_query(**TRANSIT_Q)
        direct = right_zone["cited_passages"][0]
        self.assertEqual(direct["clause_id"], "CST-1305")
        self.assertEqual(direct["disposition_class"], "direct")
        self.assertEqual(direct["applicability"]["condition_gaps"], [])
        self.assertEqual(right_zone["pending_verification"], [])

    def test_manual_breaker_switch_enforces_citation_only_and_reset_restores(self) -> None:
        self.pipe.trip_cst_breaker("CST_MANUAL_REVISION_HOLD", "2026-12-02T12:00:00Z")
        res = self.pipe.execute_cst_query(**NORMAL_Q)
        self.assertTrue(res["breaker_tripped"])
        self.assertEqual(res["breaker_trigger"], "persisted_breaker_switch")
        self.assertEqual(res["experiment_arm"], "control")
        self.assertEqual(
            sorted(e["clause_id"] for e in res["cited_passages"]), ["CST-1301", "CST-1302"]
        )
        self.assertEqual(res["pending_verification"], [])
        self.pipe.reset_cst_breaker("2026-12-02T12:05:00Z")
        again = self.pipe.execute_cst_query(**NORMAL_Q)
        self.assertFalse(again["breaker_tripped"])
        self.assertEqual(again["answer_policy"], "FULL_GROUNDED")
        self.assertEqual([e["clause_id"] for e in again["cited_passages"]][0], "CST-1301")

    def test_srm_guardrail_detects_skew_and_failure(self) -> None:
        at = "2026-12-02T21:00:00Z"
        points = [
            BondedClauseTelemetryPoint("CST-1301", 0.9, "score", "v2", at, at, "control", 900, 5),
            BondedClauseTelemetryPoint("CST-1301", 0.2, "score", "v2", at, at, "treatment", 100, 40),
        ]
        grd = cst_compute_srm_guardrail(points, at)
        self.assertTrue(grd.cst_breached)
        self.assertGreater(grd.cst_chi2, 3.84)
        self.assertGreaterEqual(grd.cst_fail_rate, 0.25)
        # 种子数据无实验臂计数时护栏不得误报
        bundle = self.pipe.cst_telemetry.resolve_cst_bundle(self.cat.list_cst_items(), at)
        self.assertFalse(bundle.cst_guardrail.cst_breached)


class TestReceiptClauseScopedInvalidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "customsfaq_receipt.sqlite3"
        self.store = CustomsRagLedger(self.db_path)
        load_cst_baseline_seed(self.store.connection)
        self.pipe = CustomsQaPipeline(self.store)
        self.server = create_cst_http_server("127.0.0.1", 0, self.pipe)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)
        self.store.close()
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return int(err.code), json.loads(err.read().decode("utf-8"))

    def test_low_trust_backfill_invalidates_only_citing_receipts(self) -> None:
        # 回执 R1 引用首选条文 CST-1301；回执 R2 只引用跨区备选 CST-1305
        st, q1 = self._http("POST", "/api/v1/answers", {
            "text": NORMAL_Q["query_text"], "at": NORMAL_Q["at"], "zone": NORMAL_Q["zone"],
            "user_id": "broker-01", "history": NORMAL_Q["history"],
        })
        self.assertEqual(st, 200)
        rid1 = q1["receipt"]["receipt_id"]
        self.assertIn("CST-1301", q1["receipt"]["item_ids"])

        st, q2 = self._http("POST", "/api/v1/answers", {
            "text": TRANSIT_Q["query_text"], "at": TRANSIT_Q["at"],
            "zone": TRANSIT_Q["zone"], "user_id": "broker-01",
        })
        self.assertEqual(st, 200)
        rid2 = q2["receipt"]["receipt_id"]
        self.assertEqual(q2["receipt"]["item_ids"], ["CST-1305"])

        st, v1 = self._http("GET", f"/api/v1/receipts/{rid1}")
        self.assertEqual(st, 200)
        self.assertTrue(v1["valid"])
        st, v2 = self._http("GET", f"/api/v1/receipts/{rid2}")
        self.assertEqual(st, 200)
        self.assertTrue(v2["valid"])

        # 低信任读数补录并入库（CST-1301），telemetry 世代推进
        st, ing = self._http("POST", "/api/v1/telemetry", {
            "item_id": "CST-1301", "value": 0.12, "unit": "score", "schema_ver": "v2",
            "sampled_at": "2026-12-02T19:50:00Z", "ingested_at": "2026-12-02T20:10:00Z",
            "at": "2026-12-02T20:10:00Z",
        })
        self.assertEqual(st, 200)
        self.assertEqual(ing["telemetry_generation"], 2)

        # 引用 CST-1301 的旧回执条款级失效（HTTP 409 + 明确原因与受影响条文）
        st, c1 = self._http("GET", f"/api/v1/receipts/{rid1}")
        self.assertEqual(st, 409)
        self.assertFalse(c1["valid"])
        self.assertEqual(c1["reason_code"], "CST_TELEMETRY_CLAUSE_REVISED")
        self.assertEqual(c1["mismatched_slots"], ["telemetry"])
        self.assertEqual(c1["stale_clauses"], ["CST-1301"])

        # 引用其他条文的回执照常核验
        st, c2 = self._http("GET", f"/api/v1/receipts/{rid2}")
        self.assertEqual(st, 200)
        self.assertTrue(c2["valid"])
        self.assertEqual(c2["reason_code"], "CST_RECEIPT_VALID")

        # 反馈闸门同样按条款级失效执行
        st_fb2, fb2 = self._http("POST", f"/api/v1/receipts/{rid2}/feedback",
                                 {"note": "other-clause-still-valid", "at": "2026-12-02T20:15:00Z"})
        self.assertEqual(st_fb2, 200)
        self.assertTrue(fb2["accepted"])
        st_fb1, fb1 = self._http("POST", f"/api/v1/receipts/{rid1}/feedback",
                                 {"note": "stale-cite", "at": "2026-12-02T20:16:00Z"})
        self.assertEqual(st_fb1, 409)
        self.assertEqual(fb1["check"]["reason_code"], "CST_TELEMETRY_CLAUSE_REVISED")
        self.assertEqual(fb1["check"]["stale_clauses"], ["CST-1301"])

        # 重启后水位与失效结论可完整回读（原连接保持打开，另开连接模拟重启）
        reopened = CustomsRagLedger(self.db_path)
        try:
            pipe2 = CustomsQaPipeline(reopened)
            chk1 = pipe2.verify_cst_receipt(rid1)
            chk2 = pipe2.verify_cst_receipt(rid2)
            self.assertFalse(chk1["valid"])
            self.assertEqual(chk1["reason_code"], "CST_TELEMETRY_CLAUSE_REVISED")
            self.assertEqual(chk1["stale_clauses"], ["CST-1301"])
            self.assertTrue(chk2["valid"])
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
