import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from customsfaq.session_ledger.contracts import BondedClauseEditionVector, BondedClauseReceiptCheck


def cst_compute_edition_digest(cst_editions: BondedClauseEditionVector, cst_iids: Sequence[str], cst_outc: str) -> str:
    cst_body = json.dumps(
        {"editions": cst_editions.serialize_cst_editions(), "items": list(cst_iids), "outcome": cst_outc, "pkg": "customsfaq"},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(cst_body.encode("utf-8")).hexdigest()[:24]


def cst_build_receipt_id(cst_at: str, clause_query: str, cst_dig: str) -> str:
    cst_seed = f"{cst_at}|{clause_query}|{cst_dig}|SES"
    return "SES-" + hashlib.sha256(cst_seed.encode("utf-8")).hexdigest()[:12].upper()


def cst_compare_editions(
    cst_receipt_id: str,
    cst_bound: BondedClauseEditionVector,
    cst_live: BondedClauseEditionVector,
) -> BondedClauseReceiptCheck:
    cst_bm = cst_bound.serialize_cst_editions()
    cst_lm = cst_live.serialize_cst_editions()
    cst_diffs: List[str] = [sl for sl in ("lexicon", "catalog", "restriction", "telemetry") if cst_bm[sl] != cst_lm[sl]]
    if cst_diffs:
        return BondedClauseReceiptCheck(
            cst_receipt_id=cst_receipt_id,
            cst_valid=False,
            cst_block_reason="CST_STALE_EDITION_MISMATCH",
            cst_mismatched=tuple(cst_diffs),
            cst_bound_ed=cst_bm,
            cst_live_ed=cst_lm,
        )
    return BondedClauseReceiptCheck(
        cst_receipt_id=cst_receipt_id,
        cst_valid=True,
        cst_block_reason="CST_RECEIPT_VALID",
        cst_mismatched=(),
        cst_bound_ed=cst_bm,
        cst_live_ed=cst_lm,
    )


CST_TELEMETRY_CLAUSE_REVISED = "CST_TELEMETRY_CLAUSE_REVISED"
CST_CLAUSE_TELEMETRY_WATERMARK_KEY = "cst_tel_clause_watermark"


def cst_read_clause_watermark(cst_conn: Any) -> Dict[str, int]:
    """从运行态表读取条文级遥测世代水位。"""
    cst_row = cst_conn.execute(
        "SELECT cst_state_json FROM cst_runtime_state WHERE cst_state_key = ?",
        (CST_CLAUSE_TELEMETRY_WATERMARK_KEY,),
    ).fetchone()
    if cst_row is None:
        return {}
    try:
        cst_doc = json.loads(cst_row[0])
    except (TypeError, ValueError):
        return {}
    return {str(k): int(v) for k, v in cst_doc.items() if str(k) and int(v) >= 0}


def cst_write_clause_watermark(
    cst_conn: Any, cst_clause_id: str, cst_generation: int, cst_at: str
) -> Dict[str, int]:
    """在调用方事务内更新某条文的遥测世代水位并持久化运行态。"""
    cst_wm = cst_read_clause_watermark(cst_conn)
    cst_wm[str(cst_clause_id)] = int(cst_generation)
    cst_conn.execute(
        "INSERT INTO cst_runtime_state (cst_state_key, cst_state_json, cst_updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(cst_state_key) DO UPDATE SET cst_state_json=excluded.cst_state_json, cst_updated_at=excluded.cst_updated_at",
        (CST_CLAUSE_TELEMETRY_WATERMARK_KEY, json.dumps(cst_wm, sort_keys=True, ensure_ascii=False), cst_at),
    )
    return cst_wm


def cst_compare_receipt_scope(
    cst_receipt_id: str,
    cst_bound: BondedClauseEditionVector,
    cst_live: BondedClauseEditionVector,
    cst_cited_ids: Sequence[str],
    cst_clause_watermark: Optional[Dict[str, int]] = None,
) -> BondedClauseReceiptCheck:
    """条款级回执核验。

    词典/目录/限制世代漂移仍按四维台账整单拦截；遥测世代漂移只在“回执引用的
    某个条文在签发后又补录了读数（低信任读数生效）”时使该回执失效，
    引用其他条文的回执照常核验。
    """
    cst_bm = cst_bound.serialize_cst_editions()
    cst_lm = cst_live.serialize_cst_editions()
    cst_wm = cst_clause_watermark or {}

    cst_hard_diffs: List[str] = [
        sl for sl in ("lexicon", "catalog", "restriction") if cst_bm[sl] != cst_lm[sl]
    ]
    cst_tel_drift = cst_bm["telemetry"] != cst_lm["telemetry"]
    cst_stale_clauses: List[str] = []
    if cst_tel_drift:
        for cst_cid in sorted(set(cst_cited_ids)):
            cst_wg = int(cst_wm.get(cst_cid, 0) or 0)
            # 水位记录该条文最近一次读数入库后的全局 telemetry 世代
            if cst_wg > int(cst_bm["telemetry"]):
                cst_stale_clauses.append(cst_cid)

    if cst_hard_diffs:
        cst_diffs = list(cst_hard_diffs)
        if cst_tel_drift:
            cst_diffs.append("telemetry")
        return BondedClauseReceiptCheck(
            cst_receipt_id=cst_receipt_id,
            cst_valid=False,
            cst_block_reason="CST_STALE_EDITION_MISMATCH",
            cst_mismatched=tuple(cst_diffs),
            cst_bound_ed=cst_bm,
            cst_live_ed=cst_lm,
            cst_stale_clauses=tuple(cst_stale_clauses),
        )

    if cst_stale_clauses:
        return BondedClauseReceiptCheck(
            cst_receipt_id=cst_receipt_id,
            cst_valid=False,
            cst_block_reason=CST_TELEMETRY_CLAUSE_REVISED,
            cst_mismatched=("telemetry",),
            cst_bound_ed=cst_bm,
            cst_live_ed=cst_lm,
            cst_stale_clauses=tuple(cst_stale_clauses),
        )

    # 遥测世代虽前进，但变更只涉及本回执未引用的条文：回执仍然有效
    return BondedClauseReceiptCheck(
        cst_receipt_id=cst_receipt_id,
        cst_valid=True,
        cst_block_reason="CST_RECEIPT_VALID",
        cst_mismatched=(),
        cst_bound_ed=cst_bm,
        cst_live_ed=cst_lm,
        cst_stale_clauses=(),
    )


def cst_atomic_write_json(cst_dst: Path, cst_payload: Dict[str, object]) -> Path:
    cst_dst.parent.mkdir(parents=True, exist_ok=True)
    cst_tmp = cst_dst.with_suffix(cst_dst.suffix + ".tmp")
    cst_tmp.write_text(json.dumps(cst_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(cst_tmp, cst_dst)
    return cst_dst
