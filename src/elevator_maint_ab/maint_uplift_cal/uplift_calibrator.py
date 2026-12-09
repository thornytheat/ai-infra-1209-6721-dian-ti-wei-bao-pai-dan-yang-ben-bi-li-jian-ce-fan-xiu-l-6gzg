"""Numerically stable LogSumExp, Decimal unity allocation, ECE calibration, and IPS."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_DOWN, localcontext
from typing import Sequence

from .contracts import (
    BinaryMetricsReport,
    CalibratedScoreResult,
    CalibrationFitResult,
    IpsUpliftEstimate,
)


def stable_logsumexp(values: Sequence[float]) -> float:
    """Compute log(sum(exp(x))) with max-shift overflow/underflow protection."""
    if not values:
        raise ValueError("stable_logsumexp requires at least one logit")
    cleaned = [float(v) for v in values]
    if any(not math.isfinite(v) for v in cleaned):
        raise ValueError("Logits contain non-finite NaN or Inf values")
    m = max(cleaned)
    acc = sum(math.exp(v - m) for v in cleaned)
    return m + math.log(acc)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[list[float], float]:
    """Compute shifted temperature-scaled softmax and LogSumExp."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError(f"Temperature must be finite and positive, got {temperature!r}")
    if not logits:
        raise ValueError("stable_softmax requires non-empty logits")
    scaled = [float(v) / temperature for v in logits]
    if any(not math.isfinite(v) for v in scaled):
        raise ValueError("Scaled logits contain non-finite values")
    m = max(scaled)
    exps = [math.exp(v - m) for v in scaled]
    denom = sum(exps)
    lse = m + math.log(denom)
    probs = [e / denom for e in exps]
    return probs, lse


def decimal_softmax_oracle(logits: Sequence[float], temperature: float = 1.0) -> list[Decimal]:
    """High-precision Decimal reference oracle for verifying floating-point softmax."""
    with localcontext() as ctx:
        ctx.prec = 50
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(v)) / t_dec for v in logits]
        m = max(scaled)
        exps = [(x - m).exp() for x in scaled]
        total = sum(exps)
        return [e / total for e in exps]


def quantize_probabilities_decimal(
    probs: Sequence[float],
    quantum_str: str = "0.000001",
) -> tuple[tuple[str, ...], str]:
    """Quantize probabilities via largest-remainder method so sum == Decimal('1.000000')."""
    quantum = Decimal(quantum_str)
    scale_units = int(Decimal("1") / quantum)
    raw_units = [Decimal(str(p)) * Decimal(scale_units) for p in probs]
    floored = [int(u.to_integral_value(rounding=ROUND_DOWN)) for u in raw_units]
    remainder = scale_units - sum(floored)
    remainders = [
        (raw_units[i] - Decimal(floored[i]), -i, i)
        for i in range(len(probs))
    ]
    remainders.sort(reverse=True)
    for step in range(max(0, remainder)):
        _, _, idx = remainders[step % len(remainders)]
        floored[idx] += 1
    decs = [Decimal(u) * quantum for u in floored]
    total_str = f"{sum(decs):.6f}"
    return tuple(f"{d:.6f}" for d in decs), total_str


def score_and_check_ood(
    logits: Sequence[float],
    temperature: float = 1.45,
    helmholtz_threshold: float = -3.0,
) -> CalibratedScoreResult:
    """Compute calibrated probabilities, Decimal unity check, and Helmholtz OOD rejection."""
    if not logits:
        raise ValueError("Candidate logits must not be empty")
    probs, lse = stable_softmax(logits, temperature=temperature)
    helmholtz_energy = -temperature * lse
    dec_probs, dec_sum = quantize_probabilities_decimal(probs)
    ood_rejected = helmholtz_energy > helmholtz_threshold
    reason_code = "OOD_HELMHOLTZ_ENERGY" if ood_rejected else "CALIBRATED_IN_DOMAIN"
    return CalibratedScoreResult(
        temperature=temperature,
        logsumexp=lse,
        helmholtz_energy=helmholtz_energy,
        ood_rejected=ood_rejected,
        reason_code=reason_code,
        probabilities=tuple(probs),
        decimal_probabilities=dec_probs,
        decimal_sum=dec_sum,
        max_confidence=max(probs),
    )


def compute_ece(
    confidences: Sequence[float],
    correctness: Sequence[int],
    num_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error across uniform probability bins."""
    if len(confidences) != len(correctness):
        raise ValueError("confidences and correctness must have identical length")
    if not confidences:
        return 0.0
    n = len(confidences)
    ece = 0.0
    for b in range(num_bins):
        lo = b / num_bins
        hi = (b + 1) / num_bins
        indices = [
            i
            for i, c in enumerate(confidences)
            if (lo <= c <= hi if b == num_bins - 1 else lo <= c < hi)
        ]
        if not indices:
            continue
        avg_conf = sum(confidences[i] for i in indices) / len(indices)
        avg_acc = sum(correctness[i] for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_acc - avg_conf)
    return ece


def fit_temperature_scaling(
    logits_batch: Sequence[Sequence[float]],
    labels: Sequence[int],
    num_bins: int = 10,
) -> CalibrationFitResult:
    """Grid-search optimal temperature minimizing NLL on validation logits."""
    if len(logits_batch) != len(labels) or not logits_batch:
        raise ValueError("Non-empty matched logits_batch and labels are required")

    def eval_at_temp(temp: float) -> tuple[float, float]:
        nll = 0.0
        confs: list[float] = []
        hits: list[int] = []
        for logits, label in zip(logits_batch, labels):
            probs, _ = stable_softmax(logits, temperature=temp)
            p_true = max(probs[label], 1e-15)
            nll -= math.log(p_true)
            pred = max(range(len(probs)), key=lambda idx: probs[idx])
            confs.append(probs[pred])
            hits.append(1 if pred == label else 0)
        return nll / len(labels), compute_ece(confs, hits, num_bins=num_bins)

    nll_before, ece_before = eval_at_temp(1.0)
    best_temp = 1.0
    best_nll = nll_before
    best_ece = ece_before
    for step in range(25, 405, 5):
        cand_t = step / 100.0
        cand_nll, cand_ece = eval_at_temp(cand_t)
        if cand_nll < best_nll:
            best_nll = cand_nll
            best_ece = cand_ece
            best_temp = cand_t
    return CalibrationFitResult(
        fitted_temperature=best_temp,
        ece_before=ece_before,
        ece_after=best_ece,
        nll_before=nll_before,
        nll_after=best_nll,
        sample_count=len(labels),
    )


def estimate_ips_uplift(
    outcomes: Sequence[float],
    treatments: Sequence[int],
    propensities: Sequence[float],
    min_propensity: float = 0.05,
) -> IpsUpliftEstimate:
    """Compute clipped IPS treatment-minus-control uplift to prevent extreme propensity blowup."""
    if not (len(outcomes) == len(treatments) == len(propensities)) or not outcomes:
        raise ValueError("Matched non-empty outcomes, treatments, and propensities required")
    if min_propensity <= 0.0 or min_propensity > 0.5:
        raise ValueError(f"min_propensity must lie in (0, 0.5], got {min_propensity}")

    n = len(outcomes)
    raw_sum = 0.0
    clipped_sum = 0.0
    clipped_count = 0
    for y, t, p in zip(outcomes, treatments, propensities):
        if p <= 0.0 or p >= 1.0:
            raise ValueError(f"Propensity must lie strictly in (0, 1), got {p}")
        eff_p = p if t == 1 else (1.0 - p)
        sign = 1.0 if t == 1 else -1.0
        raw_sum += sign * y / eff_p
        if eff_p < min_propensity:
            clipped_count += 1
            eff_p = min_propensity
        clipped_sum += sign * y / eff_p
    return IpsUpliftEstimate(
        clipped_uplift=clipped_sum / n,
        raw_uplift=raw_sum / n,
        clipped_count=clipped_count,
        min_propensity_clip=min_propensity,
        sample_count=n,
    )


def evaluate_binary_rework_metrics(
    y_true: Sequence[int],
    y_prob: Sequence[float],
    threshold: float = 0.5,
) -> BinaryMetricsReport:
    """Compute Precision, Recall, F1, and PR-AUC without 0/0 division on all-negative batches."""
    if len(y_true) != len(y_prob):
        raise ValueError("y_true and y_prob must have identical length")
    if not y_true:
        return BinaryMetricsReport(0, 0, 0, 0.0, 0.0, 0.0, 0.0, "EMPTY_BATCH")

    pos_total = sum(1 for y in y_true if y == 1)
    neg_total = len(y_true) - pos_total
    if pos_total == 0:
        return BinaryMetricsReport(
            sample_count=len(y_true),
            positive_count=0,
            negative_count=neg_total,
            precision=0.0,
            recall=0.0,
            f1=0.0,
            pr_auc=0.0,
            status_code="EMPTY_POSITIVE_CLASS",
        )

    tp = sum(1 for y, p in zip(y_true, y_prob) if y == 1 and p >= threshold)
    fp = sum(1 for y, p in zip(y_true, y_prob) if y == 0 and p >= threshold)
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / pos_total
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0

    paired = sorted(zip(y_prob, y_true), key=lambda item: item[0], reverse=True)
    cum_tp = 0
    cum_fp = 0
    prev_recall = 0.0
    pr_auc = 0.0
    for _, y in paired:
        if y == 1:
            cum_tp += 1
        else:
            cum_fp += 1
        cur_prec = cum_tp / (cum_tp + cum_fp)
        cur_rec = cum_tp / pos_total
        pr_auc += (cur_rec - prev_recall) * cur_prec
        prev_recall = cur_rec

    status = "EMPTY_NEGATIVE_CLASS" if neg_total == 0 else "METRICS_OK"
    return BinaryMetricsReport(
        sample_count=len(y_true),
        positive_count=pos_total,
        negative_count=neg_total,
        precision=precision,
        recall=recall,
        f1=f1,
        pr_auc=pr_auc,
        status_code=status,
    )
