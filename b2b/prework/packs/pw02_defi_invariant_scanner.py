#!/usr/bin/env python3
"""DeFi Protocol Static AST & Exact-Integer Invariant Scanner (`defi_invariant_scanner.py`).

Clean-room Python 3.12 (`stdlib`-only, `0` IEEE-754 floats) vulnerability scanner for
DeFi vault, AMM, lending, and oracle Python reference models / differential fuzzing specs:

1. `scan_protocol_python_model`:
   Static `ast` analyzer detecting:
   - `SPEC_CLASS_09`: IEEE-754 `float` literals (including `1e18` scientific notation losing
     1-wei precision above `2^53`), `float(...)` casts, Python `/` true division in token/fee
     math, `1 / price` or `1 // price` inversion collapse, and negative slippage bounds or
     unguarded `slippage_bps` parameters.
   - `SPEC_CLASS_10`: Look-ahead time-series indexing (`candles[i + 1]`, `prices[t + 1]`) and
     `float('inf')` / `float('nan')` returns on depleted margin/equity.
   - `SPEC_CLASS_11`: Static or zero replay nonces (`nonce = 0`, `{"nonce": 0}`, static seeds).

2. `audit_vault_rounding_invariants`:
   Exact-integer (`Z`) prober for ERC-4626 vaults verifying:
   - Floor/ceiling Galois connections across `(convert_to_shares, preview_mint)` and
     `(convert_to_assets, preview_withdraw)` plus atomic `deposit -> redeem` arbitrage bounds.
   - 1-wei first-depositor + `10**18` donation inflation griefing/theft vs OpenZeppelin-style
     virtual shares / decimals-offset hardening.
   - Sub-quantum dust fee truncation leaks (`(amount * fee_bps) // 10_000 == 0` multicall bypass).

3. `audit_oracle_scaling_invariant`:
   Exact-integer cross-decimal conservation & price-inversion precision collapse verifier.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Literal

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

BPS_DENOMINATOR: int = 10_000
WAD: int = 10**18
NS_PER_MS: int = 1_000_000
MAX_SAFE_DECIMALS: int = 36

Severity = Literal["CRITICAL", "HIGH", "MEDIUM"]
VaultFn = Callable[[int, int, int], int]

_TIME_SERIES_CONTAINERS: frozenset[str] = frozenset(
    {
        "bars",
        "blocks",
        "candles",
        "checkpoints",
        "feed",
        "feeds",
        "history",
        "klines",
        "observations",
        "ohlc",
        "ohlcv",
        "oracles",
        "prices",
        "quotes",
        "rates",
        "returns",
        "samples",
        "series",
        "snapshots",
        "ticks",
    }
)

_PRICE_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "answer",
        "exchange_rate",
        "mark_price",
        "oracle_price",
        "price",
        "price_raw",
        "price_wad",
        "quote_price",
        "rate",
        "spot_price",
        "twap",
    }
)


def _require_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an exact int (0 floats permitted), got {type(value).__name__}")
    return value


def ceil_div(numerator: int, denominator: int) -> int:
    """Exact integer ceiling division `ceil(numerator / denominator)` for `numerator >= 0, denominator > 0`."""
    num = _require_int(numerator, "numerator")
    den = _require_int(denominator, "denominator")
    if num < 0:
        raise ValueError(f"numerator must be >= 0, got {num}")
    if den <= 0:
        raise ValueError(f"denominator must be > 0, got {den}")
    if num == 0:
        return 0
    return (num + den - 1) // den


@dataclass(frozen=True, slots=True)
class InvariantFinding:
    """Structured static or dynamic conservation violation with deterministic witness."""

    rule_id: str
    spec_class: str
    severity: Severity
    location: str
    symbol: str
    summary: str
    remediation: str
    witness: dict[str, int | str]


@dataclass(frozen=True, slots=True)
class ERC4626Model:
    """Stateless exact-integer ERC-4626 vault specification `(amount_or_shares, total_assets, total_supply) -> int`."""

    name: str
    convert_to_shares: VaultFn
    convert_to_assets: VaultFn
    preview_deposit: VaultFn
    preview_mint: VaultFn
    preview_withdraw: VaultFn
    preview_redeem: VaultFn


@dataclass(frozen=True, slots=True)
class VaultAuditReport:
    """Summary and witness list from `audit_vault_rounding_invariants`."""

    vault_name: str
    passed: bool
    probes_executed: int
    findings: tuple[InvariantFinding, ...]


@dataclass(frozen=True, slots=True)
class OracleAuditReport:
    """Summary and witness list from `audit_oracle_scaling_invariant`."""

    passed: bool
    base_decimals: int
    quote_decimals: int
    oracle_decimals: int
    canonical_numerator_scale: int
    canonical_denominator_scale: int
    probes_executed: int
    findings: tuple[InvariantFinding, ...]


# ---------------------------------------------------------------------------
# 1. Static AST Protocol Specification Scanner (`scan_protocol_python_model`)
# ---------------------------------------------------------------------------
def _extract_negative_int_literal(node: ast.AST) -> int | None:
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, int)
        and not isinstance(node.operand.value, bool)
        and node.operand.value > 0
    ):
        return -node.operand.value
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
        and node.value < 0
    ):
        return node.value
    return None


def _extract_positive_int_literal(node: ast.AST) -> int | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, int)
        and not isinstance(node.value, bool)
        and node.value > 0
    ):
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.UAdd)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, int)
        and not isinstance(node.operand.value, bool)
        and node.operand.value > 0
    ):
        return node.operand.value
    return None


def _subtree_mentions_price(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id.lower() in _PRICE_IDENTIFIERS:
            return True
        if isinstance(child, ast.Attribute) and child.attr.lower() in _PRICE_IDENTIFIERS:
            return True
    return False


def _is_slippage_identifier(name: str) -> bool:
    low = name.lower()
    return "slippage" in low


def _is_nonce_or_static_seed_identifier(name: str) -> bool:
    low = name.lower()
    if low == "nonce" or low.endswith("_nonce") or low.startswith("nonce_"):
        return True
    if "static" in low and ("seed" in low or "nonce" in low or "salt" in low):
        return True
    return False


def _function_has_non_negative_guard(func_node: ast.FunctionDef | ast.AsyncFunctionDef, param_name: str) -> bool:
    """Return True if `func_node` guards `param_name` against `< 0` via Compare or `max(0, param_name)`."""
    for child in ast.walk(func_node):
        if isinstance(child, ast.Compare):
            operands = [child.left, *child.comparators]
            names_in_cmp = {op.id for op in operands if isinstance(op, ast.Name)}
            if param_name not in names_in_cmp:
                continue
            has_zero_bound = any(
                isinstance(op, ast.Constant)
                and isinstance(op.value, int)
                and not isinstance(op.value, bool)
                and op.value == 0
                for op in operands
            )
            if has_zero_bound:
                return True
        elif isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == "max":
            arg_names = {a.id for a in child.args if isinstance(a, ast.Name)}
            has_zero_arg = any(
                isinstance(a, ast.Constant)
                and isinstance(a.value, int)
                and not isinstance(a.value, bool)
                and a.value == 0
                for a in child.args
            )
            if param_name in arg_names and has_zero_arg:
                return True
    return False


def _function_uses_name_in_arithmetic(func_node: ast.FunctionDef | ast.AsyncFunctionDef, param_name: str) -> bool:
    for child in ast.walk(func_node):
        if isinstance(child, ast.BinOp):
            for sub in ast.walk(child):
                if isinstance(sub, ast.Name) and sub.id == param_name:
                    return True
    return False


def _class_mutates_attribute(class_node: ast.ClassDef, attr_name: str) -> bool:
    for child in ast.walk(class_node):
        if isinstance(child, ast.AugAssign) and isinstance(child.target, ast.Attribute):
            if child.target.attr == attr_name:
                return True
        if isinstance(child, ast.Assign):
            for tgt in child.targets:
                if isinstance(tgt, ast.Attribute) and tgt.attr == attr_name and isinstance(child.value, ast.BinOp):
                    return True
    return False


class _ProtocolModelAstScanner(ast.NodeVisitor):
    def __init__(self, filename: str) -> None:
        self._filename = filename
        self._scope_stack: list[str] = []
        self._class_stack: list[ast.ClassDef] = []
        self.findings: list[InvariantFinding] = []

    @property
    def _current_symbol(self) -> str:
        return ".".join(self._scope_stack) if self._scope_stack else "<module>"

    def _loc(self, node: ast.AST) -> str:
        lineno = getattr(node, "lineno", 1)
        col = getattr(node, "col_offset", 0)
        return f"{self._filename}:{lineno}:{col}"

    def _emit(
        self,
        *,
        node: ast.AST,
        rule_id: str,
        spec_class: str,
        severity: Severity,
        summary: str,
        remediation: str,
        witness: dict[str, int | str],
    ) -> None:
        self.findings.append(
            InvariantFinding(
                rule_id=rule_id,
                spec_class=spec_class,
                severity=severity,
                location=self._loc(node),
                symbol=self._current_symbol,
                summary=summary,
                remediation=remediation,
                witness=witness,
            )
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope_stack.append(node.name)
        self._class_stack.append(node)
        self.generic_visit(node)
        self._class_stack.pop()
        self._scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_like(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function_like(node)

    def _visit_function_like(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._scope_stack.append(node.name)
        self._inspect_function_signature(node)
        self.generic_visit(node)
        self._scope_stack.pop()

    def _inspect_function_signature(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        all_args = list(node.args.posonlyargs) + list(node.args.args)
        num_defaults = len(node.args.defaults)
        default_pairs: list[tuple[ast.arg, ast.AST]] = []
        if num_defaults > 0:
            for arg_node, def_node in zip(all_args[-num_defaults:], node.args.defaults, strict=True):
                default_pairs.append((arg_node, def_node))
        for kw_arg, kw_def in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True):
            if kw_def is not None:
                default_pairs.append((kw_arg, kw_def))

        flagged_slippage_params: set[str] = set()
        for arg_node, def_node in default_pairs:
            if _is_slippage_identifier(arg_node.arg):
                neg_val = _extract_negative_int_literal(def_node)
                if neg_val is not None:
                    flagged_slippage_params.add(arg_node.arg)
                    self._emit(
                        node=arg_node,
                        rule_id="AST_NEGATIVE_SLIPPAGE_HAZARD",
                        spec_class="SPEC_CLASS_09",
                        severity="CRITICAL",
                        summary=f"Parameter '{arg_node.arg}' defaults to negative slippage ({neg_val} bps).",
                        remediation="Default slippage_bps to >= 0 and reject slippage_bps < 0 before execution.",
                        witness={"param": arg_node.arg, "default_bps": neg_val},
                    )
            if _is_nonce_or_static_seed_identifier(arg_node.arg):
                if (
                    isinstance(def_node, ast.Constant)
                    and isinstance(def_node.value, int)
                    and not isinstance(def_node.value, bool)
                ):
                    self._emit(
                        node=arg_node,
                        rule_id="AST_STATIC_OR_ZERO_NONCE",
                        spec_class="SPEC_CLASS_11",
                        severity="HIGH",
                        summary=f"Parameter '{arg_node.arg}' defaults to static integer nonce ({def_node.value}).",
                        remediation="Require explicit per-account monotonic nonce or cryptographic domain-separated nonce.",
                        witness={"param": arg_node.arg, "static_nonce": def_node.value},
                    )

        for arg_node in [*all_args, *node.args.kwonlyargs]:
            if arg_node.arg in flagged_slippage_params:
                continue
            if _is_slippage_identifier(arg_node.arg) and _function_uses_name_in_arithmetic(node, arg_node.arg):
                if not _function_has_non_negative_guard(node, arg_node.arg):
                    self._emit(
                        node=arg_node,
                        rule_id="AST_NEGATIVE_SLIPPAGE_HAZARD",
                        spec_class="SPEC_CLASS_09",
                        severity="HIGH",
                        summary=(
                            f"Parameter '{arg_node.arg}' enters arithmetic without a `>= 0` / `< 0` boundary guard."
                        ),
                        remediation=f"Enforce `if {arg_node.arg} < 0: raise ValueError(...)` prior to amount calculation.",
                        witness={"param": arg_node.arg},
                    )

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, float):
            self._emit(
                node=node,
                rule_id="AST_FLOAT_FINANCIAL_ARITHMETIC",
                spec_class="SPEC_CLASS_09",
                severity="CRITICAL",
                summary=(
                    f"IEEE-754 float literal `{repr(node.value)}` loses exact wei/share precision above 2^53."
                ),
                remediation="Replace float literals (`0.003`, `1e18`) with exact integer basis points or `10**18`.",
                witness={"float_repr": repr(node.value)},
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id == "float":
            arg_str = ""
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                arg_str = node.args[0].value.strip().lower()
            if arg_str in {"inf", "+inf", "-inf", "infinity", "-infinity", "nan"}:
                self._emit(
                    node=node,
                    rule_id="AST_NON_FINITE_FLOAT_SENTINEL",
                    spec_class="SPEC_CLASS_10",
                    severity="CRITICAL",
                    summary=f"Non-finite sentinel `float({arg_str!r})` corrupts margin/leverage/solvency bounds.",
                    remediation="Raise a typed solvency/margin exception or clamp to explicit `max_leverage_bps`.",
                    witness={"sentinel": arg_str},
                )
            else:
                self._emit(
                    node=node,
                    rule_id="AST_FLOAT_FINANCIAL_ARITHMETIC",
                    spec_class="SPEC_CLASS_09",
                    severity="CRITICAL",
                    summary="Explicit `float(...)` cast introduces IEEE-754 rounding drift in protocol accounting.",
                    remediation="Maintain fixed-point `int` representation (wei / bps / WAD) end-to-end.",
                    witness={"call": "float(...)"},
                )

        for kw in node.keywords:
            if kw.arg and _is_slippage_identifier(kw.arg):
                neg_val = _extract_negative_int_literal(kw.value)
                if neg_val is not None:
                    self._emit(
                        node=kw,
                        rule_id="AST_NEGATIVE_SLIPPAGE_HAZARD",
                        spec_class="SPEC_CLASS_09",
                        severity="CRITICAL",
                        summary=f"Call passes negative slippage `{kw.arg}={neg_val}`.",
                        remediation="Pass non-negative slippage in `[0, 10_000]` bps.",
                        witness={"keyword": kw.arg, "value_bps": neg_val},
                    )
            if kw.arg and _is_nonce_or_static_seed_identifier(kw.arg):
                if (
                    isinstance(kw.value, ast.Constant)
                    and isinstance(kw.value.value, int)
                    and not isinstance(kw.value.value, bool)
                ):
                    self._emit(
                        node=kw,
                        rule_id="AST_STATIC_OR_ZERO_NONCE",
                        spec_class="SPEC_CLASS_11",
                        severity="HIGH",
                        summary=f"Call hardcodes static nonce `{kw.arg}={kw.value.value}` enabling replay.",
                        remediation="Bind call nonce to monotonic account/channel sequence state.",
                        witness={"keyword": kw.arg, "static_nonce": kw.value.value},
                    )
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, ast.Div):
            is_one_num = (
                isinstance(node.left, ast.Constant)
                and isinstance(node.left.value, int)
                and not isinstance(node.left.value, bool)
                and node.left.value == 1
            )
            if is_one_num and _subtree_mentions_price(node.right):
                self._emit(
                    node=node,
                    rule_id="AST_ORACLE_PRICE_INVERSION_COLLAPSE",
                    spec_class="SPEC_CLASS_09",
                    severity="CRITICAL",
                    summary="Float price inversion `1 / price` suffers IEEE-754 drift and scale loss.",
                    remediation="Cross-multiply directly by `10**(base_decimals + oracle_decimals)` and floor-divide by `price_raw`.",
                    witness={"operator": "/"},
                )
            else:
                self._emit(
                    node=node,
                    rule_id="AST_FLOAT_FINANCIAL_ARITHMETIC",
                    spec_class="SPEC_CLASS_09",
                    severity="CRITICAL",
                    summary="True division `/` coerces integer token/fee operands to IEEE-754 `float`.",
                    remediation="Use exact integer floor division `//` or `ceil_div(num, den)` after scaling.",
                    witness={"operator": "/"},
                )
        elif isinstance(node.op, ast.FloorDiv):
            if (
                isinstance(node.left, ast.Constant)
                and isinstance(node.left.value, int)
                and not isinstance(node.left.value, bool)
                and node.left.value == 1
                and _subtree_mentions_price(node.right)
            ):
                self._emit(
                    node=node,
                    rule_id="AST_ORACLE_PRICE_INVERSION_COLLAPSE",
                    spec_class="SPEC_CLASS_09",
                    severity="CRITICAL",
                    summary="Unscaled integer inversion `1 // price` truncates to `0` for all `price > 1`.",
                    remediation="Avoid intermediate inversion; divide scaled quote product directly by `price_raw`.",
                    witness={"operator": "//", "numerator": 1},
                )
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._check_assignment_targets(node.targets, node.value, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._check_assignment_targets([node.target], node.value, node)
        self.generic_visit(node)

    def _check_assignment_targets(self, targets: Sequence[ast.AST], value: ast.AST, parent_node: ast.AST) -> None:
        for tgt in targets:
            ident: str | None = None
            is_self_attr = False
            if isinstance(tgt, ast.Name):
                ident = tgt.id
            elif isinstance(tgt, ast.Attribute):
                ident = tgt.attr
                if isinstance(tgt.value, ast.Name) and tgt.value.id == "self":
                    is_self_attr = True

            if ident is None:
                continue

            if _is_slippage_identifier(ident):
                neg_val = _extract_negative_int_literal(value)
                if neg_val is not None:
                    self._emit(
                        node=parent_node,
                        rule_id="AST_NEGATIVE_SLIPPAGE_HAZARD",
                        spec_class="SPEC_CLASS_09",
                        severity="CRITICAL",
                        summary=f"Assignment sets `{ident} = {neg_val}` (negative slippage).",
                        remediation="Reject negative slippage; constrain `0 <= slippage_bps <= max_slippage_bps`.",
                        witness={"target": ident, "value_bps": neg_val},
                    )

            if _is_nonce_or_static_seed_identifier(ident):
                if (
                    isinstance(value, ast.Constant)
                    and isinstance(value.value, int)
                    and not isinstance(value.value, bool)
                ):
                    in_init_counter = (
                        is_self_attr
                        and bool(self._scope_stack)
                        and self._scope_stack[-1] == "__init__"
                        and bool(self._class_stack)
                        and _class_mutates_attribute(self._class_stack[-1], ident)
                    )
                    if not in_init_counter:
                        self._emit(
                            node=parent_node,
                            rule_id="AST_STATIC_OR_ZERO_NONCE",
                            spec_class="SPEC_CLASS_11",
                            severity="CRITICAL" if value.value == 0 else "HIGH",
                            summary=(
                                f"Static constant `{ident} = {value.value}` creates deterministic replay / Sybil surface."
                            ),
                            remediation="Derive nonces from monotonically incremented persistent state per signer/chain.",
                            witness={"target": ident, "constant_value": value.value},
                        )

    def visit_Dict(self, node: ast.Dict) -> None:
        for k_node, v_node in zip(node.keys, node.values, strict=True):
            if (
                isinstance(k_node, ast.Constant)
                and isinstance(k_node.value, str)
                and _is_nonce_or_static_seed_identifier(k_node.value)
                and isinstance(v_node, ast.Constant)
                and isinstance(v_node.value, int)
                and not isinstance(v_node.value, bool)
            ):
                self._emit(
                    node=k_node,
                    rule_id="AST_STATIC_OR_ZERO_NONCE",
                    spec_class="SPEC_CLASS_11",
                    severity="CRITICAL" if v_node.value == 0 else "HIGH",
                    summary=f"Payload dictionary hardcodes `'{k_node.value}': {v_node.value}`.",
                    remediation="Populate payload nonce dynamically from sequential state before signing.",
                    witness={"dict_key": k_node.value, "constant_value": v_node.value},
                )
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        operands = [node.left, *node.comparators]
        slippage_names = [op.id for op in operands if isinstance(op, ast.Name) and _is_slippage_identifier(op.id)]
        if slippage_names:
            for op in operands:
                neg_val = _extract_negative_int_literal(op)
                if neg_val is not None:
                    self._emit(
                        node=node,
                        rule_id="AST_NEGATIVE_SLIPPAGE_HAZARD",
                        spec_class="SPEC_CLASS_09",
                        severity="HIGH",
                        summary=f"Guard compares `{slippage_names[0]}` against negative bound `{neg_val}`.",
                        remediation="Enforce strict `slippage_bps >= 0` lower bound.",
                        witness={"ident": slippage_names[0], "negative_bound": neg_val},
                    )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        container_name = self._extract_container_name(node.value)
        is_series = container_name is not None and container_name.lower() in _TIME_SERIES_CONTAINERS

        for idx_expr in self._iter_slice_expressions(node.slice):
            lookahead = self._detect_positive_index_offset(idx_expr, allow_any_container=not isinstance(node.slice, ast.Slice))
            if lookahead is not None:
                base_var, step_desc = lookahead
                if is_series or base_var.lower() in {"i", "t", "k", "idx", "step", "bar_idx", "tick_idx", "block_idx"}:
                    self._emit(
                        node=node,
                        rule_id="AST_LOOKAHEAD_INDEX_LEAK",
                        spec_class="SPEC_CLASS_10",
                        severity="CRITICAL",
                        summary=(
                            f"Look-ahead subscript `{container_name or '<seq>'}[{base_var} + {step_desc}]` "
                            "reads future state unavailable at decision step."
                        ),
                        remediation=f"Restrict causal logic at step `{base_var}` to indices `<= {base_var}`.",
                        witness={"container": container_name or "<expr>", "index_var": base_var, "offset": step_desc},
                    )
        self.generic_visit(node)

    @staticmethod
    def _extract_container_name(node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return None

    @staticmethod
    def _iter_slice_expressions(slice_node: ast.AST) -> list[ast.AST]:
        if isinstance(slice_node, ast.Slice):
            return [x for x in (slice_node.lower, slice_node.upper) if x is not None]
        if isinstance(slice_node, ast.Tuple):
            return list(slice_node.elts)
        return [slice_node]

    @staticmethod
    def _detect_positive_index_offset(expr: ast.AST, *, allow_any_container: bool) -> tuple[str, int | str] | None:
        if not isinstance(expr, ast.BinOp) or not isinstance(expr.op, ast.Add):
            return None
        if isinstance(expr.left, ast.Name):
            pos = _extract_positive_int_literal(expr.right)
            if pos is not None:
                return expr.left.id, pos
            if allow_any_container and isinstance(expr.right, ast.Name) and "lookahead" in expr.right.id.lower():
                return expr.left.id, expr.right.id
        if isinstance(expr.right, ast.Name):
            pos = _extract_positive_int_literal(expr.left)
            if pos is not None:
                return expr.right.id, pos
        return None


def scan_protocol_python_model(
    source_code: str,
    *,
    filename: str = "<protocol_model>",
) -> list[InvariantFinding]:
    """Parse `source_code` with Python `ast` and detect DeFi precision/spec hazards (`SPEC_CLASS_09..11`)."""
    tree = ast.parse(source_code, filename=filename)
    scanner = _ProtocolModelAstScanner(filename=filename)
    scanner.visit(tree)
    return scanner.findings


# ---------------------------------------------------------------------------
# 2. ERC-4626 Exact-Integer Rounding, Inflation & Fee-Truncation Prober
# ---------------------------------------------------------------------------
def build_vulnerable_erc4626_model() -> ERC4626Model:
    """Reference ERC-4626 vault with 0 virtual offset and wrong floor rounding on `mint`/`withdraw`."""

    def convert_to_shares(assets: int, total_assets: int, total_supply: int) -> int:
        if total_supply == 0 or total_assets == 0:
            return assets
        return (assets * total_supply) // total_assets

    def convert_to_assets(shares: int, total_assets: int, total_supply: int) -> int:
        if total_supply == 0:
            return shares
        return (shares * total_assets) // total_supply

    def preview_mint_wrong_floor(shares: int, total_assets: int, total_supply: int) -> int:
        if total_supply == 0:
            return shares
        return (shares * total_assets) // total_supply

    def preview_withdraw_wrong_floor(assets: int, total_assets: int, total_supply: int) -> int:
        if total_supply == 0 or total_assets == 0:
            return assets
        return (assets * total_supply) // total_assets

    return ERC4626Model(
        name="vulnerable_naive_erc4626",
        convert_to_shares=convert_to_shares,
        convert_to_assets=convert_to_assets,
        preview_deposit=convert_to_shares,
        preview_mint=preview_mint_wrong_floor,
        preview_withdraw=preview_withdraw_wrong_floor,
        preview_redeem=convert_to_assets,
    )


def build_hardened_erc4626_model(
    *,
    decimals_offset: int = 6,
    entry_fee_bps: int = 0,
    exit_fee_bps: int = 0,
) -> ERC4626Model:
    """Reference OpenZeppelin-v5-style ERC-4626 vault with virtual shares (`10**offset`) + ceiling fees."""
    offset = _require_int(decimals_offset, "decimals_offset")
    in_bps = _require_int(entry_fee_bps, "entry_fee_bps")
    out_bps = _require_int(exit_fee_bps, "exit_fee_bps")
    if offset < 0 or offset > 18:
        raise ValueError("decimals_offset must be in [0, 18]")
    if not (0 <= in_bps < BPS_DENOMINATOR) or not (0 <= out_bps < BPS_DENOMINATOR):
        raise ValueError("fee_bps must be in [0, 9999]")

    virtual_shares: int = 10**offset
    virtual_assets: int = 1

    def convert_to_shares(assets: int, total_assets: int, total_supply: int) -> int:
        a = _require_int(assets, "assets")
        ta = _require_int(total_assets, "total_assets")
        ts = _require_int(total_supply, "total_supply")
        return (a * (ts + virtual_shares)) // (ta + virtual_assets)

    def convert_to_assets(shares: int, total_assets: int, total_supply: int) -> int:
        s = _require_int(shares, "shares")
        ta = _require_int(total_assets, "total_assets")
        ts = _require_int(total_supply, "total_supply")
        return (s * (ta + virtual_assets)) // (ts + virtual_shares)

    def preview_deposit(assets: int, total_assets: int, total_supply: int) -> int:
        a = _require_int(assets, "assets")
        fee = ceil_div(a * in_bps, BPS_DENOMINATOR) if in_bps > 0 and a > 0 else 0
        return convert_to_shares(a - fee, total_assets, total_supply)

    def preview_mint(shares: int, total_assets: int, total_supply: int) -> int:
        s = _require_int(shares, "shares")
        ta = _require_int(total_assets, "total_assets")
        ts = _require_int(total_supply, "total_supply")
        raw_assets = ceil_div(s * (ta + virtual_assets), ts + virtual_shares)
        if in_bps == 0 or raw_assets == 0:
            return raw_assets
        fee = ceil_div(raw_assets * in_bps, BPS_DENOMINATOR - in_bps)
        return raw_assets + fee

    def preview_redeem(shares: int, total_assets: int, total_supply: int) -> int:
        gross_assets = convert_to_assets(shares, total_assets, total_supply)
        if out_bps == 0 or gross_assets == 0:
            return gross_assets
        fee = ceil_div(gross_assets * out_bps, BPS_DENOMINATOR)
        return gross_assets - fee

    def preview_withdraw(assets: int, total_assets: int, total_supply: int) -> int:
        a = _require_int(assets, "assets")
        ta = _require_int(total_assets, "total_assets")
        ts = _require_int(total_supply, "total_supply")
        if a == 0:
            return 0
        gross_assets = a + ceil_div(a * out_bps, BPS_DENOMINATOR - out_bps) if out_bps > 0 else a
        return ceil_div(gross_assets * (ts + virtual_shares), ta + virtual_assets)

    return ERC4626Model(
        name=f"hardened_erc4626_offset_{offset}",
        convert_to_shares=convert_to_shares,
        convert_to_assets=convert_to_assets,
        preview_deposit=preview_deposit,
        preview_mint=preview_mint,
        preview_withdraw=preview_withdraw,
        preview_redeem=preview_redeem,
    )


def audit_vault_rounding_invariants(
    vault: ERC4626Model | None = None,
    *,
    vault_name: str = "custom_erc4626_vault",
    convert_to_shares: VaultFn | None = None,
    convert_to_assets: VaultFn | None = None,
    preview_deposit: VaultFn | None = None,
    preview_mint: VaultFn | None = None,
    preview_withdraw: VaultFn | None = None,
    preview_redeem: VaultFn | None = None,
    expected_entry_fee_bps: int = 0,
    expected_exit_fee_bps: int = 0,
    max_victim_inflation_loss_bps: int = 100,
) -> VaultAuditReport:
    """Audit an ERC-4626 model across exact-integer rounding, 1-wei donation, and fee-dust matrices."""
    in_fee_bps = _require_int(expected_entry_fee_bps, "expected_entry_fee_bps")
    out_fee_bps = _require_int(expected_exit_fee_bps, "expected_exit_fee_bps")
    max_loss_bps = _require_int(max_victim_inflation_loss_bps, "max_victim_inflation_loss_bps")

    if vault is not None:
        model = vault
    else:
        if convert_to_shares is None or convert_to_assets is None:
            raise ValueError("Provide either `vault: ERC4626Model` or `convert_to_shares` + `convert_to_assets`")
        model = ERC4626Model(
            name=vault_name,
            convert_to_shares=convert_to_shares,
            convert_to_assets=convert_to_assets,
            preview_deposit=preview_deposit or convert_to_shares,
            preview_mint=preview_mint or convert_to_assets,
            preview_withdraw=preview_withdraw or convert_to_shares,
            preview_redeem=preview_redeem or convert_to_assets,
        )

    findings: list[InvariantFinding] = []
    emitted_rules: set[str] = set()
    probes = 0

    def record_once(
        rule_id: str,
        spec_class: str,
        severity: Severity,
        symbol: str,
        summary: str,
        remediation: str,
        witness: dict[str, int | str],
    ) -> None:
        if rule_id in emitted_rules:
            return
        emitted_rules.add(rule_id)
        findings.append(
            InvariantFinding(
                rule_id=rule_id,
                spec_class=spec_class,
                severity=severity,
                location=model.name,
                symbol=symbol,
                summary=summary,
                remediation=remediation,
                witness=witness,
            )
        )

    state_grid: tuple[tuple[int, int], ...] = (
        (100, 30),
        (30, 100),
        (1_000_003, 999_983),
        (100 * WAD, 30 * WAD),
        (30 * WAD, 100 * WAD),
        (WAD + 17, WAD + 3),
    )
    delta_grid: tuple[int, ...] = (1, 3, 11, 997, 10**6 + 7, WAD // 3)

    # Matrix 1: Pure conversion & preview rounding direction + Galois bounds
    for total_assets, total_supply in state_grid:
        for delta in delta_grid:
            probes += 1
            s_conv = _require_int(model.convert_to_shares(delta, total_assets, total_supply), "convert_to_shares_out")
            a_round = _require_int(model.convert_to_assets(s_conv, total_assets, total_supply), "convert_to_assets_out")
            a_conv = _require_int(model.convert_to_assets(delta, total_assets, total_supply), "convert_to_assets_s")
            s_round = _require_int(model.convert_to_shares(a_conv, total_assets, total_supply), "convert_to_shares_a")

            if a_round > delta or s_round > delta:
                record_once(
                    "ERC4626_CONVERSION_ROUND_UP_LEAK",
                    "ERC4626_ROUNDING",
                    "CRITICAL",
                    "convert_to_shares/convert_to_assets",
                    "Base share/asset conversion rounds UP instead of DOWN, violating value conservation.",
                    "Floor-divide both `convert_to_shares` and `convert_to_assets` using `//`.",
                    {
                        "total_assets": total_assets,
                        "total_supply": total_supply,
                        "probe_delta": delta,
                        "assets_roundtrip": a_round,
                        "shares_roundtrip": s_round,
                    },
                )

            probes += 1
            dep_shares = _require_int(model.preview_deposit(delta, total_assets, total_supply), "preview_deposit_out")
            if dep_shares > s_conv:
                record_once(
                    "ERC4626_PREVIEW_DEPOSIT_FAVORS_USER",
                    "ERC4626_ROUNDING",
                    "CRITICAL",
                    "preview_deposit",
                    "`preview_deposit` mints strictly more shares than floor `convert_to_shares`.",
                    "Ensure `preview_deposit` deducts ceiling entry fees and floors share conversion.",
                    {
                        "total_assets": total_assets,
                        "total_supply": total_supply,
                        "assets_in": delta,
                        "preview_deposit": dep_shares,
                        "convert_to_shares": s_conv,
                    },
                )

            redeem_back = _require_int(
                model.preview_redeem(dep_shares, total_assets + delta, total_supply + dep_shares),
                "preview_redeem_roundtrip",
            )
            if redeem_back > delta:
                record_once(
                    "ERC4626_DEPOSIT_REDEEM_FREE_EXTRACTION",
                    "ERC4626_ROUNDING",
                    "CRITICAL",
                    "preview_deposit -> preview_redeem",
                    "Atomic `deposit -> redeem` extracts strictly more assets than deposited.",
                    "Round `preview_deposit` and `preview_redeem` DOWN toward zero.",
                    {
                        "total_assets": total_assets,
                        "total_supply": total_supply,
                        "assets_in": delta,
                        "assets_redeemed": redeem_back,
                        "free_profit_wei": redeem_back - delta,
                    },
                )

            probes += 1
            mint_assets_req = _require_int(model.preview_mint(delta, total_assets, total_supply), "preview_mint_out")
            mint_galois_shares = _require_int(
                model.convert_to_shares(mint_assets_req, total_assets, total_supply),
                "mint_galois_shares",
            )
            if mint_assets_req == 0 or mint_galois_shares < delta:
                record_once(
                    "ERC4626_PREVIEW_MINT_ROUNDS_DOWN",
                    "ERC4626_ROUNDING",
                    "CRITICAL",
                    "preview_mint",
                    "`preview_mint` undercharges assets (rounds DOWN instead of UP), diluting existing vault LPs.",
                    "Compute `preview_mint` via exact integer `ceil_div(shares * (TA + V_A), TS + V_S)`.",
                    {
                        "total_assets": total_assets,
                        "total_supply": total_supply,
                        "shares_requested": delta,
                        "assets_charged": mint_assets_req,
                        "implied_floor_shares": mint_galois_shares,
                    },
                )

            probes += 1
            withdraw_shares_req = _require_int(
                model.preview_withdraw(delta, total_assets, total_supply),
                "preview_withdraw_out",
            )
            withdraw_galois_assets = _require_int(
                model.convert_to_assets(withdraw_shares_req, total_assets, total_supply),
                "withdraw_galois_assets",
            )
            if withdraw_shares_req == 0 or withdraw_galois_assets < delta:
                record_once(
                    "ERC4626_PREVIEW_WITHDRAW_ROUNDS_DOWN",
                    "ERC4626_ROUNDING",
                    "CRITICAL",
                    "preview_withdraw",
                    "`preview_withdraw` under-burns shares (rounds DOWN instead of UP), enabling vault drain.",
                    "Compute `preview_withdraw` via exact integer `ceil_div(assets * (TS + V_S), TA + V_A)`.",
                    {
                        "total_assets": total_assets,
                        "total_supply": total_supply,
                        "assets_withdrawn": delta,
                        "shares_burned": withdraw_shares_req,
                        "implied_floor_assets": withdraw_galois_assets,
                    },
                )

    # Matrix 2: 1-Wei First-Depositor + Direct Donation Inflation Attack
    inflation_cases: tuple[tuple[int, int, int], ...] = (
        (1, WAD, WAD),
        (1, WAD, 2 * WAD - 1),
        (1, 10**9, 10**9),
    )
    for seed_assets, donation_assets, victim_assets in inflation_cases:
        probes += 1
        attacker_shares = _require_int(model.preview_deposit(seed_assets, 0, 0), "seed_shares")
        if attacker_shares <= 0:
            continue
        ta_after_donation = seed_assets + donation_assets
        ts_after_donation = attacker_shares

        victim_shares = _require_int(
            model.preview_deposit(victim_assets, ta_after_donation, ts_after_donation),
            "victim_shares",
        )
        ta_post = ta_after_donation + victim_assets
        ts_post = ts_after_donation + victim_shares

        victim_redeem = (
            _require_int(model.preview_redeem(victim_shares, ta_post, ts_post), "victim_redeem")
            if victim_shares > 0
            else 0
        )
        attacker_redeem = _require_int(model.preview_redeem(attacker_shares, ta_post, ts_post), "attacker_redeem")

        expected_victim_net = (
            victim_assets * (BPS_DENOMINATOR - in_fee_bps) * (BPS_DENOMINATOR - out_fee_bps)
        ) // (BPS_DENOMINATOR * BPS_DENOMINATOR)
        inflation_loss = max(0, expected_victim_net - victim_redeem)
        victim_loss_bps = (inflation_loss * BPS_DENOMINATOR) // victim_assets
        attacker_net_profit = attacker_redeem - (seed_assets + donation_assets)

        if victim_shares == 0 or attacker_net_profit > 0 or victim_loss_bps > max_loss_bps:
            record_once(
                "ERC4626_FIRST_DEPOSITOR_INFLATION_ATTACK",
                "ERC4626_INFLATION",
                "CRITICAL",
                "preview_deposit (empty vault + donation)",
                (
                    f"1-wei seed + {donation_assets}-wei donation inflicts {victim_loss_bps} bps victim loss "
                    f"(victim_shares={victim_shares}, attacker_profit={attacker_net_profit})."
                ),
                "Add virtual shares/assets (`decimalsOffset >= 3`, e.g. `10**6`) or burn dead initial shares.",
                {
                    "seed_assets": seed_assets,
                    "donation_assets": donation_assets,
                    "victim_assets": victim_assets,
                    "victim_shares": victim_shares,
                    "victim_redeemable": victim_redeem,
                    "victim_loss_bps": victim_loss_bps,
                    "attacker_net_profit_wei": attacker_net_profit,
                },
            )

    # Matrix 3: Sub-Quantum Fee-BPS Truncation Leak
    if in_fee_bps > 0:
        probes += 1
        dust_in = max(1, (BPS_DENOMINATOR - 1) // in_fee_bps)
        base_shares = _require_int(model.convert_to_shares(dust_in, WAD, WAD), "dust_conv_shares")
        fee_shares = _require_int(model.preview_deposit(dust_in, WAD, WAD), "dust_dep_shares")
        if base_shares > 0 and fee_shares >= base_shares:
            record_once(
                "ERC4626_ENTRY_FEE_TRUNCATION_LEAK",
                "ERC4626_FEE_TRUNCATION",
                "HIGH",
                "preview_deposit",
                f"Sub-quantum deposit ({dust_in} wei at {in_fee_bps} bps) truncates entry fee to 0 via floor division.",
                "Round protocol fees UP via `ceil_div(amount * fee_bps, 10_000)` to block multicall dust splitting.",
                {"dust_assets": dust_in, "entry_fee_bps": in_fee_bps, "shares_minted": fee_shares},
            )

    if out_fee_bps > 0:
        probes += 1
        dust_shares = max(1, (BPS_DENOMINATOR - 1) // out_fee_bps)
        gross_out = _require_int(model.convert_to_assets(dust_shares, WAD, WAD), "dust_conv_assets")
        net_out = _require_int(model.preview_redeem(dust_shares, WAD, WAD), "dust_redeem_assets")
        if gross_out > 0 and net_out >= gross_out:
            record_once(
                "ERC4626_EXIT_FEE_TRUNCATION_LEAK",
                "ERC4626_FEE_TRUNCATION",
                "HIGH",
                "preview_redeem",
                f"Sub-quantum redeem ({dust_shares} shares at {out_fee_bps} bps) truncates exit fee to 0.",
                "Round exit fees UP via `ceil_div(gross_assets * fee_bps, 10_000)`.",
                {"dust_shares": dust_shares, "exit_fee_bps": out_fee_bps, "assets_paid": net_out},
            )

    return VaultAuditReport(
        vault_name=model.name,
        passed=len(findings) == 0,
        probes_executed=probes,
        findings=tuple(findings),
    )


# ---------------------------------------------------------------------------
# 3. Oracle Decimal-Mismatch & Price-Inversion Precision Verifier
# ---------------------------------------------------------------------------
def audit_oracle_scaling_invariant(
    *,
    base_decimals: int,
    quote_decimals: int,
    oracle_decimals: int,
    price_raw: int,
    quote_fn: Callable[[int, int], int] | None = None,
    invert_price_fn: Callable[[int], int] | None = None,
    inverse_scale_decimals: int | None = None,
) -> OracleAuditReport:
    """Verify exact-integer cross-decimal oracle conversion and inverse-price precision conservation."""
    d_base = _require_int(base_decimals, "base_decimals")
    d_quote = _require_int(quote_decimals, "quote_decimals")
    d_oracle = _require_int(oracle_decimals, "oracle_decimals")
    p_raw = _require_int(price_raw, "price_raw")

    for label, dec in (("base_decimals", d_base), ("quote_decimals", d_quote), ("oracle_decimals", d_oracle)):
        if not (0 <= dec <= MAX_SAFE_DECIMALS):
            raise ValueError(f"{label} must be in [0, {MAX_SAFE_DECIMALS}], got {dec}")
    if p_raw <= 0:
        raise ValueError(f"price_raw must be > 0, got {p_raw}")

    num_scale = 10**d_quote
    den_scale = 10 ** (d_base + d_oracle)
    findings: list[InvariantFinding] = []
    probes = 0

    if quote_fn is not None:
        fractional_base = 5 * (10 ** (d_base - 1)) if d_base >= 1 else 1
        sample_amounts = (1, fractional_base, 10**d_base, 1_000 * (10**d_base))
        for amt_base in sample_amounts:
            probes += 1
            actual_quote = _require_int(quote_fn(amt_base, p_raw), "quote_fn_output")
            exact_num = amt_base * p_raw * num_scale
            expected_floor = exact_num // den_scale
            expected_ceil = ceil_div(exact_num, den_scale)

            if actual_quote < expected_floor or actual_quote > expected_ceil:
                unscaled_candidate = (amt_base * p_raw) // (10**d_oracle)
                if d_base != d_quote and actual_quote == unscaled_candidate:
                    findings.append(
                        InvariantFinding(
                            rule_id="ORACLE_DECIMAL_MISMATCH_UNSCALED",
                            spec_class="SPEC_CLASS_09",
                            severity="CRITICAL",
                            location="oracle.quote_fn",
                            symbol="quote_fn",
                            summary=(
                                f"`quote_fn` omits `10**quote_decimals / 10**base_decimals` normalization "
                                f"(`base_decimals={d_base}`, `quote_decimals={d_quote}`)."
                            ),
                            remediation=(
                                "Compute `(amount_base * price_raw * 10**quote_decimals) // "
                                "10**(base_decimals + oracle_decimals)` in a single integer division."
                            ),
                            witness={
                                "amount_base": amt_base,
                                "price_raw": p_raw,
                                "actual_quote": actual_quote,
                                "expected_quote_floor": expected_floor,
                                "base_decimals": d_base,
                                "quote_decimals": d_quote,
                            },
                        )
                    )
                else:
                    findings.append(
                        InvariantFinding(
                            rule_id="ORACLE_PREMATURE_DIVISION_TRUNCATION",
                            spec_class="SPEC_CLASS_09",
                            severity="CRITICAL" if expected_floor > 0 and actual_quote == 0 else "HIGH",
                            location="oracle.quote_fn",
                            symbol="quote_fn",
                            summary=(
                                f"`quote_fn` returned {actual_quote} outside exact `[floor={expected_floor}, "
                                f"ceil={expected_ceil}]` conservation bounds."
                            ),
                            remediation="Multiply `amount_base * price_raw * 10**quote_decimals` fully before `//`.",
                            witness={
                                "amount_base": amt_base,
                                "price_raw": p_raw,
                                "actual_quote": actual_quote,
                                "expected_quote_floor": expected_floor,
                            },
                        )
                    )
                break

    if invert_price_fn is not None:
        probes += 1
        target_dec = d_oracle if inverse_scale_decimals is None else _require_int(inverse_scale_decimals, "inverse_scale_decimals")
        if not (0 <= target_dec <= MAX_SAFE_DECIMALS):
            raise ValueError(f"inverse_scale_decimals must be in [0, {MAX_SAFE_DECIMALS}]")

        inv_val = _require_int(invert_price_fn(p_raw), "invert_price_fn_output")
        if inv_val <= 0:
            findings.append(
                InvariantFinding(
                    rule_id="ORACLE_PRICE_INVERSION_ZERO_COLLAPSE",
                    spec_class="SPEC_CLASS_09",
                    severity="CRITICAL",
                    location="oracle.invert_price_fn",
                    symbol="invert_price_fn",
                    summary=f"Inverted oracle price collapsed to `{inv_val}` at `price_raw={p_raw}`.",
                    remediation=(
                        "Scale numerator to `10**(oracle_decimals + target_decimals) // price_raw` "
                        "or eliminate intermediate price inversion entirely."
                    ),
                    witness={"price_raw": p_raw, "inverted_output": inv_val, "oracle_decimals": d_oracle},
                )
            )
        else:
            unit_oracle = 10**d_oracle
            reconstructed = (inv_val * p_raw) // (10**target_dec)
            drift_abs = abs(unit_oracle - reconstructed)
            drift_bps = (drift_abs * BPS_DENOMINATOR) // unit_oracle
            if drift_bps > 50:
                findings.append(
                    InvariantFinding(
                        rule_id="ORACLE_PRICE_INVERSION_PRECISION_LOSS",
                        spec_class="SPEC_CLASS_09",
                        severity="HIGH",
                        location="oracle.invert_price_fn",
                        symbol="invert_price_fn",
                        summary=(
                            f"Inverted oracle price loses {drift_bps} bps on round-trip reconstruction "
                            f"(target_decimals={target_dec})."
                        ),
                        remediation="Increase inverse fixed-point precision (`>= 18` decimals) or cross-multiply directly.",
                        witness={
                            "price_raw": p_raw,
                            "inverted_output": inv_val,
                            "roundtrip_drift_bps": drift_bps,
                        },
                    )
                )

    return OracleAuditReport(
        passed=len(findings) == 0,
        base_decimals=d_base,
        quote_decimals=d_quote,
        oracle_decimals=d_oracle,
        canonical_numerator_scale=num_scale,
        canonical_denominator_scale=den_scale,
        probes_executed=probes,
        findings=tuple(findings),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ProtocolSecurity Clean-Room DeFi Protocol AST & Exact-Integer Invariant Scanner"
    )
    parser.add_argument("--scan-file", type=Path, help="Optional Python protocol model file to scan via AST")
    parser.add_argument("--self-check", action="store_true", help="Run built-in vulnerable vs hardened ERC-4626 audit")
    args = parser.parse_args(argv)

    t0_ns = time.perf_counter_ns()
    payload: dict[str, Any] = {}

    if args.scan_file is not None:
        src = args.scan_file.read_text(encoding="utf-8")
        ast_findings = scan_protocol_python_model(src, filename=str(args.scan_file))
        payload["ast_scan"] = {
            "file": str(args.scan_file),
            "finding_count": len(ast_findings),
            "findings": [asdict(f) for f in ast_findings],
        }

    if args.self_check or args.scan_file is None:
        vuln_report = audit_vault_rounding_invariants(build_vulnerable_erc4626_model())
        hard_report = audit_vault_rounding_invariants(
            build_hardened_erc4626_model(decimals_offset=6, entry_fee_bps=30, exit_fee_bps=30),
            expected_entry_fee_bps=30,
            expected_exit_fee_bps=30,
        )
        self_src = Path(__file__).read_text(encoding="utf-8")
        self_ast = scan_protocol_python_model(self_src, filename=Path(__file__).name)
        payload["erc4626_differential_check"] = {
            "vulnerable_vault_passed": vuln_report.passed,
            "vulnerable_finding_rules": [f.rule_id for f in vuln_report.findings],
            "hardened_vault_passed": hard_report.passed,
            "hardened_probes_executed": hard_report.probes_executed,
            "scanner_self_ast_zero_float_findings": len(self_ast),
        }

    payload["elapsed_ms"] = max(0, (time.perf_counter_ns() - t0_ns) // NS_PER_MS)
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
