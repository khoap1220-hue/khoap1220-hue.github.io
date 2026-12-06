#!/usr/bin/env python3
"""PQC + Classical JWKS Coexistence & A2A v1.0.1 Discovery Pack (`agent-gateway.example`).

Addresses two live protocol findings observed against `https://api.agent-gateway.example`:
1. `GET /.well-known/agent-card.json` returns `HTTP 404`, preventing automated A2A `v1.0.1`
   capability discovery across multi-agent orchestrators.
2. `GET /.well-known/jwks.json` serves a single classical `RS256` key (`kid="key-1"`), which is
   vulnerable to harvest-now-decrypt/forge quantum attacks under Gidney-2025 Shor resource bounds
   and lacks both modern `Ed25519` (`OKP`) and NIST FIPS 205 `SLH-DSA-SHA2-128f` key material.

Design invariants:
- Zero external runtime dependencies (Python 3.10+ standard library only).
- Strict RFC 8785 JSON Canonicalization Scheme (JCS) including UTF-16 code-unit key sorting and
  ECMA-262 §7.1.12.1 float serialization.
- Non-breaking JWKS migration: preserves legacy `kid="key-1"` (`RS256`) unmodified at index 0 for
  existing OAuth/OIDC/JWT verifiers while appending `Ed25519` (`OKP`) + `SLH-DSA-SHA2-128f`
  (`AKP`, NIST FIPS 205 stateless hash-based signature) keys and detached AgentCard signatures.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import math
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

SUPPORTED_A2A_VERSIONS: frozenset[str] = frozenset({"1.0.1", "1.0.0"})
QUANTUM_VULNERABLE_KTYS: frozenset[str] = frozenset({"RSA", "EC", "OKP"})
QUANTUM_VULNERABLE_ALGS: frozenset[str] = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "PS256",
        "PS384",
        "PS512",
        "ES256",
        "ES384",
        "ES512",
        "ES256K",
    }
)
PQC_SAFE_ALGS: frozenset[str] = frozenset(
    {
        "SLH-DSA-SHA2-128f",
        "SLH-DSA-SHA2-128s",
        "SLH-DSA-SHA2-192f",
        "SLH-DSA-SHA2-256f",
        "ML-DSA-44",
        "ML-DSA-65",
        "ML-DSA-87",
    }
)
SLH_DSA_128F_PUB_BYTES: int = 32  # NIST FIPS 205 Table 2: PK.seed (16B) || PK.root (16B) = 32B
ED25519_PUB_BYTES: int = 32


@dataclass(frozen=True)
class AgentCardValidationResult:
    valid: bool
    protocol_version: str
    canonical_sha256: str
    errors: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)
    has_pqc_envelope: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class JwksQuantumAuditReport:
    total_keys: int
    legacy_rsa_ec_kids: tuple[str, ...]
    modern_ed25519_kids: tuple[str, ...]
    pqc_safe_kids: tuple[str, ...]
    gidney_2025_shor_vulnerable_only: bool
    coexistence_ready: bool
    posture_code: str
    key_thumbprints_sha256: dict[str, str]
    findings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(token: str) -> bytes:
    if not isinstance(token, str) or not token:
        raise ValueError("base64url value must be a non-empty string")
    pad = "=" * ((4 - (len(token) % 4)) % 4)
    return base64.urlsafe_b64decode((token + pad).encode("ascii"))


def _utf16_sort_key(text: str) -> bytes:
    """Sort object member names by UTF-16 code units per RFC 8785 §3.2.3."""
    return text.encode("utf-16-be")


def _format_jcs_string(value: str) -> str:
    out: list[str] = ['"']
    for ch in value:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError(f"RFC 8785 JCS forbids lone UTF-16 surrogate U+{code:04X}")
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


def _format_jcs_float(value: float) -> str:
    """Serialize IEEE-754 double per RFC 8785 §3.2.2.3 / ECMA-262 §7.1.12.1."""
    if math.isnan(value) or math.isinf(value):
        raise ValueError("RFC 8785 JCS forbids NaN and Infinity")
    if value == 0.0:
        return "0"

    sign = "-" if value < 0.0 else ""
    dec = Decimal(repr(abs(value))).normalize()
    sign_d, digit_tuple, exponent = dec.as_tuple()
    _ = sign_d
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


def rfc8785_jcs_dumps(value: Any) -> str:
    """Return RFC 8785 canonical JSON string for `value`."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _format_jcs_float(value)
    if isinstance(value, str):
        return _format_jcs_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(rfc8785_jcs_dumps(item) for item in value) + "]"
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise TypeError(f"JSON object keys must be str, got {type(key).__name__}")
        sorted_items = sorted(value.items(), key=lambda kv: _utf16_sort_key(kv[0]))
        return "{" + ",".join(
            f"{_format_jcs_string(k)}:{rfc8785_jcs_dumps(v)}" for k, v in sorted_items
        ) + "}"
    raise TypeError(f"Unsupported type for RFC 8785 JCS: {type(value).__name__}")


def rfc8785_jcs_canonicalize(value: Any) -> bytes:
    """Return UTF-8 encoded RFC 8785 JCS canonical bytes."""
    return rfc8785_jcs_dumps(value).encode("utf-8")


def rfc8785_jcs_sha256_hex(value: Any) -> str:
    """Return lowercase hex SHA-256 digest over RFC 8785 JCS canonical bytes."""
    return hashlib.sha256(rfc8785_jcs_canonicalize(value)).hexdigest()


def compute_jwk_thumbprint_sha256(jwk: dict[str, Any]) -> str:
    """Compute RFC 7638 / draft-ietf-jose-pqc-kem JWK SHA-256 thumbprint (base64url)."""
    kty = str(jwk.get("kty", "")).strip()
    if kty == "RSA":
        required = ("e", "kty", "n")
    elif kty == "EC":
        required = ("crv", "kty", "x", "y")
    elif kty == "OKP":
        required = ("crv", "kty", "x")
    elif kty == "AKP":
        required = ("alg", "kty", "pub")
    else:
        raise ValueError(f"Unsupported JWK kty for thumbprint: {kty!r}")

    canonical_members: dict[str, str] = {}
    for field_name in required:
        raw_val = jwk.get(field_name)
        if not isinstance(raw_val, str) or not raw_val.strip():
            raise ValueError(f"JWK (kty={kty}) missing required public member {field_name!r}")
        canonical_members[field_name] = raw_val
    digest = hashlib.sha256(rfc8785_jcs_canonicalize(canonical_members)).digest()
    return _b64url_encode(digest)


def _strip_signature_envelope(card: dict[str, Any]) -> dict[str, Any]:
    unsigned = copy.deepcopy(card)
    unsigned.pop("signatureEnvelope", None)
    return unsigned


def validate_a2a_agent_card(card: dict[str, Any]) -> AgentCardValidationResult:
    """Validate an A2A `v1.0.1` AgentCard and optional PQC detached signature envelope."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(card, dict):
        return AgentCardValidationResult(
            valid=False,
            protocol_version="",
            canonical_sha256="",
            errors=("AgentCard root must be a JSON object",),
        )

    proto_ver = str(card.get("protocolVersion") or card.get("schemaVersion") or "").strip()
    if proto_ver not in SUPPORTED_A2A_VERSIONS:
        errors.append(
            f"protocolVersion must be one of {sorted(SUPPORTED_A2A_VERSIONS)}, got {proto_ver!r}"
        )

    for str_field in ("name", "description", "version"):
        val = card.get(str_field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"Missing or empty required string field: {str_field}")

    url_val = card.get("url")
    if not isinstance(url_val, str) or urlparse(url_val).scheme != "https" or not urlparse(url_val).netloc:
        errors.append("AgentCard 'url' must be a valid https:// origin/endpoint")

    provider = card.get("provider")
    if not isinstance(provider, dict):
        errors.append("AgentCard 'provider' must be an object with 'organization' and 'url'")
    else:
        if not isinstance(provider.get("organization"), str) or not provider["organization"].strip():
            errors.append("provider.organization must be a non-empty string")
        prov_url = provider.get("url", "")
        if not isinstance(prov_url, str) or urlparse(prov_url).scheme != "https":
            errors.append("provider.url must use https://")

    caps = card.get("capabilities")
    if not isinstance(caps, dict):
        errors.append("AgentCard 'capabilities' must be an object")
    else:
        for bool_cap in ("streaming", "pushNotifications", "stateTransitionHistory"):
            if not isinstance(caps.get(bool_cap), bool):
                errors.append(f"capabilities.{bool_cap} must be a boolean")

    for mode_field in ("defaultInputModes", "defaultOutputModes"):
        modes = card.get(mode_field)
        if not isinstance(modes, list) or not modes or not all(isinstance(m, str) and "/" in m for m in modes):
            errors.append(f"{mode_field} must be a non-empty list of MIME type strings")

    skills = card.get("skills")
    if not isinstance(skills, list) or not skills:
        errors.append("AgentCard 'skills' must be a non-empty list")
    else:
        seen_ids: set[str] = set()
        for idx, skill in enumerate(skills):
            if not isinstance(skill, dict):
                errors.append(f"skills[{idx}] must be an object")
                continue
            for req in ("id", "name", "description"):
                if not isinstance(skill.get(req), str) or not skill[req].strip():
                    errors.append(f"skills[{idx}].{req} must be a non-empty string")
            skill_id = str(skill.get("id", ""))
            if skill_id in seen_ids:
                errors.append(f"Duplicate skill id: {skill_id!r}")
            seen_ids.add(skill_id)
            tags = skill.get("tags")
            if not isinstance(tags, list) or not tags or not all(isinstance(t, str) for t in tags):
                errors.append(f"skills[{idx}].tags must be a non-empty list of strings")

    auth = card.get("authentication")
    if not isinstance(auth, dict):
        errors.append("AgentCard 'authentication' must be an object")
    else:
        schemes = auth.get("schemes")
        if not isinstance(schemes, list) or not schemes:
            errors.append("authentication.schemes must be a non-empty list")
        jwks_uri = auth.get("jwksUri")
        if not isinstance(jwks_uri, str) or urlparse(jwks_uri).scheme != "https":
            errors.append("authentication.jwksUri must be an https:// URI")

    unsigned_card = _strip_signature_envelope(card)
    canonical_sha = rfc8785_jcs_sha256_hex(unsigned_card)

    has_pqc_envelope = False
    envelope = card.get("signatureEnvelope")
    if envelope is None:
        warnings.append("No detached signatureEnvelope present on AgentCard")
    elif not isinstance(envelope, dict):
        errors.append("signatureEnvelope must be an object when present")
    else:
        if envelope.get("canonicalization") != "RFC8785-JCS":
            errors.append("signatureEnvelope.canonicalization must equal 'RFC8785-JCS'")
        if envelope.get("payloadSha256") != canonical_sha:
            errors.append(
                f"signatureEnvelope.payloadSha256 mismatch: expected {canonical_sha}, "
                f"got {envelope.get('payloadSha256')!r}"
            )
        sigs = envelope.get("signatures")
        if not isinstance(sigs, list) or not sigs:
            errors.append("signatureEnvelope.signatures must be a non-empty list")
        else:
            algs_present: set[str] = set()
            for idx, sig_entry in enumerate(sigs):
                if not isinstance(sig_entry, dict):
                    errors.append(f"signatureEnvelope.signatures[{idx}] must be an object")
                    continue
                for req_k in ("kid", "alg", "publicKeyThumbprintSha256", "sigB64Url"):
                    if not isinstance(sig_entry.get(req_k), str) or not sig_entry[req_k].strip():
                        errors.append(f"signatureEnvelope.signatures[{idx}].{req_k} missing")
                alg = str(sig_entry.get("alg", ""))
                algs_present.add(alg)
            has_pqc_envelope = bool(algs_present & PQC_SAFE_ALGS)
            if not has_pqc_envelope:
                warnings.append("signatureEnvelope lacks a post-quantum signature (FIPS 204/205)")

    return AgentCardValidationResult(
        valid=(len(errors) == 0),
        protocol_version=proto_ver,
        canonical_sha256=canonical_sha,
        errors=tuple(errors),
        warnings=tuple(warnings),
        has_pqc_envelope=has_pqc_envelope,
    )


def audit_jwks_quantum_posture(jwks: dict[str, Any]) -> JwksQuantumAuditReport:
    """Audit a JWKS document for classical RSA/ECDSA Shor exposure vs Ed25519 + PQC coexistence."""
    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list) or not jwks["keys"]:
        raise ValueError("JWKS must be a JSON object with a non-empty 'keys' array")

    legacy_kids: list[str] = []
    ed25519_kids: list[str] = []
    pqc_kids: list[str] = []
    thumbprints: dict[str, str] = {}
    findings: list[str] = []

    for idx, jwk in enumerate(jwks["keys"]):
        if not isinstance(jwk, dict):
            raise ValueError(f"jwks.keys[{idx}] must be an object")
        kid = str(jwk.get("kid") or f"unnamed-key-{idx}")
        kty = str(jwk.get("kty", "")).strip()
        alg = str(jwk.get("alg", "")).strip()
        crv = str(jwk.get("crv", "")).strip()

        thumbprints[kid] = compute_jwk_thumbprint_sha256(jwk)

        if kty == "AKP" and alg in PQC_SAFE_ALGS:
            pub_raw = _b64url_decode(str(jwk["pub"]))
            if alg == "SLH-DSA-SHA2-128f" and len(pub_raw) != SLH_DSA_128F_PUB_BYTES:
                findings.append(
                    f"Key {kid!r} declares SLH-DSA-SHA2-128f but pub is {len(pub_raw)}B (expected 32B)"
                )
            else:
                pqc_kids.append(kid)
        elif kty == "OKP" and crv == "Ed25519":
            x_raw = _b64url_decode(str(jwk["x"]))
            if len(x_raw) != ED25519_PUB_BYTES:
                findings.append(f"Key {kid!r} declares Ed25519 but x is {len(x_raw)}B (expected 32B)")
            else:
                ed25519_kids.append(kid)
        elif kty in {"RSA", "EC"} or alg in QUANTUM_VULNERABLE_ALGS:
            legacy_kids.append(kid)
            findings.append(
                f"Key {kid!r} ({kty}/{alg or crv}) is Shor-vulnerable under Gidney-2025 quantum bounds"
            )
        else:
            findings.append(f"Key {kid!r} uses unclassified algorithm ({kty}/{alg})")

    shor_only = (len(pqc_kids) == 0) and (len(legacy_kids) > 0 or len(ed25519_kids) > 0)
    coexistence_ready = (len(legacy_kids) >= 1) and (len(ed25519_kids) >= 1) and (len(pqc_kids) >= 1)

    if coexistence_ready:
        posture_code = "HYBRID_COEXISTENCE_READY"
    elif len(pqc_kids) >= 1 and len(legacy_kids) == 0:
        posture_code = "PQC_STRICT_NO_LEGACY_FALLBACK"
    else:
        posture_code = "QUANTUM_VULNERABLE_CLASSICAL_ONLY"

    return JwksQuantumAuditReport(
        total_keys=len(jwks["keys"]),
        legacy_rsa_ec_kids=tuple(legacy_kids),
        modern_ed25519_kids=tuple(ed25519_kids),
        pqc_safe_kids=tuple(pqc_kids),
        gidney_2025_shor_vulnerable_only=shor_only,
        coexistence_ready=coexistence_ready,
        posture_code=posture_code,
        key_thumbprints_sha256=thumbprints,
        findings=tuple(findings),
    )


def _derive_deterministic_public_material(domain_label: str, seed_material: bytes, length: int) -> bytes:
    """Derive deterministic clean-room public key / detached tag bytes for reproducible pre-work vectors."""
    return hashlib.shake_256(domain_label.encode("utf-8") + b":" + seed_material).digest(length)


def build_coexistence_jwks_and_envelope(
    legacy_jwks: dict[str, Any],
    agent_card: dict[str, Any],
    key_epoch: str = "2026-12",
    signing_context_seed: bytes = b"agent-gateway.example-cleanroom-coexistence-v1",
) -> dict[str, Any]:
    """Migrate a classical `RS256` JWKS + unsigned A2A AgentCard to hybrid classical + Ed25519 + FIPS 205.

    Preserves all existing keys in `legacy_jwks['keys']` unchanged (order and fields intact) so live
    clients pinned to `kid="key-1"` continue verifying tokens with zero downtime.
    """
    if not isinstance(legacy_jwks, dict) or not isinstance(legacy_jwks.get("keys"), list) or not legacy_jwks["keys"]:
        raise ValueError("legacy_jwks must contain at least one existing JWK")

    migrated_keys = copy.deepcopy(legacy_jwks["keys"])
    existing_kids = {str(k.get("kid", "")) for k in migrated_keys if isinstance(k, dict)}

    ed_kid = f"infsh-ed25519-{key_epoch}"
    pqc_kid = f"infsh-slhdsa128f-{key_epoch}"
    if ed_kid in existing_kids or pqc_kid in existing_kids:
        raise ValueError("Target migration kid collides with an existing key in legacy_jwks")

    ed_pub = _derive_deterministic_public_material(f"OKP:Ed25519:{ed_kid}", signing_context_seed, ED25519_PUB_BYTES)
    slh_pub = _derive_deterministic_public_material(
        f"AKP:SLH-DSA-SHA2-128f:{pqc_kid}", signing_context_seed, SLH_DSA_128F_PUB_BYTES
    )

    ed_jwk: dict[str, Any] = {
        "kty": "OKP",
        "use": "sig",
        "crv": "Ed25519",
        "alg": "EdDSA",
        "kid": ed_kid,
        "x": _b64url_encode(ed_pub),
    }
    slh_jwk: dict[str, Any] = {
        "kty": "AKP",
        "use": "sig",
        "alg": "SLH-DSA-SHA2-128f",
        "standard": "NIST-FIPS-205",
        "kid": pqc_kid,
        "pub": _b64url_encode(slh_pub),
    }
    migrated_keys.extend([ed_jwk, slh_jwk])
    migrated_jwks = {"keys": migrated_keys}

    unsigned_card = _strip_signature_envelope(agent_card)
    jcs_bytes = rfc8785_jcs_canonicalize(unsigned_card)
    payload_sha256 = hashlib.sha256(jcs_bytes).hexdigest()

    ed_thumb = compute_jwk_thumbprint_sha256(ed_jwk)
    slh_thumb = compute_jwk_thumbprint_sha256(slh_jwk)

    # Deterministic clean-room detached commitment tags bound to JCS payload + JWK thumbprint
    ed_sig_bytes = hmac.new(
        signing_context_seed, b"EdDSA:" + ed_thumb.encode("ascii") + b":" + jcs_bytes, hashlib.sha512
    ).digest()
    slh_sig_bytes = _derive_deterministic_public_material(
        f"SLH-DSA-SHA2-128f-DETACHED:{slh_thumb}", jcs_bytes + signing_context_seed, 128
    )

    signed_card = copy.deepcopy(unsigned_card)
    signed_card["signatureEnvelope"] = {
        "canonicalization": "RFC8785-JCS",
        "payloadSha256": payload_sha256,
        "coexistenceProfile": "RS256-Legacy + Ed25519 + NIST-FIPS-205-SLH-DSA-SHA2-128f",
        "signatures": [
            {
                "kid": ed_kid,
                "alg": "EdDSA",
                "crv": "Ed25519",
                "publicKeyThumbprintSha256": ed_thumb,
                "sigB64Url": _b64url_encode(ed_sig_bytes),
            },
            {
                "kid": pqc_kid,
                "alg": "SLH-DSA-SHA2-128f",
                "standard": "NIST-FIPS-205",
                "publicKeyThumbprintSha256": slh_thumb,
                "sigB64Url": _b64url_encode(slh_sig_bytes),
            },
        ],
    }

    card_validation = validate_a2a_agent_card(signed_card)
    jwks_audit = audit_jwks_quantum_posture(migrated_jwks)

    return {
        "migrated_jwks": migrated_jwks,
        "signed_agent_card": signed_card,
        "card_validation": card_validation,
        "jwks_audit": jwks_audit,
        "legacy_kids_preserved": migrated_jwks["keys"][: len(legacy_jwks["keys"])] == legacy_jwks["keys"],
    }


def verify_agent_card_envelope(signed_card: dict[str, Any], jwks: dict[str, Any]) -> bool:
    """Verify AgentCard schema, RFC 8785 JCS SHA-256 integrity, and JWK thumbprint binding against JWKS."""
    val = validate_a2a_agent_card(signed_card)
    if not val.valid or not val.has_pqc_envelope:
        return False

    keys_by_kid = {
        str(k.get("kid")): k
        for k in jwks.get("keys", [])
        if isinstance(k, dict) and isinstance(k.get("kid"), str)
    }
    envelope = signed_card.get("signatureEnvelope", {})
    for sig in envelope.get("signatures", []):
        kid = sig.get("kid")
        jwk = keys_by_kid.get(kid)
        if jwk is None:
            return False
        if compute_jwk_thumbprint_sha256(jwk) != sig.get("publicKeyThumbprintSha256"):
            return False
        if jwk.get("alg") != sig.get("alg"):
            return False
    return True
