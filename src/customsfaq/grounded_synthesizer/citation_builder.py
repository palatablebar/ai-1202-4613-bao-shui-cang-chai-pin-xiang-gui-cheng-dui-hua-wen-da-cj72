import hashlib
import math
from typing import Dict, List, Optional, Sequence, Tuple

from customsfaq.clause_corpus.contracts import BondedClauseCatalogItem
from customsfaq.passage_retriever.contracts import BondedClauseRecallHit
from customsfaq.doc_freshness.contracts import BondedClauseResolvedSignal, BondedClauseTrustCircuit
from customsfaq.doc_freshness.revision_feed import cst_decayed_trust
from customsfaq.grounded_synthesizer.contracts import (
    BondedClausePendingItem,
    BondedClauseRankedEntry,
)

# 信任衰减分量在综合排序分中的权重；其余为 BM25、RRF 融合与目录基线分。
CST_W_BM25 = 0.45
CST_W_RRF = 0.20
CST_W_BASE = 0.15
CST_W_TRUST = 0.20
CST_SOFTMAX_TEMP = 0.10
CST_ANSWER_POLICY_FULL = "FULL_GROUNDED"
CST_ANSWER_POLICY_BREAKER = "BREAKER_CITATION_ONLY"
CST_OUTCOME_BREAKER_ONLY = "CST_BREAKER_CITATION_ONLY"
CST_OUTCOME_BREAKER_EMPTY = "CST_BREAKER_NO_CITABLE_DISPOSITION"

CST_GAP_ZONE = "CST_COND_ZONE_MISMATCH"
CST_GAP_WINDOW = "CST_COND_WINDOW_OUTSIDE"
CST_GAP_AUTH = "CST_COND_NOT_AUTHORIZED"
CST_REASON_TRUST_COLLAPSE = "CST_CLAUSE_TRUST_COLLAPSED"
CST_REASON_CONDITION = "CST_APPLICABILITY_CONDITION_MISMATCH"


def cst_stable_softmax(cst_logits: Sequence[float], cst_temp: float = 1.0) -> List[float]:
    if not cst_logits:
        return []
    cst_t = max(1e-6, float(cst_temp))
    cst_sc = [float(x) / cst_t for x in cst_logits]
    cst_pk = max(cst_sc)
    cst_ex = [math.exp(x - cst_pk) for x in cst_sc]
    cst_dn = sum(cst_ex)
    if cst_dn <= 0.0:
        return [1.0 / len(cst_logits) for _ in cst_logits]
    return [v / cst_dn for v in cst_ex]


def cst_extract_verbatim_quote(
    cst_pass: str,
    cst_qterms: Sequence[str],
) -> Tuple[str, int, int, bool]:
    """在条文正文中锚定最具体的命中词，截取逐字引文窗口并校验偏移可回溯。"""
    if not cst_pass:
        return "", -1, -1, False
    cst_lp = cst_pass.lower()
    cst_anchors: List[Tuple[int, int, str]] = []
    for cst_t in cst_qterms:
        if not cst_t:
            continue
        cst_tl = str(cst_t).lower()
        cst_bp = cst_lp.find(cst_tl)
        if cst_bp >= 0:
            cst_anchors.append((len(cst_tl), cst_bp, cst_tl))
    if cst_anchors:
        # 优先最长命中词（最具体的处置要点），同长取最早出现位置
        cst_anchors.sort(key=lambda a: (-a[0], a[1]))
        _, cst_bp, cst_anchor = cst_anchors[0]
        cst_sp = max(0, cst_bp - 12)
        cst_ep = min(len(cst_pass), cst_bp + len(cst_anchor) + 40)
    else:
        cst_sp = 0
        cst_ep = min(len(cst_pass), 48)
    cst_qt = cst_pass[cst_sp:cst_ep]
    return cst_qt, cst_sp, cst_ep, cst_pass[cst_sp:cst_ep] == cst_qt


def cst_evaluate_applicability(
    clause_doc: BondedClauseCatalogItem,
    cst_at: str,
    cst_zone: str = "",
    cst_visible_ids: Optional[Sequence[str]] = None,
) -> Tuple[bool, bool, bool, Tuple[str, ...]]:
    """核对分区、生效窗与授权可见性三类适用条件（窗口左闭右开）。"""
    cst_gaps: List[str] = []
    cst_zone_match = True
    if cst_zone and clause_doc.bonded_zone != cst_zone:
        cst_zone_match = False
        cst_gaps.append(CST_GAP_ZONE)
    cst_window_valid = clause_doc.cst_win_start <= cst_at < clause_doc.cst_win_end
    if not cst_window_valid:
        cst_gaps.append(CST_GAP_WINDOW)
    cst_auth_ok = True
    if cst_visible_ids is not None and clause_doc.clause_id not in set(cst_visible_ids):
        cst_auth_ok = False
        cst_gaps.append(CST_GAP_AUTH)
    return cst_zone_match, cst_window_valid, cst_auth_ok, tuple(cst_gaps)


def cst_assign_experiment_arm(
    cst_subj: str = "",
    cst_layer: str = "",
    cst_query_seed: str = "",
    cst_breaker_active: bool = False,
) -> str:
    """确定性实验分桶；熔断/护栏触发时一律回落到安全对照臂 control。"""
    if cst_breaker_active:
        return "control"
    cst_seed = f"{cst_layer.strip() or 'default_layer'}|{cst_subj.strip() or cst_query_seed.strip() or 'anonymous'}"
    cst_digest = hashlib.sha256(cst_seed.encode("utf-8")).hexdigest()
    cst_bucket = int(cst_digest[:8], 16) % 100
    return "treatment" if cst_bucket < 50 else "control"


def cst_rank_components(
    cst_hit: BondedClauseRecallHit,
    clause_doc: BondedClauseCatalogItem,
    cst_sig: BondedClauseResolvedSignal,
    cst_max_bm25: float,
    cst_max_rrf: float,
) -> Tuple[float, float, float, float, float]:
    """计算归一化的相关性分量与衰减信任分量，返回 (综合分, 相关融合分, bm25_norm, rrf_norm, 衰减信任)。"""
    cst_bm_n = (cst_hit.cst_bm25 / cst_max_bm25) if cst_max_bm25 > 0 else 0.0
    cst_rrf_n = (cst_hit.cst_rrf / cst_max_rrf) if cst_max_rrf > 0 else 0.0
    cst_base = max(0.0, min(1.0, float(clause_doc.cst_base_score)))
    cst_eff = min(1.0, max(0.0, cst_decayed_trust(cst_sig)))
    cst_rel_blend = (
        CST_W_BM25 * cst_bm_n
        + CST_W_RRF * cst_rrf_n
        + CST_W_BASE * cst_base
    )
    cst_final = cst_rel_blend + CST_W_TRUST * cst_eff
    return cst_final, cst_rel_blend, cst_bm_n, cst_rrf_n, cst_eff


def cst_build_ranked_plan(
    cst_hits: Sequence[BondedClauseRecallHit],
    cst_imap: Dict[str, BondedClauseCatalogItem],
    cst_smap: Dict[str, BondedClauseResolvedSignal],
    cst_limit: int,
    cst_at: str,
    cst_zone: str = "",
    cst_visible_ids: Optional[Sequence[str]] = None,
    cst_circuit: Optional[BondedClauseTrustCircuit] = None,
    cst_exp_arm: str = "",
) -> Tuple[List[BondedClauseRankedEntry], str, List[BondedClausePendingItem], str, str]:
    """信任衰减重排 + 适用条件标注 + 熔断引文-only 策略，返回计划部件。"""
    cst_circuit = cst_circuit or BondedClauseTrustCircuit()
    cst_breaker = bool(cst_circuit.cst_tripped)
    cst_collapsed = set(cst_circuit.cst_collapsed)

    cst_max_bm25 = max((float(h.cst_bm25) for h in cst_hits), default=0.0)
    cst_max_rrf = max((float(h.cst_rrf) for h in cst_hits), default=0.0)
    cst_scored: List[Tuple[float, BondedClauseRecallHit, BondedClauseCatalogItem, BondedClauseResolvedSignal, float, float]] = []
    for cst_hit in cst_hits:
        clause_doc = cst_imap[cst_hit.clause_id]
        cst_sig = cst_smap[cst_hit.clause_id]
        cst_final, cst_rel, _bm_n, _rrf_n, cst_eff = cst_rank_components(
            cst_hit, clause_doc, cst_sig, cst_max_bm25, cst_max_rrf
        )
        cst_scored.append((cst_final, cst_hit, clause_doc, cst_sig, cst_rel, cst_eff))
    # 排序反映信任随时间衰减后的综合序；同分时按 clause_id 保证稳定
    cst_scored.sort(key=lambda row: (-row[0], row[1].clause_id))
    cst_selected = cst_scored[: max(1, int(cst_limit))]

    cst_probs = cst_stable_softmax([row[0] for row in cst_selected], cst_temp=CST_SOFTMAX_TEMP)
    cst_entries: List[BondedClauseRankedEntry] = []
    cst_pending: List[BondedClausePendingItem] = []
    cst_answer_parts: List[str] = []
    cst_actionable_ids: List[str] = []

    for cst_idx, (cst_final, cst_hit, clause_doc, cst_sig, cst_rel, cst_eff) in enumerate(cst_selected):
        cst_pass = str(clause_doc.cst_meta.get("passage", clause_doc.clause_title))
        cst_qt, cst_qs, cst_qe, cst_verified = cst_extract_verbatim_quote(cst_pass, cst_hit.cst_matched)
        cst_zone_match, cst_window_valid, _cst_auth_ok, cst_gaps = cst_evaluate_applicability(
            clause_doc, cst_at, cst_zone, cst_visible_ids
        )
        cst_is_collapsed = clause_doc.clause_id in cst_collapsed
        if cst_is_collapsed:
            cst_class = "held_pending"
        elif cst_gaps:
            cst_class = "conditional_supplement"
        else:
            cst_class = "direct"

        cst_entry = BondedClauseRankedEntry(
            clause_id=clause_doc.clause_id,
            clause_title=clause_doc.clause_title,
            bonded_zone=clause_doc.bonded_zone,
            cst_score=cst_final,
            cst_prob=cst_probs[cst_idx] if cst_probs else 0.0,
            cst_sig_val=cst_sig.cst_canon_val,
            cst_sig_src=cst_sig.cst_src_kind,
            cst_fb_reason=cst_sig.cst_fb_reason,
            cst_dec_reason="CST_TRUST_DECAY_GROUNDED_CITATION",
            cst_ood=(cst_class == "held_pending"),
            cst_exp_arm=cst_exp_arm,
            cst_quote=cst_qt,
            cst_qstart=cst_qs,
            cst_qend=cst_qe,
            cst_members=(),
            cst_trust_value=cst_sig.cst_canon_val,
            cst_decay_factor=cst_sig.cst_decay,
            cst_effective_trust=cst_eff,
            cst_relevance_score=cst_rel,
            cst_applicable=(not cst_gaps),
            cst_condition_gaps=cst_gaps,
            cst_zone_match=cst_zone_match,
            cst_window_valid=cst_window_valid,
            cst_citation_verified=cst_verified,
            cst_disposition_class=cst_class,
        )
        cst_entries.append(cst_entry)

        if cst_qt and cst_verified:
            # 常规模式下答复拼接全部可核验引文（含带条件标注的备选条文）
            cst_answer_parts.append(f"[{clause_doc.clause_id}] {cst_qt}")
        if cst_class == "direct" and cst_verified:
            cst_actionable_ids.append(clause_doc.clause_id)

        if cst_class == "held_pending":
            cst_pending.append(
                BondedClausePendingItem(
                    clause_id=clause_doc.clause_id,
                    clause_title=clause_doc.clause_title,
                    cst_reason_code=CST_REASON_TRUST_COLLAPSE,
                    cst_detail=(
                        f"实测信任 {cst_sig.cst_canon_val:.2f} 低于熔断地板 "
                        f"{cst_circuit.cst_threshold:.2f}（衰减因子 {cst_sig.cst_decay:.3f}，"
                        f"来源 {cst_sig.cst_src_kind}）；公告修订期处置依据存疑，留待人工核实"
                    ),
                    cst_disposition_class="held_pending",
                    cst_quote=cst_qt,
                    cst_qstart=cst_qs,
                    cst_qend=cst_qe,
                    cst_condition_gaps=cst_gaps,
                )
            )
        elif cst_class == "conditional_supplement":
            cst_pending.append(
                BondedClausePendingItem(
                    clause_id=clause_doc.clause_id,
                    clause_title=clause_doc.clause_title,
                    cst_reason_code=CST_REASON_CONDITION,
                    cst_detail=(
                        f"引文可核验但适用条件未完全接上：{','.join(cst_gaps)}；"
                        "可作为备选处置依据，采用前需审单员核对分区/时效/授权条件"
                    ),
                    cst_disposition_class="conditional_supplement",
                    cst_quote=cst_qt,
                    cst_qstart=cst_qs,
                    cst_qend=cst_qe,
                    cst_condition_gaps=cst_gaps,
                )
            )

    if cst_breaker:
        # 熔断：cited_passages 只保留引文可证实且条件接得上的直接处置；
        # 信任骤降与条件不接的条目转入 pending_verification。
        cst_actionable_set = set(cst_actionable_ids)
        cst_entries_out = [e for e in cst_entries if e.clause_id in cst_actionable_set]
        if cst_entries_out:
            cst_outcome = CST_OUTCOME_BREAKER_ONLY
            cst_policy = CST_ANSWER_POLICY_BREAKER
            cst_answer = " ; ".join(
                f"[{e.clause_id}] {e.cst_quote}" for e in cst_entries_out if e.cst_quote
            )
        else:
            cst_outcome = CST_OUTCOME_BREAKER_EMPTY
            cst_policy = CST_ANSWER_POLICY_BREAKER
            cst_answer = (
                "CST_BREAKER_CITATION_ONLY：熔断期间没有同时满足逐字引文核验、"
                "信任阈值与适用条件的处置条文；存疑事项已列入 pending_verification 留待核实。"
            )
        return cst_entries_out, cst_answer, cst_pending, cst_outcome, cst_policy

    cst_answer = " ; ".join(cst_answer_parts)
    return cst_entries, cst_answer, cst_pending, "", CST_ANSWER_POLICY_FULL


def cst_select_entries(
    cst_hits: Sequence[BondedClauseRecallHit],
    cst_imap: Dict[str, BondedClauseCatalogItem],
    cst_smap: Dict[str, BondedClauseResolvedSignal],
    cst_limit: int,
) -> Tuple[List[BondedClauseRankedEntry], str]:
    """旧接口兼容包装：不做熔断上下文时的信任衰减重排与逐字引文合成。"""
    entries, answer, _pending, _outcome, _policy = cst_build_ranked_plan(
        cst_hits, cst_imap, cst_smap, cst_limit, cst_at="2026-12-02T10:00:00Z"
    )
    return entries, answer
