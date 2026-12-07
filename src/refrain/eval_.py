# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Refrain evaluator.

Walks an `IRProtocol` against an input `Source`, producing a stream of
events. Two phases:

  1. **Setup** — instantiate one `PrimitiveImpl` per `IRCall`,
     pre-resolve static arguments (numbers, strings, tuples), and
     classify which arguments are dynamic stream inputs that must be
     evaluated per-chunk. Pre-compute control values (Phase 0d controls
     are static at session start; the `--set control=value` ergonomic
     for runtime tuning is a Phase 0e concern).
  2. **Run** — per chunk pulled from the source, walk each IR stream's
     expression with primitive `.step()` calls, evaluate `reward.*`,
     apply output bindings, apply inhibit gating at the output stage,
     emit events.

Output is an iterator of `Event` records that the caller can print to
JSON-lines, aggregate, or stream to a downstream consumer.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import numpy as np

from . import primitive_impls as impls
from .advisor import Advisor, AdviceError, ChunkFacts
from .ir import (
    IRArray,
    IRBinaryOp,
    IRBlockExpr,
    IRBoolLit,
    IRCall,
    IRConditional,
    IRControlRef,
    IRExpr,
    MASKED_HOLD_PRIMITIVES,
    IRNumberLit,
    IRProtocol,
    IRRewardField,
    IRStreamRef,
    IRStringLit,
    IRThresholdRef,
    IRTuple,
)
from .sources import Source
from .control_expr import evaluate as _eval_control_expr
from .control_expr import lower_protocol


# ---------------------------------------------------------------------------
# Event records
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Event:
    """One unit of evaluator output.

    `timestamp_s`  — start-of-recording-relative time in seconds
    `channel`      — the output-binding name (`audio_gain`, `audio_chime`, ...)
    `kind`         — `"value"` for analog channels, `"event"` for discrete
    `value`        — float in [0, 1] for analog; None for events
    """

    timestamp_s: float
    channel: str
    kind: str
    value: float | None


# ---------------------------------------------------------------------------
# Static-argument classification per primitive
# ---------------------------------------------------------------------------


# Maps primitive name -> tuple of `dynamic` arg keys (in order). All other
# args extracted from the IRCall become the static-args dict that the
# impl's __init__ receives.
#
# "_pos_0" / "_pos_1" mean "the Nth positional arg." Pipeline staging
# threads the previous stage's chunk as the first positional arg, so most
# transform primitives consume it that way.
_DYNAMIC_ARG_KEYS: dict[str, tuple[str, ...]] = {
    "bipolar": ("_RAW",),       # special: receives the raw multi-channel chunk
    "referential": ("_RAW",),
    "bandpass": ("_pos_0",),
    "band_envelope": ("_pos_0",),  # single-input pipeline stage
    "hilbert": ("_pos_0",),
    "magnitude": ("_pos_0",),
    "rectify": ("_pos_0",),
    "sqrt": ("_pos_0",),
    "smooth": ("_pos_0",),
    "differentiate": ("_pos_0",),
    # `signal` is the threshold-type form; `_pos_0` the pipeline-stage form,
    # where the resolver threads the previous stage in positionally exactly
    # as it does for `auto_range`. Only one of the two is ever present. The
    # stage form used to classify the threaded input as a *static* arg and
    # then call `.step()` with nothing (refrain#94).
    "percentile": ("signal", "_pos_0"),
    "auto_range": ("_pos_0",),
    "absolute": (),
    "above": ("_pos_0", "_pos_1"),
    "at_or_above": ("_pos_0", "_pos_1"),
    "below": ("_pos_0", "_pos_1"),
    "inside": ("_pos_0",),
    "all_of": ("_array",),       # special: array of conditions
    "any_of": ("_array",),
    "dwell": ("condition",),
    "dwell_rearm": ("condition",),
    "hold_for": ("condition",),
    "sigmoid": ("_pos_0",),
    "linear": ("_pos_0",),
    "bandpower": ("input",),
    "coherence": ("input_a", "input_b"),
    "autocorr": ("_pos_0",),     # single-input pipeline stage; input is positional 0
    # threshold/inhibit constructors with no dynamic inputs
    "mute": (),
    "freeze": (),
    "hold": (),
    "flag": (),
    "ratio": (),
}


# Slots that usually hold a compile-time constant (`absolute(value:)`) or
# nothing at all (`passthrough()`, the identity montage), but which the
# resolver will also fill with a reference to another stream:
#
#   threshold "t" { signal = "env"; type = absolute(value: "slow") }
#   inhibit "contact_loss" { metric = passthrough(input: "skin_rate") ... }
#
# Both are ordinary things to write, and for the second there is no other
# spelling at all: an inhibit's metric has to be a primitive call, so naming
# one derive as the metric means wrapping it in something. Both resolved
# cleanly, and then `_instantiate_call` threw the resolved reference away —
# `absolute` tried to `float()` it, and `passthrough` was built as a montage
# over the raw multi-channel source, whose arity check is what actually
# raised. See refrain#94.
#
# When the slot does hold a reference the primitive is an identity over the
# stream that reference names, so the slot is dynamic rather than static.
_REFERENCE_SLOTS: dict[str, str] = {
    "absolute": "value",
    "passthrough": "input",
}


def _reference_slot(call: IRCall) -> IRExpr | None:
    """The resolved stream reference filling one of `_REFERENCE_SLOTS`, or
    None when this call's slot holds a constant (or is absent)."""
    key = _REFERENCE_SLOTS.get(call.callee)
    if key is None:
        return None
    for arg in call.args:
        if arg.name == key and isinstance(arg.value, IRStreamRef):
            return arg.value
    return None


def _classify_call(call: IRCall) -> tuple[dict[str, Any], list[IRExpr]]:
    """Split an IRCall's args into (static_kwargs, dynamic_arg_exprs).

    `static_kwargs` ends up at the impl's __init__; `dynamic_arg_exprs`
    are IR expressions evaluated per chunk and passed to `.step()`.
    """
    dynamic_keys = _DYNAMIC_ARG_KEYS.get(call.callee, ())
    if _reference_slot(call) is not None:
        dynamic_keys = dynamic_keys + (_REFERENCE_SLOTS[call.callee],)
    static: dict[str, Any] = {}
    dynamic: list[IRExpr] = []

    # Positional args by index.
    positional = [a for a in call.args if a.name is None]
    named = {a.name: a.value for a in call.args if a.name is not None}

    # Pull out dynamic args (by name or position).
    used_positional = set()
    for key in dynamic_keys:
        if key.startswith("_pos_"):
            idx = int(key.split("_")[-1])
            if idx < len(positional):
                dynamic.append(positional[idx].value)
                used_positional.add(idx)
        elif key == "_RAW":
            # Marked separately; the evaluator threads the raw chunk in.
            pass
        elif key == "_array":
            # all_of/any_of: the single positional arg is an array of
            # conditions; we expand it to a list of dynamic args.
            if not positional:
                raise ValueError(f"{call.callee}: expected an array of conditions")
            arr = positional[0].value
            used_positional.add(0)
            if not isinstance(arr, IRArray):
                raise ValueError(f"{call.callee}: expected an IRArray, got {type(arr).__name__}")
            dynamic.extend(arr.elements)
        else:
            if key in named:
                dynamic.append(named.pop(key))

    # Remaining positional args become static (used as `_pos_N` keys at
    # impl construction time if needed; for now only `bandpass` uses
    # positional `band` etc., which the resolver already named).
    for i, parg in enumerate(positional):
        if i in used_positional:
            continue
        # Some primitives take a value as a positional arg (e.g.
        # absolute(value)). Use _pos_N naming convention.
        static[f"_pos_{i}"] = _to_python_value(parg.value)

    # Named static args.
    for name, value in named.items():
        static[name] = _to_python_value(value)

    # Per-primitive static-arg massaging (rename numeric durations to *_ms etc.)
    static = _massage_static_args(call.callee, static)

    return static, dynamic


def _to_python_value(expr: IRExpr) -> Any:
    """Convert an IR literal-ish expression to a plain Python value
    usable as a primitive constructor argument."""
    if isinstance(expr, IRNumberLit):
        # Convert duration units to ms for uniform constructor handling.
        if expr.unit in ("ms",):
            return float(expr.value)
        if expr.unit == "s":
            return float(expr.value * 1000.0)
        if expr.unit == "min":
            return float(expr.value * 60_000.0)
        return float(expr.value)
    if isinstance(expr, IRStringLit):
        return expr.value
    if isinstance(expr, IRBoolLit):
        return expr.value
    if isinstance(expr, IRTuple):
        return tuple(_to_python_value(e) for e in expr.elements)
    if isinstance(expr, IRArray):
        return [_to_python_value(e) for e in expr.elements]
    if isinstance(expr, IRCall) and expr.callee == "ratio":
        # `ratio(R)` is a bandwidth constructor: extract the bare number.
        return _to_python_value(expr.args[0].value)
    if isinstance(expr, IRBlockExpr):
        return {k: _to_python_value(v) for k, v in expr.fields.items()}
    # Stream refs and other non-static expressions get returned as-is so
    # the caller can detect and reject them.
    return expr


def _massage_static_args(callee: str, static: dict[str, Any]) -> dict[str, Any]:
    """Rename a few primitive args so the impl constructors stay uniform.

    The IR keeps the original surface name (`tau` for smooth, `window`
    for percentile, etc.) which carries unit info via the float value's
    pre-conversion. Here we normalize to `*_ms` / `*_hz` for impls that
    expect those.
    """
    out = dict(static)
    if callee == "smooth" and "tau" in out:
        out["tau_ms"] = out.pop("tau")
    if callee == "percentile" and "window" in out:
        out["window_ms"] = out.pop("window")
    if callee == "auto_range" and "window" in out:
        out["window_ms"] = out.pop("window")
    if callee == "band_envelope" and "latency" in out:
        out["latency_ms"] = out.pop("latency")
    if callee in ("dwell", "dwell_rearm", "hold_for") and "duration" in out:
        out["duration_ms"] = out.pop("duration")
    if callee == "dwell_rearm" and "rearm" in out:
        out["rearm_ms"] = out.pop("rearm")
    if callee in ("dwell", "dwell_rearm", "hold_for") and "tolerance" in out:
        out["tolerance_ms"] = out.pop("tolerance")
    if callee == "bandpower" and "window" in out:
        out["window_ms"] = out.pop("window")
    if callee == "coherence" and "window" in out:
        out["window_ms"] = out.pop("window")
    if callee == "autocorr":
        if "window" in out:
            out["window_ms"] = out.pop("window")
        if "lag" in out:
            out["lag_ms"] = out.pop("lag")
    if callee == "absolute" and "_pos_0" in out:
        out["value"] = out.pop("_pos_0")
    if callee == "above" or callee == "below":
        # signal/threshold passed dynamically; nothing to massage.
        pass
    if callee in ("mute", "freeze", "hold") and "release" in out:
        out["release_ms"] = out.pop("release")
    return out


# ---------------------------------------------------------------------------
# Stateful-tracker seed/export (Ask 2)
# ---------------------------------------------------------------------------

# Trackers whose rolling-window state persists across sessions. `smooth` is
# fast-settling and deliberately excluded.
_STATEFUL_CALLEES = ("auto_range", "percentile")


def _walk_calls(expr: IRExpr):
    """Yield every IRCall in `expr`, depth-first (args before parent). Mirrors
    the traversal `_instantiate_expr` uses, but yields the calls themselves so
    callers can locate stateful trackers within a derive/threshold."""
    if isinstance(expr, IRCall):
        for arg in expr.args:
            yield from _walk_calls(arg.value)
        yield expr
    elif isinstance(expr, IRBinaryOp):
        yield from _walk_calls(expr.left)
        yield from _walk_calls(expr.right)
    elif isinstance(expr, IRConditional):
        yield from _walk_calls(expr.cond)
        yield from _walk_calls(expr.then_branch)
        yield from _walk_calls(expr.else_branch)
    elif isinstance(expr, IRArray):
        for elt in expr.elements:
            yield from _walk_calls(elt)
    # Other leaves (refs, literals, member access) carry no impl.


def _literal_bound(expr) -> float | None:
    """A control range bound as a plain number, or None when there isn't one.

    `range = (0.5 uV, 30 uV)` resolves to two `IRNumberLit`s whose `value` is
    the authored face number, which is the same number the engine already
    treats as the control's value everywhere else (`_scale_to_ms_if_duration`
    does no unit conversion either). A bound the protocol omitted, or bound to
    another control, has no literal to read and yields None — that side simply
    does not clamp. Mirrored by `literal_bound` in `refrain-core/src/eval.rs`,
    which reads the same `number` node off the wire.
    """
    return float(expr.value) if isinstance(expr, IRNumberLit) else None


class _SeedLatch:
    """Per-seeded-control polled latch (§2.5). Ingests the `from` derive during
    warmup; fires once at the warmup→run edge.

    A control named in some block's `reseed` list (SPEC §4.13) keeps the same
    latch and the same buffer afterwards: `_ingest_reseed_buffers` keeps the
    buffer filling for the rest of the session and `_step_reseeds` fires it
    again at that block's boundary. Two fields carry that, and both stay inert
    for a protocol that declares no `reseed`:

    - `fresh` — samples ingested since the control was last measured. The
      re-seed fires only when it reaches `window_samples`, which is what makes
      "a short window" mean something: the `PercentileImpl` buffer is a
      `maxlen` deque that never shrinks, so buffer length alone would report a
      full window of samples the previous seeding already spent.
    - `history` — one record per seeding event, warm-up included, in order.
      Surfaced by `seed_report()`.
    """

    def __init__(self, *, control_name, control_target, seed, buffer,
                 range_low=None, range_high=None):
        self.control_name = control_name        # bare, for _apply_control + report key
        self.control_target = control_target     # "control/<name>"
        self.from_entity = seed.from_entity       # "derive/<name>"
        self.target_pct = seed.target_pct          # IRExpr (control_ref or number)
        self.scale = float(seed.scale)              # dimensionless multiplier, 1.0 = as measured
        # The control's declared range, as plain numbers, or None on a side the
        # protocol left open or bound to another control. Only consulted when
        # `scale != 1.0` — see `_step_seeds`.
        self.range_low = range_low
        self.range_high = range_high
        # Baked at the evaluator's actual runtime rate by `buffer` itself
        # (PercentileImpl), not re-derived from the rate-independent
        # `seed.window_ms` here — single source of truth, no round-trip.
        self.window_samples = buffer.window_samples
        self.buffer = buffer                        # impls.PercentileImpl (reused storage)
        self.armed = True
        self.fired = False
        self.status = "pending"
        self.value = None
        self.n_samples = 0
        self.at_time_s = None
        self.fresh = 0
        self.history: list[dict] = []
        # Set when the warm-up seed fails closed, which is terminal for this
        # control: the session's output is muted for the rest of its life, so
        # nothing may re-measure the control afterwards and nothing may rewrite
        # the `insufficient_samples` status a host reads to explain the
        # silence. Kept per latch rather than reusing the evaluator-wide
        # `_seed_failed_mute`, because the terminal state belongs to the
        # control that failed, not to the session.
        self.failed_closed = False
        # When a failure mutes (SPEC §4.9.4): None = always; otherwise a
        # boolean expression over switch controls — a guard switched off does
        # not silence the session. Read by `Evaluator._seed_failed_mute`.
        self.live_when = seed.live_when


# ---------------------------------------------------------------------------
# Evaluator
# ---------------------------------------------------------------------------


class Evaluator:
    """Runs a resolved `IRProtocol` against incoming sample chunks.

    Two construction modes:

      - `Evaluator(ir, source)` — *pull-mode*. Wraps a `Source` (file or
        synthetic) and yields events from `run()`. Best for offline
        replay and validation.

      - `Evaluator.live(ir, sample_rate_hz, channel_names)` — *push-mode*.
        Host applications (a recording app, an LSL bridge) hand chunks
        in via `step_chunk(chunk)` and receive the events that fired
        during that chunk. Best for live operation.

    Lifecycle (SPEC §7.1):

        ready  -- start() -->  warmup  -- (auto, after first muted phase)
                                                 \\
                                                  V
                                                  run  -- stop() --> stopped

    During `warmup`, primitive state (filter delay lines, percentile
    windows) continues to update, but output bindings are muted so the
    patient never hears artifacts from filter settling. The protocol
    declares the warmup window via `session.phases[0].output_muted`.

    Mid-session control tuning (SPEC §7.7) goes through `set_control`.
    Filter coefficients recompute warm-restart-style; primitive state
    is preserved across the change.
    """

    def __init__(
        self,
        ir: IRProtocol,
        source: Source | None = None,
        *,
        sample_rate_hz: float | None = None,
        channel_names: tuple[str, ...] | None = None,
        record_streams: bool = False,
        seed_state: dict | None = None,
    ):
        if source is not None:
            if sample_rate_hz is not None or channel_names is not None:
                raise ValueError(
                    "Evaluator: pass either a Source OR explicit "
                    "sample_rate_hz + channel_names, not both"
                )
            self.source = source
            self.sample_rate_hz = source.sample_rate_hz
            self.channel_names = source.channel_names
        else:
            if sample_rate_hz is None or channel_names is None:
                raise ValueError(
                    "Evaluator: in push-mode (no Source), both "
                    "sample_rate_hz and channel_names are required"
                )
            self.source = None
            self.sample_rate_hz = float(sample_rate_hz)
            self.channel_names = tuple(channel_names)
        # The engine runs the LOWERED protocol: every switch-holding control
        # expression is a `control_ref` to a computed control (`control/@N`),
        # exactly what the IR-JSON carries to the Rust core. Lowering returns
        # `ir` itself for a protocol with no switch conditional. The advisor
        # is built from the protocol as written (`_source_ir`).
        self._source_ir = ir
        self._controls_base = control_defaults(ir)
        self.ir, self._computed = lower_protocol(ir, self._controls_base)
        ir = self.ir
        # declared target -> computed controls that read it, document order.
        self._computed_by_read: dict[str, list] = {}
        for _cc in self._computed.values():
            for _t in _cc.reads:
                self._computed_by_read.setdefault(_t, []).append(_cc)

        # impls keyed by id(IRCall). One instance per CALL SITE so state
        # is per-call-site, not shared.
        self._impls: dict[int, impls.PrimitiveImpl] = {}
        # Static control values, resolved once at construction. Computed
        # controls are included under their `control/@N` targets, so a slot
        # bound to one is built, broadcast and retuned like any control.
        self._controls: dict[str, float] = self._resolve_controls()
        # `control_target -> [impls that consumed it at construction]`
        # so set_control(...) can forward updates.
        self._control_deps: dict[str, list[impls.PrimitiveImpl]] = {}
        # Pre-instantiate input/derive/threshold/inhibit primitives.
        self._build_pipeline()
        # One _SeedLatch per seeded control (SPEC §baseline-seeding). Built
        # unconditionally: on the Rust backend (self._rust, set below) these
        # Python latches are simply never stepped — the Rust evaluator owns
        # its own latches — so no backend guard is needed here.
        self._build_seed_latches()
        # Block-boundary re-seeding (SPEC §4.13). Built from the IR once, so
        # the run-time path is a set membership test and a dict lookup rather
        # than a walk over the blocks: every collection here is empty for a
        # protocol that declares no `reseed`, which is what keeps today's
        # per-chunk cost unchanged.
        self._build_reseed_maps()
        # Autopilot advisor (SPEC §7.10, §5): built from the same IR-JSON the
        # Rust core loads, so both engines start from identical configuration.
        self._advisor, self._advisor_error = _build_advisor(
            self._source_ir, self.sample_rate_hz)
        # Seed adaptive tracker state from a prior session (Ask 2). Opt-in;
        # None => today's cold start (bit-identical). Applied after the
        # pipeline exists so the stateful impls are constructed.
        if seed_state:
            self._apply_seed_state(seed_state)
        # Inhibit actions are at the output stage.
        self._inhibit_actions: dict[str, Any] = self._build_inhibit_actions()
        # `hold` (SPEC §4.6): per value channel, the value it emitted at the
        # most recent sample with no mute/freeze and no hold gate up. Absent
        # means no such sample yet, which holds 0. Carried across chunks, so
        # what a hold repeats does not depend on how the host chunks input.
        self._held_values: dict[str, float] = {}
        self._has_hold_action = any(
            isinstance(a, impls.HoldAction) for a in self._inhibit_actions.values()
        )
        # Track output-binding canonical names for event emission order.
        self._output_channels = list(ir.output.keys())

        # Lifecycle state.
        self._state: str = "ready"
        self._samples_pushed: int = 0
        # Phase cursor (N-phase runtime).
        self._phases_samples: list[int] = self._compute_phase_samples()
        self._phase_index: int = 0
        self._phase_elapsed: int = 0
        self._held: bool = False
        self._clock_frozen: bool = False
        # The phase occurrence a re-seed has already fired for, or None. This
        # is deliberately NOT `phase_elapsed == 0`: both engines skip the
        # elapsed increment while the clock is frozen (`_advance_if_due`), and
        # freezing the clock is a public host API, so a practitioner who
        # paused at the start of a re-seeding phase would re-fire the re-seed
        # and restart every downstream hold on every chunk of the pause —
        # identically on both engines, which means the drift gate could not
        # see it. Mirrored by `reseed_fired_phase` in `refrain-core/src/eval.rs`.
        self._reseed_fired_phase: int | None = None
        # When `start(skip_warmup=True)` is used and phase 0 is output-muted,
        # the leading warmup mute is bypassed (offline analysis / tests that
        # don't exercise warmup). Only suppresses the leading-phase mute; any
        # later muted phase (e.g. a mid-session rest or cooldown) still mutes.
        self._skip_leading_warmup_mute: bool = False
        # Snapshot of the phase active during the chunk just processed, kept
        # aligned with last_taps (see current_phase()). index -1 == terminal.
        self._phase_snapshot: dict = {"index": -1}
        # Backward-compatible warmup-window scalar: duration (in samples) of a
        # leading output-muted phase, else 0. Preserves the pre-cursor
        # `_warmup_samples` semantics relied on by existing lifecycle tests.
        self._warmup_samples: int = self._compute_warmup_samples()

        # Per-chunk last-sample values for introspection (the tap API).
        # Repopulated every step_chunk call by `_capture_taps`. Empty
        # before the first step_chunk. See `last_taps()` for the schema.
        self._last_taps: dict[str, float | bool] = {}

        # Per-chunk full stream arrays for benchmark harness use.
        # Only populated when `record_streams=True`. See `last_streams()`.
        self._record_streams: bool = bool(record_streams)
        self._last_streams: dict[str, np.ndarray] = {}

        # The two hold masks, each live only for the stage that sets it and
        # dropped the moment that stage ends (Rust removes the matching env
        # keys at the same points). The observability mask is set twice per
        # chunk, once around the reward stage and once per output channel; the
        # eligibility mask only ever belongs to the output loop. Declared here,
        # as None, so the "which stage is running?" test in `_eval_call` is a
        # value check rather than a `hasattr` — the attribute used to appear on
        # the first chunk and then stay, which left a hold nested in a REWARD
        # condition reading last chunk's masks.
        self._hold_for_eligible: np.ndarray | None = None
        self._hold_for_observable: np.ndarray | None = None

        # Per-channel artifact exemptions (§4.6), resolved once rather than
        # per chunk: `{channel: frozenset(inhibit names that do NOT pause it)}`.
        # A channel with nothing to exempt is absent, and when the whole map is
        # empty the chunk path takes the shared mask unchanged — so a protocol
        # that declares no `exempt` computes exactly what it computed before
        # this existed, from the same single array.
        self._channel_artifact_exempt: dict[str, frozenset[str]] = {}
        for _channel in self.ir.output:
            _names = frozenset(
                ih.name
                for ih in self.ir.inhibits.values()
                if ih.kind == "artifact" and _channel in ih.exempt
            )
            if _names:
                self._channel_artifact_exempt[_channel] = _names

        # Rust backend delegation (set by Evaluator.live when backend="rust").
        # When not None, all public push-mode methods forward to _rust.
        self._backend: str = "python"
        self._rust: Any = None  # refrain_core.RustEvaluator | None
        self._rust_bool_tap_keys: frozenset[str] = frozenset()
        # Stream keys (last_streams) that should be coerced to bool dtype when
        # bridging from Rust (Rust stores all streams as f64 0.0/1.0).
        # Distinct from _rust_bool_tap_keys: stream keys use "reward.event"
        # (dot-separated) while tap keys use "reward/event" (slash-separated).
        self._rust_bool_stream_keys: frozenset[str] = frozenset()

    # -- Live-mode factory --------------------------------------------------

    @classmethod
    def live(
        cls,
        ir: IRProtocol,
        *,
        sample_rate_hz: float,
        channel_names: tuple[str, ...],
        record_streams: bool = False,
        backend: str = "auto",
        seed_state: dict | None = None,
    ) -> Evaluator:
        """Construct a push-mode evaluator. The host calls `start()`,
        then `step_chunk(chunk)` per arriving sample chunk, then `stop()`.

        `backend` selects the evaluation engine:

        - `"auto"` (default): use the compiled Rust core if the `refrain_core`
          wheel is importable, otherwise fall back to the pure-Python engine.
          The two are gated to machine precision in CI, so the choice is
          transparent; this prefers the faster single implementation when it
          is available without making the wheel a hard dependency.
        - `"rust"`: require the Rust core (`refrain_core.RustEvaluator`); raise
          `ImportError` if the wheel is not installed.
        - `"python"`: always use the pure-Python engine.

        All public methods (`start`, `stop`, `step_chunk`, `set_control`,
        `last_taps`, `last_streams`) behave identically across backends.
        """
        if backend not in ("auto", "python", "rust"):
            raise ValueError(
                f"Evaluator.live: unknown backend {backend!r}. "
                "Valid values: 'auto', 'python', 'rust'."
            )
        if backend == "auto":
            backend = "rust" if _refrain_core_available() else "python"
        ev = cls(
            ir,
            sample_rate_hz=sample_rate_hz,
            channel_names=channel_names,
            record_streams=record_streams,
            seed_state=seed_state,
        )
        if backend == "rust":
            ev._backend = "rust"
            ev._rust = _build_rust_evaluator(ir, sample_rate_hz, channel_names, seed_state)
            # Pre-compute the set of tap keys whose values should be returned
            # as Python booleans. Rust stores all taps as f64 (0.0/1.0 for
            # booleans); we coerce them back at the Python boundary.
            ev._rust_bool_tap_keys = _rust_bool_tap_keys(ir)
            # Pre-compute stream keys that need bool coercion.  Reuses the
            # event-channel set from _rust_bool_tap_keys (which already
            # determined which output channels are event-kind) but maps them
            # to the stream key namespace (output/<channel>, reward.event, …).
            ev._rust_bool_stream_keys = _rust_bool_stream_keys(ir)
        return ev

    # -- Lifecycle ----------------------------------------------------------

    @property
    def state(self) -> str:
        """`"ready"` | `"warmup"` | `"run"` | `"stopped"`."""
        if self._rust is not None:
            return self._rust.state()
        return self._state

    @property
    def warmup_remaining_s(self) -> float:
        """Seconds of warmup left, or 0 if not in warmup."""
        if self._rust is not None:
            return self._rust.warmup_remaining_s()
        if self._state != "warmup":
            return 0.0
        if self._phase_index < len(self._phases_samples):
            dur = self._phases_samples[self._phase_index]
        else:
            dur = 0
        return max(0, dur - self._phase_elapsed) / self.sample_rate_hz

    def current_phase(self) -> dict:
        """Snapshot of the phase active during the most recently processed
        chunk. `{"index": -1}`-shaped once the session is terminal."""
        if self._rust is not None:
            return dict(self._rust.current_phase())
        return dict(self._phase_snapshot)

    def advance_phase(self) -> bool:
        """End the current phase now and enter the next; advancing past the
        last phase transitions to `stopped`. Returns False if already stopped."""
        if self._rust is not None:
            return bool(self._rust.advance_phase())
        if self._state == "stopped":
            return False
        self._goto_next_phase()
        self._snapshot_current_phase()
        return True

    def hold(self, held: bool = True) -> bool:
        """Extend a `timed_with_floor` phase past its floor (suppress
        auto-advance). `hold(False)` re-arms the countdown. Returns True if it
        took effect (current phase is timed_with_floor), else False (open holds
        implicitly; `timed` is firm)."""
        if self._rust is not None:
            return bool(self._rust.hold(held))
        ph = self._current_phase_ir()
        if ph is None or ph.mode != "timed_with_floor":
            return False
        self._held = bool(held)
        self._snapshot_current_phase()
        return True

    def set_clock_frozen(self, frozen: bool) -> None:
        """Freeze/resume the phase clock on ANY phase type (transport pause).
        While frozen no auto-advance fires; the countdown resumes from where it
        stopped. Orthogonal to output muting. advance_phase() still works."""
        if self._rust is not None:
            self._rust.set_clock_frozen(bool(frozen))
            return
        self._clock_frozen = bool(frozen)
        if frozen:
            self.reset_held_outputs()
        self._snapshot_current_phase()

    def reset_held_outputs(self) -> None:
        """Invalidate held feedback streaks after audio mute or a data gap."""
        if self._rust is not None:
            self._rust.reset_held_outputs()
            return
        for impl in self._impls.values():
            if isinstance(impl, impls.HoldForImpl):
                impl.reset()
        for expr in self.ir.output.values():
            if isinstance(expr, IRCall) and expr.callee in ("dwell", "dwell_rearm"):
                self._impls[id(expr)].reset()

    def start(self, *, skip_warmup: bool = False) -> None:
        """Enter `warmup` (or directly `run` if the protocol has no
        warmup-muted phase). Call before the first `step_chunk`.

        `skip_warmup=True` jumps straight to `run`, useful for offline
        analysis and tests where the warmup-output-muting behaviour is
        not the thing under test. Real clinical sessions should NEVER
        skip warmup — filter state and percentile windows need the
        warmup window to populate, and the patient would hear settling
        transients without it.
        """
        if self._rust is not None:
            rust_state = self._rust.state()
            if rust_state != "ready":
                raise RuntimeError(f"Evaluator.start() called in state {rust_state!r}")
            self._rust.start(skip_warmup)
            return
        if self._state != "ready":
            raise RuntimeError(f"Evaluator.start() called in state {self._state!r}")
        self._samples_pushed = 0
        self._phase_index = 0
        self._phase_elapsed = 0
        self._held = False
        self._clock_frozen = False
        self._reseed_fired_phase = None
        self._skip_leading_warmup_mute = bool(skip_warmup)
        first = self._current_phase_ir()
        if skip_warmup or first is None:
            self._state = "run"
        elif first.output_muted and self._phase_index == 0:
            self._state = "warmup"
        else:
            self._state = "run"
        self._snapshot_current_phase()

    def _phase_mutes_output(self) -> bool:
        """Whether the current phase suppresses patient-facing output. Any
        `output_muted` phase mutes (warmup AND mid-session rests), except the
        leading warmup phase when `start(skip_warmup=True)` bypassed it."""
        ph = self._current_phase_ir()
        if ph is None or not ph.output_muted:
            return False
        if self._skip_leading_warmup_mute and self._phase_index == 0:
            return False
        return True

    def _snapshot_current_phase(self) -> None:
        """Refresh `_phase_snapshot` from the live cursor. Called from `start()`
        (initial phase, before any chunk) and from `_process_chunk` at
        tap-capture time, so `current_phase()` reflects the phase the most
        recently processed chunk ran under — aligned with `last_taps`."""
        ph = self._current_phase_ir()
        if ph is None:
            self._phase_snapshot = {
                "index": -1, "name": None, "mode": None, "output_muted": False,
                "block": None, "remaining_s": None, "clock_frozen": False, "held": False,
            }
            return
        idx = self._phase_index
        dur = self._phases_samples[idx]
        has_clock = (
            ph.mode in ("timed", "timed_with_floor")
            and not self._held
            and not self._clock_frozen
        )
        remaining = (
            max(0, dur - self._phase_elapsed) / self.sample_rate_hz if has_clock else None
        )
        self._phase_snapshot = {
            "index": idx, "name": ph.name, "mode": ph.mode,
            "output_muted": bool(ph.output_muted), "block": ph.block,
            "remaining_s": remaining, "clock_frozen": self._clock_frozen, "held": self._held,
        }

    def _advance_if_due(self, n: int) -> None:
        ph = self._current_phase_ir()
        if ph is None:
            return
        if not self._clock_frozen:
            self._phase_elapsed += n
        duration = self._phases_samples[self._phase_index]
        auto = ph.mode == "timed" or (ph.mode == "timed_with_floor" and not self._held)
        if (
            auto
            and not self._clock_frozen
            and ph.mode != "open"
            and self._phase_elapsed >= duration
        ):
            self._goto_next_phase()

    def _goto_next_phase(self) -> None:
        if self._state == "warmup":
            self._state = "run"
        self._phase_index += 1
        self._phase_elapsed = 0
        self._held = False
        if self._phase_index >= len(self.ir.session.phases):
            self._state = "stopped"

    def stop(self) -> None:
        """End the session. Subsequent `step_chunk` calls raise."""
        if self._rust is not None:
            self._rust.stop()
            return
        self._state = "stopped"

    def _compute_phase_samples(self) -> list[int]:
        return [
            int(round(ph.duration_ms / 1000.0 * self.sample_rate_hz))
            for ph in self.ir.session.phases
        ]

    def _current_phase_ir(self):
        phases = self.ir.session.phases
        if 0 <= self._phase_index < len(phases):
            return phases[self._phase_index]
        return None

    def _active_block_ir(self):
        """The block the current phase activates, or None (warmup, a rest, a
        blockless protocol). Same lookup the mute gates and the output stage
        make further down `_process_chunk`; separate so the seed slot can ask
        the question without that lookup having to move up the method."""
        ph = self._current_phase_ir()
        if ph is None or ph.block is None:
            return None
        return self.ir.blocks.get(ph.block)

    def _compute_warmup_samples(self) -> int:
        """Look at the first session phase; if `output_muted = true`, its
        duration becomes the warmup window. Otherwise the protocol enters
        `run` immediately."""
        if not self.ir.session.phases:
            return 0
        first = self.ir.session.phases[0]
        if not first.output_muted:
            return 0
        return int(round(first.duration_ms / 1000.0 * self.sample_rate_hz))

    # -- Setup -------------------------------------------------------------

    def _resolve_controls(self) -> dict[str, float]:
        """Read each control's `default` value at session start, plus each
        computed control's value at those defaults."""
        out = dict(self._controls_base)
        for cc in self._computed.values():
            out[cc.target] = cc.default
        return out

    def _build_pipeline(self) -> None:
        # Inputs: each has a single montage call.
        for inp in self.ir.inputs.values():
            self._instantiate_call(inp.montage)
        # Derives, thresholds, inhibits: walk each expression looking for
        # IRCalls to instantiate. We instantiate them depth-first so
        # nested calls are constructed in their dependency order.
        for d in self.ir.derives.values():
            self._instantiate_expr(d.expression)
        for t in self.ir.thresholds.values():
            self._instantiate_call(t.threshold_call)
        for ih in self.ir.inhibits.values():
            self._instantiate_expr(ih.metric)
            self._instantiate_call(ih.threshold)
        # Reward expressions may contain calls.
        if self.ir.reward.continuous is not None:
            self._instantiate_expr(self.ir.reward.continuous)
        if self.ir.reward.event is not None:
            self._instantiate_expr(self.ir.reward.event)
        # Component signals (named reward / suppress-inhibit, v0.2 composite).
        for comp in self.ir.reward.components:
            self._instantiate_expr(comp.signal)
        # Reward bundles (staged protocols): instantiate every declared
        # bundle's exprs so their impls exist and stay warm even while the
        # bundle's block is inactive (dwell timers must keep ticking).
        for rb in self.ir.reward_bundles.values():
            if rb.continuous is not None:
                self._instantiate_expr(rb.continuous)
            if rb.event is not None:
                self._instantiate_expr(rb.event)
        # Output bindings.
        for expr in self.ir.output.values():
            self._instantiate_expr(expr)

    def _instantiate_expr(self, expr: IRExpr) -> None:
        if isinstance(expr, IRCall):
            self._instantiate_call(expr)
        elif isinstance(expr, IRBinaryOp):
            self._instantiate_expr(expr.left)
            self._instantiate_expr(expr.right)
        elif isinstance(expr, IRConditional):
            self._instantiate_expr(expr.cond)
            self._instantiate_expr(expr.then_branch)
            self._instantiate_expr(expr.else_branch)
        elif isinstance(expr, IRArray):
            for elt in expr.elements:
                self._instantiate_expr(elt)
        # Other leaves (refs, literals, member access) don't need an impl.

    def _instantiate_call(self, call: IRCall) -> None:
        if id(call) in self._impls:
            return
        # First instantiate any nested call args.
        for arg in call.args:
            self._instantiate_expr(arg.value)
        static, _dynamic = _classify_call(call)
        # Note any IRControlRefs in the static args *before* substitution
        # so we can later forward set_control updates to this impl.
        control_targets = _collect_control_targets(static)
        # Substitute IRControlRefs with their resolved Python values
        # (SPEC §5.4 / §7.7). `bandpass(center: orf, ...)` picks up
        # `orf`'s default here; live retuning is wired via `set_control`.
        static = _substitute_controls(static, self._controls)
        if call.callee in ("mute", "freeze", "hold", "flag"):
            return
        if call.callee == "ratio":
            return  # bandwidth constructor; consumed by bandpass
        if _reference_slot(call) is not None:
            # The slot holds a resolved reference to another stream, so this
            # call is an identity over that stream — not a constant to read
            # and not a montage over the raw source. `_classify_call` has
            # already moved the reference into the dynamic args, so
            # `_eval_call` feeds the right chunk in (refrain#94).
            self._impls[id(call)] = impls.IdentityImpl()
            return
        impl = impls.make_filter_impl(
            call.callee,
            static,
            sample_rate_hz=self.sample_rate_hz,
            channel_names=self.channel_names,
        )
        self._impls[id(call)] = impl
        for target in control_targets:
            self._control_deps.setdefault(target, []).append(impl)

    # -- Baseline seeding (control seed latches) ----------------------------

    def _build_seed_latches(self) -> None:
        self._seed_latches: dict[str, _SeedLatch] = {}
        for name, ctrl in self.ir.controls.items():
            if ctrl.seed is None:
                continue
            init_pct = self._seed_target_pct_value(ctrl.seed.target_pct)
            # window_ms is rate-independent on the IR (SPEC baseline-seeding
            # fix); bake it to samples here at the evaluator's actual runtime
            # rate, exactly like DSP filter windows are baked (_bake_coeffs).
            window_ms = ctrl.seed.window_ms
            buf = impls.PercentileImpl(
                target_pct=init_pct, window_ms=window_ms, sample_rate_hz=self.sample_rate_hz)
            self._seed_latches[ctrl.canonical_name] = _SeedLatch(
                control_name=name, control_target=ctrl.canonical_name, seed=ctrl.seed, buffer=buf,
                range_low=_literal_bound(ctrl.range_low),
                range_high=_literal_bound(ctrl.range_high))

    def _build_reseed_maps(self) -> None:
        """Bake the three things the re-seed run-time path needs.

        `_reseed_controls` is every control named in any block's `reseed`, for
        the `set_control` disarm gate. `_reseed_ingest` is the latches whose
        buffers keep filling after they fire, in control-name order so the
        per-chunk work is in a fixed order. `_reseed_hold_impls` maps a block
        name to the hold implementations a re-seed of its controls restarts,
        read off the `reseed_holds` sites the resolver baked — not re-derived
        here. An engine that tried to be cleverer than the baked set would
        diverge from the wire and from the other engine.
        """
        self._reseed_controls: set[str] = {
            name for b in self.ir.blocks.values() for name in b.reseed
        }
        self._reseed_ingest: tuple[_SeedLatch, ...] = tuple(
            self._seed_latches[f"control/{name}"]
            for name in sorted(self._reseed_controls)
            if f"control/{name}" in self._seed_latches
        )
        self._reseed_hold_impls: dict[str, tuple[Any, ...]] = {}
        for name, block in self.ir.blocks.items():
            if not block.reseed:
                continue
            found: list[Any] = []
            for site in block.reseed_holds:
                expr = self._reseed_site_expr(site)
                if expr is None:
                    continue
                for call in _walk_calls(expr):
                    if call.callee not in ("hold_for", "dwell", "dwell_rearm"):
                        continue
                    impl = self._impls.get(id(call))
                    # An empty `reseed_holds` beside a non-empty `reseed` is a
                    # real answer — the control reaches no hold — and must not
                    # be read as "reset everything", which is why this map is
                    # built from the sites and nothing else.
                    if impl is not None and not any(impl is seen for seen in found):
                        found.append(impl)
            self._reseed_hold_impls[name] = tuple(found)

    def _reseed_site_expr(self, site: str) -> IRExpr | None:
        """The expression a baked `reseed_holds` site names, or None.

        The three spellings are the resolver's (`_reseed_downstream_holds`):
        `"reward/event"`, `"reward_bundle/<name>"`, `"output/<channel>"`.
        """
        kind, _, rest = site.partition("/")
        if kind == "reward" and rest == "event":
            return self.ir.reward.event
        if kind == "reward_bundle":
            bundle = self.ir.reward_bundles.get(rest)
            return bundle.event if bundle is not None else None
        if kind == "output":
            return self.ir.output.get(rest)
        return None

    def _seed_history_record(
        self, latch: _SeedLatch, *, trigger: str, old_value: float | None,
        new_value: float | None, status: str, fresh: int, at_time_s: float,
        target_pct: float,
    ) -> dict:
        """One `seed_report()["history"]` record. Built in one place so the
        warm-up fire and a boundary re-seed cannot drift in shape, and so the
        Rust `SeedHistoryEntry` has exactly one thing to mirror.

        `old_value` is the measurement this event replaced — the latch's own
        previous value — and deliberately not the live control value. The live
        value is a quantity the Rust core cannot reproduce faithfully: it
        keeps control values in each bound stage's own cell (a percentile's
        target, a smooth's alpha), with no single live map, and the surface
        unit a declared default would have to be converted with does not reach
        it. "The measurement this replaced" is the same number in both engines
        by construction, which is what a report a trainee's threshold is
        scored from has to be. It is null for a control's first measurement,
        where the control was still at its declared `default`.
        """
        return {
            "at_time_s": at_time_s,
            "old_value": old_value,
            "new_value": new_value,
            "source": latch.from_entity,
            "window_s": latch.window_samples / self.sample_rate_hz,
            "target_pct": target_pct,
            "scale": latch.scale,
            "status": status,
            "trigger": trigger,
            "fresh_samples": fresh,
        }

    def _seed_target_pct_value(self, target_pct) -> float:
        if isinstance(target_pct, IRControlRef):
            return float(self._controls.get(target_pct.target, 0.0))
        if isinstance(target_pct, IRNumberLit):
            return float(target_pct.value)
        raise TypeError("seed.target_pct must be a control_ref or number")

    def _step_seeds(
        self,
        stream_values: dict,
        control_chunks_cache: dict[str, np.ndarray],
        actual_chunk_size: int,
        t0_s: float,
    ) -> None:
        """Drive every armed seed latch for one chunk: ingest the `from` derive
        during warmup; at the first `run` chunk, fire exactly once — compute the
        percentile and write the control BEFORE any threshold steps run this
        chunk (§2.5). A host write to the control (Task 9's `set_control` hook)
        disarms the latch before it ever reaches here."""
        for latch in self._seed_latches.values():
            if not latch.armed:
                continue
            src = stream_values.get(latch.from_entity)
            if self._state == "warmup":
                if src is not None:
                    latch.buffer.ingest(src)        # append-only, skips non-finite
                    # The same count `ingest` keeps, so one rule ("finite
                    # samples ingested since the control was last measured")
                    # covers the warm-up fire and every re-seed after it.
                    # Note the warm-up ingest does NOT consult the artifact
                    # mask and must not start doing so: that would move the
                    # seeded value of a protocol that declared nothing new.
                    latch.fresh += int(np.count_nonzero(np.isfinite(src)))
                continue
            # state == "run", armed, not yet fired -> fire exactly once.
            if latch.fired:
                continue
            latch.fired = True
            pct = self._seed_target_pct_value(latch.target_pct)  # tracks a live reward_pct
            latch.buffer.update_control(latch.control_target, pct)
            st = latch.buffer.export_state()
            n_eff = int(st["n_eff"])
            latch.n_samples = n_eff
            latch.at_time_s = t0_s
            # The measurement this event replaces — None here, since a warm-up
            # seed is by definition the control's first. Captured before the
            # write below either way, so the two call sites read alike.
            replaced = latch.value
            if n_eff < latch.window_samples:
                # The measurement did not complete (short/skipped warmup, early
                # advance) -> fail closed for the rest of the session (§2.6).
                latch.status = "insufficient_samples"
                latch.failed_closed = True
                latch.history.append(self._seed_history_record(
                    latch, trigger="warmup", old_value=replaced, new_value=None,
                    status="insufficient_samples", fresh=latch.fresh,
                    at_time_s=t0_s, target_pct=pct))
                continue
            # `scale` multiplies the statistic (SPEC §4.9.4); `* 1.0` is exact
            # in IEEE-754, so an unscaled seed writes the same bits it wrote
            # before this field existed.
            value = float(st["value"]) * latch.scale
            if latch.scale != 1.0:
                # The clamp attaches to `scale`, not to seeding in general.
                # There is no range clamp on a seeded value today, so clamping
                # every seed would move the seeded value — and the reward
                # behaviour — of a protocol that declared nothing new, which
                # this release forbids. `scale` is the new declaration and the
                # one that can push a value far out, so it brings the clamp
                # with it. Whether an unscaled seed should clamp too is a
                # behaviour change with its own argument; `tests/
                # test_eval_seed_scale.py` pins today's answer either way.
                if latch.range_low is not None and value < latch.range_low:
                    value = latch.range_low
                if latch.range_high is not None and value > latch.range_high:
                    value = latch.range_high
            latch.value = value
            latch.status = "seeded"
            changed = self._apply_control(latch.control_name, value)   # NOT set_control
            if self._advisor is not None:
                self._advisor.note_control(latch.control_name, latch.value, "seed")
            # Refresh this chunk's control broadcast cache so expression-position
            # control_refs (e.g. `"env" / thr_uv` as a bare operand, not an impl
            # param slot) read the freshly seeded value THIS chunk too — matching
            # the Rust core's shared ConstCell, which is always fresh. Without
            # this, expression-position consumers evaluated after _step_seeds
            # would read the stale pre-seed default for one chunk (impl-parameter
            # consumers already refresh via update_control, so they're unaffected).
            # `changed` includes every computed control the write moved, so a
            # control expression over the seeded control is fresh this chunk too.
            for target, new in changed:
                control_chunks_cache[target] = np.full(
                    actual_chunk_size, new, dtype=np.float64)
            latch.history.append(self._seed_history_record(
                latch, trigger="warmup", old_value=replaced, new_value=value,
                status="seeded", fresh=latch.fresh, at_time_s=t0_s,
                target_pct=pct))
            # The freshness counter restarts whenever the control is actually
            # written, so a re-seed measures the signal since the last value
            # the trainee was scored against — not since the session started.
            latch.fresh = 0

    # -- Block-boundary re-seeding (SPEC §4.13) -----------------------------

    def _step_reseeds(
        self,
        active_block,
        t0_s: float,
        control_chunks_cache: dict[str, np.ndarray],
        actual_chunk_size: int,
    ) -> None:
        """Re-measure the active block's `reseed` controls, once per entry.

        Called from the seed slot in `_process_chunk`, after `_step_seeds` and
        before any threshold steps, so the re-seeded value is live for this
        very chunk's comparison rather than one chunk late (the same reason
        the warm-up fire sits there).

        Three rules differ from warm-up seeding, each deliberately:

        - **A window that has not filled keeps the old value** and records the
          miss, instead of failing the session closed. At a re-seed there IS a
          known-good value — the one that has been running all session — so
          killing the session is not proportionate. At warm-up there is none.
        - **A host write disarms it.** A practitioner who moved this threshold
          by hand took responsibility for the number; block three does not
          take it back. `set_control` sets that, gated on this control being
          named in some block's `reseed`.
        - **The downstream holds restart only when a value is actually
          written.** A boundary that kept the old value changed nothing a
          streak was measured against, so taking the streak away would be a
          penalty with no cause.
        """
        if active_block is None or not active_block.reseed:
            return
        if self._reseed_fired_phase == self._phase_index:
            return
        self._reseed_fired_phase = self._phase_index
        wrote_any = False
        for name in active_block.reseed:        # duplicate-free (resolver)
            latch = self._seed_latches.get(f"control/{name}")
            if latch is None or not latch.armed:
                continue                        # a host write took it over
            if latch.failed_closed:
                # The warm-up seed failed closed, which muted the output for
                # the rest of the session (§4.9.4). Re-measuring now would
                # write a real value and flip `status` from
                # `insufficient_samples` to `seeded` while the trainee stays
                # silent — so the one field a host reads to explain the
                # silence would say everything is fine. Skipped silently: no
                # history record either, because `history` records seeding
                # events and a dead latch had no event.
                continue
            pct = self._seed_target_pct_value(latch.target_pct)
            latch.buffer.update_control(latch.control_target, pct)
            replaced = latch.value          # the measurement now standing
            fresh = latch.fresh
            if fresh < latch.window_samples:
                latch.history.append(self._seed_history_record(
                    latch, trigger=f"block:{active_block.name}", old_value=replaced,
                    new_value=None, status="insufficient_samples", fresh=fresh,
                    at_time_s=t0_s, target_pct=pct))
                continue
            st = latch.buffer.export_state()
            # The same three lines as the warm-up fire, in the same order:
            # the statistic, the multiplier, and the clamp that `scale` brings
            # with it. Reusing the latch's own `PercentileImpl` means the
            # arithmetic is the one baseline seeding already ships, so nothing
            # new has to be proved bit-exact.
            value = float(st["value"]) * latch.scale
            if latch.scale != 1.0:
                if latch.range_low is not None and value < latch.range_low:
                    value = latch.range_low
                if latch.range_high is not None and value > latch.range_high:
                    value = latch.range_high
            latch.value = value
            latch.status = "seeded"
            latch.n_samples = int(st["n_eff"])
            latch.at_time_s = t0_s
            changed = self._apply_control(latch.control_name, value)  # NOT set_control
            if self._advisor is not None:
                self._advisor.note_control(latch.control_name, value, "seed")
            for target, new in changed:
                control_chunks_cache[target] = np.full(
                    actual_chunk_size, new, dtype=np.float64)
            latch.history.append(self._seed_history_record(
                latch, trigger=f"block:{active_block.name}", old_value=replaced,
                new_value=value, status="seeded", fresh=fresh, at_time_s=t0_s,
                target_pct=pct))
            latch.fresh = 0
            wrote_any = True
        if wrote_any:
            for impl in self._reseed_hold_impls.get(active_block.name, ()):
                impl.reset()

    def _ingest_reseed_buffers(
        self,
        stream_values: dict[str, np.ndarray],
        artifact_muted: np.ndarray | None,
        freeze_ingest: bool,
    ) -> None:
        """Keep a re-seeding control's buffer filling for the rest of the
        session, with the two freezes.

        Only latches that have already fired ingest here: before the fire the
        buffer belongs to `_step_seeds`, and feeding it twice would make the
        warm-up window fill at double rate over duplicated samples.

        `freeze_ingest` is the evaluator's existing mid-session-rest freeze
        (`output_muted` and not the first phase). The compile-time window
        check leaves output-muted phases out of the time available to fill a
        window *because* of this freeze, so the two have to agree: a ten-minute
        rest contributes no samples, and a window that would only fill by
        counting rest time is refused at compile time rather than quietly
        seeding from rest-period signal.

        `artifact_muted` drops the samples an inhibit labelled
        `kind = "artifact"` says the engine could not read. An unlabelled mute
        is a sample the engine read and scored against the trainee, so it
        stays in the baseline — the same asymmetry the hold paths make.
        """
        if freeze_ingest:
            return
        for latch in self._reseed_ingest:
            if not latch.armed or not latch.fired or latch.failed_closed:
                # `failed_closed`: nothing will ever read this buffer again
                # (the boundary skips a dead latch), so filling it is waste.
                continue
            src = stream_values.get(latch.from_entity)
            if src is None:
                continue
            observed = src if artifact_muted is None else src[~artifact_muted]
            latch.buffer.ingest(observed)
            latch.fresh += int(np.count_nonzero(np.isfinite(observed)))

    # -- Adaptive-state seed/export (Ask 2) ---------------------------------

    def _collect_stateful_impls(self) -> dict[str, Any]:
        """Map a stable `"<entity>.<callee>"` key to each stateful tracker impl
        (`auto_range`/`percentile`) found in a derive or threshold. The key
        scheme mirrors the canonical tap names (`derive/<n>` → `<n>`); on the
        rare collision (two same-callee trackers in one entity) a `#<n>` suffix
        keeps keys unique. This single scheme is reused verbatim by the Rust
        core so seed/export keys match across backends."""
        out: dict[str, Any] = {}

        def add(short: str, call: IRCall) -> None:
            if call.callee not in _STATEFUL_CALLEES:
                return
            impl = self._impls.get(id(call))
            if impl is None:
                return
            base = f"{short}.{call.callee}"
            key, i = base, 1
            while key in out:
                i += 1
                key = f"{base}#{i}"
            out[key] = impl

        for d in self.ir.derives.values():
            short = d.canonical_name.split("/", 1)[-1]
            for c in _walk_calls(d.expression):
                add(short, c)
        for t in self.ir.thresholds.values():
            short = t.canonical_name.split("/", 1)[-1]
            for c in _walk_calls(t.threshold_call):
                add(short, c)
        return out

    def export_state(self) -> dict[str, dict]:
        """Return the compact adaptive-tracker state for cross-session
        persistence (Ask 2): `{ "<entity>.<callee>": {<anchors>}, ... }`.
        Separate from `last_taps()` so the strict tap key-set is untouched."""
        if self._rust is not None:
            return dict(self._rust.export_state())
        return {k: impl.export_state() for k, impl in self._collect_stateful_impls().items()}

    def _apply_seed_state(self, seed_state: dict) -> None:
        """Re-prime stateful trackers from a prior session's `export_state()`.
        Unknown keys are ignored (protocol may have changed). The Rust backend
        is seeded at rust-evaluator construction, not here."""
        by_key = self._collect_stateful_impls()
        for key, st in seed_state.items():
            impl = by_key.get(key)
            if impl is not None:
                impl.seed(st)

    def _build_inhibit_actions(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for ih in self.ir.inhibits.values():
            # The IRInhibit's action_kind tells us the family; we also
            # need the release_ms from the action call's args (if any).
            # The resolver already extracted action_release_ms.
            release_ms = ih.action_release_ms or 200.0
            static = {"release_ms": release_ms}
            try:
                act = impls.make_action(
                    ih.action_kind, static, sample_rate_hz=self.sample_rate_hz
                )
            except NotImplementedError:
                act = impls.FlagAction()
            out[ih.canonical_name] = act
        return out

    # -- Run / step_chunk --------------------------------------------------

    def run(
        self,
        *,
        chunk_size: int = 64,
        skip_warmup: bool = False,
    ) -> Iterator[Event]:
        """Pull-mode runner: iterate over the configured Source, yielding
        events as they fire.

        Equivalent to repeatedly calling `step_chunk(chunk)`. The first
        chunk transitions the lifecycle from `ready` → `warmup` (or
        directly to `run` if the protocol has no warmup phase or
        `skip_warmup=True` was passed). See `start()` for the warmup
        rationale.
        """
        if self.source is None:
            raise RuntimeError(
                "Evaluator.run() requires a Source. For push-mode (without "
                "a Source), use Evaluator.live(...) and step_chunk()."
            )
        if self._state == "ready":
            self.start(skip_warmup=skip_warmup)
        for raw_chunk in self.source.iter_chunks(chunk_size):
            yield from self.step_chunk(raw_chunk)

    def step_chunk(self, raw_chunk: np.ndarray) -> list[Event]:
        """Push-mode chunk processor: consume one (n_samples, n_channels)
        chunk, return the events that fired during it.

        The first call after construction implicitly transitions from
        `ready` to `warmup`/`run`. During `warmup`, primitive state
        still updates (filters settle, percentile windows populate),
        but output events are suppressed so the patient doesn't hear
        artifacts. After enough samples have been pushed to satisfy the
        protocol's first muted phase, the evaluator transitions to `run`
        and starts emitting events.

        Re-shapes a 1-D chunk to (n, 1) for single-channel sources.
        """
        if self._rust is not None:
            # Ensure chunk is C-contiguous float64 2-D array.
            raw_chunk = np.asarray(raw_chunk, dtype=np.float64)
            if raw_chunk.ndim == 1:
                raw_chunk = raw_chunk[:, None]
            raw_chunk = np.ascontiguousarray(raw_chunk)
            # Validate channel count before forwarding to Rust (matches the
            # Python branch check so both backends raise the same ValueError).
            _validate_chunk_channels(raw_chunk, self.channel_names)
            # step_chunk_events is the lifecycle-aware path (handles warmup
            # suppression, cursor advance, and caches last_streams).
            rust_events = self._rust.step_chunk_events(raw_chunk)
            # Wrap Rust Event objects into the Python Event dataclass.
            return [
                Event(
                    timestamp_s=e.timestamp_s,
                    channel=e.channel,
                    kind=e.kind,
                    value=e.value,
                )
                for e in rust_events
            ]
        if self._state == "ready":
            self.start()
        if self._state == "stopped":
            raise RuntimeError("Evaluator.step_chunk() called after stop()")

        if raw_chunk.ndim == 1:
            raw_chunk = raw_chunk[:, None]
        _validate_chunk_channels(raw_chunk, self.channel_names)

        actual_chunk_size = raw_chunk.shape[0]
        t0_s = self._samples_pushed / self.sample_rate_hz

        # Build per-chunk control broadcasts.
        control_chunks_cache: dict[str, np.ndarray] = {
            name: np.full(actual_chunk_size, val, dtype=np.float64)
            for name, val in self._controls.items()
        }

        events = list(self._process_chunk(raw_chunk, t0_s, control_chunks_cache))

        # Advance the phase cursor (auto-advances timed phases; flips
        # warmup -> run on the first advance out of a leading muted phase).
        # The phase snapshot was already captured inside _process_chunk so
        # current_phase() stays aligned with last_taps (the phase THIS chunk
        # ran under), per the recorder's tap/phase-alignment contract; the
        # advance below only moves the cursor for the NEXT chunk.
        self._samples_pushed += actual_chunk_size
        self._advance_if_due(actual_chunk_size)

        return events

    def _process_chunk(
        self,
        raw_chunk: np.ndarray,
        t0_s: float,
        control_chunks_cache: dict[str, np.ndarray],
    ) -> Iterator[Event]:
        """Walk the IR for one chunk. Always updates state; only emits
        events when state == 'run'."""
        actual_chunk_size = raw_chunk.shape[0]
        suppress_output = self._phase_mutes_output()

        stream_values: dict[str, np.ndarray] = {}

        # Inputs
        for inp in self.ir.inputs.values():
            impl = self._impls[id(inp.montage)]
            stream_values[inp.canonical_name] = impl.step(raw_chunk)

        # Derives
        for d in self.ir.derives.values():
            stream_values[d.canonical_name] = self._eval_expr(
                d.expression, stream_values, control_chunks_cache, actual_chunk_size
            )

        # Baseline seeding (§2.5): ingest the `from` derive during warmup; at the
        # first run chunk compute the percentile and write the control BEFORE any
        # threshold steps, so the seeded value is live with no one-chunk lag.
        if self._seed_latches:
            self._step_seeds(stream_values, control_chunks_cache, actual_chunk_size, t0_s)
            # Block-boundary re-seeding (SPEC §4.13), in the same slot and
            # after the warm-up fire: on the chunk a re-seeding block goes
            # active the warm-up seed may still be firing, and a re-seed
            # measures the signal *since* the previous seeding, so warm-up has
            # to be the previous seeding and not a simultaneous one. Reads the
            # active block directly rather than taking the lookup further
            # down: that one is read by the mute gates and the output stage,
            # and moving it would reorder stages this task has no business
            # reordering.
            if self._reseed_controls:
                self._step_reseeds(
                    self._active_block_ir(), t0_s, control_chunks_cache,
                    actual_chunk_size,
                )
            suppress_output = suppress_output or self._seed_failed_mute

        # Freeze adaptive-window ingestion during mid-session muted rests so a
        # later block's window isn't polluted by rest-period artifact: ingest
        # during the initial phase (warmup populates) and any non-muted phase;
        # FREEZE during `output_muted` phases AFTER the first ("one baseline up
        # front"). Equivalent to: output_muted and phase_index > 0.
        _ph = self._current_phase_ir()
        freeze_ingest = (
            bool(_ph.output_muted and self._phase_index > 0) if _ph is not None else False
        )

        # Thresholds: per-threshold call, fed the signal it tracks.
        for t in self.ir.thresholds.values():
            impl = self._impls[id(t.threshold_call)]
            setter = getattr(impl, "set_ingesting", None)
            if setter is not None:
                setter(not freeze_ingest)
            if isinstance(impl, impls.AbsoluteThresholdImpl):
                stream_values[t.canonical_name] = impl.step(np.zeros(actual_chunk_size))
            elif isinstance(impl, impls.IdentityImpl):
                # `absolute(value: "<a derive>")` — the threshold level IS
                # another stream, so feed it the reference the resolver
                # worked out and not this threshold's own signal, which
                # would make every comparison against it trivially false.
                stream_values[t.canonical_name] = self._eval_call(
                    t.threshold_call, stream_values, control_chunks_cache,
                    actual_chunk_size,
                )
            else:
                signal_chunk = stream_values[t.signal]
                stream_values[t.canonical_name] = impl.step(signal_chunk)

        # Inhibits: metric → threshold → boolean active stream.
        inhibit_active: dict[str, np.ndarray] = {}
        for ih in self.ir.inhibits.values():
            metric_chunk = self._eval_expr(
                ih.metric, stream_values, control_chunks_cache, actual_chunk_size
            )
            thresh_impl = self._impls[id(ih.threshold)]
            if isinstance(thresh_impl, impls.AbsoluteThresholdImpl):
                thresh_chunk = thresh_impl.step(np.zeros(actual_chunk_size))
            elif isinstance(thresh_impl, impls.IdentityImpl):
                # As above: `absolute(value: "<a derive>")` on an inhibit.
                thresh_chunk = self._eval_call(
                    ih.threshold, stream_values, control_chunks_cache,
                    actual_chunk_size,
                )
            else:
                thresh_chunk = thresh_impl.step(metric_chunk)
            inhibit_active[ih.canonical_name] = metric_chunk > thresh_chunk

        # Active block (from the current phase) selects which reward bundle and
        # which output/inhibit set are live. All bundles are EVALUATED every
        # chunk (keeping dwell timers warm); only the active one drives output.
        # When there is no active block (warmup / rest / blockless protocol),
        # the default top-level reward results computed below remain in effect.
        #
        # This lookup and the two mute gates below used to sit BETWEEN the
        # reward stage and the output stage. They moved up here so the reward
        # event's dwell can be handed the observability mask, which it cannot
        # be if `artifact_muted` does not exist yet. Nothing between here and
        # the old position touched the phase cursor or any inhibit gate, so
        # the values are the same ones; `active_channels` and `active_bundle`
        # are still derived from this same `ph`/`active_block` pair and still
        # read at their original points below.
        #
        # Rust needed no equivalent reorder: `eval_chunk` already reads the
        # active block at the top and runs its inhibit loop before the reward
        # stage. That asymmetry is why this task's Python diff is the larger
        # of the two, and it is not accidental.
        ph = self._current_phase_ir()
        active_block = None
        if ph is not None and ph.block is not None:
            active_block = self.ir.blocks.get(ph.block)
        active_bundle = active_block.reward if active_block is not None else None

        # Combined inhibit gates. Inhibits not in the active block's
        # `.inhibits` set do not contribute. `muted` (mute and freeze; also the
        # `muted` tap) zeroes the output; `held` (hold; the `held` tap) repeats
        # it. Scoring does not tell the two apart: eligibility and the advisor
        # read `any_gate`, their union, exactly as they read `muted` before
        # `hold` existed, so adding the action changed no reward rule.
        muted, held = self._compute_muted(inhibit_active, actual_chunk_size, active_block)
        any_gate = muted | held
        # The same gate restricted to inhibits labelled `kind = "artifact"`:
        # the samples the engine could not read, as opposed to the samples it
        # read and scored against the trainee. Must follow `_compute_muted`,
        # which is what steps each inhibit's gate for this chunk.
        artifact_muted = self._compute_artifact_muted(
            inhibit_active, actual_chunk_size, active_block
        )
        # The samples the engine could read, as one array for the whole chunk.
        # Both hold stages below take this same value: it is not per-channel
        # and not per-block, because an artifact is an artifact whichever block
        # is live and whichever channel is listening.
        artifact_observable = ~artifact_muted

        # Re-seed ingestion, here rather than literally at the end of this
        # method for two reasons. It must run after the mute gate exists (it
        # reads it) and after the boundary fire above (so a fire reads the
        # trailing window through the PREVIOUS chunk, which is causal and
        # needs no reordering of the inhibit stage). And `_process_chunk` is a
        # generator that returns early when output is suppressed, so anything
        # after that return would simply not run on a muted chunk. Every value
        # it reads — the derive's samples, the artifact mask, the freeze flag —
        # is final by this point, so this position and the end of the chunk are
        # the same ingestion. Rust ingests at the matching point in
        # `eval_chunk`, right after it builds `artifact_observable`.
        if self._reseed_ingest:
            self._ingest_reseed_buffers(stream_values, artifact_muted, freeze_ingest)

        # The reward stage's observability mask, set here and cleared the
        # moment the stage ends. A `hold_for`/`dwell`/`dwell_rearm` written
        # INSIDE a reward condition is evaluated here, before the output loop
        # runs, so this is the only place it can be handed one — and it must
        # be, or it banks samples the engine has declared unreadable, which is
        # what "a streak of N samples means N samples genuinely above threshold
        # and observable" forbids.
        #
        # `_hold_for_eligible` stays None through the whole stage, on purpose.
        # Eligibility carries the mute, the muted rest and the inactive channel
        # and folds into the condition as a FAILURE; this path has never
        # applied it, and applying it would change what a reward condition
        # means for every protocol with nothing declared. Unobservable freezes;
        # it does not fail. The two masks are independent and are read
        # independently, which is exactly the shape `refrain-core/src/eval.rs`
        # already had — its hold arms each `get` the two env keys separately,
        # so Rust needed no change to them at all, only the insert and remove.
        self._hold_for_observable = artifact_observable

        # Reward
        reward_event: impls.DwellResult | None = None
        reward_sub_chunks: list[np.ndarray] = []

        # Weighted composite (v0.2). Computed BEFORE reward.continuous so
        # that `continuous = reward.composite` can reference it. Recomputed
        # each chunk from current control values, so a live set_control on
        # any weight moves it immediately.
        reward_composite: np.ndarray | None = None
        reward_component_signals: dict[str, np.ndarray] = {}
        if self.ir.reward.components:
            num = np.zeros(actual_chunk_size, dtype=np.float64)
            weight_sum = np.zeros(actual_chunk_size, dtype=np.float64)
            for comp in self.ir.reward.components:
                signal = np.clip(
                    self._eval_expr(
                        comp.signal, stream_values, control_chunks_cache,
                        actual_chunk_size,
                        reward_composite=reward_composite,
                        reward_component_signals=reward_component_signals,
                    ),
                    0.0, 1.0,
                )
                reward_component_signals[comp.name] = signal
                w = self._component_weight_chunk(comp, control_chunks_cache, actual_chunk_size)
                success = signal if comp.role == "reward" else (1.0 - signal)
                num += w * success
                weight_sum += w
            # Runtime all-zero-weight guard: composite is 0 where no weight.
            reward_composite = np.where(weight_sum > 0.0, num / np.where(weight_sum > 0.0, weight_sum, 1.0), 0.0)

        reward_continuous: np.ndarray | None = None
        if self.ir.reward.continuous is not None:
            reward_continuous = self._eval_expr(
                self.ir.reward.continuous,
                stream_values, control_chunks_cache, actual_chunk_size,
                reward_composite=reward_composite,
                reward_component_signals=reward_component_signals,
            )
        if self.ir.reward.event is not None:
            reward_event, reward_sub_chunks = self._eval_reward_event(
                self.ir.reward.event,
                stream_values, control_chunks_cache, actual_chunk_size,
                reward_composite=reward_composite,
                reward_component_signals=reward_component_signals,
                observable=artifact_observable,
            )

        for name, rb in self.ir.reward_bundles.items():
            if rb.continuous is not None:
                c = self._eval_expr(
                    rb.continuous, stream_values, control_chunks_cache, actual_chunk_size
                )
                if name == active_bundle:
                    reward_continuous = c
            if rb.event is not None:
                ev_res, subs = self._eval_reward_event(
                    rb.event, stream_values, control_chunks_cache, actual_chunk_size,
                    observable=artifact_observable,
                )
                if name == active_bundle:
                    reward_event, reward_sub_chunks = ev_res, subs
        # The reward stage is over, so its mask stops meaning anything. Cleared
        # here for the same reason the output loop's pair is cleared below, and
        # with the same discipline: a mask left standing on `self` is read by
        # whatever evaluates next, a chunk late and at the previous chunk's
        # length. Rust removes `__hold_for_observable` from the env at this
        # same point.
        self._hold_for_observable = None

        # Active-channel set for output masking: channels NOT in the active
        # block's `.outputs` are forced silent. Empty `.outputs` (or no active
        # block) => all channels live (back-compat with blockless protocols).
        if active_block is not None and active_block.outputs:
            active_channels = set(active_block.outputs)
        else:
            active_channels = set(self.ir.output.keys())

        # Feed the autopilot advisor what happened this chunk (SPEC §7.10).
        # Advice is never a tap (global-constraints) — it has its own
        # accessors (advice(), autopilot_policy(), ...), so this runs
        # unconditionally alongside tap capture, not inside it.
        if self._advisor is not None:
            # Guards see exactly the inhibits the mute gate counts: the active
            # block's set when it declares a non-empty one, every inhibit
            # otherwise (mirrors `_compute_muted`).
            guard_set = (set(active_block.inhibits)
                         if (active_block is not None and active_block.inhibits) else None)
            self._advisor.feed(ChunkFacts(
                n=actual_chunk_size,
                running=self._state == "run",
                phase_index=self._phase_index if ph is not None else -1,
                phase_name=ph.name if ph is not None else None,
                output_muted=bool(suppress_output),
                clock_frozen=bool(self._clock_frozen),
                bundle=active_bundle,
                muted=any_gate,
                inhibits={k.split("/", 1)[1]: v for k, v in inhibit_active.items()
                          if guard_set is None or k.split("/", 1)[1] in guard_set},
                checks=list(reward_sub_chunks),
                events=(reward_event.events if reward_event is not None
                        else np.zeros(actual_chunk_size, dtype=bool)),
                derive_samples={s: stream_values[s] for s in self._advisor.rebaseline_sources()
                                if s in stream_values},
            ))

        # Pre-compute each output binding's gated/clamped values now so
        # we can capture them as `output/<channel>` taps *and* emit
        # them as events below. Tap capture lands BEFORE the warmup
        # early-return so a host clinician observation window can plot
        # envelopes / thresholds / output traces during warmup.
        per_channel_output: dict[str, tuple[np.ndarray, bool]] = {}

        # One mask per distinct exempt-set, built on demand and shared by every
        # channel with the same set. Protocols have one or two of these at
        # most, and a protocol with none never enters the branch at all.
        _observable_cache: dict[frozenset[str], np.ndarray] = {}

        def _observable_for(channel: str) -> np.ndarray:
            ex = self._channel_artifact_exempt.get(channel)
            if ex is None:
                return artifact_observable
            cached = _observable_cache.get(ex)
            if cached is None:
                cached = ~self._compute_artifact_muted(
                    inhibit_active, actual_chunk_size, active_block, exclude=ex
                )
                _observable_cache[ex] = cached
            return cached

        for channel, expr in self.ir.output.items():
            # Held feedback states must lose eligibility on guards, muted
            # phases, and inactive blocks, not merely have their output hidden.
            # Otherwise a hidden streak can emerge as an immediate reward.
            self._hold_for_eligible = (
                ~any_gate & (not suppress_output) & (channel in active_channels)
            )
            # The second mask. It carries ONLY the artifact label: a
            # mid-session rest and an inactive-block channel are reasons the
            # engine scored a sample, not reasons it could not read one, so
            # neither belongs here.
            #
            # It varies by channel only where an inhibit named this channel in
            # its `exempt` list. Without that — every protocol written before
            # the field existed — this is the same array the reward stage was
            # given, one answer to "could the engine read this sample"
            # whichever stage is asking. With it, the reward criterion still
            # refuses to bank a contaminated sample while a detector bound
            # here fires through it, which one shared array could not express.
            self._hold_for_observable = _observable_for(channel)
            values = self._eval_expr(
                expr,
                stream_values, control_chunks_cache, actual_chunk_size,
                reward_continuous=reward_continuous,
                reward_event=reward_event,
                reward_composite=reward_composite,
                reward_component_signals=reward_component_signals,
            )
            is_event = self._is_event_channel(expr)
            if isinstance(values, impls.DwellResult):
                values = values.events
            if channel not in active_channels:
                # Inactive-block channel: forced silent (same effect as an
                # output_muted phase) — mirror the warmup zeroing pattern.
                if is_event:
                    per_channel_output[channel] = (
                        np.zeros_like(values, dtype=bool), True
                    )
                else:
                    per_channel_output[channel] = (
                        np.zeros_like(values, dtype=np.float64), False
                    )
            elif is_event:
                # Event channels: gate by inhibits, keep as boolean. A held
                # channel does not fire either: there is nothing to repeat.
                gated_bool = values.astype(bool) & ~any_gate
                per_channel_output[channel] = (gated_bool, True)
            else:
                clamped = np.clip(values, 0.0, 1.0)
                gated = np.where(muted, 0.0, clamped)
                per_channel_output[channel] = (gated, False)
        # Both masks are per-channel and per-chunk, so they stop meaning
        # anything the moment this loop ends. Dropping them matches Rust,
        # which removes `__hold_for_eligible` / `__hold_for_observable` from
        # the env at exactly this point (`refrain-core/src/eval.rs`). Left
        # standing, a `hold_for`/`dwell`/`dwell_rearm` nested inside a REWARD
        # condition — which is evaluated above, before this loop runs — read
        # the previous chunk's masks in Python and none at all in Rust: a live
        # divergence in `reward.event`, and a hard shape error the first time
        # a chunk arrived shorter than the one before it.
        self._hold_for_eligible = None
        self._hold_for_observable = None

        # During an output-muted phase (warmup or a mid-session rest) the
        # patient hears nothing: zero the patient-facing output channels so
        # the `output/<channel>` taps and recorded streams reflect what was
        # actually presented (silence). Upstream taps (envelopes, thresholds,
        # reward) still populate so the clinician retains full visibility.
        if suppress_output:
            for channel, (out_arr, is_event) in per_channel_output.items():
                if is_event:
                    per_channel_output[channel] = (np.zeros_like(out_arr, dtype=bool), True)
                else:
                    per_channel_output[channel] = (np.zeros_like(out_arr), False)

        # `hold` (SPEC §4.6), last of the output stages because it is the one
        # with the lowest precedence: a sample a mute or freeze gate, an
        # output-muted phase or an inactive block has already zeroed stays 0.
        # Every other held sample repeats the channel's held value, which is
        # updated only at samples with neither gate up — so a hold that outlasts
        # a mute resumes the value from before both, never the mute's zero.
        # A sample an output-muted phase or an inactive block zeroed DOES
        # update it (no gate was up; 0 is what was emitted). Rust applies the
        # same loop to `outs` in `eval_chunk`, after its silence step.
        if self._has_hold_action:
            for channel, (out_arr, is_event) in per_channel_output.items():
                if is_event:
                    continue
                silenced = suppress_output or channel not in active_channels
                last = self._held_values.get(channel, 0.0)
                for i in range(actual_chunk_size):
                    if muted[i]:
                        continue
                    if held[i]:
                        if not silenced:
                            out_arr[i] = last
                    else:
                        last = float(out_arr[i])
                self._held_values[channel] = last

        # Capture taps for introspection (SPEC §7.8 / EMBEDDING.md).
        # This populates `self._last_taps` and runs in BOTH warmup and
        # run states — the host wants warmup visibility.
        self._capture_taps(
            stream_values=stream_values,
            inhibit_active=inhibit_active,
            muted=muted,
            held=held,
            reward_continuous=reward_continuous,
            reward_event=reward_event,
            reward_sub_chunks=reward_sub_chunks,
            per_channel_output=per_channel_output,
            reward_composite=reward_composite,
            reward_component_signals=reward_component_signals,
        )
        # Capture the phase snapshot at the SAME point as the taps, reflecting
        # the phase THIS chunk ran under (before step_chunk advances the cursor
        # for the next chunk). This keeps current_phase() aligned with
        # last_taps so a host polling both after step_chunk sees a coherent
        # pair with no boundary off-by-one (recorder seam #2).
        self._snapshot_current_phase()
        if self._record_streams:
            captured = {
                k.split("/", 1)[-1]: np.asarray(v).copy()
                for k, v in stream_values.items()
            }
            if reward_continuous is not None:
                captured["reward.continuous"] = np.asarray(reward_continuous).copy()
            if reward_event is not None:
                captured["reward.event"] = np.asarray(reward_event.events).copy()
                captured["reward.event.holds"] = np.asarray(reward_event.holds).copy()
            if reward_composite is not None:
                captured["reward.composite"] = np.asarray(reward_composite).copy()
            for cname, csig in reward_component_signals.items():
                captured[f"reward.component.{cname}"] = np.asarray(csig).copy()
            for channel, (out_arr, _is_event) in per_channel_output.items():
                captured[f"output/{channel}"] = np.asarray(out_arr).copy()
            self._last_streams = captured

        # Output emission: during warmup we still computed everything
        # (so primitive state stays current and taps populate), but we
        # suppress events so the patient hears nothing while filters
        # settle.
        if suppress_output:
            return

        for channel, (out_chunk, is_event) in per_channel_output.items():
            if is_event:
                for i in range(actual_chunk_size):
                    if out_chunk[i]:
                        yield Event(
                            timestamp_s=t0_s + i / self.sample_rate_hz,
                            channel=channel,
                            kind="event",
                            value=None,
                        )
            else:
                yield Event(
                    timestamp_s=t0_s,
                    channel=channel,
                    kind="value",
                    value=float(np.mean(out_chunk)),
                )

    # -- Introspection: live taps (SPEC §7.8) ------------------------------

    def _capture_taps(
        self,
        *,
        stream_values: dict[str, np.ndarray],
        inhibit_active: dict[str, np.ndarray],
        muted: np.ndarray,
        held: np.ndarray,
        reward_continuous: np.ndarray | None,
        reward_event: impls.DwellResult | None,
        reward_sub_chunks: list[np.ndarray],
        per_channel_output: dict[str, tuple[np.ndarray, bool]],
        reward_composite: np.ndarray | None = None,
        reward_component_signals: dict[str, np.ndarray] | None = None,
    ) -> None:
        """Repopulate `self._last_taps` from the current chunk's
        intermediate values. Called once per `_process_chunk` *before*
        the warmup output-suppression early-return so the host can
        plot envelopes / thresholds during warmup.

        Mutates the existing dict in place to avoid per-chunk
        allocation. The dict's keyset is stable for a given protocol,
        so re-creating the dict every step would be wasted work.
        """
        taps = self._last_taps

        # Inputs and derives — last sample of each canonical stream.
        for inp in self.ir.inputs.values():
            chunk = stream_values.get(inp.canonical_name)
            if chunk is not None and chunk.size:
                taps[inp.canonical_name] = float(chunk[-1])
        for d in self.ir.derives.values():
            chunk = stream_values.get(d.canonical_name)
            if chunk is not None and chunk.size:
                taps[d.canonical_name] = float(chunk[-1])

        # Thresholds — current adaptive value (last sample).
        for t in self.ir.thresholds.values():
            chunk = stream_values.get(t.canonical_name)
            if chunk is not None and chunk.size:
                taps[t.canonical_name] = float(chunk[-1])

        # Inhibits — last-sample boolean for each.
        for ih in self.ir.inhibits.values():
            chunk = inhibit_active.get(ih.canonical_name)
            if chunk is not None and chunk.size:
                taps[ih.canonical_name] = bool(chunk[-1])

        # Combined gates: `muted` the output is zeroed (mute/freeze), `held`
        # it is held (hold). Both always present, false with no inhibits.
        taps["muted"] = bool(muted[-1]) if muted.size else False
        taps["held"] = bool(held[-1]) if held.size else False

        # Reward.
        if reward_continuous is not None and reward_continuous.size:
            taps["reward/continuous"] = float(reward_continuous[-1])
        if reward_event is not None:
            # `reward/event` semantics: did the dwell fire ANY sample
            # in this chunk. The regular Event stream from step_chunk
            # is the source of truth for edge timing; this tap is a
            # quick "anything fired" indicator for the observation
            # window.
            taps["reward/event"] = bool(reward_event.events.any())
            if reward_event.holds.size:
                taps["reward/event.holds"] = bool(reward_event.holds[-1])
        # Sub-condition taps. `reward_sub_chunks` is empty when reward
        # has no event; populated with at least one element otherwise
        # (single-condition dwells are still exposed as
        # `reward/condition[0]` for uniform host iteration).
        for i, sub in enumerate(reward_sub_chunks):
            if sub.size:
                taps[f"reward/condition[{i}]"] = bool(sub[-1])

        # Composite and per-component taps (v0.2).
        if reward_composite is not None and reward_composite.size:
            taps["reward/composite"] = float(reward_composite[-1])
        if reward_component_signals:
            for cname, csig in reward_component_signals.items():
                if csig.size:
                    taps[f"reward/component[{cname}]"] = float(csig[-1])

        # Output taps — what the patient-facing value actually was,
        # post-gating and post-clamp. For event channels we expose
        # "did the channel fire any sample this chunk."
        for channel, (out_chunk, is_event) in per_channel_output.items():
            key = f"output/{channel}"
            if out_chunk.size == 0:
                continue
            if is_event:
                taps[key] = bool(out_chunk.any())
            else:
                taps[key] = float(out_chunk[-1])

        # Phase cursor taps (numeric — not booleans, so not in
        # _rust_bool_tap_keys / event-channel set).
        taps["phase/index"] = float(self._phase_index)
        _ph = self._current_phase_ir()
        taps["phase/output_muted"] = 1.0 if (_ph is not None and _ph.output_muted) else 0.0

    def last_taps(self) -> dict[str, float | bool]:
        """Return last-sample values for internal taps from the most
        recent `step_chunk` call. Repopulated on every step_chunk;
        empty before the first one.

        A host application uses this to populate a clinician observation
        window — envelope traces per derive, threshold lines, dwell
        sub-condition tape, pre-gating reward.continuous overlay.

        Keys included when the corresponding entity exists in the
        resolved protocol:

          - "input/<name>"           last sample of post-montage input
          - "derive/<name>"          last sample of the derive's output
          - "threshold/<name>"       current threshold value (last sample)
          - "inhibit/<name>"         boolean: inhibit active this sample
          - "muted"                  boolean: a mute/freeze gate is up, so
                                     every output is zeroed
          - "held"                   boolean: a hold gate is up, so value
                                     outputs repeat their last ungated value
          - "reward/continuous"      pre-gating sigmoid value
          - "reward/event"           boolean: did dwell event fire any
                                     sample in this chunk (np.any)
          - "reward/event.holds"     boolean: dwell condition currently held
          - "reward/condition[i]"    boolean: i-th sub-condition. Uniform
                                     indexed form — single-condition
                                     dwells emit `reward/condition[0]`.
          - "reward/composite"       weighted-composite success in [0,1]
                                     (v0.2; present only when the protocol
                                     declares named reward/suppress components)
          - "reward/component[<n>]"  per-component [0,1] success signal
                                     (v0.2; one key per named component)
          - "output/<channel>"       post-gating, post-clamp value of
                                     the patient-facing channel

        Returns a copy, so callers can persist or aggregate without
        worrying about subsequent step_chunk mutating the snapshot.

        Populated identically during `warmup` and `run` states — hosts
        legitimately want to plot warmup progress.
        """
        if self._rust is not None:
            # Rust stores all taps as f64 (0.0/1.0 for booleans). Coerce
            # known-boolean keys back to Python bool so the return type is
            # identical to the Python backend.
            raw: dict[str, float] = dict(self._rust.last_taps())
            result: dict[str, float | bool] = {}
            for k, v in raw.items():
                if k in self._rust_bool_tap_keys:
                    result[k] = bool(v)
                else:
                    result[k] = float(v)
            return result
        return dict(self._last_taps)

    def last_streams(self) -> dict[str, np.ndarray]:
        """Per-chunk snapshot of all stream arrays, including reward and outputs.

        Empty unless `record_streams=True` was passed at construction. The bench
        harness uses this to compare per-sample stream outputs against
        independently computed baselines. Returns a fresh dict each call; callers
        may mutate it freely.

        Key conventions:
          - input/derive/threshold streams → bare names (e.g. ``"raw"``,
            ``"smr_envelope"``, ``"smr_t"``) — the ``"input/"`` / ``"derive/"``
            / ``"threshold/"`` prefix is stripped via ``split("/", 1)[-1]``.
          - reward → ``"reward.continuous"``, ``"reward.event"`` (rising-edge
            ``.events`` boolean array), ``"reward.event.holds"``
          - reward composite (v0.2) → ``"reward.composite"`` and one
            ``"reward.component.<name>"`` per named component (present only when
            the protocol uses named reward/suppress components). Note the
            stream namespace uses dots (``reward.component.<name>``) where the
            ``last_taps`` namespace uses brackets (``reward/component[<name>]``).
          - outputs → ``"output/<channel>"``
        """
        if self._rust is not None:
            # When record_streams=False, return {} to match the Python backend.
            # When record_streams=True, return the streams cached by
            # step_chunk_events (same eval_chunk pass, no double-step).
            if not self._record_streams:
                return {}
            raw: dict[str, Any] = dict(self._rust.last_streams())
            # Rust stores all streams as f64 (0.0/1.0 for booleans). Coerce
            # known-boolean stream keys back to numpy bool dtype so the return
            # type is identical to the Python backend. Boolean streams are:
            # "reward.event", "reward.event.holds", and "output/<channel>"
            # for event-kind output channels. Value/derive/input streams
            # remain float64.
            bool_keys = self._rust_bool_stream_keys
            return {
                k: np.asarray(v).astype(bool) if k in bool_keys else np.asarray(v)
                for k, v in raw.items()
            }
        return dict(self._last_streams)

    # -- Mid-session control tuning (SPEC §7.7) ----------------------------

    def set_control(self, name: str, value: float) -> None:
        """Update a control's runtime value and forward the change to any
        primitive impls that depend on it (warm-restart per SPEC §7.7 —
        impl state is preserved across the update).

        Looks up `name` against the protocol's `controls.<name>`
        declarations. Raises if the name doesn't match a declared
        control.

        Phase 0e-a scope: PercentileImpl (target_pct), SigmoidImpl
        (midpoint/steepness), SmoothImpl (tau). Other impls receiving a
        control change silently ignore — Phase 0e-c extends this.
        """
        if name in self._computed:
            # A computed control is the compiler's, not a host's: it is not a
            # declared control, on either backend.
            raise KeyError(f"no control named {name!r}")
        ctrl = self._source_ir.controls.get(name)
        if ctrl is not None and ctrl.type_kind == "boolean" and float(value) not in (0.0, 1.0):
            # Checked before either backend, so both raise the same error.
            raise ValueError(
                f"control {name!r} is an on/off switch: set it to 1.0 (on) or "
                f"0.0 (off), got {value!r}"
            )
        if self._rust is not None:
            # Rust raises KeyError on unknown control names; propagate it.
            self._rust.set_control(name, float(value))
            return
        # A host write to a seeded control that has not fired yet is a deliberate
        # clinical judgement — disarm the seed and run normally (§2.6). Disarm,
        # NOT fail: the clinician just took responsibility for the value.
        #
        # A control some block RE-SEEDS is disarmed by a write at any time,
        # before or after the warm-up fire, because for that control the
        # engine still intends to write the value again later: without this, a
        # re-seed at block three would silently take back a threshold the
        # practitioner set by hand during block one, which is exactly what
        # SPEC §4.9.4 promises it will not do. The gate on
        # `_reseed_controls` is what keeps that safe. Extending the post-fire
        # disarm to every seeded control would change
        # `seed_report()["status"]` from "seeded" to "disarmed_by_host" for
        # every existing protocol in which a practitioner retunes a seeded
        # control mid-session — a host-facing report change with no new
        # declaration present. No protocol in the repository has a `reseed`
        # list, so no existing protocol's report moves at all
        # (`tests/test_eval_reseed.py` pins both halves).
        latch = self._seed_latches.get(f"control/{name}")
        if latch is not None and latch.armed and (
            not latch.fired or latch.control_name in self._reseed_controls
        ):
            latch.armed = False
            latch.status = "disarmed_by_host"
        self._apply_control(name, value)
        if self._advisor is not None:
            self._advisor.note_control(name, float(value), "manual")

    def seed_report(self) -> dict:
        """Per-control baseline-seed outcome (§2.7), keyed by bare control name.
        Empty for a protocol with no seeds. Deliberately NOT a tap — keeps the
        strict tap key-set parity test untouched (mirrors export_state, v0.8.0)."""
        if self._rust is not None:
            return self._rust.seed_report()
        out: dict[str, dict] = {}
        for latch in self._seed_latches.values():
            out[latch.control_name] = {
                "status": latch.status,
                "value": latch.value,
                "source": latch.from_entity,
                "target_pct": self._seed_target_pct_value(latch.target_pct),
                "scale": latch.scale,
                "n_samples": latch.n_samples,
                "window_s": latch.window_samples / self.sample_rate_hz,
                "at_time_s": latch.at_time_s,
                # One record per seeding event, in order, the warm-up seed
                # included — so a host can show a practitioner what this
                # threshold has been, not just what it is. Empty until the
                # warm-up seed fires, and permanently empty for a control a
                # host write disarmed before it fired: the control was never
                # measured at all. Additive (0.25.0): every key above stays
                # where it is.
                "history": [dict(h) for h in latch.history],
            }
        return out

    # --- Autopilot advice (SPEC §5) --------------------------------------

    def _require_advisor(self) -> Advisor:
        if self._advisor is None:
            raise RuntimeError(f"autopilot advice is unavailable: {self._advisor_error}")
        return self._advisor

    def advice(self) -> dict:
        """The current structured advice (collecting / hold / hint / adjust)."""
        if self._rust is not None:
            return json.loads(self._rust.advice())
        return self._require_advisor().advice()

    def apply_advice(self, advice_id: str, by: str = "practitioner") -> dict:
        """Apply the current `adjust` advice. `by="autopilot"` is refused when
        the protocol allows that change only as a suggestion."""
        if self._rust is not None:
            try:
                return json.loads(self._rust.apply_advice(advice_id, by))
            except ValueError as exc:
                raise AdviceError(str(exc)) from None
        control, value, event = self._require_advisor().apply(advice_id, by)
        # Reached only once the advice really applied: `apply` raises on a
        # stale id or a forbidden auto-apply, so a refusal never gets here and
        # never disarms anything.
        if by == "practitioner":
            self._disarm_reseed_on_accepted_advice(control)
        self._apply_control(control, value)
        return event

    def dismiss_advice(self, advice_id: str) -> dict:
        if self._rust is not None:
            try:
                return json.loads(self._rust.dismiss_advice(advice_id))
            except ValueError as exc:
                raise AdviceError(str(exc)) from None
        return self._require_advisor().dismiss(advice_id)

    def mark_equipment_change(self) -> None:
        if self._rust is not None:
            self._rust.mark_equipment_change()
            return
        self._require_advisor().mark_equipment_change()

    def drain_advice_events(self) -> list[dict]:
        if self._rust is not None:
            return json.loads(self._rust.drain_advice_events())
        return self._require_advisor().drain_events()

    def autopilot_policy(self) -> dict:
        if self._rust is not None:
            return json.loads(self._rust.autopilot_policy())
        return self._require_advisor().policy()

    def _disarm_reseed_on_accepted_advice(self, control_name: str) -> None:
        """The second door a practitioner sets a value by hand through.

        `set_control` is the first: someone types a number, and a re-seed must
        not take it back (SPEC §4.9.4). Accepting the advisor's suggestion is
        the same act — the practitioner did not type the number, they took
        responsibility for it — so it disarms the same way. A protocol with an
        advisor is exactly the sophisticated one where re-seeding gets used, so
        leaving this door open would have made the promise false precisely
        where it matters most.

        **The asymmetry with `by="autopilot"` is deliberate.** An automatic
        apply has nobody taking responsibility, and between two automatic
        mechanisms a fresh measurement of the person is more authoritative
        than an inference from reward rate: the re-seed wins, and the autopilot
        resumes nudging from the new baseline. That is why the caller tests
        `by` rather than this method doing it.

        Gated on the re-seed control set, like the post-fire half of
        `set_control`'s disarm, and for the same reason: no protocol in the
        repository declares a `reseed`, so no existing protocol's
        `seed_report()` changes. Deliberately narrower than `set_control`,
        which also disarms a not-yet-fired seed on ANY seeded control —
        extending that to this door would change what an existing protocol
        with an advisor and a seeded control reports, which this release
        forbids. `tests/test_eval_reseed.py` pins both halves.
        """
        if control_name not in self._reseed_controls:
            return
        latch = self._seed_latches.get(f"control/{control_name}")
        if latch is not None and latch.armed:
            latch.armed = False
            latch.status = "disarmed_by_host"

    def _apply_control(self, name: str, value: float) -> list[tuple[str, float]]:
        """Forward a control value to its dependent impls WITHOUT the disarm
        hook. Used by both `set_control` and the seed latch's fire path (the
        seed must never disarm itself).

        Then re-evaluates every computed control (SPEC §4.9.6) that reads this
        control and routes each new value through the same path — no disarm,
        no advisor note, since a computed control is nobody's setting. A value
        that did not move is not routed, so retuning a guard's level while its
        switch is off touches nothing (a `hold_for` would otherwise restart).
        Mirrored by `apply_control_value` / `recompute_dependents` in
        refrain-core/src/eval.rs.

        Returns every `(target, value)` written, the control's own first, so a
        caller mid-chunk can refresh its control broadcast cache."""
        target = f"control/{name}"
        if target not in self._controls:
            raise KeyError(f"no control named {name!r}")
        self._route_control(target, float(value))
        changed = [(target, float(value))]
        for cc in self._computed_by_read.get(target, ()):
            new = _eval_control_expr(cc.expr, self._controls)
            if new == self._controls[cc.target]:
                continue
            self._route_control(cc.target, new)
            changed.append((cc.target, new))
        return changed

    def _route_control(self, target: str, value: float) -> None:
        self._controls[target] = value
        for impl in self._control_deps.get(target, []):
            updater = getattr(impl, "update_control", None)
            if updater is not None:
                updater(target, value)

    @property
    def _seed_failed_mute(self) -> bool:
        """True while a seed has failed closed AND its control is read in the
        current switch positions (`live_when`; None = always). Evaluated each
        chunk, so switching a guard on after its seed failed mutes from then
        and switching it off releases (SPEC §4.9.4)."""
        return any(
            latch.failed_closed and (
                latch.live_when is None
                or _eval_control_expr(latch.live_when, self._controls) != 0.0
            )
            for latch in getattr(self, "_seed_latches", {}).values()
        )

    # -- Helpers ----------------------------------------------------------

    def _eval_expr(
        self,
        expr: IRExpr,
        stream_values: dict[str, np.ndarray],
        control_chunks: dict[str, np.ndarray],
        chunk_size: int,
        *,
        reward_continuous: np.ndarray | None = None,
        reward_event: impls.DwellResult | None = None,
        reward_composite: np.ndarray | None = None,
        reward_component_signals: dict[str, np.ndarray] | None = None,
    ) -> np.ndarray:
        if isinstance(expr, IRNumberLit):
            return np.full(chunk_size, _scale_to_ms_if_duration(expr), dtype=np.float64)
        if isinstance(expr, IRBoolLit):
            return np.full(chunk_size, expr.value, dtype=bool)
        if isinstance(expr, IRStringLit):
            # A string in an arithmetic context is a value (rare); use 0
            # as a safe fallback. The resolver's type check should have
            # rejected this if it would matter.
            return np.zeros(chunk_size, dtype=np.float64)
        if isinstance(expr, IRStreamRef):
            return stream_values[expr.target]
        if isinstance(expr, IRThresholdRef):
            return stream_values[expr.target]
        if isinstance(expr, IRControlRef):
            return control_chunks[expr.target]
        if isinstance(expr, IRRewardField):
            if expr.field_path == "continuous":
                if reward_continuous is None:
                    return np.zeros(chunk_size, dtype=np.float64)
                return reward_continuous
            if expr.field_path == "event":
                if reward_event is None:
                    return np.zeros(chunk_size, dtype=bool)
                return reward_event.events
            if expr.field_path == "event.holds":
                if reward_event is None:
                    return np.zeros(chunk_size, dtype=bool)
                return reward_event.holds
            if expr.field_path == "composite":
                if reward_composite is None:
                    return np.zeros(chunk_size, dtype=np.float64)
                return reward_composite
            if expr.field_path.endswith(".signal"):
                name = expr.field_path[: -len(".signal")]
                if reward_component_signals is None or name not in reward_component_signals:
                    return np.zeros(chunk_size, dtype=np.float64)
                return reward_component_signals[name]
            raise ValueError(f"unknown reward field {expr.field_path!r}")
        if isinstance(expr, IRBinaryOp):
            left = self._eval_expr(
                expr.left, stream_values, control_chunks, chunk_size,
                reward_continuous=reward_continuous, reward_event=reward_event,
                reward_composite=reward_composite, reward_component_signals=reward_component_signals,
            )
            right = self._eval_expr(
                expr.right, stream_values, control_chunks, chunk_size,
                reward_continuous=reward_continuous, reward_event=reward_event,
                reward_composite=reward_composite, reward_component_signals=reward_component_signals,
            )
            return _apply_binop(expr.op, left, right)
        if isinstance(expr, IRConditional):
            cond = self._eval_expr(
                expr.cond, stream_values, control_chunks, chunk_size,
                reward_continuous=reward_continuous, reward_event=reward_event,
                reward_composite=reward_composite, reward_component_signals=reward_component_signals,
            )
            t = self._eval_expr(
                expr.then_branch, stream_values, control_chunks, chunk_size,
                reward_continuous=reward_continuous, reward_event=reward_event,
                reward_composite=reward_composite, reward_component_signals=reward_component_signals,
            )
            e = self._eval_expr(
                expr.else_branch, stream_values, control_chunks, chunk_size,
                reward_continuous=reward_continuous, reward_event=reward_event,
                reward_composite=reward_composite, reward_component_signals=reward_component_signals,
            )
            return np.where(cond, t, e)
        if isinstance(expr, IRCall):
            return self._eval_call(
                expr, stream_values, control_chunks, chunk_size,
                reward_continuous=reward_continuous, reward_event=reward_event,
                reward_composite=reward_composite, reward_component_signals=reward_component_signals,
            )
        if isinstance(expr, IRArray):
            # An array used as a value (rare outside primitive args).
            raise ValueError("IRArray not directly evaluable as a stream")
        raise ValueError(f"can't evaluate {type(expr).__name__} as a stream expression")

    def _eval_call(
        self,
        call: IRCall,
        stream_values: dict[str, np.ndarray],
        control_chunks: dict[str, np.ndarray],
        chunk_size: int,
        *,
        reward_continuous: np.ndarray | None = None,
        reward_event: impls.DwellResult | None = None,
        reward_composite: np.ndarray | None = None,
        reward_component_signals: dict[str, np.ndarray] | None = None,
    ) -> np.ndarray:
        if call.callee == "ratio":
            # Used only inside bandpass; not a stream-producing call.
            raise ValueError("ratio() should not appear as a stream-producing call")
        impl = self._impls[id(call)]
        _static, dynamic_exprs = _classify_call(call)
        # Evaluate each dynamic arg to a chunk.
        dynamic_chunks: list[np.ndarray] = []
        for e in dynamic_exprs:
            dynamic_chunks.append(
                self._eval_expr(
                    e, stream_values, control_chunks, chunk_size,
                    reward_continuous=reward_continuous, reward_event=reward_event,
                    reward_composite=reward_composite, reward_component_signals=reward_component_signals,
                )
            )
        if call.callee in MASKED_HOLD_PRIMITIVES and (
            self._hold_for_eligible is not None
            or self._hold_for_observable is not None
        ):
            # Two masks, read independently, and the order between them is the
            # whole point. `_hold_for_eligible` carries the mute, the muted
            # rest and the inactive-channel rules, all of which still zero the
            # streak, so it folds into the condition as "false". The
            # observability mask carries only the artifact label, and the hold
            # implementations check it FIRST — before the condition is looked
            # at — which is what makes an artifact-muted sample neither a
            # success nor a failure. An artifact mute appears in `muted` too,
            # so such a sample arrives with the condition already false; were
            # the mask merely AND-ed in, an artifact mute longer than
            # `tolerance` would reset the streak through the dip path and the
            # `kind` label would buy nothing at all.
            #
            # Neither mask implies the other, which is why each is tested on
            # its own rather than one standing in for both. A hold inside an
            # `output` binding is reached with both set. A hold inside a REWARD
            # condition is reached with only the observability mask: that stage
            # has never applied eligibility, and giving it eligibility would
            # turn a muted sample into a failed one and change what a reward
            # condition means for every protocol with nothing declared. A hold
            # anywhere else — a derive, an inhibit metric — is reached with
            # neither and is stepped bare, as before.
            #
            # `refrain-core/src/eval.rs` reaches the same three states by
            # `get`-ting the two env keys separately in each of its hold arms;
            # this is that code, written out.
            condition = dynamic_chunks[0].astype(bool)
            if self._hold_for_eligible is not None:
                condition = condition & self._hold_for_eligible
            return impl.step(condition, self._hold_for_observable)
        return impl.step(*dynamic_chunks)

    def _eval_reward_event(
        self,
        expr: IRExpr,
        stream_values: dict[str, np.ndarray],
        control_chunks: dict[str, np.ndarray],
        chunk_size: int,
        reward_composite: np.ndarray | None = None,
        reward_component_signals: dict[str, np.ndarray] | None = None,
        *,
        observable: np.ndarray | None = None,
    ) -> tuple[impls.DwellResult, list[np.ndarray]]:
        """The reward.event expression's top-level call is `dwell` (or
        another event-producing primitive). Special-cased so we keep the
        DwellResult around for `.events` and `.holds` view access.

        `observable` is the per-sample mask of samples the engine could read:
        false wherever an inhibit labelled `kind = "artifact"` is gating. The
        dwell checks it before it looks at the condition, so an artifact-muted
        sample is neither a success nor a failure and the reward clock pauses
        instead of running on through a blind window. `None` means every
        sample is observable, which is what every caller passed before this
        existed and what a protocol with no `"artifact"` label still gets
        (the mask is then all-true, same answer either way).

        Note the asymmetry with the `output`-bound hold path in `_eval_call`:
        there the mute ALSO folds into the condition as a failure, via
        `_hold_for_eligible`. Here it does not, because this path has never
        applied an eligibility mask at all and giving it one would change what
        every existing protocol scores with nothing declared.

        Returns (dwell_result, sub_condition_chunks) where
        sub_condition_chunks is a list of per-sub-condition boolean
        arrays — one element per `all_of` / `any_of` sub-expression,
        or one element wrapping the whole condition when it's not a
        compound. The host's `last_taps()` exposes these as
        `reward/condition[i]`.
        """
        if not isinstance(expr, IRCall) or expr.callee != "dwell":
            # For Phase 0d, only `dwell` is supported as a reward event source.
            raise NotImplementedError(
                f"reward.event must be a `dwell(...)` call; got {type(expr).__name__}"
            )
        impl = self._impls[id(expr)]
        # `dwell`'s dynamic input is the `condition` expression.
        _static, dynamic_exprs = _classify_call(expr)
        condition_expr = dynamic_exprs[0]

        # Sub-condition expansion for the tap API. When the condition
        # is `all_of([c0, c1, ...])` or `any_of([...])`, evaluate each
        # element individually so the host can see which sub-condition
        # is blocking reward. Then recombine for the dwell's input —
        # cheaper than re-evaluating, semantically identical to the
        # AllOfImpl / AnyOfImpl reduction (np.all / np.any).
        sub_chunks: list[np.ndarray]
        if (
            isinstance(condition_expr, IRCall)
            and condition_expr.callee in ("all_of", "any_of")
            and condition_expr.args
            and isinstance(condition_expr.args[0].value, IRArray)
        ):
            arr = condition_expr.args[0].value
            sub_chunks = [
                self._eval_expr(
                    elt, stream_values, control_chunks, chunk_size,
                    reward_composite=reward_composite,
                    reward_component_signals=reward_component_signals,
                )
                for elt in arr.elements
            ]
            stacked = np.stack(sub_chunks, axis=0)
            if condition_expr.callee == "all_of":
                condition_chunk = np.all(stacked, axis=0)
            else:
                condition_chunk = np.any(stacked, axis=0)
        else:
            # Single condition — expose it as `reward/condition[0]`
            # so the host iteration loop is uniform.
            condition_chunk = self._eval_expr(
                condition_expr, stream_values, control_chunks, chunk_size,
                reward_composite=reward_composite,
                reward_component_signals=reward_component_signals,
            )
            sub_chunks = [condition_chunk]

        return impl.step(condition_chunk, observable), sub_chunks

    def _component_weight_chunk(
        self, comp, control_chunks: dict[str, np.ndarray], chunk_size: int
    ) -> np.ndarray:
        """Resolve a component's weight to a per-sample chunk. A control-ref
        weight reads the live control value (so set_control retunes it); a
        literal weight is a constant; absent weight is implicit 1.0."""
        w = comp.weight
        if w is None:
            return np.ones(chunk_size, dtype=np.float64)
        if isinstance(w, IRControlRef):
            return control_chunks[w.target]
        if isinstance(w, IRNumberLit):
            return np.full(chunk_size, float(w.value), dtype=np.float64)
        # Fallback: evaluate as a stream expression.
        return self._eval_expr(w, {}, control_chunks, chunk_size)

    def _compute_muted(
        self, inhibit_active: dict[str, np.ndarray], chunk_size: int, active_block=None
    ) -> tuple[np.ndarray, np.ndarray]:
        """Combine all inhibits' output gates into two boolean streams:
        `muted` (a mute or freeze gate is up: the output is zeroed) and
        `held` (a hold gate is up: value outputs repeat their held value).

        When `active_block` declares a non-empty `.inhibits` set, only those
        inhibits contribute to the gate; inhibits outside the set still compute
        (so their state stays warm) but do not mute output. An empty set (or no
        active block) gates on all inhibits (back-compat)."""
        if not inhibit_active:
            return np.zeros(chunk_size, dtype=bool), np.zeros(chunk_size, dtype=bool)
        allowed = (
            set(active_block.inhibits)
            if (active_block is not None and active_block.inhibits)
            else None
        )
        muted = np.zeros(chunk_size, dtype=bool)
        held = np.zeros(chunk_size, dtype=bool)
        # Each gating inhibit's gate output for THIS chunk, for
        # `_compute_artifact_muted` to recombine. See its docstring: the gate
        # is a state machine and must be stepped exactly once per chunk.
        self._inhibit_gates = {}
        for canonical, active in inhibit_active.items():
            short = canonical.split("/", 1)[-1]
            if allowed is not None and short not in allowed:
                continue
            action = self._inhibit_actions.get(canonical)
            if action is None or isinstance(action, impls.FlagAction):
                continue
            gated = action.gate(active)
            # Recorded for every gating action, hold included, so an artifact
            # label on a hold makes its samples unobservable exactly as on a
            # mute: `_compute_artifact_muted` reads this cache and asks only
            # for the label.
            self._inhibit_gates[canonical] = gated
            if isinstance(action, impls.HoldAction):
                held |= gated
            else:
                muted |= gated
        return muted, held

    def _compute_artifact_muted(
        self,
        inhibit_active: dict[str, np.ndarray],
        chunk_size: int,
        active_block=None,
        *,
        exclude: frozenset[str] | None = None,
    ) -> np.ndarray:
        """`muted`, restricted to the inhibits labelled `kind = "artifact"`.

        `exclude` leaves the named inhibits out of the OR, which is how a
        channel listed in an inhibit's `exempt` gets a mask that does not
        pause it (§4.6). `None` — the default and every pre-`exempt` caller —
        includes every artifact inhibit. Safe to call more than once per
        chunk: this reads the gate outputs `_compute_muted` already recorded
        and steps nothing, so a second call cannot shorten a release.

        The same combination rule as `_compute_muted`: the same block-scoping
        `allowed` filter, the same exclusion of `flag` inhibits, the same OR
        over each action's gate — `hold` included, whose gate `_compute_muted`
        records beside the others. So an artifact-muted sample is always a
        gated one too (in `muted`, or in `held` for a hold), which is what lets
        a hold treat the artifact mask as "could not observe" on top of a
        condition that already reads false.

        Reads the gate outputs `_compute_muted` recorded for this chunk rather
        than calling `gate()` a second time: `MuteAction.gate` advances the
        release hangover as a side effect, so a second call would run the
        hangover down twice as fast and quietly shorten every mute in the
        protocol. Call this after `_compute_muted`, on the same chunk and the
        same arguments. Rust needs no equivalent: its inhibit loop accumulates
        both gates in one pass (`refrain-core/src/eval.rs`).
        """
        artifact_muted = np.zeros(chunk_size, dtype=bool)
        if not inhibit_active:
            return artifact_muted
        gates = getattr(self, "_inhibit_gates", None)
        if gates is None:
            raise RuntimeError(
                "_compute_artifact_muted: _compute_muted has not run for this "
                "chunk, so no inhibit gate outputs are available"
            )
        # The same `allowed` filter `_compute_muted` applied. It is a no-op on
        # a cache this chunk filled — a non-allowed inhibit never had its gate
        # stepped, so it is not in there — and it is what keeps a cache left
        # over from a chunk under a different active block from contributing.
        allowed = (
            set(active_block.inhibits)
            if (active_block is not None and active_block.inhibits)
            else None
        )
        for canonical, gated in gates.items():
            short = canonical.split("/", 1)[-1]
            if allowed is not None and short not in allowed:
                continue
            if exclude is not None and short in exclude:
                continue
            inhibit = self.ir.inhibits.get(short)
            if inhibit is None or inhibit.kind != "artifact":
                continue
            artifact_muted |= gated
        # Artifact-labelled FLAG inhibits (§4.6). A flag has no output gate, so
        # `_compute_muted` recorded nothing for it and the loop above cannot
        # see it; its `active` stream IS the mask. This is the one declaration
        # that separates the two axes — `action` says what happens to the
        # audio, `kind` says how the sample is scored — so `flag()` plus
        # `kind = "artifact"` reads "do not credit this sample, and do not
        # silence the output either".
        #
        # No release hangover, deliberately. A release exists to stop an audio
        # gate chattering across the threshold; a flag has no audio gate to
        # chatter, and a mask that dithers around the threshold costs a hold
        # nothing — freezing is idempotent, it only pauses. That is also why
        # `flag()` still takes no arguments.
        for canonical, active in inhibit_active.items():
            short = canonical.split("/", 1)[-1]
            if allowed is not None and short not in allowed:
                continue
            if exclude is not None and short in exclude:
                continue
            inhibit = self.ir.inhibits.get(short)
            if inhibit is None or inhibit.kind != "artifact":
                continue
            if inhibit.action_kind != "flag":
                continue
            artifact_muted |= active
        return artifact_muted

    @staticmethod
    def _is_event_channel(expr: IRExpr) -> bool:
        """An event-stream binding emits pulses; held booleans are analog."""
        return (
            isinstance(expr, IRRewardField) and expr.field_path == "event"
        ) or (
            isinstance(expr, IRCall) and expr.stream_type.value_kind == "event"
        )


# ---------------------------------------------------------------------------
# Free-standing helpers
# ---------------------------------------------------------------------------


def _validate_chunk_channels(
    raw_chunk: np.ndarray, channel_names: tuple[str, ...]
) -> None:
    """Raise `ValueError` if the chunk's column count doesn't match the
    configured channel count. Called by both the Python and Rust branches
    of `step_chunk` so the error message is identical for both backends.

    Assumes the caller has already reshaped a 1-D input to (n, 1).
    """
    if raw_chunk.shape[1] != len(channel_names):
        raise ValueError(
            f"step_chunk: chunk has {raw_chunk.shape[1]} channels "
            f"but evaluator was configured for {len(channel_names)} "
            f"({channel_names!r})"
        )


def control_defaults(ir: IRProtocol) -> dict[str, float]:
    """Resolve each control's `default` to a `{canonical_name: float}` map.

    Default values carry surface units; durations are converted to ms while
    frequency / voltage / percent keep their raw value. A control with no
    numeric default resolves to 0.0. Shared by the `Evaluator` (session-start
    control values) and the IR-JSON emitter (so control-refs in inline
    expressions and coefficient baking resolve to a literal numeric value)."""
    out: dict[str, float] = {}
    for control in ir.controls.values():
        if control.default is not None and isinstance(control.default, IRNumberLit):
            # Default is in surface units; convert duration→ms when
            # relevant. For frequency / voltage / percent, raw value
            # is fine.
            val = float(control.default.value)
            if control.default.unit == "ms":
                pass
            elif control.default.unit == "s":
                val *= 1000.0
            elif control.default.unit == "min":
                val *= 60_000.0
            out[control.canonical_name] = val
        elif isinstance(control.default, IRBoolLit):
            # A switch (SPEC §4.9.6): on is 1.0, off is 0.0 — the values
            # `set_control` takes for it.
            out[control.canonical_name] = 1.0 if control.default.value else 0.0
        else:
            out[control.canonical_name] = 0.0
    return out


def _collect_control_targets(value: Any) -> list[str]:
    """Walk a static-args structure looking for IRControlRefs; return
    the list of canonical control names they reference. Used by the
    evaluator to register control->impl dependencies for `set_control`."""
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, IRControlRef):
            out.append(v.target)
        elif isinstance(v, dict):
            for val in v.values():
                walk(val)
        elif isinstance(v, (tuple, list)):
            for item in v:
                walk(item)

    walk(value)
    return out


def _substitute_controls(value: Any, controls: dict[str, float]) -> Any:
    """Walk a static-args structure, replacing IRControlRefs with the
    corresponding control's resolved Python value.

    Handles nested dicts / tuples / lists so that constructs like
    `bandpass(center: orf, bandwidth: ratio(2.5))` see a float for
    `center` even though the IR carried an IRControlRef.
    """
    if isinstance(value, IRControlRef):
        if value.target not in controls:
            raise KeyError(
                f"control reference {value.target!r} has no resolved value"
            )
        return controls[value.target]
    if isinstance(value, dict):
        return {k: _substitute_controls(v, controls) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_substitute_controls(v, controls) for v in value)
    if isinstance(value, list):
        return [_substitute_controls(v, controls) for v in value]
    return value


def _apply_binop(op: str, left: np.ndarray, right: np.ndarray) -> np.ndarray:
    if op == "+":
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if op == "/":
        # Avoid divide-by-zero noise. NF protocols dividing by a tracker
        # that hasn't warmed up will see large values briefly; that's OK.
        with np.errstate(divide="ignore", invalid="ignore"):
            out = left / right
        return np.where(np.isfinite(out), out, 0.0)
    if op == "<":
        return left < right
    if op == ">":
        return left > right
    if op == "<=":
        return left <= right
    if op == ">=":
        return left >= right
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    raise ValueError(f"unsupported binary op: {op}")


def _scale_to_ms_if_duration(n: IRNumberLit) -> float:
    """For inline arithmetic, return the bare numeric value with no
    unit conversion. (Static-arg conversion lives in `_to_python_value`.)"""
    return float(n.value)


# ---------------------------------------------------------------------------
# Autopilot advisor helpers
# ---------------------------------------------------------------------------


def _build_advisor(ir: IRProtocol, sample_rate_hz: float) -> tuple[Advisor | None, str | None]:
    """The advisor is built from the same IR-JSON the Rust core loads, so both
    engines start from identical configuration. A protocol the emitter cannot
    serialise gets no advisor; advice() then raises with the reason."""
    from .ir_json import ir_to_json_obj  # lazy: ir_json imports this module

    try:
        return Advisor(ir_to_json_obj(ir, sample_rate_hz=sample_rate_hz), sample_rate_hz), None
    except Exception as exc:  # noqa: BLE001 — surfaced by advice(), never swallowed
        return None, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Rust backend helpers
# ---------------------------------------------------------------------------


def _refrain_core_available() -> bool:
    """True if the compiled `refrain_core` wheel is importable.

    Used to resolve `backend="auto"`: prefer Rust when present, else Python.
    Uses `find_spec` so we don't import the module until a Rust backend is
    actually built (`_build_rust_evaluator` does the real import).
    """
    import importlib.util

    return importlib.util.find_spec("refrain_core") is not None


def _build_rust_evaluator(
    ir: IRProtocol,
    sample_rate_hz: float,
    channel_names: tuple[str, ...],
    seed_state: dict | None = None,
) -> Any:
    """Lazily import `refrain_core` and construct a `RustEvaluator`.

    Raises a clear `ImportError` if the wheel is not installed — the user
    must run `maturin develop --release` inside `refrain-core/` first.

    `seed_state` (Ask 2), if given, is JSON-serialized and handed to the Rust
    core, which re-primes its adaptive trackers at construction — mirroring the
    Python `Evaluator(seed_state=...)` path.
    """
    try:
        import refrain_core  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "Evaluator.live(backend='rust') requires the refrain_core wheel. "
            "Build it with: cd refrain-core && maturin develop --release"
        ) from exc

    from .ir_json import ir_to_json
    ir_json = ir_to_json(ir, sample_rate_hz=sample_rate_hz)
    seed_json = json.dumps(seed_state) if seed_state else None
    return refrain_core.RustEvaluator(
        ir_json, float(sample_rate_hz), list(channel_names), seed_json
    )


def _rust_bool_tap_keys(ir: IRProtocol) -> frozenset[str]:
    """Compute the set of tap keys whose values must be coerced to Python
    `bool` when bridging from the Rust evaluator (which stores all taps as
    `f64`, 0.0/1.0 for booleans).

    Boolean tap keys are: `inhibit/<name>`, `muted`, `held`, `reward/event`,
    `reward/event.holds`, `reward/condition[i]` (for all i), and
    `output/<channel>` for event-type output channels.
    """
    keys: set[str] = {"muted", "held"}

    # inhibit/<name>
    for ih in ir.inhibits:
        keys.add(f"inhibit/{ih}")

    # reward booleans
    if ir.reward.event is not None:
        keys.add("reward/event")
        keys.add("reward/event.holds")
        # Determine number of sub-conditions to add reward/condition[i] keys.
        # Mirrors _eval_reward_event: all_of/any_of over an array expands;
        # single condition → condition[0].
        event_expr = ir.reward.event
        n_sub = 1  # default: single condition
        if (
            isinstance(event_expr, IRCall)
            and event_expr.callee == "dwell"
        ):
            # Find the condition arg.
            condition = next(
                (a.value for a in event_expr.args if a.name == "condition"),
                None,
            )
            if condition is not None and isinstance(condition, IRCall):
                if condition.callee in ("all_of", "any_of") and condition.args:
                    arr = condition.args[0].value
                    if isinstance(arr, IRArray):
                        n_sub = len(arr.elements)
        for i in range(n_sub):
            keys.add(f"reward/condition[{i}]")

    # output/<channel> — event-stream channels include direct dwell outputs.
    for channel, expr in ir.output.items():
        if Evaluator._is_event_channel(expr):
            keys.add(f"output/{channel}")

    return frozenset(keys)


def _rust_bool_stream_keys(ir: IRProtocol) -> frozenset[str]:
    """Compute the set of `last_streams()` keys whose arrays must be coerced
    to numpy ``bool`` dtype when bridging from the Rust evaluator.

    Uses a dot-separated key convention (``"reward.event"``) matching
    the Python ``_process_chunk``'s ``captured`` dict, distinct from the
    slash-separated tap keys in ``_rust_bool_tap_keys``.  Reuses the same
    event-output-channel determination logic to avoid duplication.
    """
    keys: set[str] = set()

    # reward.event and reward.event.holds are always bool when a dwell exists.
    if ir.reward.event is not None:
        keys.add("reward.event")
        keys.add("reward.event.holds")

    # output/<channel> for event-kind (reward.event) output channels.
    for channel, expr in ir.output.items():
        if Evaluator._is_event_channel(expr):
            keys.add(f"output/{channel}")

    return frozenset(keys)


# ---------------------------------------------------------------------------
# Convenience entry point
# ---------------------------------------------------------------------------


def eval_protocol(
    ir: IRProtocol,
    source: Source,
    *,
    chunk_size: int = 64,
    skip_warmup: bool = False,
) -> Iterator[Event]:
    """Run the IR against the source, yielding events.

    `skip_warmup=True` jumps the evaluator straight to `run` state,
    bypassing the protocol's session.phases[0] output-mute window.
    Useful for tests and offline analysis; never appropriate for live
    clinical use.
    """
    yield from Evaluator(ir, source).run(chunk_size=chunk_size, skip_warmup=skip_warmup)


__all__ = ["Evaluator", "Event", "control_defaults", "eval_protocol"]
