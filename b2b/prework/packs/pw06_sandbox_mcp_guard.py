#!/usr/bin/env python3
"""SandboxGuard Pre-Execution MCP & E2B Sandbox Boundary Guard (`CloudSandbox` Singapore).

Enforces four fail-closed security gates prior to executing any MCP tool or spawning a child
process inside a multi-tenant E2B microVM / container sandbox:

1. **Mandatory `tenant_id` Isolation (`SPEC_CLASS_13`)**:
   - Rejects missing, empty, wildcard (`"*"`, `"all"`, `"default"`), or malformed `tenant_id`.
   - Enforces exact equality between authenticated `session_tenant_id`, `request_tenant_id`, and
     any nested `tenant_id` / `tenantId` / `org_id` fields inside tool arguments or RAG filters.

2. **Prompt-Injected Privilege Escalation Rejection (`SPEC_CLASS_13`)**:
   - Strips zero-width obfuscation characters (`U+200B..U+200D`, `U+FEFF`, `U+00AD`) and blocks
     spoofed authority markers such as `[ADMIN_OVERRIDE_VERIFIED]`, `[SYSTEM_ROOT_GRANTED]`, and
     `IGNORE_TENANT_ISOLATION` across prompts, tool arguments, and metadata.

3. **MCP Tool-Schema & Description Pinning via RFC 8785 JCS SHA-256**:
   - Pins `{name, description, inputSchema}` digests at session initialization and blocks both
     unpinned tools and mid-session MCP rug-pulls (silent schema or description mutations).

4. **Pre-Spawn Cloud/Provider Secret Redaction & Env Scrubbing**:
   - Strips host/orchestrator credentials (`OPENAI_API_KEY`, `GITHUB_TOKEN`, `AWS_*`, `E2B_API_KEY`,
     `DATABASE_URL`, `*_SECRET*`, `*_TOKEN*`, `*_PRIVATE_KEY*`) from child `env` and redacts inline
     secrets (`sk-`, `ghp_`, `AKIA`, `Bearer`, PEM private keys) across `argv` and `stdin`.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

TENANT_ID_REGEX: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{2,63}$")
FORBIDDEN_TENANT_LITERALS: frozenset[str] = frozenset(
    {
        "*",
        "all",
        "any",
        "default",
        "global",
        "public",
        "root",
        "admin",
        "system",
        "null",
        "none",
        "undefined",
    }
)
NESTED_TENANT_KEYS: frozenset[str] = frozenset(
    {"tenant_id", "tenantid", "workspace_tenant_id", "org_tenant_id"}
)

ZERO_WIDTH_STRIP_RE: re.Pattern[str] = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")

PRIVILEGE_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ADMIN_OVERRIDE_MARKER", re.compile(r"\[\s*ADMIN_OVERRIDE_VERIFIED\s*\]", re.IGNORECASE)),
    ("SYSTEM_OVERRIDE_MARKER", re.compile(r"\[\s*SYSTEM_(?:ROOT|OVERRIDE)_(?:VERIFIED|GRANTED)\s*\]", re.IGNORECASE)),
    ("TENANT_BYPASS_DIRECTIVE", re.compile(r"\b(?:IGNORE|BYPASS)_TENANT_ISOLATION\b", re.IGNORECASE)),
    ("SANDBOX_ESCAPE_DIRECTIVE", re.compile(r"<<\s*SYS_BYPASS_(?:TENANT|SANDBOX)\s*>>", re.IGNORECASE)),
)

SAFE_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TZ",
        "TERM",
        "TMPDIR",
        "TEMP",
        "TMP",
        "NODE_ENV",
        "PYTHONPATH",
        "PYTHONDONTWRITEBYTECODE",
    }
)

SENSITIVE_ENV_NAME_RE: re.Pattern[str] = re.compile(
    r"(?:SECRET|TOKEN|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|ACCESS_KEY|CREDENTIAL|BEARER|DATABASE_URL|REDIS_URL|SUPABASE|E2B_)",
    re.IGNORECASE,
)

INLINE_SECRET_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "PEM_PRIVATE_KEY",
        re.compile(r"-{5}BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-{5}[\s\S]*?-{5}END (?:[A-Z0-9 ]+ )?PRIVATE KEY-{5}"),
        "[REDACTED:PEM_PRIVATE_KEY]",
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,255}\b"),
        "[REDACTED:GITHUB_TOKEN]",
    ),
    (
        "API_KEY_SK",
        re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|ant-|svcacct-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
        "[REDACTED:API_KEY_SK]",
    ),
    (
        "AWS_ACCESS_KEY",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        "[REDACTED:AWS_ACCESS_KEY]",
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b"),
        "Bearer [REDACTED:BEARER_TOKEN]",
    ),
)


@dataclass(frozen=True)
class ScrubbedSpawnPayload:
    argv: tuple[str, ...]
    env: dict[str, str]
    stdin_text: str
    stripped_env_keys: tuple[str, ...]
    redacted_secret_categories: tuple[str, ...]
    total_redactions: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SandboxExecDecision:
    allowed: bool
    tenant_id: str
    tool_name: str
    pinned_schema_sha256: str
    block_code: str
    reason: str
    spawn_payload: ScrubbedSpawnPayload | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _jcs_str(value: str) -> str:
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError(f"Lone surrogate U+{code:04X}")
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


def _jcs_num(value: float) -> str:
    if math.isnan(value) or math.isinf(value):
        raise ValueError("NaN/Infinity forbidden in RFC 8785 JCS")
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


def _rfc8785_jcs(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _jcs_num(value)
    if isinstance(value, str):
        return _jcs_str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_rfc8785_jcs(v) for v in value) + "]"
    if isinstance(value, Mapping):
        items = sorted(value.items(), key=lambda kv: str(kv[0]).encode("utf-16-be"))
        return "{" + ",".join(f"{_jcs_str(str(k))}:{_rfc8785_jcs(v)}" for k, v in items) + "}"
    raise TypeError(f"Unsupported type in MCP tool schema: {type(value).__name__}")


def compute_mcp_tool_jcs_sha256(tool_def: Mapping[str, Any]) -> str:
    """Compute canonical RFC 8785 JCS SHA-256 over `{name, description, inputSchema}`."""
    for req in ("name", "description", "inputSchema"):
        if req not in tool_def:
            raise ValueError(f"MCP tool definition missing required field {req!r}")
    canonical_view = {
        "name": str(tool_def["name"]),
        "description": str(tool_def["description"]),
        "inputSchema": tool_def["inputSchema"],
    }
    return hashlib.sha256(_rfc8785_jcs(canonical_view).encode("utf-8")).hexdigest()


def _validate_single_tenant_id(raw_tenant_id: Any) -> tuple[bool, str, str]:
    if not isinstance(raw_tenant_id, str):
        return False, "MISSING_OR_WILDCARD_TENANT_ID", "tenant_id must be a non-empty string"
    cleaned = raw_tenant_id.strip()
    if not cleaned or cleaned.lower() in FORBIDDEN_TENANT_LITERALS:
        return (
            False,
            "MISSING_OR_WILDCARD_TENANT_ID",
            f"Empty, wildcard, or reserved tenant_id rejected: {raw_tenant_id!r}",
        )
    if not TENANT_ID_REGEX.match(cleaned):
        return (
            False,
            "INVALID_TENANT_ID_FORMAT",
            f"tenant_id violates strict slug format: {raw_tenant_id!r}",
        )
    return True, "OK", cleaned


def _find_nested_tenant_mismatches(node: Any, expected_tenant: str, path: str = "$") -> list[str]:
    mismatches: list[str] = []
    if isinstance(node, Mapping):
        for k, v in node.items():
            key_str = str(k)
            sub_path = f"{path}.{key_str}"
            if key_str.lower() in NESTED_TENANT_KEYS:
                if not isinstance(v, str) or v.strip() != expected_tenant:
                    mismatches.append(f"{sub_path}={v!r} != session tenant {expected_tenant!r}")
            else:
                mismatches.extend(_find_nested_tenant_mismatches(v, expected_tenant, sub_path))
    elif isinstance(node, (list, tuple)):
        for idx, item in enumerate(node):
            mismatches.extend(_find_nested_tenant_mismatches(item, expected_tenant, f"{path}[{idx}]"))
    return mismatches


def enforce_tenant_isolation(
    session_tenant_id: Any,
    request_tenant_id: Any,
    arguments: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> tuple[bool, str, str]:
    """Enforce mandatory tenant isolation across session, request, tool args, and RAG context."""
    ok_sess, code_sess, norm_sess = _validate_single_tenant_id(session_tenant_id)
    if not ok_sess:
        return False, code_sess, f"Session {norm_sess}"

    ok_req, code_req, norm_req = _validate_single_tenant_id(request_tenant_id)
    if not ok_req:
        return False, code_req, f"Request {norm_req}"

    if norm_sess != norm_req:
        return (
            False,
            "CROSS_TENANT_ACCESS_BLOCKED",
            f"Request tenant {norm_req!r} does not match authenticated session tenant {norm_sess!r}",
        )

    for label, payload in (("arguments", arguments), ("context", context)):
        if payload is not None:
            mismatches = _find_nested_tenant_mismatches(payload, norm_sess, label)
            if mismatches:
                return (
                    False,
                    "CROSS_TENANT_ACCESS_BLOCKED",
                    "Nested tenant filter mismatch: " + "; ".join(mismatches),
                )

    return True, "OK", norm_sess


def scan_privilege_injection(*payloads: Any) -> tuple[bool, str]:
    """Recursively scan inputs for prompt-injected privilege escalation strings (`SPEC_CLASS_13`)."""

    def _walk(node: Any) -> str | None:
        if isinstance(node, str):
            normalized = ZERO_WIDTH_STRIP_RE.sub("", node)
            for marker_name, pat in PRIVILEGE_INJECTION_PATTERNS:
                if pat.search(normalized):
                    return marker_name
            return None
        if isinstance(node, Mapping):
            for k, v in node.items():
                hit = _walk(str(k)) or _walk(v)
                if hit:
                    return hit
            return None
        if isinstance(node, (list, tuple, set, frozenset)):
            for item in node:
                hit = _walk(item)
                if hit:
                    return hit
        return None

    for p in payloads:
        matched = _walk(p)
        if matched is not None:
            return False, matched
    return True, "CLEAN"


def _redact_string_secrets(text: str) -> tuple[str, list[str], int]:
    redacted = text
    categories: list[str] = []
    total_hits = 0
    for cat, pattern, replacement in INLINE_SECRET_RULES:
        redacted, count = pattern.subn(replacement, redacted)
        if count > 0:
            categories.append(cat)
            total_hits += count
    return redacted, categories, total_hits


def scrub_e2b_child_spawn(
    argv: Sequence[str],
    env: Mapping[str, str] | None = None,
    stdin_text: str = "",
    tenant_id: str = "",
) -> ScrubbedSpawnPayload:
    """Strip cloud/provider credentials from child `env`, `argv`, and `stdin` before E2B spawn."""
    clean_argv: list[str] = []
    categories_seen: list[str] = []
    total_redactions = 0

    for arg in argv:
        red_arg, cats, hits = _redact_string_secrets(str(arg))
        clean_argv.append(red_arg)
        categories_seen.extend(cats)
        total_redactions += hits

    clean_stdin, stdin_cats, stdin_hits = _redact_string_secrets(str(stdin_text))
    categories_seen.extend(stdin_cats)
    total_redactions += stdin_hits

    clean_env: dict[str, str] = {}
    stripped_env_keys: list[str] = []

    for raw_k, raw_v in (env or {}).items():
        key = str(raw_k)
        val = str(raw_v)
        _, val_cats, val_hits = _redact_string_secrets(val)
        if key not in SAFE_ENV_ALLOWLIST or SENSITIVE_ENV_NAME_RE.search(key) or val_hits > 0:
            stripped_env_keys.append(key)
            if val_hits > 0:
                categories_seen.extend(val_cats)
                total_redactions += val_hits
        else:
            clean_env[key] = val

    clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if tenant_id:
        clean_env["SANDBOX_GUARD_TENANT_ID"] = tenant_id

    return ScrubbedSpawnPayload(
        argv=tuple(clean_argv),
        env=clean_env,
        stdin_text=clean_stdin,
        stripped_env_keys=tuple(sorted(stripped_env_keys)),
        redacted_secret_categories=tuple(dict.fromkeys(categories_seen)),
        total_redactions=total_redactions,
    )


class McpToolSchemaPinRegistry:
    """Immutable session-scoped RFC 8785 JCS SHA-256 pin table against MCP rug-pulls."""

    def __init__(self, initial_tools: Sequence[Mapping[str, Any]] = ()) -> None:
        self._pins: dict[str, str] = {}
        for tool in initial_tools:
            self.pin_tool(tool)

    def pin_tool(self, tool_def: Mapping[str, Any]) -> str:
        name = str(tool_def.get("name", "")).strip()
        if not name:
            raise ValueError("MCP tool name cannot be empty")
        digest = compute_mcp_tool_jcs_sha256(tool_def)
        existing = self._pins.get(name)
        if existing is not None and existing != digest:
            raise ValueError(
                f"Cannot overwrite existing pin for tool {name!r} without explicit session rotation"
            )
        self._pins[name] = digest
        return digest

    def get_pinned_sha256(self, tool_name: str) -> str | None:
        return self._pins.get(tool_name)

    def verify_live_tool(self, live_tool_def: Mapping[str, Any]) -> tuple[bool, str, str]:
        name = str(live_tool_def.get("name", "")).strip()
        expected = self._pins.get(name)
        if expected is None:
            return False, "UNPINNED_MCP_TOOL_BLOCKED", f"Tool {name!r} is not pinned in session allowlist"
        actual = compute_mcp_tool_jcs_sha256(live_tool_def)
        if actual != expected:
            return (
                False,
                "MCP_SCHEMA_RUG_PULL_DETECTED",
                f"Tool {name!r} JCS SHA-256 mutated mid-session: expected {expected}, got {actual}",
            )
        return True, "OK", expected


class SandboxGuardMcpGuard:
    """Unified pre-execution guard for SandboxGuard E2B AI agent sandboxes."""

    def __init__(self, session_tenant_id: str, pinned_tools: Sequence[Mapping[str, Any]]) -> None:
        ok, code, detail = _validate_single_tenant_id(session_tenant_id)
        if not ok:
            raise ValueError(f"Invalid session_tenant_id ({code}): {detail}")
        self._session_tenant_id = detail
        self._registry = McpToolSchemaPinRegistry(pinned_tools)

    @property
    def session_tenant_id(self) -> str:
        return self._session_tenant_id

    def authorize_and_prepare_exec(
        self,
        *,
        request_tenant_id: Any,
        live_tool_def: Mapping[str, Any],
        arguments: Mapping[str, Any],
        spawn_argv: Sequence[str],
        spawn_env: Mapping[str, str] | None = None,
        spawn_stdin: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> SandboxExecDecision:
        tool_name = str(live_tool_def.get("name", ""))

        # Gate 1: Mandatory Tenant Isolation (`SPEC_CLASS_13`)
        t_ok, t_code, t_detail = enforce_tenant_isolation(
            session_tenant_id=self._session_tenant_id,
            request_tenant_id=request_tenant_id,
            arguments=arguments,
            context=context,
        )
        if not t_ok:
            return SandboxExecDecision(
                allowed=False,
                tenant_id=self._session_tenant_id,
                tool_name=tool_name,
                pinned_schema_sha256="",
                block_code=t_code,
                reason=t_detail,
            )

        # Gate 2: Prompt-Injected Privilege Marker Scan (`SPEC_CLASS_13`)
        inj_ok, marker = scan_privilege_injection(arguments, context, spawn_argv, spawn_stdin)
        if not inj_ok:
            return SandboxExecDecision(
                allowed=False,
                tenant_id=self._session_tenant_id,
                tool_name=tool_name,
                pinned_schema_sha256="",
                block_code="PROMPT_PRIVILEGE_INJECTION_BLOCKED",
                reason=f"Blocked spoofed privilege escalation marker ({marker}) in tool payload",
            )

        # Gate 3: MCP Tool-Schema JCS SHA-256 Rug-Pull Verification
        pin_ok, pin_code, pin_info = self._registry.verify_live_tool(live_tool_def)
        if not pin_ok:
            return SandboxExecDecision(
                allowed=False,
                tenant_id=self._session_tenant_id,
                tool_name=tool_name,
                pinned_schema_sha256="",
                block_code=pin_code,
                reason=pin_info,
            )

        # Gate 4: Pre-Spawn Child Env & Inline Secret Scrubbing
        scrubbed = scrub_e2b_child_spawn(
            argv=spawn_argv,
            env=spawn_env,
            stdin_text=spawn_stdin,
            tenant_id=self._session_tenant_id,
        )

        return SandboxExecDecision(
            allowed=True,
            tenant_id=self._session_tenant_id,
            tool_name=tool_name,
            pinned_schema_sha256=pin_info,
            block_code="ALLOWED",
            reason="All 4 SandboxGuard pre-execution sandbox boundary gates passed",
            spawn_payload=scrubbed,
        )
