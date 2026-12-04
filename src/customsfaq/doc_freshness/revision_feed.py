from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Dict, List, Optional, Sequence, Tuple

from customsfaq.clause_corpus.contracts import BondedClauseCatalogItem
from customsfaq.doc_freshness.contracts import (
    BondedClauseGuardrailSummary,
    BondedClauseResolvedSignal,
    BondedClauseTelemetryPoint,
    BondedClauseTrustCircuit,
)

_CST_PRI_UNIT = "score"
_CST_ALT_UNIT = "pct"
_CST_ALT_SCALE = Decimal("0.0100000000")

# 信任度熔断阈值：已归一化到 [0,1] 量纲的实测信任读数低于该地板即视为“骤降”。
CST_LOW_TRUST_FLOOR = 0.30
# SRM 卡方阈值（df=1，p≈0.05）与最小样本量，避免小流量误报。
CST_SRM_CHI2_THRESHOLD = 3.841458820694124
CST_SRM_MIN_EXPOSURES = 100
# 实验组失败率护栏：样本足够且失败率超过该比例时熔断。
CST_TREATMENT_FAIL_RATE_FLOOR = 0.25
CST_TREATMENT_MIN_EXPOSURES = 20


def cst_convert_to_canonical_unit(cst_val: float, cst_unit: str) -> Tuple[float, str]:
    cst_cu = cst_unit.strip()
    cst_dv = Decimal(str(cst_val))
    if cst_cu == _CST_PRI_UNIT:
        cst_q = cst_dv.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return float(cst_q), _CST_PRI_UNIT
    if cst_cu == _CST_ALT_UNIT:
        cst_c = (cst_dv * _CST_ALT_SCALE).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return float(cst_c), _CST_PRI_UNIT
    raise ValueError(f"CST_UNSUPPORTED_UNIT: {cst_cu}")


def cst_welford_standardize(cst_vals: Dict[str, float], cst_eps: float = 1e-9) -> Dict[str, float]:
    if not cst_vals:
        return {}
    cst_keys = sorted(cst_vals)
    cst_n = 0
    cst_mu = 0.0
    cst_m2 = 0.0
    for cst_k in cst_keys:
        cst_x = float(cst_vals[cst_k])
        cst_n += 1
        cst_d1 = cst_x - cst_mu
        cst_mu += cst_d1 / cst_n
        cst_d2 = cst_x - cst_mu
        cst_m2 += cst_d1 * cst_d2
    cst_var = max(0.0, cst_m2 / cst_n)
    cst_den = math.sqrt(cst_var + cst_eps)
    return {cst_k: (float(cst_vals[cst_k]) - cst_mu) / cst_den for cst_k in cst_keys}


def cst_time_decay(cst_samp_iso: str, cst_at: str, cst_hl_h: float = 24.0) -> float:
    cst_t0 = datetime.fromisoformat(cst_samp_iso.replace("Z", "+00:00"))
    cst_t1 = datetime.fromisoformat(cst_at.replace("Z", "+00:00"))
    cst_age = max(0.0, (cst_t1 - cst_t0).total_seconds() / 3600.0)
    return math.exp(-math.log(2.0) * cst_age / max(1.0, cst_hl_h))


def cst_decayed_trust(cst_sig: BondedClauseResolvedSignal) -> float:
    """信任度随采样年龄指数衰减后的有效信任（与排序同尺度，不修改信号原值）。"""
    return max(0.0, float(cst_sig.cst_canon_val)) * float(cst_sig.cst_decay)


def cst_point_in_time_readings(
    cst_readings: Sequence[BondedClauseTelemetryPoint],
    cst_at: str,
) -> List[BondedClauseTelemetryPoint]:
    """双时点截断：采样时刻或入库时刻任一晚于查询时刻的读数均不参与。"""
    return [
        cst_obs
        for cst_obs in cst_readings
        if cst_obs.cst_sampled_at <= cst_at and cst_obs.cst_arrived_at <= cst_at
    ]


def cst_compute_srm_guardrail(
    cst_readings: Sequence[BondedClauseTelemetryPoint],
    cst_at: str,
) -> BondedClauseGuardrailSummary:
    """聚合实验臂曝光/失败计数，检测流量配比偏斜（SRM 卡方）与异常失败率。"""
    cst_ctrl_n = 0
    cst_trt_n = 0
    cst_trt_fail = 0
    for cst_obs in cst_point_in_time_readings(cst_readings, cst_at):
        cst_arm = (cst_obs.cst_exp_arm or "").strip().lower()
        if not cst_arm or cst_obs.cst_arm_impr <= 0:
            continue
        if "control" in cst_arm or cst_arm in ("ctrl", "c"):
            cst_ctrl_n += int(cst_obs.cst_arm_impr)
        elif "treatment" in cst_arm or "treat" in cst_arm or cst_arm in ("exp", "test", "t"):
            cst_trt_n += int(cst_obs.cst_arm_impr)
            cst_trt_fail += int(cst_obs.cst_arm_fail)

    cst_total = cst_ctrl_n + cst_trt_n
    cst_chi2 = 0.0
    cst_fail_rate = (cst_trt_fail / float(cst_trt_n)) if cst_trt_n > 0 else 0.0
    cst_msgs: List[str] = []
    if cst_total >= CST_SRM_MIN_EXPOSURES and cst_ctrl_n > 0 and cst_trt_n > 0:
        cst_exp_each = cst_total / 2.0
        cst_chi2 = (
            ((cst_ctrl_n - cst_exp_each) ** 2) / cst_exp_each
            + ((cst_trt_n - cst_exp_each) ** 2) / cst_exp_each
        )
        if cst_chi2 >= CST_SRM_CHI2_THRESHOLD:
            cst_msgs.append(f"CST_SRM_GUARDRAIL_BREACH:chi2={cst_chi2:.3f}")
    if cst_trt_n >= CST_TREATMENT_MIN_EXPOSURES and cst_fail_rate >= CST_TREATMENT_FAIL_RATE_FLOOR:
        cst_msgs.append(f"CST_TREATMENT_FAILURE_RATE_HIGH:{cst_fail_rate:.3f}")
    return BondedClauseGuardrailSummary(
        cst_ctrl_n=cst_ctrl_n,
        cst_trt_n=cst_trt_n,
        cst_trt_fail=cst_trt_fail,
        cst_chi2=cst_chi2,
        cst_fail_rate=cst_fail_rate,
        cst_breached=bool(cst_msgs),
        cst_breach_msg=";".join(cst_msgs),
    )


def cst_evaluate_trust_circuit(
    cst_candidate_ids: Sequence[str],
    cst_signals: Dict[str, BondedClauseResolvedSignal],
    cst_guardrail: Optional[BondedClauseGuardrailSummary] = None,
    cst_persisted_tripped: bool = False,
    cst_persisted_reason: str = "",
    cst_low_trust_floor: float = CST_LOW_TRUST_FLOOR,
) -> BondedClauseTrustCircuit:
    """按“人工开关 > 实验护栏 > 首选条文信任骤降”的优先级给出熔断判定。"""
    cst_collapsed: List[str] = []
    for cst_cid in sorted(set(cst_candidate_ids)):
        cst_sig = cst_signals.get(cst_cid)
        if cst_sig is None:
            continue
        if (
            cst_sig.cst_src_kind == "telemetry_live"
            and cst_sig.cst_canon_val <= cst_low_trust_floor
        ):
            cst_collapsed.append(cst_cid)

    if cst_persisted_tripped:
        return BondedClauseTrustCircuit(
            cst_tripped=True,
            cst_reason=cst_persisted_reason or "CST_MANUAL_BREAKER_TRIP",
            cst_trigger="persisted_breaker_switch",
            cst_collapsed=tuple(cst_collapsed),
            cst_threshold=cst_low_trust_floor,
        )
    if cst_guardrail is not None and cst_guardrail.cst_breached:
        return BondedClauseTrustCircuit(
            cst_tripped=True,
            cst_reason=cst_guardrail.cst_breach_msg or "CST_GUARDRAIL_BREACH",
            cst_trigger="srm_guardrail",
            cst_collapsed=tuple(cst_collapsed),
            cst_threshold=cst_low_trust_floor,
        )
    if cst_collapsed:
        return BondedClauseTrustCircuit(
            cst_tripped=True,
            cst_reason="CST_TRUST_COLLAPSE:" + ",".join(cst_collapsed),
            cst_trigger="clause_trust_collapse",
            cst_collapsed=tuple(cst_collapsed),
            cst_threshold=cst_low_trust_floor,
        )
    return BondedClauseTrustCircuit(
        cst_tripped=False,
        cst_reason="",
        cst_trigger="",
        cst_collapsed=tuple(cst_collapsed),
        cst_threshold=cst_low_trust_floor,
    )


def cst_resolve_point_in_time_signals(
    clause_docs: Sequence[BondedClauseCatalogItem],
    cst_readings: Sequence[BondedClauseTelemetryPoint],
    cst_at: str,
) -> Dict[str, BondedClauseResolvedSignal]:
    cst_latest: Dict[str, BondedClauseTelemetryPoint] = {}
    cst_late = set()
    for cst_obs in cst_readings:
        if cst_obs.cst_sampled_at <= cst_at and cst_obs.cst_arrived_at <= cst_at:
            cst_prev = cst_latest.get(cst_obs.clause_id)
            if cst_prev is None or (cst_obs.cst_sampled_at, cst_obs.cst_arrived_at) >= (cst_prev.cst_sampled_at, cst_prev.cst_arrived_at):
                cst_latest[cst_obs.clause_id] = cst_obs
        else:
            cst_late.add(cst_obs.clause_id)

    cst_nums: Dict[str, float] = {}
    cst_st: Dict[str, Tuple[str, str, str, float]] = {}
    for clause_doc in sorted(clause_docs, key=lambda x: x.clause_id):
        cst_obs = cst_latest.get(clause_doc.clause_id)
        if cst_obs is not None:
            try:
                cst_cv, _ = cst_convert_to_canonical_unit(cst_obs.cst_obs_val, cst_obs.cst_obs_unit)
                cst_dc = cst_time_decay(cst_obs.cst_sampled_at, cst_at)
                cst_nums[clause_doc.clause_id] = cst_cv
                cst_st[clause_doc.clause_id] = ("telemetry_live", cst_obs.cst_schema_ver, "", cst_dc)
                continue
            except ValueError:
                pass
        cst_fbr = "CST_TELEMETRY_LATE_FALLBACK" if clause_doc.clause_id in cst_late else "CST_CATALOG_NOMINAL_FALLBACK"
        cst_nums[clause_doc.clause_id] = float(clause_doc.clause_trust_score)
        cst_st[clause_doc.clause_id] = ("catalog_fallback", "nominal", cst_fbr, 1.0)

    cst_zmap = cst_welford_standardize(cst_nums)
    cst_res: Dict[str, BondedClauseResolvedSignal] = {}
    for cst_iid in sorted(cst_nums):
        cst_sk, cst_sv, cst_fb, cst_dc = cst_st[cst_iid]
        cst_res[cst_iid] = BondedClauseResolvedSignal(
            clause_id=cst_iid,
            cst_canon_val=cst_nums[cst_iid],
            cst_obs_unit=_CST_PRI_UNIT,
            cst_zscore=cst_zmap.get(cst_iid, 0.0),
            cst_src_kind=cst_sk,
            cst_schema_ver=cst_sv,
            cst_fb_reason=cst_fb,
            cst_decay=cst_dc,
        )
    return cst_res
