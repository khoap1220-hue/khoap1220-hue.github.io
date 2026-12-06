#!/usr/bin/env python3
"""VM Fault-Recovery & Idempotent JSON-RPC Session Supervisor (`vm_rpc_supervisor.py`).

Clean-room Python 3.12 stdlib runtime primitives for persistent cloud VMs across
hypervisor snapshot/suspend/resume cycles, TCP/vsock packet fragmentation, and
dead-peer worker failover:

1. `SuspendResumeClockMonitor`:
   Detects hypervisor pause/snapshot-resume wall-clock discontinuities by comparing
   per-tick `time.monotonic_ns()` deltas against `time.time_ns()` deltas. Under pure
   CPU contention or GC stalls, both clocks advance identically (`skew_ns ~ 0`),
   preventing false positives while immediately invalidating stale TCP keepalive
   generations when wall-vs-monotonic skew crosses `threshold_ms`.

2. `BoundedJsonRpcStreamFramer`:
   Byte-accurate `Content-Length: <N>\\r\\n\\r\\n<UTF-8 JSON>` stream reassembler over
   `bytearray`. Immune to split `Content-Length` headers, 1-byte TCP drip segmentation,
   and multi-byte UTF-8 codepoints split across packet boundaries, with O(1) upfront
   rejection of oversized buffers/headers (`max_buffer_bytes`).

3. `IdempotentRpcSessionRecovery`:
   Tracks in-flight JSON-RPC 2.0 mutations keyed by `idempotency_key` (`SPEC_CLASS_14`),
   enforces `action_interval_ms > 0` pacing between replay bursts (`SPEC_CLASS_12`),
   deduplicates late/replayed responses across reconnects, and deterministically reaps
   orphaned worker process groups (`Zero-Zombie`).
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Literal

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

NS_PER_MS: int = 1_000_000
HEADER_DELIMITER: bytes = b"\r\n\r\n"
DEFAULT_WALL_JUMP_THRESHOLD_MS: int = 1_500
DEFAULT_MAX_BUFFER_BYTES: int = 1_048_576  # 1 MiB hard frame + reassembly ceiling
DEFAULT_MAX_HEADER_BYTES: int = 4_096
DEFAULT_ACTION_INTERVAL_MS: int = 250
DEFAULT_MAX_SETTLED_KEYS: int = 4_096
DEFAULT_REAP_GRACE_MS: int = 200

_DIGITS_ONLY_RE: re.Pattern[bytes] = re.compile(rb"^[0-9]+$")

ClockJumpReason = Literal[
    "NOMINAL",
    "VM_SUSPEND_RESUME_FORWARD_JUMP",
    "VM_SNAPSHOT_ROLLBACK_BACKWARD_JUMP",
]


class StreamFramingError(ValueError):
    """Base error raised on JSON-RPC byte-stream framing violations."""


class FrameBufferOverflowError(StreamFramingError):
    """Raised when buffered bytes or declared Content-Length exceed `max_buffer_bytes`."""


class MalformedFrameHeaderError(StreamFramingError):
    """Raised when HTTP-style frame headers are malformed or omit valid `Content-Length`."""


class InvalidFramePayloadError(StreamFramingError):
    """Raised when a reassembled frame body is invalid UTF-8 or non-JSON-RPC 2.0."""


def _require_positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be an integer > 0, got {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class ClockTickVerdict:
    """Deterministic outcome of a single monotonic-vs-wall clock heartbeat check."""

    jumped: bool
    reason: ClockJumpReason
    delta_monotonic_ns: int
    delta_wall_ns: int
    skew_ns: int
    skew_ms: int
    epoch_generation: int
    keepalive_invalidated: bool


class SuspendResumeClockMonitor:
    """Detects VM pause/resume and snapshot restore discontinuities without CPU-load false positives.

    On Linux guests (`CLOCK_MONOTONIC` vs `CLOCK_REALTIME` updated via `kvm-clock`/PTP),
    halting vCPUs during hypervisor suspend freezes `monotonic_ns()` while wall time jumps
    forward upon guest resume (`delta_wall_ns - delta_monotonic_ns >= threshold_ns`).
    Conversely, heavy guest CPU saturation stalls the thread on both clocks equally,
    keeping `|delta_wall_ns - delta_monotonic_ns|` near zero.
    """

    def __init__(
        self,
        threshold_ms: int = DEFAULT_WALL_JUMP_THRESHOLD_MS,
        *,
        monotonic_ns_fn: Callable[[], int] = time.monotonic_ns,
        wall_ns_fn: Callable[[], int] = time.time_ns,
        on_invalidate_keepalive: Callable[[ClockTickVerdict], None] | None = None,
    ) -> None:
        self._threshold_ms: int = _require_positive_int(threshold_ms, "threshold_ms")
        self._threshold_ns: int = self._threshold_ms * NS_PER_MS
        self._monotonic_ns_fn = monotonic_ns_fn
        self._wall_ns_fn = wall_ns_fn
        self._on_invalidate_keepalive = on_invalidate_keepalive
        self._lock = threading.Lock()
        self._epoch_generation: int = 0
        self._prev_mono_ns: int = self._monotonic_ns_fn()
        self._prev_wall_ns: int = self._wall_ns_fn()

    @property
    def threshold_ms(self) -> int:
        return self._threshold_ms

    @property
    def epoch_generation(self) -> int:
        with self._lock:
            return self._epoch_generation

    def is_keepalive_generation_valid(self, observed_generation: int) -> bool:
        """Return True iff `observed_generation` matches the current post-resume epoch."""
        if isinstance(observed_generation, bool) or not isinstance(observed_generation, int):
            return False
        with self._lock:
            return observed_generation == self._epoch_generation

    def reset(self) -> None:
        """Re-anchor baseline clocks without advancing `epoch_generation`."""
        with self._lock:
            self._prev_mono_ns = self._monotonic_ns_fn()
            self._prev_wall_ns = self._wall_ns_fn()

    def tick(self) -> ClockTickVerdict:
        """Sample monotonic and wall clocks, returning jump verdict and invalidating stale keepalives."""
        callback: Callable[[ClockTickVerdict], None] | None = None
        with self._lock:
            now_mono_ns = self._monotonic_ns_fn()
            now_wall_ns = self._wall_ns_fn()

            delta_mono_ns = max(0, now_mono_ns - self._prev_mono_ns)
            delta_wall_ns = now_wall_ns - self._prev_wall_ns
            skew_ns = delta_wall_ns - delta_mono_ns
            skew_ms = abs(skew_ns) // NS_PER_MS

            self._prev_mono_ns = now_mono_ns
            self._prev_wall_ns = now_wall_ns

            reason: ClockJumpReason = "NOMINAL"
            jumped = False
            if skew_ns >= self._threshold_ns:
                jumped = True
                reason = "VM_SUSPEND_RESUME_FORWARD_JUMP"
                self._epoch_generation += 1
            elif skew_ns <= -self._threshold_ns:
                jumped = True
                reason = "VM_SNAPSHOT_ROLLBACK_BACKWARD_JUMP"
                self._epoch_generation += 1

            verdict = ClockTickVerdict(
                jumped=jumped,
                reason=reason,
                delta_monotonic_ns=delta_mono_ns,
                delta_wall_ns=delta_wall_ns,
                skew_ns=skew_ns,
                skew_ms=skew_ms,
                epoch_generation=self._epoch_generation,
                keepalive_invalidated=jumped,
            )
            if jumped and self._on_invalidate_keepalive is not None:
                callback = self._on_invalidate_keepalive

        if callback is not None:
            callback(verdict)
        return verdict


class BoundedJsonRpcStreamFramer:
    """Byte-exact `Content-Length` JSON-RPC 2.0 stream reassembler with hard DoS buffer cap.

    Invariants:
    - Slicing is strictly in UTF-8 byte offsets on an internal `bytearray` — never `str` codepoints.
    - Multi-byte UTF-8 sequences (`2..4` bytes) and `Content-Length` headers split arbitrarily across
      TCP/vsock segments decode losslessly once the full byte count arrives.
    - Both buffered byte growth and declared `Content-Length` values exceeding `max_buffer_bytes`
      purge the receive buffer immediately and raise `FrameBufferOverflowError`.
    """

    def __init__(
        self,
        max_buffer_bytes: int = DEFAULT_MAX_BUFFER_BYTES,
        *,
        max_header_bytes: int = DEFAULT_MAX_HEADER_BYTES,
    ) -> None:
        self._max_buffer_bytes: int = _require_positive_int(max_buffer_bytes, "max_buffer_bytes")
        raw_hdr_cap = _require_positive_int(max_header_bytes, "max_header_bytes")
        self._max_header_bytes: int = min(raw_hdr_cap, self._max_buffer_bytes)
        self._buf = bytearray()
        self._parsed_body_offset: int | None = None
        self._parsed_content_length: int | None = None

    @property
    def max_buffer_bytes(self) -> int:
        return self._max_buffer_bytes

    @property
    def buffered_bytes(self) -> int:
        return len(self._buf)

    def reset(self) -> None:
        """Clear partial receive state deterministically."""
        self._buf.clear()
        self._parsed_body_offset = None
        self._parsed_content_length = None

    def encode_frame(self, payload: Mapping[str, Any]) -> bytes:
        """Serialize a JSON-RPC 2.0 dictionary into a `Content-Length` byte frame."""
        if payload.get("jsonrpc") != "2.0":
            raise InvalidFramePayloadError("Outbound JSON-RPC payload must set 'jsonrpc': '2.0'")
        body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        header_bytes = f"Content-Length: {len(body_bytes)}\r\n\r\n".encode("ascii")
        frame = header_bytes + body_bytes
        if len(frame) > self._max_buffer_bytes:
            raise FrameBufferOverflowError(
                f"Encoded frame ({len(frame)} bytes) exceeds max_buffer_bytes ({self._max_buffer_bytes})"
            )
        return frame

    def feed(self, chunk: bytes | bytearray | memoryview) -> list[dict[str, Any]]:
        """Append raw transport bytes and return zero or more complete JSON-RPC 2.0 messages."""
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError(f"chunk must be bytes-like, got {type(chunk).__name__}")
        if len(chunk) == 0:
            return []

        if len(self._buf) + len(chunk) > self._max_buffer_bytes:
            self.reset()
            raise FrameBufferOverflowError(
                f"Receive buffer cap ({self._max_buffer_bytes} bytes) exceeded on {len(chunk)}-byte chunk"
            )

        self._buf.extend(chunk)
        messages: list[dict[str, Any]] = []

        while True:
            if self._parsed_content_length is None:
                delim_idx = self._buf.find(HEADER_DELIMITER)
                if delim_idx == -1:
                    if len(self._buf) > self._max_header_bytes:
                        self.reset()
                        raise MalformedFrameHeaderError(
                            f"Header delimiter \\r\\n\\r\\n not found within {self._max_header_bytes} bytes"
                        )
                    break

                if delim_idx > self._max_header_bytes:
                    self.reset()
                    raise MalformedFrameHeaderError(
                        f"Header block ({delim_idx} bytes) exceeds max_header_bytes ({self._max_header_bytes})"
                    )

                header_block = bytes(self._buf[:delim_idx])
                content_length = self._parse_content_length(header_block)
                body_offset = delim_idx + len(HEADER_DELIMITER)

                if content_length > self._max_buffer_bytes or (body_offset + content_length) > self._max_buffer_bytes:
                    self.reset()
                    raise FrameBufferOverflowError(
                        f"Declared Content-Length ({content_length}) plus {body_offset}-byte header "
                        f"exceeds max_buffer_bytes ({self._max_buffer_bytes})"
                    )

                self._parsed_body_offset = body_offset
                self._parsed_content_length = content_length

            assert self._parsed_body_offset is not None
            assert self._parsed_content_length is not None
            frame_end = self._parsed_body_offset + self._parsed_content_length
            if len(self._buf) < frame_end:
                break

            raw_body = bytes(self._buf[self._parsed_body_offset : frame_end])
            del self._buf[:frame_end]
            self._parsed_body_offset = None
            self._parsed_content_length = None

            messages.append(self._decode_jsonrpc_body(raw_body))

        return messages

    def _parse_content_length(self, header_block: bytes) -> int:
        if not header_block:
            self.reset()
            raise MalformedFrameHeaderError("Empty frame header block")

        parsed_length: int | None = None
        for raw_line in header_block.split(b"\r\n"):
            if not raw_line:
                self.reset()
                raise MalformedFrameHeaderError("Unexpected blank line inside frame header block")
            colon_idx = raw_line.find(b":")
            if colon_idx <= 0:
                self.reset()
                raise MalformedFrameHeaderError("Malformed header line missing ':' separator")

            name = raw_line[:colon_idx].strip().lower()
            value = raw_line[colon_idx + 1 :].strip()
            if name == b"content-length":
                if not _DIGITS_ONLY_RE.fullmatch(value):
                    self.reset()
                    raise MalformedFrameHeaderError("Invalid non-digit Content-Length header value")
                candidate = int(value.decode("ascii"), 10)
                if parsed_length is not None and parsed_length != candidate:
                    self.reset()
                    raise MalformedFrameHeaderError("Conflicting duplicate Content-Length headers")
                parsed_length = candidate

        if parsed_length is None:
            self.reset()
            raise MalformedFrameHeaderError("Missing required Content-Length header")
        return parsed_length

    def _decode_jsonrpc_body(self, raw_body: bytes) -> dict[str, Any]:
        try:
            text = raw_body.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            self.reset()
            raise InvalidFramePayloadError(f"Invalid UTF-8 sequence in JSON-RPC body: {exc}") from exc

        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as exc:
            self.reset()
            raise InvalidFramePayloadError(f"Malformed JSON in frame body: {exc.msg}") from exc

        if not isinstance(decoded, dict) or decoded.get("jsonrpc") != "2.0":
            self.reset()
            raise InvalidFramePayloadError("Frame payload must be a JSON-RPC 2.0 object")
        return decoded


@dataclass(slots=True)
class RpcCallRecord:
    """State record for an outbound idempotent JSON-RPC 2.0 call."""

    rpc_id: str | int
    method: str
    params: dict[str, Any]
    idempotency_key: str
    created_mono_ns: int
    epoch_generation: int
    replay_count: int = 0
    settled: bool = False
    settled_response: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class DuplicateResponseOutcome:
    """Classification returned when ingesting an inbound JSON-RPC response."""

    accepted: bool
    is_duplicate: bool
    unknown_call: bool
    rpc_id: str | int | None
    idempotency_key: str | None
    response: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ReplayBatchResult:
    """Deterministic batch of encoded JSON-RPC frames emitted on session reconnect."""

    throttled: bool
    retry_after_ms: int
    replayed_keys: tuple[str, ...]
    frames: tuple[bytes, ...]


@dataclass(frozen=True, slots=True)
class WorkerReapReport:
    """Audit record produced when reaping a dead or wedged guest/worker subprocess tree."""

    pid: int
    pgid: int | None
    returncode: int | None
    escalated_to_kill: bool
    elapsed_ms: int


class IdempotentRpcSessionRecovery:
    """Idempotent JSON-RPC in-flight replay ledger and Zero-Zombie worker failover supervisor.

    Hard invariants:
    - `SPEC_CLASS_12`: Rejects `action_interval_ms <= 0` and throttles back-to-back replay bursts
      until `action_interval_ms` has elapsed on the monotonic clock.
    - `SPEC_CLASS_14`: Requires non-empty `idempotency_key` on every tracked call, embeds it into
      outbound `params["idempotency_key"]`, prevents duplicate outbound submission of settled keys,
      and deduplicates duplicate responses arriving across socket reconnects.
    - `Zero-Zombie`: Spawns managed workers in isolated process groups (`start_new_session=True` on
      POSIX, `CREATE_NEW_PROCESS_GROUP` on Windows) and reaps the full group + closes stdio pipes.
    """

    def __init__(
        self,
        *,
        action_interval_ms: int = DEFAULT_ACTION_INTERVAL_MS,
        clock_monitor: SuspendResumeClockMonitor | None = None,
        framer: BoundedJsonRpcStreamFramer | None = None,
        max_settled_keys: int = DEFAULT_MAX_SETTLED_KEYS,
        monotonic_ns_fn: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        if isinstance(action_interval_ms, bool) or not isinstance(action_interval_ms, int) or action_interval_ms <= 0:
            raise ValueError(f"action_interval_ms must be an integer > 0 (SPEC_CLASS_12), got {action_interval_ms!r}")
        self._action_interval_ms: int = action_interval_ms
        self._action_interval_ns: int = action_interval_ms * NS_PER_MS
        self._max_settled_keys: int = _require_positive_int(max_settled_keys, "max_settled_keys")
        self._monotonic_ns_fn = monotonic_ns_fn
        self._clock_monitor = clock_monitor or SuspendResumeClockMonitor(monotonic_ns_fn=monotonic_ns_fn)
        self._framer = framer or BoundedJsonRpcStreamFramer()

        self._lock = threading.Lock()
        self._inflight_by_key: OrderedDict[str, RpcCallRecord] = OrderedDict()
        self._key_by_rpc_id: dict[str | int, str] = {}
        self._settled_by_key: OrderedDict[str, RpcCallRecord] = OrderedDict()
        self._settled_rpc_ids: OrderedDict[str | int, str] = OrderedDict()
        self._last_replay_mono_ns: int | None = None
        self._managed_workers: dict[int, subprocess.Popen[bytes]] = {}

    @property
    def action_interval_ms(self) -> int:
        return self._action_interval_ms

    @property
    def inflight_count(self) -> int:
        with self._lock:
            return len(self._inflight_by_key)

    @property
    def active_worker_pids(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(self._managed_workers.keys())

    @staticmethod
    def _validate_idempotency_key(idempotency_key: str) -> str:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string (SPEC_CLASS_14)")
        return idempotency_key.strip()

    @staticmethod
    def _validate_rpc_id(rpc_id: str | int) -> str | int:
        if isinstance(rpc_id, bool) or not isinstance(rpc_id, (str, int)):
            raise ValueError("rpc_id must be a string or integer")
        if isinstance(rpc_id, str) and not rpc_id.strip():
            raise ValueError("rpc_id string must be non-empty")
        return rpc_id

    def register_outbound_call(
        self,
        *,
        rpc_id: str | int,
        method: str,
        params: Mapping[str, Any] | None,
        idempotency_key: str,
    ) -> tuple[RpcCallRecord, bytes | None]:
        """Register an idempotent outbound call and return `(record, wire_frame_or_None)`.

        If `idempotency_key` is already settled, returns `(settled_record, None)` so the caller
        reads the cached outcome without re-transmitting (`SPEC_CLASS_14`). If already in-flight,
        returns the existing `RpcCallRecord` and `None` to suppress duplicate concurrent dispatch.
        """
        clean_key = self._validate_idempotency_key(idempotency_key)
        clean_id = self._validate_rpc_id(rpc_id)
        if not isinstance(method, str) or not method.strip():
            raise ValueError("method must be a non-empty string")

        with self._lock:
            if clean_key in self._settled_by_key:
                return self._settled_by_key[clean_key], None

            if clean_key in self._inflight_by_key:
                return self._inflight_by_key[clean_key], None

            if clean_id in self._key_by_rpc_id or clean_id in self._settled_rpc_ids:
                raise ValueError(f"rpc_id {clean_id!r} conflicts with another tracked idempotency_key")

            wire_params = dict(params) if params is not None else {}
            wire_params["idempotency_key"] = clean_key

            record = RpcCallRecord(
                rpc_id=clean_id,
                method=method.strip(),
                params=wire_params,
                idempotency_key=clean_key,
                created_mono_ns=self._monotonic_ns_fn(),
                epoch_generation=self._clock_monitor.epoch_generation,
            )
            frame = self._framer.encode_frame(
                {
                    "jsonrpc": "2.0",
                    "id": record.rpc_id,
                    "method": record.method,
                    "params": record.params,
                }
            )
            self._inflight_by_key[clean_key] = record
            self._key_by_rpc_id[clean_id] = clean_key
            return record, frame

    def ingest_response(self, response: Mapping[str, Any]) -> DuplicateResponseOutcome:
        """Process an inbound JSON-RPC 2.0 response and deduplicate reconnect/replay duplicates."""
        if response.get("jsonrpc") != "2.0" or ("result" not in response and "error" not in response):
            raise InvalidFramePayloadError("Inbound message is not a valid JSON-RPC 2.0 response")

        rpc_id = response.get("id")
        result_obj = response.get("result")
        embedded_key: str | None = None
        if isinstance(result_obj, Mapping) and isinstance(result_obj.get("idempotency_key"), str):
            embedded_key = result_obj["idempotency_key"].strip() or None

        response_copy = dict(response)

        with self._lock:
            # 1. Check if already settled by idempotency_key or rpc_id (reconnect duplicate)
            if embedded_key is not None and embedded_key in self._settled_by_key:
                settled_rec = self._settled_by_key[embedded_key]
                return DuplicateResponseOutcome(
                    accepted=False,
                    is_duplicate=True,
                    unknown_call=False,
                    rpc_id=settled_rec.rpc_id,
                    idempotency_key=embedded_key,
                    response=settled_rec.settled_response or response_copy,
                )

            if isinstance(rpc_id, (str, int)) and not isinstance(rpc_id, bool) and rpc_id in self._settled_rpc_ids:
                settled_key = self._settled_rpc_ids[rpc_id]
                settled_rec = self._settled_by_key.get(settled_key)
                return DuplicateResponseOutcome(
                    accepted=False,
                    is_duplicate=True,
                    unknown_call=False,
                    rpc_id=rpc_id,
                    idempotency_key=settled_key,
                    response=settled_rec.settled_response if settled_rec and settled_rec.settled_response else response_copy,
                )

            # 2. Match active in-flight call
            matched_key: str | None = None
            if embedded_key is not None and embedded_key in self._inflight_by_key:
                matched_key = embedded_key
            elif isinstance(rpc_id, (str, int)) and not isinstance(rpc_id, bool):
                matched_key = self._key_by_rpc_id.get(rpc_id)

            if matched_key is None:
                return DuplicateResponseOutcome(
                    accepted=False,
                    is_duplicate=False,
                    unknown_call=True,
                    rpc_id=rpc_id if isinstance(rpc_id, (str, int)) and not isinstance(rpc_id, bool) else None,
                    idempotency_key=embedded_key,
                    response=response_copy,
                )

            record = self._inflight_by_key.pop(matched_key)
            self._key_by_rpc_id.pop(record.rpc_id, None)
            record.settled = True
            record.settled_response = response_copy

            self._settled_by_key[matched_key] = record
            self._settled_rpc_ids[record.rpc_id] = matched_key
            while len(self._settled_by_key) > self._max_settled_keys:
                evicted_key, evicted_rec = self._settled_by_key.popitem(last=False)
                self._settled_rpc_ids.pop(evicted_rec.rpc_id, None)
                del evicted_key

            return DuplicateResponseOutcome(
                accepted=True,
                is_duplicate=False,
                unknown_call=False,
                rpc_id=record.rpc_id,
                idempotency_key=matched_key,
                response=response_copy,
            )

    def build_replay_batch(self) -> ReplayBatchResult:
        """Build deterministic FIFO replay frames for unacknowledged calls after reconnect/resume."""
        with self._lock:
            if not self._inflight_by_key:
                return ReplayBatchResult(throttled=False, retry_after_ms=0, replayed_keys=(), frames=())

            now_mono_ns = self._monotonic_ns_fn()
            if self._last_replay_mono_ns is not None:
                elapsed_ns = max(0, now_mono_ns - self._last_replay_mono_ns)
                if elapsed_ns < self._action_interval_ns:
                    remaining_ns = self._action_interval_ns - elapsed_ns
                    retry_after_ms = max(1, (remaining_ns + NS_PER_MS - 1) // NS_PER_MS)
                    return ReplayBatchResult(
                        throttled=True,
                        retry_after_ms=retry_after_ms,
                        replayed_keys=(),
                        frames=(),
                    )

            self._last_replay_mono_ns = now_mono_ns
            self._framer.reset()

            keys: list[str] = []
            frames: list[bytes] = []
            current_epoch = self._clock_monitor.epoch_generation
            for key, record in self._inflight_by_key.items():
                record.replay_count += 1
                record.epoch_generation = current_epoch
                frame = self._framer.encode_frame(
                    {
                        "jsonrpc": "2.0",
                        "id": record.rpc_id,
                        "method": record.method,
                        "params": record.params,
                    }
                )
                keys.append(key)
                frames.append(frame)

            return ReplayBatchResult(
                throttled=False,
                retry_after_ms=0,
                replayed_keys=tuple(keys),
                frames=tuple(frames),
            )

    def spawn_managed_worker(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.Popen[bytes]:
        """Spawn a worker subprocess inside an isolated process group for deterministic reaping."""
        if not argv:
            raise ValueError("argv must contain at least the executable path")

        merged_env = dict(os.environ if env is None else env)
        merged_env["PYTHONDONTWRITEBYTECODE"] = "1"

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": cwd,
            "env": merged_env,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        elif os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP

        proc: subprocess.Popen[bytes] = subprocess.Popen(list(argv), **popen_kwargs)
        with self._lock:
            self._managed_workers[proc.pid] = proc
        return proc

    def reap_worker(
        self,
        proc: subprocess.Popen[bytes],
        *,
        grace_timeout_ms: int = DEFAULT_REAP_GRACE_MS,
    ) -> WorkerReapReport:
        """Deterministically terminate, force-kill if wedged, waitpid, and close stdio handles."""
        grace_ms = _require_positive_int(grace_timeout_ms, "grace_timeout_ms")
        start_ns = time.monotonic_ns()
        pid = proc.pid
        pgid: int | None = None
        escalated = False

        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass

        try:
            if proc.poll() is None:
                if os.name == "posix":
                    try:
                        pgid = os.getpgid(pid)
                        os.killpg(pgid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                else:
                    try:
                        proc.terminate()
                    except OSError:
                        pass

                try:
                    proc.wait(timeout=grace_ms / 1000.0)
                except subprocess.TimeoutExpired:
                    escalated = True
                    if os.name == "posix":
                        try:
                            target_pgid = pgid if pgid is not None else os.getpgid(pid)
                            os.killpg(target_pgid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                    proc.wait(timeout=max(1.0, grace_ms / 1000.0))
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
            with self._lock:
                self._managed_workers.pop(pid, None)

        elapsed_ms = max(0, (time.monotonic_ns() - start_ns) // NS_PER_MS)
        return WorkerReapReport(
            pid=pid,
            pgid=pgid,
            returncode=proc.returncode,
            escalated_to_kill=escalated,
            elapsed_ms=elapsed_ms,
        )

    def close(self, *, grace_timeout_ms: int = DEFAULT_REAP_GRACE_MS) -> list[WorkerReapReport]:
        """Reap all managed workers and reset partial framer buffers (`Acquire -> Execute -> Restore`)."""
        with self._lock:
            workers = list(self._managed_workers.values())
        reports = [self.reap_worker(proc, grace_timeout_ms=grace_timeout_ms) for proc in workers]
        self._framer.reset()
        return reports

    def __enter__(self) -> IdempotentRpcSessionRecovery:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _run_self_benchmark(iterations: int) -> dict[str, Any]:
    _require_positive_int(iterations, "iterations")
    framer = BoundedJsonRpcStreamFramer(max_buffer_bytes=65_536)
    sample_frame = framer.encode_frame(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "vm.netns.rebind",
            "params": {"iface": "tap0", "label": "λ-node-東京-🚀", "idempotency_key": "bench-ik-1"},
        }
    )
    split_a = sample_frame[:11]
    split_b = sample_frame[11 : len(sample_frame) - 5]
    split_c = sample_frame[len(sample_frame) - 5 :]

    t0 = time.perf_counter_ns()
    decoded_total = 0
    for _ in range(iterations):
        framer.feed(split_a)
        framer.feed(split_b)
        decoded_total += len(framer.feed(split_c))
    elapsed_ns = max(1, time.perf_counter_ns() - t0)

    return {
        "iterations": iterations,
        "decoded_frames": decoded_total,
        "elapsed_ms": elapsed_ns // NS_PER_MS,
        "throughput_frames_per_sec": (decoded_total * 1_000_000_000) // elapsed_ns,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Hand VM Fault-Recovery & Idempotent JSON-RPC Supervisor micro-benchmark"
    )
    parser.add_argument("--benchmark-iterations", type=int, default=10_000)
    args = parser.parse_args(argv)
    metrics = _run_self_benchmark(args.benchmark_iterations)
    sys.stdout.write(json.dumps(metrics, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
