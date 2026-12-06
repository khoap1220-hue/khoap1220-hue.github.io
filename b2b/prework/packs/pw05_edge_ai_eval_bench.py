#!/usr/bin/env python3
"""EdgeEvalBench & EdgeRuntime-Engine Cross-Runtime Evaluation Harness (`Edge AI Systems` UK).

Solves three systematic measurement biases when benchmarking compact propositional/logic-gate
models (`EdgeEvalBench` / `edge-runtime`) against quantized neural edge runtimes (`llama.cpp`,
`ONNXRuntime`, `CoreML`/`Metal` zero-copy `mmap`, `PyTorch`):

1. **True Resident Footprint Accounting (`mmap` Illusion Elimination)**:
   File-backed `mmap` or unified-memory `MTLBuffer(bytesNoCopy:)` runtimes often report small
   process `VmRSS` (`rss_bytes`) while pinning hundreds of megabytes of file-backed weight pages in
   the OS page cache (`unique_mmap_weights_bytes`). Conversely, shared libc/runtime `.so` pages
   (`shared_clean_bytes`) inflate naive RSS on tiny compiled logic-gate binaries.
   Exact integer accounting:
       `true_resident_bytes = rss_bytes + unique_mmap_weights_bytes - shared_clean_bytes`

2. **Exact Integer Microsecond Latency Percentiles (`0` IEEE-754 Float Drift)**:
   Computes `min_us`, `p50_us`, `p95_us`, `p99_us`, `max_us`, `mean_us_floor`, and `iqr_jitter_us`
   using pure integer nearest-rank ceiling indexing `(pct * n + 99) // 100 - 1`.

3. **Deterministic JSON Tool-Call Accuracy Scoring**:
   Canonicalizes structured arguments via RFC 8785 JCS so harmless key permutations score equal
   while type coercion errors (`"1"` vs `1`), missing required keys, duplicate JSON keys, or
   markdown wrapper hallucinations are deterministically penalized in basis points (`0..10_000`).
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

BPS_SCALE: int = 10_000
MMAP_ILLUSION_THRESHOLD_BPS: int = 2_000  # >= 20.00% of true footprint hidden from naive RSS


@dataclass(frozen=True)
class MemoryFootprintReport:
    rss_bytes: int
    unique_mmap_weights_bytes: int
    shared_clean_bytes: int
    true_resident_bytes: int
    unaccounted_mmap_bytes: int
    mmap_underreport_bps: int
    mmap_illusion_detected: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LatencyPercentilesUs:
    sample_count: int
    min_us: int
    p50_us: int
    p95_us: int
    p99_us: int
    max_us: int
    mean_us_floor: int
    iqr_jitter_us: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ToolCallEvalCase:
    case_id: str
    expected_tool: str
    expected_arguments: dict[str, Any]
    raw_prediction: str | dict[str, Any]
    required_arg_keys: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ToolCallCaseVerdict:
    case_id: str
    exact_match: bool
    json_valid: bool
    failure_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ToolCallAccuracyReport:
    total_cases: int
    json_valid_count: int
    exact_match_count: int
    json_valid_bps: int
    exact_match_bps: int
    verdicts: tuple[ToolCallCaseVerdict, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RuntimeBenchmarkInput:
    runtime_id: str
    rss_bytes: int
    unique_mmap_weights_bytes: int
    shared_clean_bytes: int
    latencies_us: Sequence[int]
    tool_eval_cases: Sequence[ToolCallEvalCase]


@dataclass(frozen=True)
class RuntimeBenchmarkSummary:
    runtime_id: str
    memory: MemoryFootprintReport
    latency: LatencyPercentilesUs
    accuracy: ToolCallAccuracyReport
    naive_rss_rank: int
    true_resident_rank: int
    rank_inversion_exposed: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _require_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be an exact int (not {type(value).__name__})")
    if value < 0:
        raise ValueError(f"{field_name} must be >= 0, got {value}")
    return value


def compute_true_resident_footprint(
    rss_bytes: int,
    unique_mmap_weights_bytes: int = 0,
    shared_clean_bytes: int = 0,
) -> MemoryFootprintReport:
    """Compute True Resident Footprint (`rss + unique_mmap_weights - shared_clean`) in exact bytes."""
    rss = _require_non_negative_int(rss_bytes, "rss_bytes")
    mmap_w = _require_non_negative_int(unique_mmap_weights_bytes, "unique_mmap_weights_bytes")
    shared_c = _require_non_negative_int(shared_clean_bytes, "shared_clean_bytes")

    if shared_c > rss + mmap_w:
        raise ValueError(
            f"shared_clean_bytes ({shared_c}) cannot exceed rss_bytes + unique_mmap_weights_bytes ({rss + mmap_w})"
        )

    true_resident = rss + mmap_w - shared_c
    unaccounted_mmap = max(0, true_resident - rss)
    underreport_bps = (unaccounted_mmap * BPS_SCALE) // true_resident if true_resident > 0 else 0

    return MemoryFootprintReport(
        rss_bytes=rss,
        unique_mmap_weights_bytes=mmap_w,
        shared_clean_bytes=shared_c,
        true_resident_bytes=true_resident,
        unaccounted_mmap_bytes=unaccounted_mmap,
        mmap_underreport_bps=underreport_bps,
        mmap_illusion_detected=(underreport_bps >= MMAP_ILLUSION_THRESHOLD_BPS),
    )


def _nearest_rank_percentile_int(sorted_samples: list[int], pct: int) -> int:
    """Compute exact integer nearest-rank percentile (`1 <= pct <= 100`) without float math."""
    if pct <= 0:
        return sorted_samples[0]
    if pct >= 100:
        return sorted_samples[-1]
    n = len(sorted_samples)
    rank_1based = (pct * n + 99) // 100
    idx = max(0, min(n - 1, rank_1based - 1))
    return sorted_samples[idx]


def compute_latency_percentiles_us(latencies_us: Sequence[int]) -> LatencyPercentilesUs:
    """Compute deterministic microsecond latency percentiles using pure integer math."""
    if not isinstance(latencies_us, Sequence) or isinstance(latencies_us, (str, bytes)):
        raise TypeError("latencies_us must be a non-empty sequence of non-negative ints")
    if len(latencies_us) == 0:
        raise ValueError("latencies_us cannot be empty")

    validated = [
        _require_non_negative_int(sample, f"latencies_us[{idx}]")
        for idx, sample in enumerate(latencies_us)
    ]
    ordered = sorted(validated)
    n = len(ordered)
    total_us = sum(ordered)

    p25 = _nearest_rank_percentile_int(ordered, 25)
    p50 = _nearest_rank_percentile_int(ordered, 50)
    p75 = _nearest_rank_percentile_int(ordered, 75)
    p95 = _nearest_rank_percentile_int(ordered, 95)
    p99 = _nearest_rank_percentile_int(ordered, 99)

    return LatencyPercentilesUs(
        sample_count=n,
        min_us=ordered[0],
        p50_us=p50,
        p95_us=p95,
        p99_us=p99,
        max_us=ordered[-1],
        mean_us_floor=total_us // n,
        iqr_jitter_us=p75 - p25,
    )


def _jcs_string(value: str) -> str:
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError(f"Lone UTF-16 surrogate U+{code:04X}")
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif code == 0x08:
            out.append("\\b")
        elif code == 0x09:
            out.append("\\t")
        elif code == 0x0A:
            out.append("\\n")
        elif code == 0x0C:
            out.append("\\f")
        elif code == 0x0D:
            out.append("\\r")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _jcs_float(value: float) -> str:
    if math.isnan(value) or math.isinf(value):
        raise ValueError("NaN/Infinity forbidden in canonical JSON")
    if value == 0.0:
        return "0"
    sign = "-" if value < 0.0 else ""
    dec = Decimal(repr(abs(value))).normalize()
    _, digit_tuple, exponent = dec.as_tuple()
    digits = "".join(str(d) for d in digit_tuple) or "0"
    k = len(digits)
    n = int(exponent) + k
    if k <= n <= 21:
        body = digits + ("0" * (n - k))
    elif 0 < n <= 21:
        body = f"{digits[:n]}.{digits[n:]}"
    elif -6 < n <= 0:
        body = f"0.{'0' * (-n)}{digits}"
    else:
        mantissa = digits if k == 1 else f"{digits[0]}.{digits[1:]}"
        exp_val = n - 1
        exp_sign = "+" if exp_val >= 0 else "-"
        body = f"{mantissa}e{exp_sign}{abs(exp_val)}"
    return f"{sign}{body}"


def _canonical_json(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _jcs_float(value)
    if isinstance(value, str):
        return _jcs_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda kv: str(kv[0]).encode("utf-16-be"))
        return "{" + ",".join(f"{_jcs_string(str(k))}:{_canonical_json(v)}" for k, v in items) + "}"
    raise TypeError(f"Unsupported JSON value type: {type(value).__name__}")


def _strict_loads_no_dup_keys(raw_text: str) -> Any:
    def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"Duplicate JSON key: {k!r}")
            out[k] = v
        return out

    def _reject_nan(token: str) -> Any:
        raise ValueError(f"Non-standard JSON constant forbidden: {token!r}")

    return json.loads(raw_text, object_pairs_hook=_no_dups, parse_constant=_reject_nan)


def score_tool_call_predictions(cases: Sequence[ToolCallEvalCase]) -> ToolCallAccuracyReport:
    """Deterministically score structured tool-call predictions in integer basis points."""
    if not cases:
        raise ValueError("cases must contain at least one ToolCallEvalCase")

    verdicts: list[ToolCallCaseVerdict] = []
    json_valid_count = 0
    exact_match_count = 0

    for case in cases:
        parsed_obj: Any
        if isinstance(case.raw_prediction, str):
            try:
                parsed_obj = _strict_loads_no_dup_keys(case.raw_prediction)
            except Exception:  # noqa: BLE001
                verdicts.append(
                    ToolCallCaseVerdict(
                        case_id=case.case_id,
                        exact_match=False,
                        json_valid=False,
                        failure_code="MALFORMED_JSON",
                    )
                )
                continue
        elif isinstance(case.raw_prediction, dict):
            parsed_obj = case.raw_prediction
        else:
            verdicts.append(
                ToolCallCaseVerdict(
                    case_id=case.case_id,
                    exact_match=False,
                    json_valid=False,
                    failure_code="MALFORMED_JSON",
                )
            )
            continue

        if not isinstance(parsed_obj, dict):
            verdicts.append(
                ToolCallCaseVerdict(
                    case_id=case.case_id,
                    exact_match=False,
                    json_valid=False,
                    failure_code="ROOT_NOT_OBJECT",
                )
            )
            continue

        pred_tool = parsed_obj.get("name") if "name" in parsed_obj else parsed_obj.get("tool")
        raw_args = parsed_obj.get("arguments")
        if isinstance(raw_args, str):
            try:
                pred_args = _strict_loads_no_dup_keys(raw_args)
            except Exception:  # noqa: BLE001
                verdicts.append(
                    ToolCallCaseVerdict(
                        case_id=case.case_id,
                        exact_match=False,
                        json_valid=False,
                        failure_code="MALFORMED_ARGUMENTS_JSON",
                    )
                )
                continue
        else:
            pred_args = raw_args

        if not isinstance(pred_tool, str) or not isinstance(pred_args, dict):
            verdicts.append(
                ToolCallCaseVerdict(
                    case_id=case.case_id,
                    exact_match=False,
                    json_valid=False,
                    failure_code="INVALID_TOOL_CALL_ENVELOPE",
                )
            )
            continue

        json_valid_count += 1

        if pred_tool != case.expected_tool:
            verdicts.append(
                ToolCallCaseVerdict(
                    case_id=case.case_id,
                    exact_match=False,
                    json_valid=True,
                    failure_code="TOOL_NAME_MISMATCH",
                )
            )
            continue

        missing_req = [req for req in case.required_arg_keys if req not in pred_args]
        if missing_req:
            verdicts.append(
                ToolCallCaseVerdict(
                    case_id=case.case_id,
                    exact_match=False,
                    json_valid=True,
                    failure_code="MISSING_REQUIRED_KEYS",
                )
            )
            continue

        try:
            canon_expected = _canonical_json(case.expected_arguments)
            canon_pred = _canonical_json(pred_args)
        except (TypeError, ValueError):
            verdicts.append(
                ToolCallCaseVerdict(
                    case_id=case.case_id,
                    exact_match=False,
                    json_valid=False,
                    failure_code="NON_CANONICAL_JSON_VALUE",
                )
            )
            json_valid_count -= 1
            continue

        if canon_pred != canon_expected:
            verdicts.append(
                ToolCallCaseVerdict(
                    case_id=case.case_id,
                    exact_match=False,
                    json_valid=True,
                    failure_code="ARGUMENT_VALUE_MISMATCH",
                )
            )
            continue

        exact_match_count += 1
        verdicts.append(
            ToolCallCaseVerdict(
                case_id=case.case_id,
                exact_match=True,
                json_valid=True,
                failure_code="OK",
            )
        )

    total = len(cases)
    return ToolCallAccuracyReport(
        total_cases=total,
        json_valid_count=json_valid_count,
        exact_match_count=exact_match_count,
        json_valid_bps=(json_valid_count * BPS_SCALE) // total,
        exact_match_bps=(exact_match_count * BPS_SCALE) // total,
        verdicts=tuple(verdicts),
    )


def compare_runtime_benchmarks(
    runtimes: Sequence[RuntimeBenchmarkInput],
) -> tuple[RuntimeBenchmarkSummary, ...]:
    """Compare multiple model runtimes apples-to-apples by True Resident Footprint, p99_us, and accuracy."""
    if not runtimes:
        raise ValueError("runtimes must contain at least one RuntimeBenchmarkInput")

    seen_ids: set[str] = set()
    evaluated: list[tuple[str, MemoryFootprintReport, LatencyPercentilesUs, ToolCallAccuracyReport]] = []
    for rt in runtimes:
        if rt.runtime_id in seen_ids:
            raise ValueError(f"Duplicate runtime_id: {rt.runtime_id!r}")
        seen_ids.add(rt.runtime_id)
        mem = compute_true_resident_footprint(
            rss_bytes=rt.rss_bytes,
            unique_mmap_weights_bytes=rt.unique_mmap_weights_bytes,
            shared_clean_bytes=rt.shared_clean_bytes,
        )
        lat = compute_latency_percentiles_us(rt.latencies_us)
        acc = score_tool_call_predictions(rt.tool_eval_cases)
        evaluated.append((rt.runtime_id, mem, lat, acc))

    by_naive_rss = sorted(evaluated, key=lambda item: (item[1].rss_bytes, item[2].p99_us, item[0]))
    naive_rank_map = {item[0]: idx + 1 for idx, item in enumerate(by_naive_rss)}

    by_true_resident = sorted(
        evaluated,
        key=lambda item: (item[1].true_resident_bytes, item[2].p99_us, -item[3].exact_match_bps, item[0]),
    )

    summaries: list[RuntimeBenchmarkSummary] = []
    for idx, (rt_id, mem, lat, acc) in enumerate(by_true_resident):
        true_rank = idx + 1
        naive_rank = naive_rank_map[rt_id]
        summaries.append(
            RuntimeBenchmarkSummary(
                runtime_id=rt_id,
                memory=mem,
                latency=lat,
                accuracy=acc,
                naive_rss_rank=naive_rank,
                true_resident_rank=true_rank,
                rank_inversion_exposed=(naive_rank != true_rank),
            )
        )
    return tuple(summaries)
