# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Refrain intermediate representation.

The IR is what the resolver produces: a fully-typed, fully-resolved
protocol ready for the evaluator. Compared to the AST:

  - Every string-literal-in-expression-position has been classified as
    a stream reference, threshold reference, control reference, or
    plain value. (SPEC §5.4 said the grammar can't distinguish; the IR
    now records the classification.)
  - Every call has its `PrimitiveSpec` attached.
  - Every expression has its `StreamType` (or scalar `Dimensions`) typed.
  - The dataflow graph has been validated as a DAG and topologically
    ordered (canonical names like `"input/raw"`, `"derive/smr_envelope"`).
  - Composition (`extends`/`amend`/`remove`/`final`) has been applied.
    (Phase 0b ships the IR shape without composition; Phase 0c will
    wire that in.)
  - Hardware requirements have been satisfied against an amp profile,
    and the actual sample rate the runtime will use has been chosen.
  - The protocol's resource budget has been summed.

IR dataclasses are frozen at the field level. Dict fields hold resolved
maps; conventionally nobody mutates them after the resolver returns.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .amp_profile import AmpProfile
from .ast import Loc
from .primitives import PrimitiveSpec, ResourceBudget
from .types_ import Dimensions, StreamType


# ---------------------------------------------------------------------------
# Expression layer
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IRNode:
    """Base for every IR node. `loc` carries the source span for
    diagnostics. Excluded from equality/repr like the AST analogue."""

    loc: Loc | None = field(default=None, kw_only=True, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class IRExpr(IRNode):
    """Marker base for typed expressions."""


# Atoms ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IRNumberLit(IRExpr):
    value: float
    dims: Dimensions
    # Original surface unit (`"Hz"`, `"ms"`, `"min"`, ...) preserved
    # alongside the abstract `dims` so the printer can render
    # `250 ms` rather than the abstract `250 time`. None means a bare
    # numeric literal.
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class IRStringLit(IRExpr):
    """A genuine string value (not a reference). E.g. `description = "..."`."""

    value: str


@dataclass(frozen=True, slots=True)
class IRBoolLit(IRExpr):
    value: bool


@dataclass(frozen=True, slots=True)
class IRStreamRef(IRExpr):
    """Reference to a named stream — input or derive.

    `target` is the canonical name `"input/<name>"` or `"derive/<name>"`.
    `stream_type` is the referenced stream's type.
    """

    target: str
    stream_type: StreamType


@dataclass(frozen=True, slots=True)
class IRThresholdRef(IRExpr):
    """Reference to a `threshold "<name>"` declaration."""

    target: str        # canonical name "threshold/<name>"
    stream_type: StreamType


@dataclass(frozen=True, slots=True)
class IRControlRef(IRExpr):
    """Reference to a `controls.<name>` entry (used in expression position)."""

    target: str        # canonical name "control/<name>"
    dims: Dimensions


@dataclass(frozen=True, slots=True)
class IRRewardField(IRExpr):
    """`reward.continuous`, `reward.event`, or `reward.event.holds`."""

    field_path: str        # "continuous" | "event" | "event.holds"
    stream_type: StreamType


@dataclass(frozen=True, slots=True)
class IRArg(IRNode):
    """A typed argument inside a call."""

    name: str | None    # None for positional
    value: IRExpr


@dataclass(frozen=True, slots=True)
class IRCall(IRExpr):
    """A typed primitive (or custom) call."""

    callee: str
    primitive: PrimitiveSpec | None    # None for custom primitives
    args: tuple[IRArg, ...]
    stream_type: StreamType


@dataclass(frozen=True, slots=True)
class IRArray(IRExpr):
    elements: tuple[IRExpr, ...]


@dataclass(frozen=True, slots=True)
class IRTuple(IRExpr):
    elements: tuple[IRExpr, ...]


@dataclass(frozen=True, slots=True)
class IRBinaryOp(IRExpr):
    op: str
    left: IRExpr
    right: IRExpr
    stream_type: StreamType


@dataclass(frozen=True, slots=True)
class IRConditional(IRExpr):
    cond: IRExpr
    then_branch: IRExpr
    else_branch: IRExpr
    stream_type: StreamType


@dataclass(frozen=True, slots=True)
class IRSwitch(IRConditional):
    """A *switch conditional* `sw ? a : b` (SPEC §4.9.6): `cond` is an
    `IRControlRef` to a `boolean` control and both branches are control
    expressions (number literals, numeric control refs, `+ - * /`, nested
    switches). A subclass, so every walker that handles `IRConditional` sees
    the controls it reads; `refrain.control_expr.lower_protocol` turns each
    one into a computed control before an engine runs it."""


@dataclass(frozen=True, slots=True)
class IRBlockExpr(IRExpr):
    """`phase { ... }`, `frequency { ... }`, `voltage { ... }`, etc.

    `kind` is the leading identifier (`None` for anonymous records).
    `fields` is the resolved body keyed by field name.
    """

    kind: str | None
    fields: dict[str, IRExpr]


# ---------------------------------------------------------------------------
# Protocol-level shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IRInput:
    name: str
    canonical_name: str    # "input/<name>"
    stream_type: StreamType
    montage: IRCall        # the bipolar/referential/source_project call
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRDerive:
    name: str
    canonical_name: str    # "derive/<name>"
    stream_type: StreamType
    expression: IRExpr     # body of the derive — pipeline desugared or formula
    upstream: tuple[str, ...]  # canonical names this derive consumes
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRThreshold:
    name: str
    canonical_name: str    # "threshold/<name>"
    signal: str            # canonical name of the source stream
    threshold_call: IRCall # absolute() / percentile() / dynamic()
    stream_type: StreamType
    live_tunable: bool
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRInhibit:
    name: str
    canonical_name: str    # "inhibit/<name>"
    metric: IRExpr         # typically a bandpower() call
    threshold: IRCall      # absolute() / percentile() etc.
    action_kind: str       # "mute" | "freeze" | "hold" | "flag"
    action_release_ms: float | None
    final: bool            # §11.4 — children cannot override or remove
    loc: Loc | None = None
    # What kind of inhibit this is (§4.6): "artifact" (the signal is
    # unreadable, so muted time is unobservable and a hold's clock is held),
    # "trained" (the trainee is doing the thing the protocol trains away from,
    # so it resets the clock) or None. None is *unlabelled*, which behaves
    # exactly as "trained" does today but is not an assertion that the
    # condition is a trained one — most unlabelled inhibits are artifact
    # gates nobody has got round to labelling. Appended last so positional
    # construction elsewhere is unaffected.
    kind: str | None = None
    # Output channels this inhibit's artifact label does NOT pause (§4.6).
    # Empty — the default, and every protocol written before this existed —
    # means it pauses every channel and the reward stage, which is the
    # conservative reading: an artifact is an artifact whoever is listening.
    # A channel named here still has its audio gated if the action is a
    # mute/freeze; what it loses is only the hold-clock pause, so a detector
    # bound in `output { }` can fire through contamination while the reward
    # criterion still refuses to bank it. Requires `kind = "artifact"` —
    # there is nothing to be exempt from otherwise. Appended after `kind` for
    # the same reason `kind` was appended after `loc`.
    exempt: tuple[str, ...] = ()


# The primitives whose hold clock reads the artifact observability mask
# (SPEC §4.6): a sample the engine declared unreadable neither advances nor
# resets their streak, it pauses them. Defined here because three places need
# the same answer and must not drift — the evaluator applies the mask to
# exactly these, and the resolver refuses an `exempt` entry on a channel whose
# binding contains none of them, because the exemption would be a no-op.
MASKED_HOLD_PRIMITIVES: tuple[str, ...] = ("hold_for", "dwell", "dwell_rearm")


@dataclass(frozen=True, slots=True)
class IRCustom:
    name: str
    canonical_name: str    # "custom/<name>"
    module: str
    signature_str: str     # raw type string; full parsing deferred
    budget: ResourceBudget
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRRewardComponent:
    """A named reward/suppress component of a weighted composite (v0.2).

    `role` is "reward" (contributes `signal`) or "suppress" (contributes
    `1 - signal`). `signal` is a [0,1] scalar-dimensionless stream. `weight`
    is an IRControlRef or IRNumberLit; `None` means an implicit weight of 1.0.
    """

    name: str
    canonical_name: str    # "reward/<name>"
    role: str              # "reward" | "suppress"
    signal: IRExpr
    weight: IRExpr | None
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRReward:
    """`reward { continuous?, event?, combine?, components? }`.

    For a single-reward (v0.1) protocol, `components` is empty and `combine`
    is "all". A weighted composite (v0.2) carries one IRRewardComponent per
    named reward/suppress block and `combine == "weighted"`.
    """

    continuous: IRExpr | None
    event: IRExpr | None
    combine: str = "all"    # "all" | "any" | "weighted"
    components: tuple = ()   # tuple[IRRewardComponent, ...]
    check_names: tuple = ()  # tuple[str | None, ...], aligned with dwell condition indices
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRControlSeed:
    """A control's baseline-seed rule (SPEC §baseline-seeding): derive the
    control's value from a percentile of a named signal measured during warmup,
    then hold it for the run."""

    statistic: str          # "percentile" — v1's only statistic; from the block kind
    from_entity: str        # canonical source, e.g. "derive/env"
    window_ms: float        # trailing window, rate-independent; baked to samples at emit time
    target_pct: IRExpr      # a `number` node or a `percent` control_ref
    loc: Loc | None = None
    # Dimensionless multiplier applied to the statistic's result before the
    # control is written (SPEC §4.9.4). 1.0 means "the statistic as measured",
    # which is what an absent `scale` resolves to, so a protocol that does not
    # declare one emits byte-identical IR-JSON.
    scale: float = 1.0
    # When a failed (fail-closed) seed mutes the output (SPEC §4.9.4): a
    # boolean expression over switch `IRControlRef`s, built from
    # `IRConditional` / `IRBoolLit`. None means always — the control is read
    # outside any switch conditional, which is every protocol without one.
    live_when: IRExpr | None = None


@dataclass(frozen=True, slots=True)
class IRControlAutopilot:
    """A control's autopilot policy (SPEC §4.9.5): how the advisor may nudge it."""

    strategy: str                     # "fixed_step" | "proportional_step" | "rebaseline"
    fixes: str                        # the named reward check it addresses
    higher_is: str                    # "harder" | "easier"
    apply: str                        # "auto" | "suggest"
    limits: tuple[float, float]       # autopilot bounds, knob units
    round_to: float | None = None
    say: str | None = None
    between_moves_ms: float | None = None
    step: float | None = None         # fixed: knob units; proportional: fraction (0.10)
    from_entity: str | None = None    # rebaseline: "derive/<name>"
    window_ms: float | None = None    # rebaseline
    percentile: float | None = None   # rebaseline, 1..99
    citations: tuple[str, ...] = ()
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRGuard:
    """`<inhibit> = guard { max; say }` inside `autopilot { }`."""

    inhibit: str
    max_frac: float                   # declared as a percent, stored as 0..1
    say: str | None
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRLimiter:
    """`<check> = limiter { say }`: message when that check limits and no knob fixes it."""

    check: str
    say: str
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRAutopilot:
    """The protocol-wide `autopilot { }` section (SPEC §4.12). Absent settings
    are None and resolved to built-in defaults by the advisor at runtime."""

    evidence: str
    citations: tuple[str, ...]
    rationale: str
    reviewed: str | None = None
    reward_target: tuple[float, float] | None = None   # fractions, 0..1
    phases: tuple[str, ...] | None = None
    watch_ms: float | None = None
    between_moves_ms: float | None = None
    equipment_settle_ms: float | None = None
    tighten_first: tuple[str, ...] = ()
    # Points (as a fraction) a designed check may pass above its design rate
    # before the advisor rebalances it (SPEC §7.10.3 step 7). None = off.
    balance_margin: float | None = None
    guards: tuple[IRGuard, ...] = ()
    limiters: tuple[IRLimiter, ...] = ()
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRControl:
    name: str
    canonical_name: str    # "control/<name>"
    type_kind: str         # "frequency"|"duration"|"voltage"|"percent"|"boolean"|"enum"|"placement"|"mode"
    dims: Dimensions
    default: IRExpr | None
    range_low: IRExpr | None
    range_high: IRExpr | None
    log_scale: bool
    label: str | None
    live_tunable: bool
    tune_strategy: str | None
    loc: Loc | None = None
    # Placement-control fields (all None/empty/False for numeric controls):
    kind: str | None = None             # placement only: "active" | "bipolar" | "pair" | "set"
    allowed: tuple = ()                  # placement only: tuple of channel names or pairs; () means "any"
    final: bool = False
    default_placement: tuple = ()        # active: ("Cz",); bipolar/pair: ("T3","T4"); set: ("Cz",); () if none
    set_min: int | None = None           # set only: minimum number of sites (default 1)
    set_max: int | None = None           # set only: maximum number of sites (None = unlimited)
    # Mode-control fields (empty/None for non-mode controls):
    choices: tuple = ()                  # mode only: tuple of allowed string choices
    default_mode: str | None = None      # mode only: the default choice
    seed: IRControlSeed | None = None    # baseline-seed rule, or None
    autopilot: IRControlAutopilot | None = None   # autopilot policy, or None


@dataclass(frozen=True, slots=True)
class IRPhase:
    name: str
    duration_ms: float
    output_muted: bool
    mode: str = "timed"          # "timed" | "open" | "timed_with_floor"
    block: str | None = None     # name of the block active during this phase
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRBlock:
    """A named activation set referenced by `phase.block`.

    `thresholds` is declarative (validation + telemetry). `reward` names a
    reward bundle (key into `IRProtocol.reward_bundles`) or None to use the
    default top-level reward. `outputs` is the set of output channels that may
    emit during this block (empty tuple => all channels). `inhibits` is the set
    of inhibits that gate during this block (empty tuple => all inhibits).

    `reseed` names the seeded controls that re-measure themselves from a
    trailing window when this block goes active, in declaration order.
    `reseed_holds` is the set of hold sites a re-seed resets, computed once at
    resolve time so both engines reset the same holds instead of each
    rediscovering them at run time. Each entry names one site: `"reward/event"`
    (the top-level reward event), `"reward_bundle/<name>"` (a bundle's event),
    or `"output/<channel>"` (a hold bound directly in an output channel).
    Sorted, so the emitted JSON is stable. Both empty for every protocol that
    declares no `reseed`, which is what keeps today's wire format byte-identical.
    """

    name: str
    thresholds: tuple[str, ...]
    reward: str | None
    outputs: tuple[str, ...]
    inhibits: tuple[str, ...]
    reseed: tuple[str, ...] = ()
    reseed_holds: tuple[str, ...] = ()
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRSession:
    phases: tuple[IRPhase, ...]
    loc: Loc | None = None


@dataclass(frozen=True, slots=True)
class IRRequires:
    """Resolved hardware requirements."""

    coupling: str | None            # "dc" | "ac" | None (unspecified)
    sample_rate_min_hz: int | None  # protocol's >= threshold
    sample_rate_chosen_hz: int      # selected from amp's available rates
    channels: tuple[str, ...]
    impedance: str                  # "required" | "preferred" | "not_required"
    markers: str                    # "required" | "preferred" | "not_required"


@dataclass(frozen=True, slots=True)
class IRMeta:
    """All `meta` block fields kept verbatim for CRED-nf export and
    introspection. Values are IRExprs so units and richer structure
    (lists of outcome measures, etc.) survive."""

    fields: dict[str, IRExpr]


@dataclass(frozen=True, slots=True)
class IRFeedbackEntry:
    name: str
    output: str
    kind: str
    role: str
    label: str
    priority: int
    asset_role: str
    preview: bool
    suppress_on_inhibit: bool
    suppress_on_mute: bool
    reset_on_gap: bool
    attack_ms: float | None = None
    release_ms: float | None = None
    rearm_ms: float | None = None
    min_interval_ms: float | None = None


@dataclass(frozen=True, slots=True)
class IRFeedback:
    version: int
    external_background: bool
    entries: tuple[IRFeedbackEntry, ...]


@dataclass(frozen=True, slots=True)
class IRProtocol:
    """A fully resolved, typed, validated protocol."""

    name: str
    extends: str | None
    meta: IRMeta
    requires: IRRequires
    inputs: dict[str, IRInput]
    derives: dict[str, IRDerive]
    thresholds: dict[str, IRThreshold]
    inhibits: dict[str, IRInhibit]
    customs: dict[str, IRCustom]
    reward: IRReward
    output: dict[str, IRExpr]   # output-channel-name -> typed expression
    controls: dict[str, IRControl]
    session: IRSession
    topological_order: tuple[str, ...]
    budget: ResourceBudget
    amp_profile: AmpProfile | None
    blocks: dict[str, IRBlock] = field(default_factory=dict)
    reward_bundles: dict[str, IRReward] = field(default_factory=dict)
    autopilot: IRAutopilot | None = None
    feedback: IRFeedback | None = None
    loc: Loc | None = None


__all__ = [
    "IRArg",
    "IRArray",
    "IRAutopilot",
    "IRBinaryOp",
    "IRBlock",
    "IRBlockExpr",
    "IRBoolLit",
    "IRCall",
    "IRConditional",
    "IRControl",
    "IRControlAutopilot",
    "IRControlRef",
    "IRControlSeed",
    "IRCustom",
    "IRDerive",
    "IRExpr",
    "IRFeedback",
    "IRFeedbackEntry",
    "IRGuard",
    "IRInhibit",
    "IRInput",
    "IRLimiter",
    "IRMeta",
    "IRNode",
    "IRNumberLit",
    "IRPhase",
    "IRProtocol",
    "IRRequires",
    "IRReward",
    "IRRewardComponent",
    "IRRewardField",
    "IRSession",
    "IRStreamRef",
    "IRStringLit",
    "IRSwitch",
    "IRThreshold",
    "IRThresholdRef",
    "IRTuple",
]
