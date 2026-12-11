# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Emit a resolved `IRProtocol` as a JSON-compatible object tree.

This is the wire format that lets a non-Python runtime (e.g. a portable
Rust core embedded on mobile or in a game engine) execute a Refrain
protocol without depending on the Python parser/resolver. The Python
front-end (`parse_file` -> `resolve`) stays the single source of truth for
*authoring*; this module serializes the resolved IR so the runtime is just
"deserialize IR-JSON -> evaluate chunks".

See `docs/IR-JSON.md` for the schema.
"""

from __future__ import annotations

import decimal
import json
from dataclasses import dataclass

import numpy as np

from .control_expr import ComputedControl, lower_protocol
from .eval_ import _classify_call, _substitute_controls, control_defaults
from .ir import (
    IRArray,
    IRAutopilot,
    IRBinaryOp,
    IRBlockExpr,
    IRBoolLit,
    IRCall,
    IRConditional,
    IRControl,
    IRControlAutopilot,
    IRControlRef,
    IRControlSeed,
    IRDerive,
    IRExpr,
    IRFeedback,
    IRInhibit,
    IRInput,
    IRMeta,
    IRNumberLit,
    IRPhase,
    IRProtocol,
    IRRequires,
    IRReward,
    IRRewardField,
    IRSession,
    IRStreamRef,
    IRStringLit,
    IRThreshold,
    IRThresholdRef,
    IRTuple,
)
from .primitive_impls import REFERENCE_KEYWORDS, make_filter_impl
from .types_ import Dimensions, StreamType

IR_JSON_VERSION = "0.1"

# Primitives whose baked coefficients include complex FIR taps
# (`fir_taps_re` / `fir_taps_im`). These fields were added in IR-JSON v0.5;
# the v0.4 schema closes `Coeffs` to additional properties, so a protocol
# using one of these cannot be represented in any earlier version.
_COMPLEX_FIR_PRIMITIVES = frozenset({"band_envelope"})

# Param kinds that name a physical electrode. The primitive registry already
# tags them (bipolar's plus/minus, referential's active/reference/channels), so
# read them from there rather than restating the list — a new montage primitive
# then needs no edit here.
_CHANNEL_PARAM_KINDS = frozenset({"channel_name", "array_of_strings"})


def _channel_param_names(call: IRCall) -> frozenset[str]:
    """Args of this montage call that name electrodes, per the primitive spec."""
    if call.primitive is None:
        return frozenset()
    return frozenset(
        param.name
        for signature in call.primitive.signatures
        for param in signature.params
        if param.kind in _CHANNEL_PARAM_KINDS
    )


def montage_channels(ir: IRProtocol) -> list[str]:
    """Physical electrodes named by the protocol's input montages.

    A `placement` control substitutes its bound channels into the montage at
    resolve time without necessarily appearing in `requires.channels` (the
    BrainBit `placement_*` protocols declare no channels at all), so the
    montage is the only place those electrodes are named."""
    found: list[str] = []
    for inp in ir.inputs.values():
        montage = inp.montage
        channel_params = _channel_param_names(montage)
        for arg in montage.args:
            if arg.name not in channel_params:
                continue
            # An array is referential's vector form, naming several electrodes;
            # anything non-literal is unresolved and has nothing to name.
            values = (
                arg.value.elements if isinstance(arg.value, IRArray) else (arg.value,)
            )
            for value in values:
                if not isinstance(value, IRStringLit):
                    continue
                # `reference` also accepts a re-referencing scheme rather than
                # an electrode; those are not channels a source can produce.
                if value.value in REFERENCE_KEYWORDS or value.value in found:
                    continue
                found.append(value.value)
    return found


def effective_channels(ir: IRProtocol) -> tuple[str, ...]:
    """The electrodes the runtime must acquire, in channel-index order.

    `requires.channels` is the author's declaration to the amp and is
    optional: a montage may name electrodes it omits, and a `placement`
    protocol typically declares none at all, substituting its bound sites
    into the montage at resolve time. Fall back to those montage-named
    electrodes so the emitted list is never empty (the IR-JSON schema pins
    it to minItems 1, and a runtime cannot acquire from an empty list).

    A declaration, when present, is emitted verbatim: it is the contract with
    the amp, a channel's index is its position here, and `content_hash`
    covers it — deriving over the top would renumber existing protocols.
    """
    if ir.requires.channels:
        return tuple(ir.requires.channels)
    return tuple(montage_channels(ir))


def _uses_complex_fir_taps(ir: IRProtocol) -> bool:
    """True when any stream expression bakes complex FIR taps.

    REUSES `cost`'s IR walkers rather than adding a parallel one. Checking
    every stream expression (not just derive pipelines) is deliberate: an
    inhibit metric can hold the same call, and if it bakes the coefficient
    fields then the document needs the schema version that allows them.
    """
    from .cost import _all_stream_exprs, _iter_calls

    return any(
        call.callee in _COMPLEX_FIR_PRIMITIVES
        for expr in _all_stream_exprs(ir)
        for call in _iter_calls(expr)
    )


def _emitted_exprs(ir: IRProtocol):
    """Every expression `ir_to_json_obj` serializes coefficients into.

    REUSES `cost._all_stream_exprs`, which covers the derive pipelines, the
    inhibit metrics, the default reward's two fields and the output bindings.
    A staged protocol's reward bundles and a weighted composite's component
    signals are emitted too and are not in that walk, so they are added here:
    a hold left out of this walk would bake its `tolerance_samples` into a
    document still tagged 0.5, which is exactly the silent drop the version
    tag exists to prevent.
    """
    from .cost import _all_stream_exprs

    yield from _all_stream_exprs(ir)
    for bundle in ir.reward_bundles.values():
        if bundle.continuous is not None:
            yield bundle.continuous
        if bundle.event is not None:
            yield bundle.event
    for bundle in (ir.reward, *ir.reward_bundles.values()):
        for component in bundle.components:
            yield component.signal


def _declares_tolerance(call: IRCall) -> bool:
    """True when this call's primitive has a dip `tolerance` parameter.

    Read from the primitive registry rather than restating the three hold
    names, exactly as `_channel_param_names` above reads the montage params:
    a fourth tolerant hold then needs no edit here, and cannot slip past the
    version gate because someone added it to the resolver's list and not to
    a copy kept here. The baked `tolerance_samples` field arrived in IR-JSON
    v0.6, and v0.5 closes `Coeffs` to additional properties, so a document
    carrying it cannot be represented in any earlier version.
    """
    if call.primitive is None:
        return False
    return any(
        param.name == "tolerance"
        for signature in call.primitive.signatures
        for param in signature.params
    )


def _bakes_a_hold_tolerance(ir: IRProtocol, ctx: _EmitCtx) -> bool:
    """True when some hold's `tolerance` actually reaches a whole sample here.

    The test is behaviour, not syntax. `tolerance: 1 ms` at 256 Hz rounds to
    0 samples, forgives nothing and emits no `tolerance_samples` key, so such
    a document is still representable in — and must keep — its pre-0.6
    version; tagging it 0.6 would get it refused by a 0.24 engine for no
    benefit. Asking `_bake_coeffs` rather than re-deriving the rounding is
    what keeps this predicate and `_extract_coeffs` from ever disagreeing
    about what a tolerance bakes to, including the case where nothing can be
    baked at all (no sample rate, a control-bound argument) and no
    `tolerance_samples` is emitted either.
    """
    from .cost import _iter_calls

    return any(
        (_bake_coeffs(call, ctx) or {}).get("tolerance_samples", 0) >= 1
        for expr in _emitted_exprs(ir)
        for call in _iter_calls(expr)
        if _declares_tolerance(call)
    )


def _protocol_ir_version(
    ir: IRProtocol, ctx: _EmitCtx, computed: dict | None = None
) -> str:
    """Lowest IR-JSON version that represents this protocol.

    A protocol that uses no named components, no weighted combine, and no
    staged-protocol features (blocks / named reward bundles) emits v0.1
    (byte-identical to the pre-v0.2 emitter); anything using the v0.2
    composite or staging features emits v0.2; a control with a baseline-seed
    rule emits v0.3; a protocol using autopilot (protocol-wide or per-control)
    or named reward checks emits v0.4; a protocol that declares typed feedback,
    binds a dwell/rearm output, or bakes complex FIR taps (`band_envelope`)
    emits v0.5. Each of those three needs a field the v0.4 schema has no slot
    for, and v0.4 closes `Coeffs` to additional properties, so such a document
    would not validate against v0.4 at all. A hold whose `tolerance` reaches
    at least one sample at this rate emits v0.6, for the same reason: the
    v0.5 schema has no `tolerance_samples` slot, and an engine that ignored
    the field would forgive nothing while the author believed otherwise. An
    inhibit labelled `kind = "artifact"` emits 0.6 too: that label changes
    what the engine scores, so an engine that dropped the key would run a
    different protocol than the author wrote. A `"trained"` label and an
    absent one do not — they run identically on a 0.24 engine, and refusing
    such a document at load would be a refusal for documentation. A seed rule
    with `scale != 1.0` emits 0.6 as well: an engine that dropped the key
    would seed the control at the bare statistic, so a muscle limit meant to
    sit at three times the warm-up median would sit at the median itself and
    gate most of the session. A block with a non-empty `reseed` is the fourth
    and last of these: an engine that dropped the key would run the whole
    session on the warm-up value, so a protocol whose later blocks depend on
    re-measuring would train against a threshold set from a state the trainee
    has since left. An empty `reseed` — which is every block written before
    the field existed — emits no key and does not bump the version.

    An inhibit labelled `kind = "artifact"` whose action is `flag()` emits
    v0.7. An inhibit carrying a non-empty `exempt` emits v0.8, and that one
    IS a dropped key of the plainest kind: an engine ignoring `exempt` pauses
    every channel, so the detector the author freed freezes in exactly the
    samples they declared it should fire through — the document would run the
    problem rather than the fix. Like v0.7 the schema is a byte-for-byte copy
    of its predecessor, because the key is additive and the inhibit object is
    not closed to extra properties; the version exists so an older engine
    refuses the document instead of mis-scoring it.

    The v0.7 case is subtler, and is the only thing that reaches 0.7. It is
    not a dropped key:
    both `kind` and the flag action exist in 0.6, so a 0.6 engine reads every
    byte of the document and still runs a different protocol, because through
    0.25.x `kind` on a flag was a resolve-time error and the engine's artifact
    mask is built only from inhibits that gate output. Such an engine would
    leave the hold unfrozen through exactly the samples the author declared
    unreadable — the failure the label was added to prevent — so the version
    has to move even though the schema does not. v0.7 is a byte-for-byte copy
    of v0.6 but for the version string, which is the point: it exists so an
    older engine refuses the document instead of mis-scoring it.

    An inhibit whose action is `hold(...)` emits v0.9. `action_kind` is a free
    string in every schema, so a 0.8 document could carry `"hold"` byte for
    byte, but no 0.8 engine runs it as written: the Rust core of 0.28 panics
    building an inhibit whose action it does not know, and the Python
    evaluator of 0.28 quietly treats an unknown action as `flag()`, so the
    tone would follow the artifact instead of holding. A refusal at load, with
    the unknown-version message, is the clean form of both. Again a
    byte-for-byte copy of the previous schema but for the version string.
    Every protocol without a `hold` keeps the version it had.

    A document carrying computed controls (a switch conditional lowered to a
    `control/@N` ref, SPEC §4.9.6) or a seed `live_when` emits v0.10. A 0.9
    engine would deserialize the ref as a constant at its default and never
    follow a switch flip — the protocol would run in one position forever —
    and would mute a session for a failed seed whose guard is switched off.
    Arithmetic on controls in a fixed argument slot (`center: alpha_peak / 2`,
    SPEC §4.9.7) is lowered to a computed control too and emits v0.10 for the
    same reason: a 0.9 engine would hold `absolute(value: limit * 2)` at its
    default while the host retuned `limit`. No protocol that emitted before
    is affected — such a document used to fail when its filter was built.
    A boolean control that nothing lowers (declared, or read only where it
    lowers to nothing) leaves the version where it was. Version tags are
    compared by membership only, never as strings: "0.10" < "0.9" as text.
    """
    if computed or any(
        c.seed is not None and c.seed.live_when is not None for c in ir.controls.values()
    ):
        return "0.10"
    if any(ih.action_kind == "hold" for ih in ir.inhibits.values()):
        return "0.9"
    if any(ih.exempt for ih in ir.inhibits.values()):
        return "0.8"
    if any(
        ih.kind == "artifact" and ih.action_kind == "flag"
        for ih in ir.inhibits.values()
    ):
        return "0.7"
    if (
        _bakes_a_hold_tolerance(ir, ctx)
        or any(ih.kind == "artifact" for ih in ir.inhibits.values())
        or any(
            c.seed is not None and c.seed.scale != 1.0 for c in ir.controls.values()
        )
        or any(b.reseed for b in ir.blocks.values())
    ):
        return "0.6"
    if (
        ir.feedback is not None
        or any(
            isinstance(expr, IRCall) and expr.callee in ("dwell", "dwell_rearm")
            for expr in ir.output.values()
        )
        or _uses_complex_fir_taps(ir)
    ):
        return "0.5"
    if (
        ir.autopilot is not None
        or any(c.autopilot is not None for c in ir.controls.values())
        or ir.reward.check_names
        or any(rb.check_names for rb in ir.reward_bundles.values())
    ):
        return "0.4"
    if any(c.seed is not None for c in ir.controls.values()):
        return "0.3"
    if (
        ir.reward.components
        or ir.reward.combine == "weighted"
        or ir.blocks
        or ir.reward_bundles
    ):
        return "0.2"
    return IR_JSON_VERSION


@dataclass(frozen=True)
class _EmitCtx:
    """Carries the runtime parameters needed to bake DSP coefficients."""

    sample_rate_hz: float | None
    channel_names: tuple[str, ...]
    controls: dict[str, float]


# ---------------------------------------------------------------------------
# Type-layer serialization
# ---------------------------------------------------------------------------


def _emit_dims(d: Dimensions) -> dict:
    # `temperature` is omitted when zero, so every protocol that uses no
    # temperature emits the wire form it emitted before the dimension existed.
    # That keeps the golden vectors and any deployed consumer byte-identical;
    # absent reads as zero, which is what an exponent vector means by absent.
    out = {"time": d.time, "voltage": d.voltage}
    if d.temperature:
        out["temperature"] = d.temperature
    return out


def _emit_stream_type(st: StreamType) -> dict:
    return {
        "value_kind": st.value_kind,
        "dimensions": _emit_dims(st.dimensions),
        "vector_size": st.vector_size,
    }


# ---------------------------------------------------------------------------
# Coefficient baking
# ---------------------------------------------------------------------------


def _extract_coeffs(impl: object) -> dict | None:
    """Read whatever DSP coefficients an instantiated impl exposes.

    Generic on purpose: it reads the attribute set each impl already
    computes (`sos`, FIR taps, `alpha`, derived window sizes), so the
    baked values are produced by the *exact same code path* the live
    evaluator uses — bit-for-bit, no reimplementation.
    """
    c: dict = {}
    if hasattr(impl, "sos"):
        c["sos"] = np.asarray(impl.sos).tolist()
    if hasattr(impl, "h"):
        c["fir_taps"] = np.asarray(impl.h).tolist()
        c["group_delay"] = int(impl.group_delay)
    if hasattr(impl, "h_complex"):
        # A complex-tap FIR (`band_envelope`) bakes as two real arrays rather
        # than an interleaved one: that is the layout the portable core's
        # complex signal already uses (parallel re/im vectors), so the runtime
        # reads it without a deinterleaving pass, and it stays legible on the
        # wire. JSON has no complex type, so some split is required either way.
        h = np.asarray(impl.h_complex)
        c["fir_taps_re"] = np.real(h).tolist()
        c["fir_taps_im"] = np.imag(h).tolist()
        c["group_delay"] = int(impl.group_delay)
    if hasattr(impl, "alpha"):
        c["alpha"] = float(impl.alpha)
    if hasattr(impl, "dt"):
        c["dt"] = float(impl.dt)
    if hasattr(impl, "window_samples"):
        c["window_samples"] = int(impl.window_samples)
    if hasattr(impl, "lag"):
        c["lag_samples"] = int(impl.lag)
    if hasattr(impl, "dwell_samples"):
        c["dwell_samples"] = int(impl.dwell_samples)
    if hasattr(impl, "rearm_samples"):
        c["rearm_samples"] = int(impl.rearm_samples)
    # Truthiness, not `hasattr`, and deliberately: every hold carries a
    # `tolerance_samples` attribute now, and a zero one forgives nothing.
    # Omitting it keeps the wire form of every protocol that declares no
    # tolerance byte-identical to what it emitted before the field existed.
    if getattr(impl, "tolerance_samples", 0):
        c["tolerance_samples"] = int(impl.tolerance_samples)
    if hasattr(impl, "nperseg"):
        c["nperseg"] = int(impl.nperseg)
    if hasattr(impl, "noverlap"):
        c["noverlap"] = int(impl.noverlap)
    return c or None


def _bake_coeffs(call: IRCall, ctx: _EmitCtx) -> dict | None:
    """Instantiate the call's impl and serialize its baked coefficients.

    Returns None when baking isn't statically possible (e.g. a
    control-parameterized argument that's only known at runtime, or a
    primitive with no precomputable coefficients)."""
    if ctx.sample_rate_hz is None:
        return None
    try:
        static, _dynamic = _classify_call(call)
        # Resolve control references to their default value (the value the
        # runtime uses by default) so control-parameterized coefficients —
        # e.g. percentile `window_samples` alongside a control-ref
        # `target_pct` — bake. REUSE the evaluator's substitution walker.
        static = _substitute_controls(static, ctx.controls)
        # A remaining non-literal argument (an unresolvable dynamic expr)
        # can't be baked ahead of time; leave it for the runtime to resolve.
        if any(isinstance(v, IRExpr) for v in static.values()):
            return None
        impl = make_filter_impl(
            call.callee,
            static,
            sample_rate_hz=ctx.sample_rate_hz,
            channel_names=ctx.channel_names,
        )
    except (ValueError, NotImplementedError, KeyError, TypeError):
        return None
    return _extract_coeffs(impl)


# ---------------------------------------------------------------------------
# Expression-layer serialization
# ---------------------------------------------------------------------------


def _emit_expr(expr: IRExpr, ctx: _EmitCtx) -> dict:
    """Serialize an IR expression into a discriminated (`"node"`-tagged) dict.

    The discriminator lets a consumer (serde on the Rust side) deserialize
    into a tagged enum without guessing.
    """
    if isinstance(expr, IRNumberLit):
        return {
            "node": "number",
            "value": expr.value,
            "dims": _emit_dims(expr.dims),
            "unit": expr.unit,
        }
    if isinstance(expr, IRStringLit):
        return {"node": "string", "value": expr.value}
    if isinstance(expr, IRBoolLit):
        return {"node": "bool", "value": expr.value}
    if isinstance(expr, IRStreamRef):
        return {
            "node": "stream_ref",
            "target": expr.target,
            "stream_type": _emit_stream_type(expr.stream_type),
        }
    if isinstance(expr, IRThresholdRef):
        return {
            "node": "threshold_ref",
            "target": expr.target,
            "stream_type": _emit_stream_type(expr.stream_type),
        }
    if isinstance(expr, IRControlRef):
        # Emit a `control_ref` node carrying BOTH the canonical control target
        # AND the resolved default value. The default is the value the runtime
        # uses until a `set_control(...)` arrives (so behaviour with no live
        # retuning is identical to baking the literal number, as before), while
        # the `target` preserves the binding "control X feeds this param" so a
        # non-Python runtime can route `set_control` to the right impl. Missing
        # default → 0.0, matching `control_defaults`. NB: coefficient *baking*
        # (`_bake_coeffs`) substitutes controls to literals on its own internal
        # path, so this change does not perturb any baked coefficient.
        return {
            "node": "control_ref",
            "target": expr.target,
            "default": ctx.controls.get(expr.target, 0.0),
            "dims": _emit_dims(expr.dims),
        }
    if isinstance(expr, IRRewardField):
        return {
            "node": "reward_field",
            "field_path": expr.field_path,
            "stream_type": _emit_stream_type(expr.stream_type),
        }
    if isinstance(expr, IRCall):
        node = {
            "node": "call",
            "callee": expr.callee,
            "args": [{"name": a.name, "value": _emit_expr(a.value, ctx)} for a in expr.args],
            "stream_type": _emit_stream_type(expr.stream_type),
        }
        coeffs = _bake_coeffs(expr, ctx)
        if coeffs is not None:
            node["coeffs"] = coeffs
        return node
    if isinstance(expr, IRArray):
        return {"node": "array", "elements": [_emit_expr(e, ctx) for e in expr.elements]}
    if isinstance(expr, IRTuple):
        return {"node": "tuple", "elements": [_emit_expr(e, ctx) for e in expr.elements]}
    if isinstance(expr, IRBinaryOp):
        return {
            "node": "binop",
            "op": expr.op,
            "left": _emit_expr(expr.left, ctx),
            "right": _emit_expr(expr.right, ctx),
            "stream_type": _emit_stream_type(expr.stream_type),
        }
    if isinstance(expr, IRConditional):
        return {
            "node": "conditional",
            "cond": _emit_expr(expr.cond, ctx),
            "then": _emit_expr(expr.then_branch, ctx),
            "else": _emit_expr(expr.else_branch, ctx),
            "stream_type": _emit_stream_type(expr.stream_type),
        }
    if isinstance(expr, IRBlockExpr):
        return {
            "node": "block",
            "kind": expr.kind,
            "fields": {k: _emit_expr(v, ctx) for k, v in expr.fields.items()},
        }
    raise TypeError(f"ir_json: don't know how to serialize {type(expr).__name__}")


# ---------------------------------------------------------------------------
# Protocol-shape serialization
# ---------------------------------------------------------------------------


def _emit_input(inp: IRInput, ctx: _EmitCtx) -> dict:
    return {
        "canonical_name": inp.canonical_name,
        "stream_type": _emit_stream_type(inp.stream_type),
        "montage": _emit_expr(inp.montage, ctx),
    }


def _emit_derive(d: IRDerive, ctx: _EmitCtx) -> dict:
    return {
        "canonical_name": d.canonical_name,
        "stream_type": _emit_stream_type(d.stream_type),
        "expression": _emit_expr(d.expression, ctx),
        # Sorted for a deterministic wire format (upstream derives from a set
        # upstream; order is irrelevant to evaluation but matters for
        # reproducible, diff-stable IR-JSON).
        "upstream": sorted(d.upstream),
    }


def _emit_threshold(t: IRThreshold, ctx: _EmitCtx) -> dict:
    return {
        "canonical_name": t.canonical_name,
        "signal": t.signal,
        "threshold_call": _emit_expr(t.threshold_call, ctx),
        "stream_type": _emit_stream_type(t.stream_type),
        "live_tunable": t.live_tunable,
    }


def _emit_inhibit(ih: IRInhibit, ctx: _EmitCtx) -> dict:
    obj = {
        "canonical_name": ih.canonical_name,
        "metric": _emit_expr(ih.metric, ctx),
        "threshold": _emit_expr(ih.threshold, ctx),
        "action_kind": ih.action_kind,
        "action_release_ms": ih.action_release_ms,
        "final": ih.final,
    }
    if ih.kind is not None:
        # Emitted only when declared. An unconditional `"kind": null` would be
        # a new key in every document in the corpus and move every pinned IR
        # hash, for a field that says nothing.
        obj["kind"] = ih.kind
    if ih.exempt:
        # Same precaution, and the same reason the empty tuple is the default:
        # an unconditional `"exempt": []` would move every pinned IR hash in
        # the corpus for a field that says "pause everything", which is what
        # absence already says.
        obj["exempt"] = list(ih.exempt)
    return obj


def _emit_reward(r: IRReward, ctx: _EmitCtx, version: str) -> dict:
    base = {
        "continuous": _emit_expr(r.continuous, ctx) if r.continuous is not None else None,
        "event": _emit_expr(r.event, ctx) if r.event is not None else None,
    }
    if version == "0.1":
        # Byte-identical to the pre-v0.2 emitter: no components/combine keys.
        return base
    base["combine"] = r.combine
    base["components"] = [
        {
            "name": c.name,
            "canonical_name": c.canonical_name,
            "role": c.role,
            "signal": _emit_expr(c.signal, ctx),
            "weight": _emit_expr(c.weight, ctx) if c.weight is not None else None,
        }
        for c in r.components
    ]
    if r.check_names:
        base["check_names"] = list(r.check_names)
    return base


def _emit_seed(seed: IRControlSeed, ctx: _EmitCtx) -> dict:
    out = {
        "statistic": seed.statistic,
        "from": seed.from_entity,
        "window_samples": max(1, int(round(seed.window_ms / 1000.0 * ctx.sample_rate_hz))),
        "target_pct": _emit_expr(seed.target_pct, ctx),
    }
    # Omitted at 1.0, which is what an absent `scale` resolves to: every seed
    # written before this field existed keeps a byte-identical `seed` object,
    # and therefore an unchanged `content_hash` and IR version.
    if seed.scale != 1.0:
        out["scale"] = seed.scale
    # Omitted when the control is read outside every switch conditional (always
    # live), which is every seed written before IR-JSON 0.10.
    if seed.live_when is not None:
        out["live_when"] = _emit_expr(seed.live_when, ctx)
    return out


def _emit_computed(cc: ComputedControl, ctx: _EmitCtx) -> dict:
    return {
        "expr": _emit_expr(cc.expr, ctx),
        "default": cc.default,
        "dims": _emit_dims(cc.dims),
    }


def _samples(ms: float | None, ctx: _EmitCtx) -> int | None:
    if ms is None:
        return None
    return max(1, int(round(ms / 1000.0 * ctx.sample_rate_hz)))


def _decimals(round_to: float | None) -> int:
    """Digits after the point for displaying a knob snapped to `round_to`,
    read from round_to's decimal representation (0.25 -> 2, 0.1 -> 1, 5 -> 0)."""
    if round_to is None:
        return 2
    exponent = decimal.Decimal(repr(float(round_to))).normalize().as_tuple().exponent
    return max(0, -int(exponent))


def _emit_autopilot(ap: IRAutopilot, ctx: _EmitCtx) -> dict:
    out = {
        "evidence": ap.evidence,
        "citation": list(ap.citations),
        "rationale": ap.rationale,
        "reviewed": ap.reviewed,
        "reward_target": list(ap.reward_target) if ap.reward_target is not None else None,
        "phases": list(ap.phases) if ap.phases is not None else None,
        "watch_samples": _samples(ap.watch_ms, ctx),
        "between_moves_samples": _samples(ap.between_moves_ms, ctx),
        "equipment_settle_samples": _samples(ap.equipment_settle_ms, ctx),
        "tighten_first": list(ap.tighten_first),
        "guards": {g.inhibit: {"max": g.max_frac, "say": g.say} for g in ap.guards},
        "limiters": {lim.check: {"say": lim.say} for lim in ap.limiters},
    }
    # Emitted only when declared, so every autopilot block written before the
    # setting existed keeps a byte-identical object, `content_hash` and IR
    # version. No version bump either way: an engine that drops the key simply
    # never rebalances, which is the advice every earlier engine gave.
    if ap.balance_margin is not None:
        out["balance_margin"] = ap.balance_margin
    return out


def _emit_control_autopilot(p: IRControlAutopilot, ctx: _EmitCtx) -> dict:
    return {
        "strategy": p.strategy,
        "fixes": p.fixes,
        "higher_is": p.higher_is,
        "apply": p.apply,
        "limits": [p.limits[0], p.limits[1]],
        "round_to": p.round_to,
        "decimals": _decimals(p.round_to),
        "say": p.say,
        "between_moves_samples": _samples(p.between_moves_ms, ctx),
        "step": p.step,
        "from": p.from_entity,
        "window_samples": _samples(p.window_ms, ctx),
        "percentile": p.percentile,
        "citation": list(p.citations),
    }


def _emit_control(c: IRControl, ctx: _EmitCtx) -> dict:
    out = {
        "canonical_name": c.canonical_name,
        "type_kind": c.type_kind,
        "dims": _emit_dims(c.dims),
        "default": _emit_expr(c.default, ctx) if c.default is not None else None,
        "range_low": _emit_expr(c.range_low, ctx) if c.range_low is not None else None,
        "range_high": _emit_expr(c.range_high, ctx) if c.range_high is not None else None,
        "log_scale": c.log_scale,
        "label": c.label,
        "live_tunable": c.live_tunable,
        "tune_strategy": c.tune_strategy,
    }
    if c.seed is not None:
        out["seed"] = _emit_seed(c.seed, ctx)
    if c.autopilot is not None:
        out["autopilot"] = _emit_control_autopilot(c.autopilot, ctx)
    return out


def _emit_phase(p: IRPhase) -> dict:
    return {
        "name": p.name,
        "duration_ms": p.duration_ms,
        "output_muted": p.output_muted,
        "mode": p.mode,
        "block": p.block,
    }


def _emit_block(b) -> dict:
    obj = {
        "name": b.name,
        "thresholds": list(b.thresholds),
        "reward": b.reward,
        "output": list(b.outputs),
        "inhibits": list(b.inhibits),
    }
    if b.reseed:
        # Both keys or neither, and only when something is re-seeded: every
        # block written before this field existed keeps a byte-identical
        # object, and therefore an unchanged `content_hash` and IR version.
        # `reseed_holds` travels with `reseed` rather than being recomputed by
        # each runtime — it is the set both engines must reset, so it is the
        # emitter's job to say which holds those are, once.
        obj["reseed"] = list(b.reseed)
        obj["reseed_holds"] = list(b.reseed_holds)
    return obj


def _emit_session(s: IRSession) -> dict:
    return {"phases": [_emit_phase(p) for p in s.phases]}


def _emit_requires(req: IRRequires) -> dict:
    return {
        "coupling": req.coupling,
        "sample_rate_min_hz": req.sample_rate_min_hz,
        "sample_rate_chosen_hz": req.sample_rate_chosen_hz,
        "channels": list(req.channels),
        "impedance": req.impedance,
        "markers": req.markers,
    }


def _emit_meta(meta: IRMeta, ctx: _EmitCtx) -> dict:
    return {k: _emit_expr(v, ctx) for k, v in meta.fields.items()}


def _emit_feedback(feedback: IRFeedback) -> dict:
    return {
        "version": feedback.version,
        "external_background": feedback.external_background,
        "entries": [
            {
                "name": entry.name,
                "output": entry.output,
                "kind": entry.kind,
                "role": entry.role,
                "label": entry.label,
                "priority": entry.priority,
                "asset_role": entry.asset_role,
                "preview": entry.preview,
                "suppress_on_inhibit": entry.suppress_on_inhibit,
                "suppress_on_mute": entry.suppress_on_mute,
                "reset_on_gap": entry.reset_on_gap,
                "attack_ms": entry.attack_ms,
                "release_ms": entry.release_ms,
                "rearm_ms": entry.rearm_ms,
                "min_interval_ms": entry.min_interval_ms,
            }
            for entry in feedback.entries
        ],
    }


def ir_to_json_obj(ir: IRProtocol, *, sample_rate_hz: float | None = None) -> dict:
    """Serialize a resolved protocol into a JSON-compatible dict.

    `sample_rate_hz` overrides the runtime sample rate used to bake
    coefficients and emitted as `sample_rate_hz`. The amp may support
    several rates at or above the protocol's minimum; the host chooses one,
    and coefficients must be baked at *that* rate. Defaults to the
    resolver's `sample_rate_chosen_hz`.
    """
    rate = float(sample_rate_hz) if sample_rate_hz is not None else ir.requires.sample_rate_chosen_hz
    # The montage impls resolve an electrode name against this list
    # (`bipolar`, `referential`, `passthrough`), so it must be the list the
    # runtime acquires — the same one emitted as top-level `channels` — and
    # not the `requires` declaration, which the protocol may omit.
    channels = effective_channels(ir)
    defaults = control_defaults(ir)
    # Lower every switch-holding control expression, and control arithmetic
    # in a fixed argument slot, to a computed control (SPEC §4.9.6, §4.9.7) —
    # the same function the Python evaluator runs, so both engines see the
    # same `control/@N` names, order and defaults. A protocol with neither
    # comes back unchanged (the same object).
    ir, computed = lower_protocol(ir, defaults)
    controls = dict(defaults)
    for cc in computed.values():
        controls[cc.target] = cc.default
    ctx = _EmitCtx(
        sample_rate_hz=rate,
        channel_names=channels,
        controls=controls,
    )
    version = _protocol_ir_version(ir, ctx, computed)
    obj = {
        "refrain_ir_version": version,
        "name": ir.name,
        "extends": ir.extends,
        "sample_rate_hz": rate,
        "channels": list(channels),
        "requires": _emit_requires(ir.requires),
        "meta": _emit_meta(ir.meta, ctx),
        "inputs": {name: _emit_input(i, ctx) for name, i in ir.inputs.items()},
        "derives": {name: _emit_derive(d, ctx) for name, d in ir.derives.items()},
        "thresholds": {name: _emit_threshold(t, ctx) for name, t in ir.thresholds.items()},
        "inhibits": {name: _emit_inhibit(ih, ctx) for name, ih in ir.inhibits.items()},
        "reward": _emit_reward(ir.reward, ctx, version),
        "output": {name: _emit_expr(expr, ctx) for name, expr in ir.output.items()},
        "controls": {
            name: _emit_control(c, ctx)
            for name, c in ir.controls.items()
            if c.type_kind not in ("placement", "mode")
        },
        "session": _emit_session(ir.session),
        "blocks": {name: _emit_block(b) for name, b in ir.blocks.items()},
        "reward_bundles": {
            name: _emit_reward(rb, ctx, version) for name, rb in ir.reward_bundles.items()
        },
        "topological_order": list(ir.topological_order),
    }
    if ir.autopilot is not None:
        obj["autopilot"] = _emit_autopilot(ir.autopilot, ctx)
    if ir.feedback is not None:
        obj["feedback"] = _emit_feedback(ir.feedback)
    if computed:
        # Only when non-empty: every document before 0.10 stays byte-identical.
        obj["computed_controls"] = {
            name: _emit_computed(cc, ctx) for name, cc in computed.items()
        }
    return obj


def ir_to_json(ir: IRProtocol, *, sample_rate_hz: float | None = None) -> str:
    """Serialize a resolved protocol into a JSON string.

    ``sort_keys`` is intentionally left ``False`` so the ``output`` section
    preserves the IR declaration order of output channels. The Rust runtime
    must emit events in that declaration order, matching Python's
    ``_process_chunk`` which iterates ``per_channel_output.items()`` in
    insertion order.  All other top-level dicts (inputs, derives, …) have
    no order-sensitive semantics and are sorted by their BTreeMap key order
    in the Rust deserialiser anyway.
    """
    return json.dumps(ir_to_json_obj(ir, sample_rate_hz=sample_rate_hz), indent=2)


__all__ = ["ir_to_json", "ir_to_json_obj", "IR_JSON_VERSION"]
