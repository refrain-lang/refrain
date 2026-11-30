# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Typed signature registry for the Refrain v0.0r1 standard library.

Each primitive in `PRIMITIVES.md` that the three Phase-0 examples use
has an entry here. Sessions 2+ will grow the registry to full PRIMITIVES.md
coverage as more protocols come online.

A primitive entry carries:
  - the parameter signature (positional vs named, types, defaults)
  - the output stream type (in terms of the input stream type)
  - the resource budget (state_kb, worst_case_us)
  - the category (signal-stream primitive, threshold-type constructor,
    inhibit-action constructor)

The resolver looks up a `Call`'s callee in this registry; if the callee
isn't found, it's either a `custom` primitive (declared in the protocol)
or an error.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .types_ import (
    BOOLEAN_STREAM,
    DIMENSIONLESS,
    EVENT_STREAM,
    FREQUENCY,
    TIME,
    VOLTAGE,
    VOLTAGE_PER_TIME,
    VOLTAGE_SQ,
    Dimensions,
    StreamType,
    complex_stream,
    dims_sqrt,
    scalar_stream,
)


# ---------------------------------------------------------------------------
# Parameter / signature descriptors
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ResourceBudget:
    state_kb: int
    worst_case_us: int


@dataclass(frozen=True, slots=True)
class ParamSpec:
    """One named parameter in a primitive's signature."""

    name: str
    # `kind` is a coarse "what is this thing?" tag rather than a full
    # type expression. Session 2's resolver matches against these tags;
    # finer typing (e.g. specific Dimensions on a Number) is handled in
    # the resolver's per-primitive checks.
    kind: str
    # Possible kinds:
    #   "number"          — a numeric literal (any unit)
    #   "number_dim"      — number with specific dimensions (see `dims`)
    #   "duration"        — number with TIME dims
    #   "frequency"       — number with FREQUENCY dims
    #   "voltage"         — number with VOLTAGE dims
    #   "ratio"           — dimensionless number
    #   "string"          — string literal
    #   "stream_ref"      — a string-lit that names a derive/input/threshold
    #   "threshold_ref"   — a string-lit that names a threshold
    #   "channel_name"    — a string-lit naming a physical channel
    #   "stream"          — an expression producing a stream
    #   "condition"       — a boolean stream (or `all_of`/`any_of` call)
    #   "array_of_strings" — array of string literals
    #   "array_of_conditions" — array of boolean-stream expressions
    #   "tuple_2_numbers" — a 2-tuple of numbers (band edges, percentile pair)
    #   "ratio_call"      — a `ratio(R)` constructor call (for bandpass center form)
    dims: Dimensions | None = None
    default: object | None = None
    required: bool = True


@dataclass(frozen=True, slots=True)
class Signature:
    """One (possibly overloaded) shape of a primitive."""

    params: tuple[ParamSpec, ...]
    # Computed output type. Callable so it can depend on the input
    # (e.g. `differentiate` returns input-units / s).
    output: Callable[[dict[str, "ResolvedArg"]], StreamType]


@dataclass(frozen=True, slots=True)
class ResolvedArg:
    """A type-resolved argument as the registry sees it. Used by output
    factories to pick up the input stream's type for unit propagation."""

    name: str | None
    stream_type: StreamType | None  # for stream inputs
    dims: Dimensions | None         # for numeric inputs


@dataclass(frozen=True, slots=True)
class PrimitiveSpec:
    """The full registry entry for one primitive name."""

    name: str
    category: str   # "signal" | "threshold_ctor" | "inhibit_action" | "ratio_ctor"
    signatures: tuple[Signature, ...]
    budget: ResourceBudget
    doc: str = field(default="")


# ---------------------------------------------------------------------------
# Output-type factories (closures over the resolved arg dict)
# ---------------------------------------------------------------------------


def _identity_input(args: dict[str, ResolvedArg]) -> StreamType:
    """Output type equals the input stream's type."""
    inp = args.get("__input__") or args.get("signal") or args.get("input")
    if inp is None or inp.stream_type is None:
        return scalar_stream(VOLTAGE)
    return inp.stream_type


def _const_scalar(dims: Dimensions) -> Callable[..., StreamType]:
    def f(args: dict[str, ResolvedArg]) -> StreamType:
        return scalar_stream(dims)
    return f


def _const_complex(dims: Dimensions) -> Callable[..., StreamType]:
    def f(args: dict[str, ResolvedArg]) -> StreamType:
        return complex_stream(dims)
    return f


def _bandpower_output(args: dict[str, ResolvedArg]) -> StreamType:
    return scalar_stream(VOLTAGE_SQ)


def _differentiate_output(args: dict[str, ResolvedArg]) -> StreamType:
    inp = args.get("__input__")
    if inp is None or inp.stream_type is None:
        return scalar_stream(VOLTAGE_PER_TIME)
    # Unit / s — only meaningful for scalar streams.
    new_dims = inp.stream_type.dimensions / TIME
    return scalar_stream(new_dims)


def _magnitude_output(args: dict[str, ResolvedArg]) -> StreamType:
    """`magnitude(complex T)` -> scalar T."""
    inp = args.get("__input__")
    if inp is None or inp.stream_type is None:
        return scalar_stream(VOLTAGE)
    return scalar_stream(inp.stream_type.dimensions)


def _rectify_output(args: dict[str, ResolvedArg]) -> StreamType:
    return _magnitude_output(args)


def _sqrt_output(args: dict[str, ResolvedArg]) -> StreamType:
    """`sqrt(T^2)` -> `T`. Every exponent of the input must be even.

    Both failure modes raise `ValueError`, which `_output_type` in the
    resolver turns into a `ResolveError` carrying the call's location.

    The other output factories fall back to `scalar_stream(VOLTAGE)` when they
    cannot see their input, because for them the input's dimensions pass
    straight through and the fallback is only ever a guess about a uV corpus.
    This one *changes* its input's dimensions, so a fallback would be a wrong
    unit asserted confidently: `sqrt("env")` on a uV stream would type as uV
    and read as an amplitude when it is a root of an amplitude. Refusing is
    the only safe answer, and it also closes the "resolves, then dies at the
    first chunk" shape — a bare `sqrt()` with nothing to root used to reach
    the evaluator and fail there.
    """
    inp = args.get("__input__") or args.get("signal") or args.get("input")
    if inp is None or inp.stream_type is None:
        raise ValueError(
            "sqrt() cannot see the stream it is rooting, so it cannot say what "
            "unit it returns. Use it as a pipeline stage, where the previous "
            'stage is its input: `derive "rms" { from = "mean_square"; '
            "pipeline = [ sqrt() ] }`."
        )
    dims = inp.stream_type.dimensions
    halved = dims_sqrt(dims)
    if halved is None:
        raise ValueError(
            f"sqrt() needs a stream whose dimensions are all even powers, got "
            f"{scalar_stream(dims)}: there is no half-power of {dims} to return. "
            f"Square the signal first (`\"x\" * \"x\"` is uV2), or take the root "
            f"of a power stream such as `bandpower`."
        )
    return scalar_stream(halved)


def _smooth_output(args: dict[str, ResolvedArg]) -> StreamType:
    return _identity_input(args)


def _auto_range_output(args: dict[str, ResolvedArg]) -> StreamType:
    return scalar_stream(DIMENSIONLESS)


def _percentile_output(args: dict[str, ResolvedArg]) -> StreamType:
    """`percentile` over a stream tracks that stream's unit."""
    inp = args.get("signal") or args.get("__input__")
    if inp is None or inp.stream_type is None:
        return scalar_stream(VOLTAGE)
    return scalar_stream(inp.stream_type.dimensions)


def _sigmoid_output(args: dict[str, ResolvedArg]) -> StreamType:
    return scalar_stream(DIMENSIONLESS)


def _linear_output(args: dict[str, ResolvedArg]) -> StreamType:
    return scalar_stream(DIMENSIONLESS)


def _boolean_stream_output(args: dict[str, ResolvedArg]) -> StreamType:
    return BOOLEAN_STREAM


def _event_stream_output(args: dict[str, ResolvedArg]) -> StreamType:
    return EVENT_STREAM


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


# Acquisition --------------------------------------------------------------

_BIPOLAR = PrimitiveSpec(
    name="bipolar",
    category="signal",
    signatures=(
        # Standard form: explicit plus and minus channel names.
        Signature(
            params=(
                ParamSpec("plus", "channel_name"),
                ParamSpec("minus", "channel_name"),
            ),
            output=_const_scalar(VOLTAGE),
        ),
        # Placement-pair form: a single `pair` arg whose value is a placement
        # control (bipolar kind).  The resolver substitutes this into the
        # standard plus/minus form at resolve time via _substitute_placement_args,
        # so _resolve_call always sees the standard signature in the final IR.
        # This overload exists so that `bipolar(pair: site)` type-checks during
        # signature matching before substitution completes.
        Signature(
            params=(
                ParamSpec("pair", "placement_pair"),
            ),
            output=_const_scalar(VOLTAGE),
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=5),
    doc="Differential signal between two physical electrodes.",
)

_REFERENTIAL = PrimitiveSpec(
    name="referential",
    category="signal",
    signatures=(
        # Scalar form: active + reference channel
        Signature(
            params=(
                ParamSpec("active", "channel_name"),
                ParamSpec("reference", "channel_name"),
            ),
            output=_const_scalar(VOLTAGE),
        ),
        # Vector form: array of channels + reference. Output is vector.
        Signature(
            params=(
                ParamSpec("channels", "array_of_strings"),
                ParamSpec("reference", "channel_name"),
            ),
            output=lambda args: StreamType(
                "vector",
                dimensions=VOLTAGE,
                vector_size=len(args["channels"].dims) if False else _vector_size_from(args, "channels"),
            ),
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=10),
    doc="Single-active or multi-channel referential signal.",
)

_PASSTHROUGH = PrimitiveSpec(
    name="passthrough",
    category="signal",
    signatures=(
        # Identity over an already-derived stream. How an `inhibit` names one
        # derive as its metric: the metric has to be a primitive call, so the
        # stream needs a wrapper, and this is the wrapper that leaves the
        # value alone. Listed FIRST because `_pick_signature` returns the
        # first signature whose required named params are supplied, and the
        # montage form's empty param list matches everything.
        #
        # The output type has to follow the input's — a rate-of-change derive
        # read this way is uV/s, and reporting it as uV would let a threshold
        # in the wrong units type-check.
        Signature(
            params=(ParamSpec("input", "stream_ref"),),
            output=_identity_input,
        ),
        # Identity montage: no args. Emits the source's single channel
        # verbatim (no re-referencing). The sanctioned replacement for the
        # `referential(reference: "device")` single-channel workaround.
        Signature(
            params=(),
            output=_const_scalar(VOLTAGE),
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=2),
    doc="Identity montage — a single raw channel carried through unchanged.",
)


def _vector_size_from(args: dict[str, ResolvedArg], key: str) -> int:
    """Extract vector size hint from an array-of-strings argument."""
    arg = args.get(key)
    if arg is None or arg.stream_type is None:
        return 1
    return arg.stream_type.vector_size or 1


# Spectral -----------------------------------------------------------------

# Permitted filter families for `bandpass(..., kind: ...)`. Cheby I and
# Elliptic are deliberately excluded — their passband ripple corrupts
# amplitude estimates, which is wrong for envelope-based NF. See
# docs/DESIGN-NOTES.md §8 for the rationale.
BANDPASS_KINDS = ("butterworth", "bessel", "chebyshev2")

HILBERT_KINDS = ("fir", "iir_allpass")

_BANDPASS = PrimitiveSpec(
    name="bandpass",
    category="signal",
    signatures=(
        # Edge-frequency form
        Signature(
            params=(
                ParamSpec("band", "tuple_2_numbers", dims=FREQUENCY),
                ParamSpec("order", "ratio", default=4, required=False),
                ParamSpec("kind", "string_enum", default="butterworth", required=False),
                # `attenuation_db` is only meaningful for kind="chebyshev2".
                # The resolver flags mismatches via _validate_kind_specific_params.
                ParamSpec("attenuation_db", "ratio", default=40, required=False),
            ),
            output=_identity_input,
        ),
        # Center-bandwidth form
        Signature(
            params=(
                ParamSpec("center", "frequency"),
                ParamSpec("bandwidth", "ratio_call_or_tuple"),
                ParamSpec("order", "ratio", default=4, required=False),
                ParamSpec("kind", "string_enum", default="butterworth", required=False),
                ParamSpec("attenuation_db", "ratio", default=40, required=False),
            ),
            output=_identity_input,
        ),
    ),
    budget=ResourceBudget(state_kb=2, worst_case_us=20),
    doc="Bandpass filter. Default Butterworth; `kind=\"bessel\"` for "
        "constant group delay; `kind=\"chebyshev2\"` for sharper rolloff "
        "without passband ripple (requires `attenuation_db`).",
)

_HILBERT = PrimitiveSpec(
    name="hilbert",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("kind", "string_enum", default="fir", required=False),
                # `taps` only meaningful for kind="fir".
                ParamSpec("taps", "ratio", default=65, required=False),
            ),
            output=lambda args: complex_stream(
                _identity_input(args).dimensions
            ),
        ),
    ),
    budget=ResourceBudget(state_kb=4, worst_case_us=40),
    doc="Analytic signal via Hilbert transform. Default FIR (linear phase, "
        "bounded group delay); `kind=\"iir_allpass\"` for lower latency at "
        "the cost of band-edge accuracy.",
)

def _band_envelope_output(args: dict[str, ResolvedArg]) -> StreamType:
    """`band_envelope` emits a real envelope in the input's unit."""
    return _magnitude_output(args)


_BAND_ENVELOPE = PrimitiveSpec(
    name="band_envelope",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("band", "tuple_2_numbers", dims=FREQUENCY),
                ParamSpec("latency", "duration"),
                # `taps` sizes the filter. Left out, it is derived from the
                # declared latency (~2.2x the delay in samples) so one source
                # works at any sample rate; given explicitly, the impl refuses
                # a span under ~2x the delay rather than let accuracy collapse
                # quietly.
                ParamSpec("taps", "ratio", default=None, required=False),
                # `kind` picks the filter design. Absent means "tapered", the
                # only design before the argument existed, and the default is
                # None rather than that string so a protocol that does not
                # write it emits the IR it always did. The permitted values
                # live with the impl (`BAND_ENVELOPE_KINDS`), which refuses
                # anything else by name.
                ParamSpec("kind", "string_enum", default=None, required=False),
            ),
            output=_band_envelope_output,
        ),
    ),
    budget=ResourceBudget(state_kb=8, worst_case_us=20),
    doc="Band envelope in one stage, with the feedback delay as a declared "
        "parameter. Replaces `bandpass -> hilbert -> magnitude -> smooth`, "
        "whose delay is instead the sum of four stages nobody chose. "
        "Least-squares complex FIR (Smetanin et al. 2020). `kind=\"weighted\"` "
        "for a sharper band at a short latency, at the cost of linear phase "
        "and far-stopband depth.",
)

_BANDPOWER = PrimitiveSpec(
    name="bandpower",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("input", "stream_ref"),
                ParamSpec("band", "tuple_2_numbers", dims=FREQUENCY),
                ParamSpec("window", "duration"),
            ),
            output=_bandpower_output,
        ),
    ),
    budget=ResourceBudget(state_kb=8, worst_case_us=60),
    doc="Sliding-window total power in a frequency band.",
)


def _coherence_output(args: dict[str, ResolvedArg]) -> StreamType:
    # Magnitude-squared coherence is dimensionless in [0, 1].
    return scalar_stream(DIMENSIONLESS)


_COHERENCE = PrimitiveSpec(
    name="coherence",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("input_a", "stream_ref"),
                ParamSpec("input_b", "stream_ref"),
                ParamSpec("band", "tuple_2_numbers", dims=FREQUENCY),
                # Default window 1 s; impl enforces minimum given the
                # multi-segment Welch requirement. See CoherenceImpl docstring.
                ParamSpec("window", "duration", default=None, required=False),
            ),
            output=_coherence_output,
        ),
    ),
    budget=ResourceBudget(state_kb=12, worst_case_us=500),
    doc="Magnitude-squared coherence between two streams, averaged over "
        "a frequency band. Streaming Welch on a sliding window. Returns "
        "scalar in [0, 1].",
)


def _autocorr_output(args: dict[str, ResolvedArg]) -> StreamType:
    # Pearson autocorrelation is dimensionless in [-1, 1].
    return scalar_stream(DIMENSIONLESS)


_AUTOCORR = PrimitiveSpec(
    name="autocorr",
    category="signal",
    signatures=(
        Signature(
            params=(
                # Single implicit pipeline input (like bandpass/smooth — no
                # input ParamSpec). lag/window are durations, baked to sample
                # counts at the target rate.
                ParamSpec("lag", "duration"),
                ParamSpec("window", "duration"),
            ),
            output=_autocorr_output,
        ),
    ),
    budget=ResourceBudget(state_kb=8, worst_case_us=400),
    doc="Rolling lag-k Pearson autocorrelation of a stream over a sliding "
        "window. Returns scalar in [-1, 1]; 0.0 during warm-up. The "
        "critical-slowing-down early-warning indicator.",
)


# Time-series math ---------------------------------------------------------

_DIFFERENTIATE = PrimitiveSpec(
    name="differentiate",
    category="signal",
    signatures=(
        Signature(params=(), output=_differentiate_output),
    ),
    budget=ResourceBudget(state_kb=1, worst_case_us=5),
    doc="First-order time derivative.",
)

_MAGNITUDE = PrimitiveSpec(
    name="magnitude",
    category="signal",
    signatures=(
        Signature(params=(), output=_magnitude_output),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=5),
    doc="Absolute value of a complex stream.",
)

_RECTIFY = PrimitiveSpec(
    name="rectify",
    category="signal",
    signatures=(
        Signature(params=(), output=_rectify_output),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=5),
    doc="Absolute value of a real-valued stream.",
)

_SQRT = PrimitiveSpec(
    name="sqrt",
    category="signal",
    signatures=(
        Signature(params=(), output=_sqrt_output),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=5),
    doc="Square root of a squared quantity — the root in RMS, SD and CV.",
)

_SMOOTH = PrimitiveSpec(
    name="smooth",
    category="signal",
    signatures=(
        Signature(
            params=(ParamSpec("tau", "duration"),),
            output=_smooth_output,
        ),
    ),
    budget=ResourceBudget(state_kb=1, worst_case_us=5),
    doc="Exponential-moving-average smoother.",
)


# Statistics ---------------------------------------------------------------

_AUTO_RANGE = PrimitiveSpec(
    name="auto_range",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("window", "duration"),
                ParamSpec("percentile", "tuple_2_numbers", default=None, required=False),
            ),
            output=_auto_range_output,
        ),
    ),
    budget=ResourceBudget(state_kb=16, worst_case_us=40),
    doc="Roll a stream to [0, 1] via P^2 percentile tracker.",
)


# Mappings -----------------------------------------------------------------

_SIGMOID = PrimitiveSpec(
    name="sigmoid",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("__input__", "stream_ref_or_expr"),
                ParamSpec("midpoint", "number"),
                ParamSpec("steepness", "ratio"),
            ),
            output=_sigmoid_output,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=5),
    doc="Logistic mapping to [0, 1].",
)

_LINEAR = PrimitiveSpec(
    name="linear",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("__input__", "stream_ref_or_expr"),
                ParamSpec("midpoint", "number"),
                ParamSpec("slope", "ratio"),
            ),
            output=_linear_output,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=5),
    doc="Linear mapping (downstream clamps to [0, 1] for analog outputs).",
)


# Conditions ---------------------------------------------------------------

_ABOVE = PrimitiveSpec(
    name="above",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("signal", "stream_ref"),
                ParamSpec("threshold", "threshold_ref_or_number"),
            ),
            output=_boolean_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=2),
    doc="True when signal > threshold.",
)

_AT_OR_ABOVE = PrimitiveSpec(
    name="at_or_above",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("signal", "stream_ref"),
                ParamSpec("threshold", "threshold_ref_or_number"),
            ),
            output=_boolean_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=2),
    doc="True when signal is at or above threshold.",
)

_BELOW = PrimitiveSpec(
    name="below",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("signal", "stream_ref"),
                ParamSpec("threshold", "threshold_ref_or_number"),
            ),
            output=_boolean_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=2),
    doc="True when signal < threshold.",
)

_INSIDE = PrimitiveSpec(
    name="inside",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("signal", "stream_ref"),
                ParamSpec("low", "number"),
                ParamSpec("high", "number"),
            ),
            output=_boolean_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=2),
    doc="True when low <= signal <= high.",
)

_ALL_OF = PrimitiveSpec(
    name="all_of",
    category="signal",
    signatures=(
        Signature(
            params=(ParamSpec("conditions", "array_of_conditions"),),
            output=_boolean_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=2),
    doc="Boolean AND over an array of conditions.",
)

_ANY_OF = PrimitiveSpec(
    name="any_of",
    category="signal",
    signatures=(
        Signature(
            params=(ParamSpec("conditions", "array_of_conditions"),),
            output=_boolean_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=2),
    doc="Boolean OR over an array of conditions.",
)


# Event-producing ----------------------------------------------------------

_DWELL = PrimitiveSpec(
    name="dwell",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("condition", "condition"),
                ParamSpec("duration", "duration"),
                ParamSpec("tolerance", "duration", default=None, required=False),
            ),
            output=_event_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=2, worst_case_us=5),
    doc=(
        "Emit event when condition has been true for `duration`. "
        "`tolerance` forgives a false run no longer than itself: the streak "
        "is held through such a dip, neither advanced nor reset."
    ),
)

_DWELL_REARM = PrimitiveSpec(
    name="dwell_rearm",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("condition", "condition"),
                ParamSpec("duration", "duration"),
                ParamSpec("rearm", "duration"),
                ParamSpec("tolerance", "duration", default=None, required=False),
            ),
            output=_event_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=2, worst_case_us=5),
    doc=(
        "Emit once after duration; require a continuous false rearm interval. "
        "`tolerance` forgives a false run no longer than itself, and holds the "
        "rearm countdown through it, so a dip cannot hand out a second event."
    ),
)

_HOLD_FOR = PrimitiveSpec(
    name="hold_for",
    category="signal",
    signatures=(
        Signature(
            params=(
                ParamSpec("condition", "condition"),
                ParamSpec("duration", "duration"),
                ParamSpec("tolerance", "duration", default=None, required=False),
            ),
            output=_boolean_stream_output,
        ),
    ),
    budget=ResourceBudget(state_kb=2, worst_case_us=5),
    doc=(
        "True while a condition has held continuously for `duration`. "
        "`tolerance` forgives a false run no longer than itself, so the "
        "result stays true straight through such a dip."
    ),
)


# Threshold-type constructors ---------------------------------------------

_ABSOLUTE = PrimitiveSpec(
    name="absolute",
    category="threshold_ctor",
    signatures=(
        Signature(
            params=(ParamSpec("value", "number"),),
            output=lambda args: scalar_stream(VOLTAGE),  # placeholder; resolver handles
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=0),
    doc="Fixed threshold value.",
)

_PERCENTILE = PrimitiveSpec(
    name="percentile",
    category="threshold_ctor",
    signatures=(
        Signature(
            params=(
                ParamSpec("target_pct", "ratio"),
                ParamSpec("window", "duration"),
            ),
            output=_percentile_output,
        ),
    ),
    budget=ResourceBudget(state_kb=16, worst_case_us=20),
    doc="Adaptive percentile threshold.",
)


# Inhibit-action constructors ---------------------------------------------

_MUTE = PrimitiveSpec(
    name="mute",
    category="inhibit_action",
    signatures=(
        Signature(
            params=(ParamSpec("release", "duration"),),
            output=lambda args: BOOLEAN_STREAM,  # not a stream; placeholder
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=0),
    doc="Gate output to zero, hold for `release` after metric clears.",
)

_FREEZE = PrimitiveSpec(
    name="freeze",
    category="inhibit_action",
    signatures=(
        Signature(
            params=(ParamSpec("release", "duration"),),
            output=lambda args: BOOLEAN_STREAM,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=0),
    doc="Gate output to zero exactly as `mute` does; release after `release`.",
)

_HOLD = PrimitiveSpec(
    name="hold",
    category="inhibit_action",
    signatures=(
        Signature(
            params=(ParamSpec("release", "duration"),),
            output=lambda args: BOOLEAN_STREAM,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=0),
    doc="Hold each value output at its last ungated value; release after `release`.",
)

_FLAG = PrimitiveSpec(
    name="flag",
    category="inhibit_action",
    signatures=(
        Signature(
            params=(),
            output=lambda args: BOOLEAN_STREAM,
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=0),
    doc="Emit telemetry only; do not modify output.",
)


# Helper / utility ---------------------------------------------------------

_RATIO = PrimitiveSpec(
    name="ratio",
    category="ratio_ctor",
    signatures=(
        Signature(
            params=(ParamSpec("value", "ratio"),),
            output=lambda args: scalar_stream(DIMENSIONLESS),
        ),
    ),
    budget=ResourceBudget(state_kb=0, worst_case_us=0),
    doc="Bandwidth-ratio constructor (used in bandpass center/bandwidth form).",
)


# Registry map -------------------------------------------------------------

_REGISTRY: dict[str, PrimitiveSpec] = {
    spec.name: spec
    for spec in [
        _BIPOLAR,
        _REFERENTIAL,
        _PASSTHROUGH,
        _BANDPASS,
        _HILBERT,
        _BAND_ENVELOPE,
        _BANDPOWER,
        _COHERENCE,
        _AUTOCORR,
        _DIFFERENTIATE,
        _MAGNITUDE,
        _RECTIFY,
        _SQRT,
        _SMOOTH,
        _AUTO_RANGE,
        _SIGMOID,
        _LINEAR,
        _ABOVE,
        _AT_OR_ABOVE,
        _BELOW,
        _INSIDE,
        _ALL_OF,
        _ANY_OF,
        _DWELL,
        _DWELL_REARM,
        _HOLD_FOR,
        _ABSOLUTE,
        _PERCENTILE,
        _MUTE,
        _FREEZE,
        _HOLD,
        _FLAG,
        _RATIO,
    ]
}


def lookup(name: str) -> PrimitiveSpec | None:
    """Return the registry entry for `name`, or None if absent."""
    return _REGISTRY.get(name)


def names() -> list[str]:
    """All registered primitive names (sorted for stability)."""
    return sorted(_REGISTRY)


def is_signal_primitive(name: str) -> bool:
    spec = _REGISTRY.get(name)
    return spec is not None and spec.category == "signal"


def is_threshold_ctor(name: str) -> bool:
    spec = _REGISTRY.get(name)
    return spec is not None and spec.category == "threshold_ctor"


def is_inhibit_action(name: str) -> bool:
    spec = _REGISTRY.get(name)
    return spec is not None and spec.category == "inhibit_action"


__all__ = [
    "BANDPASS_KINDS",
    "HILBERT_KINDS",
    "ParamSpec",
    "PrimitiveSpec",
    "ResourceBudget",
    "ResolvedArg",
    "Signature",
    "lookup",
    "names",
    "is_signal_primitive",
    "is_threshold_ctor",
    "is_inhibit_action",
]
