# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Refrain resolver — AST -> IR.

The resolver runs through SPEC §6's static checks and emits a fully-
typed, fully-resolved `IRProtocol`. Phase 0b scope:

  - Reference resolution: classify each string-literal-in-expression-
    position as a stream reference, threshold reference, or plain value
    (SPEC §5.4).
  - Identifier resolution: `NameRef` to a `controls.<name>` entry, to
    `reward`, or to a primitive (in call position).
  - Acyclicity: SPEC §6.1. Enforced by strict source-order processing
    (SPEC §5.4 forbids forward references in v0.0).
  - Primitive call type checking against the registry (SPEC §6.2).
  - Unit / dimension consistency on binary ops.
  - Hardware validation against an amp profile (SPEC §6.3).
  - Resource budget accounting (SPEC §6.4) — coarse, sums per-primitive
    budgets without longest-path analysis.

Phase 0b deliberately defers:
  - Composition: `extends` / `amend` / `remove` / `final`. None of the
    three example protocols use composition; library-path resolution
    needs design before that lands. Tracked in docs/DESIGN-NOTES.md.
  - Rate alignment (SPEC §6.6). The three examples don't trigger rate
    mismatches because every stream they produce runs at the input
    sample rate.
  - CRED-nf completeness check (SPEC §6.5) — warnings only; the export
    layer flags missing fields visibly.

Errors are surfaced as `ResolveError` exceptions carrying the source
`Loc` where the problem was detected. The resolver bails on the first
error rather than accumulating; multi-error reporting is a Phase 0c
follow-up.
"""

from __future__ import annotations

import dataclasses
import re
import warnings
from dataclasses import dataclass, replace

from . import ast as A
from . import primitives as P
from .amp_profile import AmpProfile
from .ast import Loc
from .compose import ComposeError, ParentLoader, compose
from .ir import (
    IRArg,
    IRArray,
    IRAutopilot,
    IRBinaryOp,
    IRBlock,
    IRBlockExpr,
    IRBoolLit,
    IRCall,
    IRConditional,
    IRControl,
    IRControlAutopilot,
    IRControlRef,
    IRControlSeed,
    IRCustom,
    IRDerive,
    IRExpr,
    IRFeedback,
    IRFeedbackEntry,
    IRGuard,
    IRInhibit,
    IRInput,
    IRLimiter,
    IRMeta,
    IRNumberLit,
    IRPhase,
    IRProtocol,
    IRRequires,
    IRReward,
    IRRewardComponent,
    IRRewardField,
    IRSession,
    IRStreamRef,
    IRStringLit,
    IRSwitch,
    IRThreshold,
    IRThresholdRef,
    IRTuple,
    MASKED_HOLD_PRIMITIVES,
)
from .control_expr import evaluate as _evaluate_control_expr
from .control_expr import is_computed_expr, is_control_expr, is_switch_expr
from .control_expr import live_when as _seed_live_when
from .primitives import PrimitiveSpec, ResolvedArg, ResourceBudget
from .types_ import (
    BOOLEAN_STREAM,
    DIMENSIONLESS,
    EVENT_STREAM,
    FREQUENCY,
    TEMPERATURE,
    TIME,
    VOLTAGE,
    Dimensions,
    StreamType,
    dims_compatible_for_add,
    scalar_stream,
    unit_dims,
)


# Amp-profile fields a protocol may read via the `amp` namespace. An
# allow-list, not the whole dataclass: exposed fields are facts a protocol
# ADOPTS; the profile's other fields are constraints the resolver CHECKS.
_AMP_ALLOWED_FIELDS: tuple[str, ...] = ("reference",)


# The protocol-wide `autopilot { }` section (SPEC §4.12).
# Same tiers as protocol `meta.evidence` in the reference protocol library.
_EVIDENCE_LEVELS = ("established", "probable", "exploratory")
_AP_SETTINGS = frozenset({
    "evidence", "citation", "rationale", "reviewed", "reward_target", "phases",
    "watch", "between_moves", "equipment_settle", "tighten_first", "balance_margin",
})

# Per-control `autopilot = <strategy> { ... }` policies (SPEC §4.9.5).
_AP_KINDS = ("number", "percent", "voltage", "frequency")
_AP_COMMON_FIELDS = frozenset({
    "fixes", "higher_is", "apply", "limits", "round_to", "say", "between_moves",
    "only_when", "citation",
})
_AP_STRATEGY_FIELDS = {
    "fixed_step": frozenset({"step"}),
    "proportional_step": frozenset({"step"}),
    "rebaseline": frozenset({"from", "window", "percentile"}),
}
_AP_KNOB_UNITS = {
    "number": ((None,), "a plain number"),
    "percent": ((None, "%"), "a plain number or %"),
    "voltage": (("uV",), "uV"),
    "frequency": (("Hz",), "Hz"),
}
_DEFAULT_WATCH_MS = 120_000.0


# ---------------------------------------------------------------------------
# Errors and warnings
# ---------------------------------------------------------------------------


class ResolveError(Exception):
    """Raised on any static validation failure during resolution."""

    def __init__(self, message: str, loc: Loc | None = None):
        self.loc = loc
        if loc is not None:
            super().__init__(f"line {loc.line}:{loc.col}: {message}")
        else:
            super().__init__(message)


@dataclass(frozen=True)
class SettingIssue:
    """One refused compile-time setting.

    `reason` is one of `unknown` (no such control), `out_of_range` (outside
    the declared range; `allowed` carries `(low, high)` in the control's
    unit), `wrong_type` (not a number), `final` (the control is `final`),
    `mode_or_placement` (those are set through `bindings`) or `unused`
    (nothing in the protocol reads the control, so the value would change
    nothing that runs).
    """

    setting: str
    reason: str
    message: str
    allowed: tuple[float, float] | None = None


class CompileSettingError(ResolveError):
    """One or more compile-time settings were refused; `issues` lists each."""

    def __init__(self, issues: list[SettingIssue]):
        self.issues = list(issues)
        super().__init__("; ".join(i.message for i in self.issues))


# Compile-time settings are numbers in the control's declared unit. One unit
# per kind, so a setting never carries a unit of its own: durations are
# seconds, frequencies Hz, voltages uV.
_SETTING_KINDS = ("frequency", "duration", "voltage", "temperature", "percent", "number")


# What a `boolean` control can do, said once so every refusal says the same.
_SWITCH_USE = (
    "a boolean control is an on/off switch and can only be the condition of a "
    "switch conditional `<switch> ? a : b`, where `a` and `b` are control "
    "expressions: number literals, numeric controls, `+ - * /`, and nested "
    "switch conditionals"
)
_SWITCH_NEEDS_MODE = (
    "to choose a kind of threshold or between calls (e.g. `absolute(...)` vs "
    "`percentile(...)`), use a `mode` control: "
    '`style == "a" ? absolute(...) : percentile(...)`'
)
# Control kinds whose value a control expression may read.
_NUMERIC_CONTROL_KINDS = (
    "frequency", "duration", "voltage", "temperature", "percent", "number",
)
# Fields a `boolean` control takes; every other field is refused by name.
_BOOLEAN_FIELDS = frozenset({"default", "label", "live_tunable", "final"})


def _controls_read(file_ast: A.File) -> set[str]:
    """Names of the declared controls that something in the protocol reads.

    A control is read when a bare name refers to it from outside the
    `controls` section (a montage, a pipeline, a threshold, a phase), or from
    inside another control that is itself read (a seed's `target_pct`). A
    control only an unread control refers to has no effect on what runs.

    Call this on the composed AST *before* fan-out: the set fan-out replaces
    a set placement's name in the montage with per-site literals.
    """
    proto = file_ast.protocol
    if proto is None:
        return set()
    declared: dict[str, A.Node] = {}
    outside: list[A.Node] = []
    for stmt in proto.body:
        if isinstance(stmt, A.SectionBlock) and stmt.keyword == "controls":
            for a in stmt.body:
                if isinstance(a, A.Assignment):
                    declared[a.target] = a.value
                else:
                    outside.append(a)
        else:
            outside.append(stmt)

    def names(node, out: set[str]) -> set[str]:
        if isinstance(node, A.NameRef):
            out.add(node.name)
        elif isinstance(node, tuple):
            for x in node:
                names(x, out)
        elif isinstance(node, A.Node):
            for f in dataclasses.fields(node):
                if f.name != "loc":
                    names(getattr(node, f.name), out)
        return out

    read = names(tuple(outside), set()) & declared.keys()
    pending = list(read)
    while pending:
        for ref in names(declared[pending.pop()], set()) & declared.keys():
            if ref not in read:
                read.add(ref)
                pending.append(ref)
    return read


def _setting_unit_value(n: IRNumberLit) -> float:
    """A literal's value in the unit a setting is given in."""
    if n.dims == TIME:
        return _to_milliseconds(n) / 1000.0
    return float(n.value)


class ResolveWarning(UserWarning):
    """A protocol that resolves, but whose source says less than it means.

    The first case is a bare number where a dimension belongs: `midpoint: 5.0`
    under a microvolt signal means 5 uV and reads as "five of something". A
    warning rather than an error because 23 of the 26 `midpoint:` values in
    the shipped corpus are bare, so rejecting them is a migration across every
    protocol file for no new capability — and a corpus-wide edit is itself a
    way for mistakes to enter. The nudge goes to the author without the churn.
    """


def _warn(message: str, loc: Loc | None) -> None:
    """Emit a `ResolveWarning`, prefixed with the source position."""
    where = f"line {loc.line}:{loc.col}: " if loc is not None else ""
    # stacklevel is deliberately left at the default: the useful position is
    # the one in the .refrain source, which is already in the message, not a
    # frame in this module.
    warnings.warn(f"{where}{message}", ResolveWarning)


# ---------------------------------------------------------------------------
# Baseline seeding (SPEC baseline-seeding) — parsed here, validated in a
# post-pass once controls/derives/session are all resolved (Task 6).
# ---------------------------------------------------------------------------


# The fields a `seed = percentile { ... }` rule defines (SPEC §4.9.4). Anything
# else in the block is a ResolveError — see `_parse_control_seed`.
_SEED_PERCENTILE_FIELDS = frozenset({"from", "window", "target_pct", "scale"})


# `nan`, `inf` and `infinity` are bare identifiers to this grammar, not numeric
# literals, so they reach `scale` as a NameRef exactly like a control name does.
# Reporting them as "the control 'nan'" sends the author looking for a control
# they never declared, so they get named for what they are.
_NON_FINITE_WORDS = frozenset({"nan", "inf", "infinity"})


def _scale_got(expr) -> str:
    """How to describe a rejected `seed.scale` value back to its author."""
    if isinstance(expr, A.NameRef):
        if expr.name.lower().lstrip("+-") in _NON_FINITE_WORDS:
            return (
                f"the name {expr.name!r} — refrain has no literal for a "
                "non-finite number, so this reads as an identifier, and a "
                "non-finite multiplier has no meaning on a seeded value anyway"
            )
        return f"the control {expr.name!r}"
    if isinstance(expr, A.NumberLit):
        return f"{expr.value!r} {expr.unit}"
    return "an expression"


@dataclass(frozen=True)
class _PendingSeed:
    statistic: str
    from_raw: str
    window_ms: float
    target_pct_ast: "A.Expr"
    scale: float
    loc: "Loc | None"


@dataclass(frozen=True)
class _PendingControlAutopilot:
    strategy: str          # the block kind: fixed_step | proportional_step | rebaseline
    fields: dict           # raw AST fields of the block
    loc: Loc | None = None


# ---------------------------------------------------------------------------
# Output channel registry (SPEC §4.8)
# ---------------------------------------------------------------------------


_ANALOG_OUTPUTS = {"audio_gain", "video_clarity", "video_brightness", "ambient_density"}
_EVENT_OUTPUTS = {"audio_chime", "score_increment"}
_KNOWN_OUTPUTS = _ANALOG_OUTPUTS | _EVENT_OUTPUTS
# Many real protocols add custom output channels (e.g. `game_speed` in
# the smr_cz example). v0.0 declares custom channels out of scope but
# the resolver accepts unknown channels with a soft type — full
# enforcement comes when extensions are defined.


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


class _Resolver:
    """Single-use resolver: instantiate with the file AST, call `resolve()`."""

    def __init__(
        self,
        file_ast: A.File,
        amp: AmpProfile | None,
        bindings: dict | None = None,
        settings: dict | None = None,
        read_controls: set[str] | None = None,
    ):
        self.file = file_ast
        self.amp = amp
        self.bindings: dict = bindings or {}
        self.settings: dict = settings or {}
        # Controls something in the protocol reads, computed before fan-out.
        # `None` skips the check that a setting or binding is actually read.
        self.read_controls = read_controls

        # Section-block AST snapshots (one each, last-wins per spec
        # composition default; composition isn't here yet so just first-wins).
        self.meta_ast: A.SectionBlock | None = None
        self.requires_ast: A.SectionBlock | None = None
        self.reward_ast: A.SectionBlock | None = None
        self.output_ast: A.SectionBlock | None = None
        self.feedback_ast: A.SectionBlock | None = None
        self.controls_ast: A.SectionBlock | None = None
        self.session_ast: A.SectionBlock | None = None
        self.groups_ast: A.SectionBlock | None = None
        self.groups: dict[str, tuple[str, ...]] = {}
        self.bands_ast: A.SectionBlock | None = None
        self.bands: dict[str, tuple[float, float]] = {}
        self.autopilot_ast: A.SectionBlock | None = None

        # The rate this protocol will run at, set by `_resolve_requires` —
        # which runs before any named decl, so every filter's band can be
        # checked against Nyquist at resolve rather than at evaluator
        # construction. With no amp profile this is the declared minimum,
        # which is the conservative reading: a protocol that says it runs at
        # 250 Hz cannot also ask for a 450 Hz band edge.
        self.sample_rate_chosen_hz: float | None = None

        # Resolved named entities (filled in source order).
        self.inputs: dict[str, IRInput] = {}
        self.derives: dict[str, IRDerive] = {}
        self.thresholds: dict[str, IRThreshold] = {}
        self.inhibits: dict[str, IRInhibit] = {}
        self.customs: dict[str, IRCustom] = {}
        self.controls: dict[str, IRControl] = {}

        # Topological order — populated as named entities are resolved.
        self._topo: list[str] = []

        # Running resource budget.
        self._state_kb = 0
        self._worst_case_us = 0

        # Reward IR (filled by resolve_reward).
        self.reward_ir: IRReward | None = None

        # Reward components (named reward / suppress-inhibit) for v0.2 composite.
        self._reward_components: list[IRRewardComponent] = []

        # Named reward bundles (block-selectable, contain continuous/event).
        self._reward_bundles: dict[str, IRReward] = {}
        # Check name -> the reward that declared it: names are unique across
        # the whole protocol (`fixes`, `limiter`, `tighten_first` use the name alone).
        self._check_name_owner: dict[str, str] = {}

        # Named block declarations (staged-protocol feature).
        self._blocks: dict[str, IRBlock] = {}

        # Pending baseline-seed blocks, captured during control resolution
        # and validated/baked in a post-pass (Task 6) once derives and
        # session phases are resolved.
        self._pending_seeds: dict[str, _PendingSeed] = {}

        # Pending per-control autopilot policy blocks, captured during
        # control resolution; Task 5 resolves them once the protocol-wide
        # `autopilot { }` section is available.
        self._pending_control_ap: dict[str, _PendingControlAutopilot] = {}

    # -- Top-level entry ----------------------------------------------------

    def resolve(self) -> IRProtocol:
        proto = self.file.protocol
        # Note: composition is applied by the public `resolve()` entry
        # point before constructing `_Resolver`, so any `extends` is
        # already merged in. If this invariant is violated (e.g. caller
        # constructs `_Resolver` directly), surface a clear error.
        if proto.extends is not None:
            raise ResolveError(
                f"internal: protocol still has `extends \"{proto.extends}\"` at "
                "resolver entry; composition must run first",
                loc=proto.loc,
            )

        self._hoist(proto)

        # Pass order matters:
        #   - controls FIRST — placement controls must be resolved before
        #     requires so that requires.channels = [site] can expand the
        #     bound placement via _bound_placement_value. Controls are
        #     protocol-global parameters with no dependency on requires.
        #   - requires SECOND (amp validation; uses resolved controls for
        #     placement expansion in _parse_channel_list). Controls can
        #     be referenced as NameRefs from any derive (e.g.
        #     `bandpass(center: orf, ...)` in the Othmer ILF protocol).
        #     Per SPEC §3 NameRefs are a distinct expression form from
        #     string-lit references; the §5.4 "previously declared" rule
        #     applies only to string-lits.
        #   - named decls in source order (inputs, derives, thresholds,
        #     inhibits, customs)
        #   - reward / output / session last, since they reference
        #     everything declared above
        self._resolve_groups()
        self._resolve_bands()
        self._resolve_controls()
        self._validate_bindings()
        requires_ir = self._resolve_requires()
        self._resolve_named_decls(proto)
        self._resolve_reward()
        output_ir = self._resolve_output()
        self.output = output_ir
        # Needs the output block, so it cannot live in `_resolve_inhibit`.
        self._validate_inhibit_exempts(output_ir)
        feedback_ir = self._resolve_feedback(output_ir)
        session_ir = self._resolve_session()
        self._validate_staging(session_ir)
        self._resolve_control_seeds(session_ir)
        # After the seeds, not with the rest of staging: a `reseed` entry is
        # checked against the attached seed, and dead-seed elimination has to
        # have run first. See `_validate_reseed`.
        self._validate_reseed(session_ir)
        autopilot_ir = self._resolve_autopilot(session_ir)
        self._resolve_control_autopilots(autopilot_ir)
        meta_ir = self._resolve_meta()

        protocol = IRProtocol(
            name=proto.name,
            extends=None,
            meta=meta_ir,
            requires=requires_ir,
            inputs=self.inputs,
            derives=self.derives,
            thresholds=self.thresholds,
            inhibits=self.inhibits,
            customs=self.customs,
            reward=self.reward_ir or IRReward(continuous=None, event=None),
            output=output_ir,
            controls=self.controls,
            session=session_ir,
            topological_order=tuple(self._topo),
            budget=ResourceBudget(
                state_kb=self._state_kb,
                worst_case_us=self._worst_case_us,
            ),
            blocks=dict(self._blocks),
            reward_bundles=dict(self._reward_bundles),
            amp_profile=self.amp,
            autopilot=autopilot_ir,
            feedback=feedback_ir,
            loc=proto.loc,
        )
        return self._validate_autopilot_trace(protocol)

    def _resolve_control_autopilots(self, autopilot_ir) -> None:
        """Validate each control's `autopilot = <strategy> { ... }` and attach it."""
        watch_ms = (autopilot_ir.watch_ms if autopilot_ir and autopilot_ir.watch_ms
                    else _DEFAULT_WATCH_MS)
        for name, pend in self._pending_control_ap.items():
            ctrl = self.controls[name]
            f = pend.fields
            what = f"control {name!r}.autopilot"
            if pend.strategy not in _AP_STRATEGY_FIELDS:
                raise ResolveError(
                    f"{what}: unknown strategy {pend.strategy!r} "
                    "(use fixed_step, proportional_step or rebaseline)", loc=pend.loc)
            extra = set(f) - _AP_COMMON_FIELDS - _AP_STRATEGY_FIELDS[pend.strategy]
            if extra:
                raise ResolveError(f"{what}: unexpected field(s) {sorted(extra)}", loc=pend.loc)
            if ctrl.type_kind not in _AP_KINDS:
                raise ResolveError(
                    f"control {name!r} is a {ctrl.type_kind!r} control; autopilot can only "
                    "adjust number, percent, voltage or frequency controls", loc=pend.loc)
            if not ctrl.live_tunable:
                raise ResolveError(
                    f"control {name!r} is not live_tunable, so autopilot cannot change it "
                    "mid-session", loc=pend.loc)
            if not isinstance(ctrl.default, IRNumberLit):
                raise ResolveError(f"control {name!r} needs a numeric `default` for autopilot",
                                   loc=pend.loc)
            if "only_when" in f and not self._ap_only_when(what, f["only_when"]):
                continue                          # not this mode: the policy does not exist
            apply = self._ap_choice(f, "apply", ("auto", "suggest"), what, pend.loc)
            if pend.strategy == "rebaseline" and apply == "auto":
                raise ResolveError(
                    f"{what}: a rebaseline policy is always suggest-only; "
                    'use `apply = "suggest"`', loc=pend.loc)
            step = from_entity = window_ms = percentile = None
            if pend.strategy == "fixed_step":
                step = self._ap_knob_value(ctrl, f.get("step"), f"{what}.step", pend.loc)
                if step <= 0:
                    raise ResolveError(f"{what}.step must be greater than zero", loc=pend.loc)
            elif pend.strategy == "proportional_step":
                if f.get("step") is None:
                    raise ResolveError(f"{what} needs `step` (a percent, e.g. `10%`)", loc=pend.loc)
                step = self._ap_percent(f["step"], f"{what}.step")
            else:
                src = f.get("from")
                if not isinstance(src, A.StringLit) or src.value not in self.derives:
                    raise ResolveError(f"{what}.from must be a quoted derive name", loc=pend.loc)
                d = self.derives[src.value]
                if d.stream_type.dimensions != ctrl.dims:
                    raise ResolveError(
                        f"{what}.from = {src.value!r} is not in {name!r}'s units", loc=pend.loc)
                from_entity = d.canonical_name
                if "window" not in f:
                    raise ResolveError(f"{what} needs `window`", loc=pend.loc)
                window_ms = self._ap_duration_ms(f["window"], f"{what}.window")
                if window_ms > watch_ms:
                    raise ResolveError(
                        f"{what}.window ({window_ms / 1000:g} s) is longer than autopilot.watch "
                        f"({watch_ms / 1000:g} s)", loc=pend.loc)
                pv = f.get("percentile")
                if not isinstance(pv, A.NumberLit) or pv.unit is not None or not 1 <= pv.value <= 99:
                    raise ResolveError(f"{what}.percentile must be a number from 1 to 99",
                                       loc=pend.loc)
                percentile = pv.value
            round_to = None
            if "round_to" in f:
                round_to = self._ap_knob_value(ctrl, f["round_to"], f"{what}.round_to", pend.loc)
                if round_to <= 0:
                    raise ResolveError(f"{what}.round_to must be greater than zero", loc=pend.loc)
            say = f.get("say")
            if say is not None and not isinstance(say, A.StringLit):
                raise ResolveError(f"{what}.say must be a string", loc=say.loc)
            pol = IRControlAutopilot(
                strategy=pend.strategy,
                fixes=self._ap_req_string(f, "fixes", what, pend.loc),
                higher_is=self._ap_choice(f, "higher_is", ("harder", "easier"), what, pend.loc),
                apply=apply,
                limits=self._ap_limits(name, ctrl, f.get("limits"), what, pend.loc),
                round_to=round_to,
                say=say.value if say is not None else None,
                between_moves_ms=(self._ap_duration_ms(f["between_moves"], f"{what}.between_moves")
                                  if "between_moves" in f else None),
                step=step, from_entity=from_entity, window_ms=window_ms, percentile=percentile,
                citations=(self._ap_citations(f["citation"], f"{what}.citation", pend.loc)
                           if "citation" in f else ()),
                loc=pend.loc,
            )
            self.controls[name] = replace(ctrl, autopilot=pol)

    def _ap_only_when(self, what, expr) -> bool:
        if not (isinstance(expr, A.BinaryOp) and expr.op in ("==", "!=")):
            raise ResolveError(
                f"{what}.only_when must compare a mode control to a string, e.g. "
                '`threshold_style == "baseline"`', loc=expr.loc)
        pair = self._mode_ref_and_literal(expr.left, expr.right)
        if pair is None:
            raise ResolveError(
                f"{what}.only_when must compare a mode control to a string, e.g. "
                '`threshold_style == "baseline"`', loc=expr.loc)
        mode_name, literal = pair
        choices = self.controls[mode_name].choices
        if literal not in choices:
            raise ResolveError(
                f"{what}.only_when: {literal!r} is not a choice of {mode_name!r} {list(choices)}",
                loc=expr.loc)
        return bool(self._eval_mode_condition(expr))

    def _ap_req_string(self, f, key, what, loc) -> str:
        v = f.get(key)
        if not isinstance(v, A.StringLit) or not v.value:
            raise ResolveError(f"{what} needs `{key} = \"...\"`", loc=loc)
        return v.value

    def _ap_choice(self, f, key, choices, what, loc) -> str:
        v = self._ap_req_string(f, key, what, loc)
        if v not in choices:
            raise ResolveError(f"{what}.{key} must be one of {list(choices)}, got {v!r}", loc=loc)
        return v

    def _ap_knob_value(self, ctrl, e, what, loc) -> float:
        units, want = _AP_KNOB_UNITS[ctrl.type_kind]
        if not isinstance(e, A.NumberLit) or e.unit not in units:
            raise ResolveError(f"{what} must be in the control's units ({want})",
                               loc=getattr(e, "loc", None) or loc)
        return float(e.value)

    def _ap_limits(self, name, ctrl, v, what, loc) -> tuple[float, float]:
        rng = None
        if isinstance(ctrl.range_low, IRNumberLit) and isinstance(ctrl.range_high, IRNumberLit):
            rng = (float(ctrl.range_low.value), float(ctrl.range_high.value))
        if v is None:
            if rng is None:
                raise ResolveError(f"{what} needs `limits` because {name!r} has no range", loc=loc)
            return rng
        if not isinstance(v, A.Tuple) or len(v.elements) != 2:
            raise ResolveError(f"{what}.limits must be a pair like `(0.5, 1.0)`", loc=v.loc)
        lo = self._ap_knob_value(ctrl, v.elements[0], f"{what}.limits", loc)
        hi = self._ap_knob_value(ctrl, v.elements[1], f"{what}.limits", loc)
        if lo >= hi:
            raise ResolveError(f"{what}.limits: the low end must be below the high end", loc=v.loc)
        if rng is not None and (lo < rng[0] or hi > rng[1]):
            raise ResolveError(
                f"{what}.limits ({lo:g}, {hi:g}) must lie inside {name!r}'s range "
                f"({rng[0]:g}, {rng[1]:g})", loc=v.loc)
        return (lo, hi)

    def _validate_autopilot_trace(self, protocol):
        """Cross-reference checks that need the whole protocol (spec §3.7)."""
        policies = {n: c.autopilot for n, c in protocol.controls.items()
                    if c.autopilot is not None}
        ap = protocol.autopilot
        if ap is None and not policies:
            return protocol
        from .advisor_trace import trace_protocol  # noqa: PLC0415 (import cycle via ir_json)
        from .ir_json import ir_to_json_obj  # noqa: PLC0415
        tr = trace_protocol(ir_to_json_obj(protocol))
        judgeable = bool(tr["bundles"]) and protocol.reward.combine != "weighted"
        if not judgeable and (policies or (ap is not None and ap.reward_target is not None)):
            loc = ap.loc if ap is not None else next(iter(policies.values())).loc
            raise ResolveError(
                "autopilot needs a reward condition to judge: this protocol's reward has no "
                "`event = dwell(...)` condition (or uses a weighted composite), so "
                "`reward_target` and control policies cannot apply", loc=loc)
        by_name = {e["name"]: e for b in tr["bundles"].values() for e in b["checks"]
                   if e["name"] is not None}
        guarded = self._ast_inhibit_controls()
        fixed: dict[str, str] = {}
        for name, p in policies.items():
            e = by_name.get(p.fixes)
            if e is None:
                raise ResolveError(
                    f"control {name!r}.autopilot.fixes = {p.fixes!r}, but no reward check has "
                    'that name (name checks with `as "..."`)', loc=p.loc)
            if name not in e["controls"]:
                raise ResolveError(
                    f"control {name!r} claims to fix check {p.fixes!r}, but it does not feed that "
                    "check in this configuration; if it only matters in one mode, add "
                    '`only_when` (e.g. `only_when = threshold_style == "baseline"`)', loc=p.loc)
            if e["knob"] == name and e["higher_is"] != p.higher_is:
                raise ResolveError(
                    f"control {name!r}.autopilot.higher_is = {p.higher_is!r}, but raising "
                    f"{name!r} makes check {p.fixes!r} {e['higher_is']}", loc=p.loc)
            if p.apply == "auto" and e["knob"] != name:
                raise ResolveError(
                    f"control {name!r}.autopilot: autopilot cannot tell which way changing "
                    f"{name!r} moves check {p.fixes!r} (the check does not compare its signal "
                    f"directly against {name!r}), so it cannot verify higher_is = "
                    f"{p.higher_is!r}; autopilot may only suggest changes to it: use "
                    '`apply = "suggest"`', loc=p.loc)
            if p.apply == "auto" and name in guarded:
                raise ResolveError(
                    f"control {name!r} feeds a guard (inhibit), so autopilot may only suggest "
                    'changes to it: use `apply = "suggest"`', loc=p.loc)
            if p.fixes in fixed:
                raise ResolveError(
                    f"controls {fixed[p.fixes]!r} and {name!r} both fix check {p.fixes!r}; "
                    "one control per check (use `only_when` to split them by mode)", loc=p.loc)
            fixed[p.fixes] = name
        return protocol

    def _ast_inhibit_controls(self) -> set[str]:
        """Controls reachable from any inhibit across EVERY mode branch — walks the
        composed AST before mode folding, following derive/threshold names."""
        decls = {(s.keyword, s.name): s for s in self.file.protocol.body
                 if isinstance(s, A.NamedDecl) and s.keyword in ("derive", "threshold", "inhibit")}
        found: set[str] = set()
        seen: set[tuple[str, str]] = set()

        def walk(node) -> None:
            if isinstance(node, A.NameRef):
                if node.name in self.controls:
                    found.add(node.name)
            elif isinstance(node, A.StringLit):
                for kw in ("derive", "threshold"):
                    key = (kw, node.value)
                    if key in decls and key not in seen:
                        seen.add(key)
                        walk(decls[key].body)
            elif isinstance(node, tuple):
                for x in node:
                    walk(x)
            elif isinstance(node, A.Node):
                for f in dataclasses.fields(node):
                    if f.name != "loc":
                        walk(getattr(node, f.name))

        for (kw, _n), d in decls.items():
            if kw == "inhibit":
                walk(d.body)
        return found

    # -- Hoisting -----------------------------------------------------------

    def _hoist(self, proto: A.Protocol) -> None:
        """Bucket each top-level statement by category."""
        for stmt in proto.body:
            if isinstance(stmt, A.SectionBlock):
                attr = {
                    "meta": "meta_ast",
                    "requires": "requires_ast",
                    "reward": "reward_ast",
                    "output": "output_ast",
                    "feedback": "feedback_ast",
                    "controls": "controls_ast",
                    "session": "session_ast",
                    "groups": "groups_ast",
                    "bands": "bands_ast",
                    "autopilot": "autopilot_ast",
                }.get(stmt.keyword)
                if attr is None:
                    raise ResolveError(
                        f"unknown section block keyword {stmt.keyword!r}",
                        loc=stmt.loc,
                    )
                if getattr(self, attr) is not None:
                    raise ResolveError(
                        f"duplicate `{stmt.keyword}` block",
                        loc=stmt.loc,
                    )
                setattr(self, attr, stmt)
            elif isinstance(stmt, (A.AmendDecl, A.RemoveDecl)):
                # After composition, only top-level section/named decls
                # remain. A stray amend/remove here means the protocol
                # used amend/remove without an `extends` — which has no
                # parent to compose against.
                raise ResolveError(
                    f"`{type(stmt).__name__.replace('Decl', '').lower()}` requires "
                    "an `extends` clause (nothing to compose against)",
                    loc=stmt.loc,
                )
            # Named decls are resolved in source order, not pre-hoisted.

    # -- Requires -----------------------------------------------------------

    def _resolve_requires(self) -> IRRequires:
        if self.requires_ast is None:
            # SPEC §4.2 doesn't say `requires` is mandatory, but in
            # practice every example has it. Allow absent for now.
            chosen = self.amp.sample_rates_hz[-1] if self.amp else 256
            self.sample_rate_chosen_hz = float(chosen)
            return IRRequires(
                coupling=None,
                sample_rate_min_hz=None,
                sample_rate_chosen_hz=chosen,
                channels=(),
                impedance="not_required",
                markers="not_required",
            )
        fields = self._assignments_dict(self.requires_ast.body)
        coupling = self._string_field(fields, "coupling")
        impedance = self._string_field(fields, "impedance", default="not_required")
        markers = self._string_field(fields, "markers", default="not_required")
        sample_rate_min, sample_rate_chosen = self._parse_sample_rate(fields)
        self.sample_rate_chosen_hz = float(sample_rate_chosen)
        channels = self._parse_channel_list(fields)

        # Validate against amp profile.
        if self.amp is not None:
            if coupling and not self.amp.supports_coupling(coupling):
                raise ResolveError(
                    f"amp {self.amp.model!r} does not support {coupling!r} coupling "
                    f"(supports: {list(self.amp.coupling)})",
                    loc=self.requires_ast.loc,
                )
            missing = [c for c in channels if not self.amp.has_channel(c)]
            if missing:
                raise ResolveError(
                    f"amp {self.amp.model!r} is missing required channels: {missing}",
                    loc=self.requires_ast.loc,
                )

        return IRRequires(
            coupling=coupling,
            sample_rate_min_hz=sample_rate_min,
            sample_rate_chosen_hz=sample_rate_chosen,
            channels=tuple(channels),
            impedance=impedance,
            markers=markers,
        )

    def _parse_sample_rate(self, fields: dict[str, A.Expr]) -> tuple[int | None, int]:
        """`sample_rate = ">= 256 Hz"` -> (256, chosen_rate)."""
        if "sample_rate" not in fields:
            chosen = self.amp.sample_rates_hz[-1] if self.amp else 256
            return None, chosen
        expr = fields["sample_rate"]
        if not isinstance(expr, A.StringLit):
            raise ResolveError(
                "requires.sample_rate must be a comparison string like \">= 256 Hz\"",
                loc=expr.loc,
            )
        # Parse e.g. ">= 256 Hz".
        text = expr.value.strip()
        if not text.startswith(">="):
            raise ResolveError(
                f"requires.sample_rate must start with '>=' (got {text!r})",
                loc=expr.loc,
            )
        rest = text[2:].strip()
        # Strip optional ` Hz` suffix.
        if rest.endswith("Hz"):
            rest = rest[:-2].strip()
        try:
            min_hz = int(rest)
        except ValueError as exc:
            raise ResolveError(
                f"requires.sample_rate has unparseable rate {rest!r}",
                loc=expr.loc,
            ) from exc

        if self.amp is None:
            return min_hz, min_hz
        chosen = self.amp.best_sample_rate_at_least(min_hz)
        if chosen is None:
            raise ResolveError(
                f"amp {self.amp.model!r} has no sample rate >= {min_hz} Hz "
                f"(available: {list(self.amp.sample_rates_hz)})",
                loc=expr.loc,
            )
        return min_hz, chosen

    def _parse_channel_list(self, fields: dict[str, A.Expr]) -> list[str]:
        if "channels" not in fields:
            return []
        arr = fields["channels"]
        if not isinstance(arr, A.Array):
            raise ResolveError(
                "requires.channels must be an array of channel-name strings",
                loc=arr.loc,
            )
        out: list[str] = []
        for elt in arr.elements:
            if isinstance(elt, A.StringLit):
                out.append(elt.value)
            elif (
                isinstance(elt, A.NameRef)
                and elt.name in self.controls
                and self.controls[elt.name].type_kind == "placement"
            ):
                # Expand a placement control reference to its bound channel(s).
                # _bound_placement_value returns a str (active) or 2-tuple (bipolar).
                bound = self._bound_placement_value(elt.name)
                if isinstance(bound, str):
                    out.append(bound)
                else:
                    # bipolar: extend with both legs
                    out.extend(bound)
            else:
                raise ResolveError(
                    "requires.channels entries must be string literals",
                    loc=elt.loc,
                )
        return out

    # -- Meta ---------------------------------------------------------------

    def _resolve_meta(self) -> IRMeta:
        if self.meta_ast is None:
            return IRMeta(fields={})
        # Meta fields are simple value expressions; they should not
        # contain references to streams. Resolve as values.
        out: dict[str, IRExpr] = {}
        for stmt in self.meta_ast.body:
            if not isinstance(stmt, A.Assignment):
                raise ResolveError("meta block only allows assignments", loc=stmt.loc)
            out[stmt.target] = self._resolve_value_expr(stmt.value)
        return IRMeta(fields=out)

    # -- Named decls in source order ---------------------------------------

    def _resolve_named_decls(self, proto: A.Protocol) -> None:
        for stmt in proto.body:
            if isinstance(stmt, A.NamedDecl):
                self._dispatch_named_decl(stmt)

    def _dispatch_named_decl(self, stmt: A.NamedDecl) -> None:  # noqa: PLR0912
        if stmt.keyword == "input":
            self.inputs[stmt.name] = self._resolve_input(stmt)
            self._topo.append(f"input/{stmt.name}")
        elif stmt.keyword == "derive":
            self.derives[stmt.name] = self._resolve_derive(stmt)
            self._topo.append(f"derive/{stmt.name}")
        elif stmt.keyword == "threshold":
            self.thresholds[stmt.name] = self._resolve_threshold(stmt)
            self._topo.append(f"threshold/{stmt.name}")
        elif stmt.keyword == "inhibit":
            fields = self._assignments_dict(stmt.body)
            if "signal" in fields and "action" not in fields:
                # Suppress band → a weighted reward component (role=suppress).
                self._reward_components.append(
                    self._resolve_reward_component(stmt, role="suppress")
                )
            else:
                # Hard gate → existing IRInhibit (v0.1 semantics).
                self.inhibits[stmt.name] = self._resolve_inhibit(stmt)
                self._topo.append(f"inhibit/{stmt.name}")
        elif stmt.keyword == "reward":
            rfields = self._assignments_dict(stmt.body)
            if "continuous" in rfields or "event" in rfields:
                self._reward_bundles[stmt.name] = self._resolve_reward_bundle(stmt)
            else:
                self._reward_components.append(
                    self._resolve_reward_component(stmt, role="reward")
                )
        elif stmt.keyword == "custom":
            self.customs[stmt.name] = self._resolve_custom(stmt)
            self._topo.append(f"custom/{stmt.name}")
        elif stmt.keyword == "block":
            self._blocks[stmt.name] = self._resolve_block(stmt)

    def _resolve_input(self, decl: A.NamedDecl) -> IRInput:
        fields = self._assignments_dict(decl.body)
        montage_ast = fields.get("montage")
        if montage_ast is None:
            raise ResolveError(f"input \"{decl.name}\" missing `montage` field", loc=decl.loc)
        if not isinstance(montage_ast, A.Call):
            raise ResolveError(
                f"input \"{decl.name}\".montage must be a call (bipolar/referential/...)",
                loc=montage_ast.loc,
            )
        # Placement substitution: rewrite any active-placement NameRef in the
        # montage call's args to a concrete StringLit before passing to
        # _resolve_call.  This keeps _resolve_call unchanged and produces an IR
        # with a concrete channel string — identical to a literal-site protocol.
        montage_ast = self._substitute_placement_args(montage_ast)
        montage_ir = self._resolve_call(montage_ast)
        stream_type = self._input_stream_type(decl, fields, montage_ir.stream_type)
        return IRInput(
            name=decl.name,
            canonical_name=f"input/{decl.name}",
            stream_type=stream_type,
            montage=montage_ir,
            loc=decl.loc,
        )

    def _input_stream_type(
        self,
        decl: A.NamedDecl,
        fields: dict[str, A.Expr],
        montage_type: StreamType,
    ) -> StreamType:
        """The input's stream type, with an optional `unit = "<unit>"` override.

        Every montage returns microvolts, which is right for an electrode and
        wrong for everything else a biosignal amplifier carries. A thermopile
        channel typed as uV is what forced a shipped skin-temperature protocol
        to write every target in `uV` and mean degrees Celsius — the file
        type-checked while lying, and the resolver printed `default = 1.5 uV`
        under a control labelled "Target rise (deg C)".

        Declaring the unit on the input makes the whole chain downstream carry
        it, because derives propagate their input's dimensions. Omitting the
        field leaves the montage's own type untouched, so no existing protocol
        moves.
        """
        unit_ast = fields.get("unit")
        if unit_ast is None:
            return montage_type
        if not isinstance(unit_ast, A.StringLit):
            raise ResolveError(
                f"input \"{decl.name}\".unit must be a string naming a surface "
                "unit (e.g. `unit = \"C\"`)",
                loc=unit_ast.loc,
            )
        try:
            dims = unit_dims(unit_ast.value)
        except ValueError as exc:
            raise ResolveError(
                f"input \"{decl.name}\".unit: {exc}", loc=unit_ast.loc
            ) from exc
        return replace(montage_type, dimensions=dims)

    def _substitute_placement_args(self, call: A.Call) -> A.Call:
        """Rewrite montage A.Call args for placement substitution.

        Two cases are handled:

        1. ``active`` placement NameRef in any slot:
           ``referential(active: site)`` → ``referential(active: "Cz")``.
           The NameRef is replaced by an A.StringLit of the bound channel.

        2. ``bipolar(pair: <NameRef naming a bipolar placement>)`` form:
           The entire ``pair:`` arg is expanded into two args:
           ``bipolar(plus: "T3", minus: "T4")``.
           This makes the IR identical to a literal ``bipolar(plus:, minus:)``,
           so ``_resolve_call`` is unchanged.

        All other args are left unchanged.  Returns a (possibly new) A.Call.
        """
        # Special case: bipolar(pair: <bipolar-placement NameRef>)
        # Detect before iterating args so we can replace the whole call shape.
        if call.callee == "bipolar":
            pair_arg = None
            for arg in call.args:
                if (
                    arg.name == "pair"
                    and isinstance(arg.value, A.NameRef)
                    and arg.value.name in self.controls
                    and self.controls[arg.value.name].type_kind == "placement"
                    and self.controls[arg.value.name].kind == "bipolar"
                ):
                    pair_arg = arg
                    break
            if pair_arg is not None:
                pair = self._bound_placement_value(pair_arg.value.name)  # type: ignore[assignment]
                plus_str, minus_str = pair  # 2-tuple guaranteed by _bound_placement_value
                loc = pair_arg.value.loc
                plus_arg = A.Arg(name="plus", value=A.StringLit(value=plus_str, loc=loc), loc=pair_arg.loc)
                minus_arg = A.Arg(name="minus", value=A.StringLit(value=minus_str, loc=loc), loc=pair_arg.loc)
                # Replace the pair: arg with plus: / minus:; keep any other args unchanged.
                other_args = [a for a in call.args if a is not pair_arg]
                return A.Call(
                    callee=call.callee,
                    args=tuple([plus_arg, minus_arg] + other_args),
                    loc=call.loc,
                )

        # General case: rewrite active-placement NameRefs and pair-leg MemberAccess in individual slots.
        new_args = []
        changed = False
        for arg in call.args:
            if (
                isinstance(arg.value, A.NameRef)
                and arg.value.name in self.controls
                and self.controls[arg.value.name].type_kind == "placement"
                and self.controls[arg.value.name].kind == "active"
            ):
                channel = self._bound_placement_value(arg.value.name)
                new_arg = A.Arg(name=arg.name, value=A.StringLit(value=channel, loc=arg.value.loc), loc=arg.loc)
                new_args.append(new_arg)
                changed = True
            elif (
                isinstance(arg.value, A.MemberAccess)
                and isinstance(arg.value.target, A.NameRef)
                and arg.value.target.name in self.controls
                and self.controls[arg.value.target.name].type_kind == "placement"
                and self.controls[arg.value.target.name].kind == "pair"
                and arg.value.member in ("a", "b")
            ):
                # coh.a → bound leg[0]; coh.b → bound leg[1]
                pair_name = arg.value.target.name
                member = arg.value.member
                legs = self._bound_placement_value(pair_name)  # 2-tuple (a, b)
                leg = legs[0] if member == "a" else legs[1]
                new_arg = A.Arg(name=arg.name, value=A.StringLit(value=leg, loc=arg.value.loc), loc=arg.loc)
                new_args.append(new_arg)
                changed = True
            else:
                new_args.append(arg)
        if not changed:
            return call
        return A.Call(callee=call.callee, args=tuple(new_args), loc=call.loc)

    def _fold_mode_conditionals(self, expr):
        """Collapse resolve-time ternaries whose condition tests a `mode` control.

        Returns the selected branch (recursively folded) when `expr` is a
        `cond ? a : b` whose `cond` compares a mode control to a string literal.
        Any other expression is returned unchanged, so runtime ternaries
        (e.g. `reward.event.holds ? ... : 0`) pass through untouched.
        """
        if isinstance(expr, A.Conditional):
            picked = self._eval_mode_condition(expr.cond)
            if picked is not None:
                chosen = expr.then_branch if picked else expr.else_branch
                return self._fold_mode_conditionals(chosen)
        return expr

    def _eval_mode_condition(self, cond):
        """Evaluate a `<mode> == "x"` / `<mode> != "x"` comparison at resolve time.

        Returns True/False when `cond` is such a comparison (operands in either
        order); None when it does not reference a mode control (leave to runtime).
        """
        if not isinstance(cond, A.BinaryOp) or cond.op not in ("==", "!="):
            return None
        pair = self._mode_ref_and_literal(cond.left, cond.right)
        if pair is None:
            return None
        mode_name, literal = pair
        bound = self._bound_mode_value(mode_name)
        equal = bound == literal
        return equal if cond.op == "==" else not equal

    def _mode_ref_and_literal(self, a, b):
        """If one operand is a NameRef to a mode control and the other a string
        literal, return (mode_name, literal_value); otherwise None."""
        for x, y in ((a, b), (b, a)):
            if (
                isinstance(x, A.NameRef)
                and x.name in self.controls
                and self.controls[x.name].type_kind == "mode"
                and isinstance(y, A.StringLit)
            ):
                return x.name, y.value
        return None

    def _resolve_derive(self, decl: A.NamedDecl) -> IRDerive:
        fields = self._assignments_dict(decl.body)
        has_from = "from" in fields
        has_pipeline = "pipeline" in fields
        has_formula = "formula" in fields

        if has_formula and (has_from or has_pipeline):
            raise ResolveError(
                f"derive \"{decl.name}\" mixes formula form with from/pipeline",
                loc=decl.loc,
            )
        if has_formula:
            expr = self._resolve_stream_expr(fields["formula"])
        elif has_from and has_pipeline:
            from_expr = fields["from"]
            if not isinstance(from_expr, A.StringLit):
                raise ResolveError(
                    f"derive \"{decl.name}\".from must be a stream reference (string)",
                    loc=from_expr.loc,
                )
            pipeline = fields["pipeline"]
            if not isinstance(pipeline, A.Array):
                raise ResolveError(
                    f"derive \"{decl.name}\".pipeline must be an array of primitive calls",
                    loc=pipeline.loc,
                )
            expr = self._lower_pipeline(from_expr, pipeline)
        else:
            raise ResolveError(
                f"derive \"{decl.name}\" must declare either `formula` or `from`+`pipeline`",
                loc=decl.loc,
            )

        upstream = tuple(_collect_upstream(expr))

        # D6: the evaluator runs every input, then every derive, then every
        # threshold, so a derive that reads a threshold can never bind it — it
        # resolved, emitted IR, and died on the first chunk with
        # `KeyError: 'threshold/<name>'` (Python) / `stream not bound` (Rust).
        # `resolve` even printed a topological order placing the threshold
        # first, which actively suggested this was supported.
        thresholds_read = sorted(
            u for u in upstream if u.startswith("threshold/")
        )
        if thresholds_read:
            names = ", ".join(t.removeprefix("threshold/") for t in thresholds_read)
            raise ResolveError(
                f'derive "{decl.name}" reads threshold(s) {names}, but every '
                "derive is evaluated before any threshold, so the reference "
                "can never bind at run time. Reference the seeded `control` "
                "the threshold is built from instead, or move the comparison "
                "into `reward` / `inhibit`, which are evaluated after "
                "thresholds.",
                loc=decl.loc,
            )

        return IRDerive(
            name=decl.name,
            canonical_name=f"derive/{decl.name}",
            stream_type=_expr_stream_type(expr),
            expression=expr,
            upstream=upstream,
            loc=decl.loc,
        )

    def _resolve_threshold(self, decl: A.NamedDecl) -> IRThreshold:
        fields = self._assignments_dict(decl.body)
        signal_expr = fields.get("signal")
        type_expr = fields.get("type")
        if signal_expr is None or type_expr is None:
            raise ResolveError(
                f"threshold \"{decl.name}\" needs both `signal` and `type` fields",
                loc=decl.loc,
            )
        if not isinstance(signal_expr, A.StringLit):
            raise ResolveError(
                f"threshold \"{decl.name}\".signal must be a stream reference",
                loc=signal_expr.loc,
            )
        signal_ir = self._resolve_string_as_reference(signal_expr)
        if not isinstance(signal_ir, IRStreamRef):
            raise ResolveError(
                f"threshold \"{decl.name}\".signal {signal_expr.value!r} is not a stream",
                loc=signal_expr.loc,
            )
        if type_expr is not None:
            type_expr = self._fold_mode_conditionals(type_expr)
        self._refuse_switch_constructor(type_expr, f'threshold "{decl.name}".type')
        if not isinstance(type_expr, A.Call):
            raise ResolveError(
                f"threshold \"{decl.name}\".type must be a constructor call "
                "(absolute/percentile/dynamic)",
                loc=type_expr.loc,
            )
        type_call = self._resolve_call(type_expr, _stream_input_hint=signal_ir.stream_type)
        # The threshold value's dimensions follow the source stream's.
        thresh_type = scalar_stream(signal_ir.stream_type.dimensions)
        live_tunable = self._bool_field(fields, "live_tunable", default=False)
        return IRThreshold(
            name=decl.name,
            canonical_name=f"threshold/{decl.name}",
            signal=signal_ir.target,
            threshold_call=type_call,
            stream_type=thresh_type,
            live_tunable=live_tunable,
            loc=decl.loc,
        )

    def _hold_release_ms(self, name: str, action_ir: IRCall) -> float:
        """`hold(release: <duration>)`'s release, in ms, or a ResolveError.

        Stricter than `mute`/`freeze`, on purpose. Those read their release
        through `_extract_duration_ms`, which accepts a missing, positional,
        unitless or misspelt argument in silence (the evaluator then falls back
        to 200 ms) and reads a value written in seconds as milliseconds.
        Tightening them would change what existing documents mean; `hold` is
        new, so it can be strict from the start and say exactly what it wants."""
        other = next((a for a in action_ir.args if a.name != "release"), None)
        if other is not None:
            what = f"`{other.name}:`" if other.name else "a positional argument"
            raise ResolveError(
                f"inhibit \"{name}\": hold needs `release: <duration>` and takes "
                f"nothing else, not {what}",
                loc=action_ir.loc,
            )
        release = next((a.value for a in action_ir.args if a.name == "release"), None)
        if release is None:
            raise ResolveError(
                f"inhibit \"{name}\": hold needs `release: <duration>`, "
                f"e.g. `hold(release: 200 ms)`",
                loc=action_ir.loc,
            )
        if not isinstance(release, IRNumberLit) or release.unit not in _TIME_UNITS:
            raise ResolveError(
                f"inhibit \"{name}\": hold release must be a fixed duration with "
                f"a time unit, e.g. `release: 200 ms`",
                loc=action_ir.loc,
            )
        # Zero is refused, not just negatives. The two engines read a release
        # of 0 differently — the Python evaluator treats it as unset and falls
        # back to 200 ms, the Rust core keeps 0 — and a hold with no hangover
        # chatters across its threshold, which is the failure a release is for.
        if release.value <= 0:
            raise ResolveError(
                f"inhibit \"{name}\": hold release must be longer than zero "
                f"(got {release.value:g} {release.unit}), e.g. `release: 200 ms`",
                loc=action_ir.loc,
            )
        return _to_milliseconds(release)

    def _resolve_inhibit(self, decl: A.NamedDecl) -> IRInhibit:
        fields = self._assignments_dict(decl.body)
        metric_expr = fields.get("metric")
        threshold_expr = fields.get("threshold")
        action_expr = fields.get("action")
        if metric_expr is None or threshold_expr is None or action_expr is None:
            raise ResolveError(
                f"inhibit \"{decl.name}\" needs `metric`, `threshold`, and `action`",
                loc=decl.loc,
            )
        if not isinstance(metric_expr, A.Call):
            raise ResolveError(
                f"inhibit \"{decl.name}\".metric must be a primitive call (e.g. bandpower)",
                loc=metric_expr.loc,
            )
        metric_ir = self._resolve_call(metric_expr)
        self._refuse_switch_constructor(threshold_expr, f'inhibit "{decl.name}".threshold')
        if not isinstance(threshold_expr, A.Call):
            raise ResolveError(
                f"inhibit \"{decl.name}\".threshold must be a constructor call",
                loc=threshold_expr.loc,
            )
        threshold_ir = self._resolve_call(threshold_expr, _stream_input_hint=metric_ir.stream_type)
        if not isinstance(action_expr, A.Call):
            raise ResolveError(
                f"inhibit \"{decl.name}\".action must be a call (mute/freeze/hold/flag)",
                loc=action_expr.loc,
            )
        action_ir = self._resolve_call(action_expr)
        action_kind = action_ir.callee
        release_ms = _extract_duration_ms(action_ir, "release")
        if action_kind == "hold":
            release_ms = self._hold_release_ms(decl.name, action_ir)
        final = self._bool_field(fields, "final", default=False)
        # `kind` (§4.6). `_resolve_inhibit` has no unknown-field check, so an
        # unvalidated read would drop a typo silently and leave the author
        # believing their artifact gate pauses the hold clock. Hence the value
        # set is checked, not merely read.
        kind = self._string_field(fields, "kind")
        if kind is not None:
            kind_loc = fields["kind"].loc
            if kind not in ("artifact", "trained"):
                raise ResolveError(
                    f"inhibit \"{decl.name}\": kind must be \"artifact\" or "
                    f"\"trained\" (got {kind!r})",
                    loc=kind_loc,
                )
            if action_kind == "flag" and kind == "trained":
                # `kind = "artifact"` on a flag is the whole point of the
                # pairing (§4.6): `action` decides what happens to the audio,
                # `kind` decides how the sample is scored, and a flag plus an
                # artifact label is "do not credit this, do not silence it".
                # `"trained"` has no such reading. A trained label says the
                # sample RESETS a hold, which is what an unlabelled inhibit
                # bound in `output { }` already does, and a flag changes
                # neither the gate nor the scoring — so on a flag it would be
                # the silent no-op this check was written to refuse.
                raise ResolveError(
                    f"inhibit \"{decl.name}\": kind = \"trained\" is not allowed "
                    f"on a flag inhibit — a flag neither gates output nor "
                    f"changes scoring, so the label would be a silent no-op; "
                    f"drop the kind, use kind = \"artifact\" to pause a hold "
                    f"without gating audio, or give the inhibit a mute/freeze "
                    f"action",
                    loc=kind_loc,
                )
        # `exempt` (§4.6). Which output channels this artifact label does NOT
        # pause. Same reasoning as `kind` above: `_resolve_inhibit` has no
        # unknown-field check, so a typo would be dropped in silence and the
        # author would believe a detector fires through contamination when it
        # is still frozen. The channel NAMES cannot be checked here — the
        # output block is resolved after every named decl — so that half is a
        # post-pass, `_validate_inhibit_exempts`.
        exempt = self._parse_inhibit_exempt(decl, fields, kind)
        return IRInhibit(
            name=decl.name,
            canonical_name=f"inhibit/{decl.name}",
            metric=metric_ir,
            threshold=threshold_ir,
            action_kind=action_kind,
            action_release_ms=release_ms,
            final=final,
            loc=decl.loc,
            kind=kind,
            exempt=exempt,
        )

    def _parse_inhibit_exempt(
        self, decl: A.NamedDecl, fields: dict[str, A.Expr], kind: str | None
    ) -> tuple[str, ...]:
        """Parse `exempt = ["chan", ...]` on an inhibit into unique strings.

        Absent means the empty tuple, which is every protocol written before
        this field existed and means "pause everything" — the conservative
        default. The list is a DENYLIST on purpose: a channel added to a
        protocol later pauses unless someone says otherwise, where an
        allowlist would silently stop pausing for anything new.
        """
        expr = fields.get("exempt")
        if expr is None:
            return ()
        if kind != "artifact":
            # Nothing to be exempt from. The artifact label is the only thing
            # that pauses a hold clock; an unlabelled inhibit folds into the
            # condition as a failure and a `"trained"` label is documentation
            # the engine does not act on. Accepting `exempt` in either case
            # would be the silent no-op this check exists to refuse.
            raise ResolveError(
                f"inhibit \"{decl.name}\": `exempt` needs kind = \"artifact\" — "
                f"it names the channels an artifact label does not pause, and "
                f"without that label there is no pause to be exempt from"
                + (f" (this inhibit has kind = \"{kind}\")" if kind else ""),
                loc=expr.loc,
            )
        if not isinstance(expr, A.Array) or not expr.elements:
            raise ResolveError(
                f"inhibit \"{decl.name}\": `exempt` must be a non-empty "
                f"`[...]` of output channel names; drop the field to pause "
                f"every channel",
                loc=expr.loc,
            )
        out: list[str] = []
        for elt in expr.elements:
            if not isinstance(elt, A.StringLit):
                raise ResolveError(
                    f"inhibit \"{decl.name}\": every `exempt` entry must be a "
                    f"string literal naming an output channel",
                    loc=elt.loc,
                )
            out.append(elt.value)
        if len(set(out)) != len(out):
            raise ResolveError(
                f"inhibit \"{decl.name}\": `exempt` entries must be unique, "
                f"got {out}",
                loc=expr.loc,
            )
        return tuple(out)

    def _validate_inhibit_exempts(self, output_ir: dict[str, IRExpr]) -> None:
        """Every `exempt` entry must name a channel the protocol binds.

        Runs after `_resolve_output` because inhibits resolve before it. An
        unknown name is refused rather than ignored: a misspelled channel
        would leave the hold it was meant to free still frozen, which is the
        failure the field was added to fix.
        """
        for inhibit in self.inhibits.values():
            for channel in inhibit.exempt:
                if channel not in output_ir:
                    known = ", ".join(sorted(output_ir)) or "(none)"
                    raise ResolveError(
                        f"inhibit \"{inhibit.name}\": `exempt` names "
                        f"\"{channel}\", which this protocol's `output` block "
                        f"does not bind. Bound channels: {known}",
                        loc=inhibit.loc,
                    )
                if not _has_masked_hold(output_ir[channel]):
                    raise ResolveError(
                        f"inhibit \"{inhibit.name}\": `exempt` names "
                        f"\"{channel}\", whose binding contains no "
                        f"{' / '.join(MASKED_HOLD_PRIMITIVES)}, so the "
                        f"exemption would do nothing. Only a hold bound in "
                        f"`output {{ }}` reads the artifact mask per channel; "
                        f"a channel bound to `reward.event` or "
                        f"`reward.continuous` has its hold in the reward "
                        f"stage, which is never exempt",
                        loc=inhibit.loc,
                    )

    def _resolve_reward_component(self, decl: A.NamedDecl, *, role: str) -> IRRewardComponent:
        """Resolve a named `reward "<n>"` or suppress-`inhibit "<n>"` component.

        `signal` must type-check to a [0,1] success metric (scalar,
        dimensionless — e.g. sigmoid/linear). `weight` is an ordinary
        numeric control ref or a literal; absent means an implicit 1.0.
        """
        fields = self._assignments_dict(decl.body)
        extra = set(fields) - {"signal", "weight"}
        if extra:
            # Catch the footgun where a hard-gate field (e.g. `gate`, or a
            # stray `action`) lands in a weighted component and would be
            # silently dropped. A suppress band uses `signal` + `weight`; a
            # hard-gate inhibit uses `metric` + `threshold` + `action`.
            raise ResolveError(
                f'{decl.keyword} "{decl.name}": unexpected field(s) '
                f"{sorted(extra)} in a weighted reward/suppress component. Use "
                "`signal` + `weight` for a suppress band, or `metric` + "
                "`threshold` + `action` for a hard-gate inhibit — not both.",
                loc=decl.loc,
            )
        signal_expr = fields.get("signal")
        if signal_expr is None:
            raise ResolveError(
                f'{decl.keyword} "{decl.name}" component needs a `signal` field',
                loc=decl.loc,
            )
        signal_ir = self._resolve_stream_expr(signal_expr)
        st = _expr_stream_type(signal_ir)
        if not (st.value_kind == "scalar" and st.dimensions == DIMENSIONLESS):
            raise ResolveError(
                f'{decl.keyword} "{decl.name}".signal must be a [0,1] success '
                f"metric (scalar, dimensionless — wrap it in sigmoid/linear); "
                f"got {st}",
                loc=signal_expr.loc,
            )
        weight_expr = fields.get("weight")
        weight_ir = self._resolve_value_expr(weight_expr) if weight_expr is not None else None
        return IRRewardComponent(
            name=decl.name,
            canonical_name=f"reward/{decl.name}",
            role=role,
            signal=signal_ir,
            weight=weight_ir,
            loc=decl.loc,
        )

    def _resolve_custom(self, decl: A.NamedDecl) -> IRCustom:
        fields = self._assignments_dict(decl.body)
        module = self._string_field(fields, "module")
        if module is None:
            raise ResolveError(f"custom \"{decl.name}\" missing `module` field", loc=decl.loc)
        signature_str = self._string_field(fields, "signature", default="")
        budget_block = fields.get("budget")
        state_kb = 0
        worst_case_us = 0
        if isinstance(budget_block, A.BlockExpr):
            for bf in budget_block.body:
                if isinstance(bf, A.Assignment) and isinstance(bf.value, A.NumberLit):
                    if bf.target == "state_kb":
                        state_kb = int(bf.value.value)
                    elif bf.target == "worst_case_us":
                        worst_case_us = int(bf.value.value)
        self._state_kb += state_kb
        self._worst_case_us += worst_case_us
        return IRCustom(
            name=decl.name,
            canonical_name=f"custom/{decl.name}",
            module=module,
            signature_str=signature_str or "",
            budget=ResourceBudget(state_kb=state_kb, worst_case_us=worst_case_us),
            loc=decl.loc,
        )

    def _resolve_block(self, decl: A.NamedDecl) -> IRBlock:
        fields = self._assignments_dict(decl.body)
        allowed = {"threshold", "reward", "output", "inhibit", "reseed"}
        extra = set(fields) - allowed
        if extra:
            # The message lists the set rather than restating it, so a fifth
            # field can never be allowed here and left out of the diagnostic.
            raise ResolveError(
                f'block "{decl.name}": unexpected field(s) {sorted(extra)}; '
                f"allowed: {', '.join(sorted(allowed))}.",
                loc=decl.loc,
            )

        def _str_list(key: str) -> tuple[str, ...]:
            e = fields.get(key)
            if e is None:
                return ()
            if isinstance(e, A.StringLit):
                return (e.value,)
            if isinstance(e, A.Array):
                out = []
                for elt in e.elements:
                    if not isinstance(elt, A.StringLit):
                        raise ResolveError(
                            f'block "{decl.name}".{key} entries must be strings',
                            loc=elt.loc,
                        )
                    out.append(elt.value)
                return tuple(out)
            raise ResolveError(
                f'block "{decl.name}".{key} must be a string or list of strings',
                loc=e.loc,
            )

        reward_e = fields.get("reward")
        reward_name = None
        if reward_e is not None:
            if not isinstance(reward_e, A.StringLit):
                raise ResolveError(f'block "{decl.name}".reward must be a string', loc=reward_e.loc)
            reward_name = reward_e.value
        return IRBlock(
            name=decl.name,
            thresholds=_str_list("threshold"),
            reward=reward_name,
            outputs=_str_list("output"),
            inhibits=_str_list("inhibit"),
            # Validated — and `reseed_holds` filled — by `_validate_reseed`,
            # which cannot run here: it needs the seed decisions, the reward
            # bundles and the output bindings, none of which exist yet.
            reseed=_str_list("reseed"),
            loc=decl.loc,
        )

    def _validate_staging(self, session_ir: IRSession) -> None:
        threshold_names = set(self.thresholds)
        output_names = set(self.output)
        inhibit_names = set(self.inhibits)
        bundle_names = set(self._reward_bundles)
        for b in self._blocks.values():
            for t in b.thresholds:
                if t not in threshold_names:
                    raise ResolveError(f'block "{b.name}": unknown threshold "{t}"', loc=b.loc)
            for o in b.outputs:
                if o not in output_names:
                    raise ResolveError(f'block "{b.name}": unknown output channel "{o}"', loc=b.loc)
            for ih in b.inhibits:
                if ih not in inhibit_names:
                    raise ResolveError(f'block "{b.name}": unknown inhibit "{ih}"', loc=b.loc)
            if b.reward is not None and b.reward not in bundle_names:
                raise ResolveError(
                    f'block "{b.name}": unknown reward bundle "{b.reward}"',
                    loc=b.loc,
                )
        if self._blocks:
            for ph in session_ir.phases:
                if not ph.output_muted and ph.block is None:
                    raise ResolveError(
                        f'non-muted phase "{ph.name}" must name a `block` when blocks are declared',
                        loc=ph.loc,
                    )
                if ph.block is not None and ph.block not in self._blocks:
                    raise ResolveError(f'phase "{ph.name}": unknown block "{ph.block}"', loc=ph.loc)

    # -- Block re-seeding ---------------------------------------------------

    def _validate_reseed(self, session_ir: IRSession) -> None:
        """Validate every block's `reseed` list and bake its hold set.

        Deliberately not part of `_validate_staging`, and run after
        `_resolve_control_seeds` rather than before it: that pass drops the
        seed of a control nothing in the pipeline references (dead-seed
        elimination), and a `reseed` naming such a control has to be refused
        rather than compiled into a re-measurement of a value no stream
        reads. Staging's own checks stay where they are, so a protocol with
        both an unknown block and a bad `reseed` still reports the unknown
        block first, exactly as it does today.
        """
        for name, b in list(self._blocks.items()):
            if not b.reseed:
                continue
            seen: set[str] = set()
            for ctrl in b.reseed:
                # Reachable only for a name every earlier entry's checks
                # passed, so a repeated name is a valid one by the time this
                # fires — a repeated *wrong* name is reported as wrong, by the
                # check below, on its first occurrence.
                if ctrl in seen:
                    raise ResolveError(
                        f'block "{name}".reseed names control "{ctrl}" twice; '
                        "keep only one — a control re-measures itself once per "
                        "boundary, and the second entry could only record a miss",
                        loc=b.loc,
                    )
                seen.add(ctrl)
                if ctrl not in self.controls:
                    raise ResolveError(
                        f'block "{name}".reseed: unknown control "{ctrl}"', loc=b.loc
                    )
                if ctrl not in self._pending_seeds:
                    raise ResolveError(
                        f'block "{name}".reseed: control "{ctrl}" has no `seed` '
                        "rule, so there is no statistic to re-measure; give it a "
                        "`seed = percentile { ... }` or drop it from the list",
                        loc=b.loc,
                    )
                if self.controls[ctrl].seed is None:
                    raise ResolveError(
                        f'block "{name}".reseed: control "{ctrl}" is referenced by '
                        "nothing in the resolved pipeline, so its seed was dropped "
                        "as dead (folded out with the control); re-seeding it would "
                        "re-measure a value no stream reads",
                        loc=b.loc,
                    )
            self._validate_reseed_window(name, b, session_ir)
            holds = {
                site for ctrl in b.reseed for site in self._reseed_downstream_holds(ctrl)
            }
            self._blocks[name] = replace(b, reseed_holds=tuple(sorted(holds)))

    def _validate_reseed_window(
        self, block_name: str, b: IRBlock, session_ir: IRSession
    ) -> None:
        """Refuse a re-seed window that no entry into this block can ever fill.

        Mirrors the warm-up window check in `_resolve_control_seeds`, down to
        its open-mode guard: a window longer than the signal available before
        the boundary is an authoring error worth catching at compile time, but
        only when the amount available is actually knowable. Refused only when
        *every* phase that activates this block is short of it — a block whose
        first entry cannot fill but whose third can is a declaration that does
        something, and at run time a re-seed that comes up short keeps the
        value it has rather than failing the session.
        """
        phases = session_ir.phases
        activating = [i for i, ph in enumerate(phases) if ph.block == block_name]
        if not activating:
            return   # nothing activates this block; there is no boundary to check
        for ctrl in b.reseed:
            window_ms = self.controls[ctrl].seed.window_ms
            best_ms = 0.0
            for index in activating:
                budget_ms, knowable = _reseed_budget_ms(phases, index)
                if not knowable:
                    break   # one unknown budget stands the whole check down
                best_ms = max(best_ms, budget_ms)
            else:
                # Reached only when every budget was knowable.
                if window_ms > best_ms:
                    raise ResolveError(
                        f'block "{block_name}".reseed: control "{ctrl}".seed.window '
                        f"({window_ms / 1000:.1f}s) exceeds the preceding block time "
                        f"before every phase that activates it (at most "
                        f"{best_ms / 1000:.1f}s of unmuted training); the re-seed "
                        "buffer can never fill",
                        loc=b.loc,
                    )

    def _reseed_downstream_holds(self, control_name: str) -> tuple[str, ...]:
        """The hold sites a re-seed of `control_name` has to reset.

        A streak banked against the old threshold says nothing about the new
        one, so every hold whose condition reads this control — directly, or
        through a threshold the re-seed moves — restarts at the boundary. A
        hold that reads neither keeps its streak: every reward bundle is
        stepped on every chunk to keep its dwell timers warm, so resetting all
        of them at a block boundary would change what the staged protocols
        already do with no new declaration present.

        Two passes, the expression walk reusing the shape of
        `_referenced_control_targets`. First the thresholds the control moves,
        closed **transitively**: a threshold's level may itself be another
        threshold (`eval_.py:1184-1188` evaluates exactly that), so
        `control -> seeded_t -> chained_t` moves `chained_t` too and a hold
        reading it is just as stale. Over-resetting costs one streak;
        under-resetting leaves a streak measured against a threshold that
        moved, which is the defect this feature exists to remove, so the
        closure errs in the safe direction. Then each hold-bearing expression
        that reads anything in that set.

        The fixed-point loop makes the result independent of the order
        `self.thresholds` happens to iterate in. Declaration order alone would
        do today — a reference resolves only to an already-declared threshold,
        so a chain always points backwards — but that is a property of another
        pass, not of this one, and a single sweep that silently depended on it
        would stop finding chains the day anything reorders the dict.

        It terminates on any input: `wanted` only grows, inside the finite set
        of declared thresholds, and a name already in it is never re-added. So
        a cycle could not loop it. One is not constructible anyway — a
        string-literal reference becomes an `IRThresholdRef` only when its
        target is already declared, so a forward or self reference stays an
        `IRStringLit` and is never followed.

        What the walk does NOT reach is in SPEC §4.13 and `docs/IR-JSON.md`
        §3.7, stated as the walk's reach rather than as a list of shapes.
        """
        target = f"control/{control_name}"
        wanted = {target}
        growing = True
        while growing:
            growing = False
            for t in self.thresholds.values():
                if t.canonical_name in wanted:
                    continue
                if _expr_named_targets(t.threshold_call) & wanted:
                    wanted.add(t.canonical_name)
                    growing = True
        sites: list[str] = []

        def record(site: str, expr) -> None:
            if expr is None or not _expr_contains_a_hold(expr):
                return
            if _expr_named_targets(expr) & wanted:
                sites.append(site)

        if self.reward_ir is not None:
            record("reward/event", self.reward_ir.event)
        for name, bundle in self._reward_bundles.items():
            record(f"reward_bundle/{name}", bundle.event)
        for channel, expr in self.output.items():
            record(f"output/{channel}", expr)
        # Deterministic (site kind, then declaration order) but not sorted:
        # `_validate_reseed` sorts the union across every control the block
        # names, and that union is what reaches the wire. Sorting here as well
        # would be a line with no behaviour behind it.
        return tuple(sites)

    # -- Groups -------------------------------------------------------------

    def _resolve_groups(self) -> None:
        if self.groups_ast is None:
            return
        control_names = {
            s.target for s in (self.controls_ast.body if self.controls_ast else [])
            if isinstance(s, A.Assignment)
        }
        for stmt in self.groups_ast.body:
            if not isinstance(stmt, A.Assignment):
                raise ResolveError(
                    "groups block may only contain `name = [channels]` entries",
                    loc=getattr(stmt, "loc", None),
                )
            name = stmt.target
            if name in control_names:
                raise ResolveError(
                    f"group {name!r} collides with a control of the same name",
                    loc=stmt.loc,
                )
            if not isinstance(stmt.value, A.Array):
                raise ResolveError(
                    f"group {name!r} must be a list of channel names", loc=stmt.value.loc
                )
            channels: list[str] = []
            for elt in stmt.value.elements:
                if not isinstance(elt, A.StringLit):
                    raise ResolveError(
                        f"group {name!r}: channel names must be strings", loc=elt.loc
                    )
                if elt.value in channels:
                    raise ResolveError(
                        f"group {name!r} lists {elt.value!r} more than once", loc=elt.loc
                    )
                channels.append(elt.value)
            if not channels:
                raise ResolveError(f"group {name!r} is empty", loc=stmt.value.loc)
            self.groups[name] = tuple(channels)

    def _resolve_bands(self) -> None:
        if self.bands_ast is None:
            return
        control_names = {
            s.target for s in (self.controls_ast.body if self.controls_ast else [])
            if isinstance(s, A.Assignment)
        }
        for stmt in self.bands_ast.body:
            if not isinstance(stmt, A.Assignment):
                raise ResolveError(
                    "bands block may only contain `name = (low Hz, high Hz)` entries",
                    loc=getattr(stmt, "loc", None),
                )
            name = stmt.target
            if name in control_names:
                raise ResolveError(
                    f"band {name!r} collides with a control of the same name", loc=stmt.loc
                )
            v = stmt.value
            if not (
                isinstance(v, A.Tuple)
                and len(v.elements) == 2
                and all(isinstance(e, A.NumberLit) and e.unit == "Hz" for e in v.elements)
            ):
                raise ResolveError(
                    f"band {name!r} must be a frequency 2-tuple like (4 Hz, 8 Hz)",
                    loc=getattr(v, "loc", None),
                )
            lo, hi = v.elements[0].value, v.elements[1].value
            if not (lo < hi):
                raise ResolveError(
                    f"band {name!r}: low ({lo}) must be < high ({hi})", loc=v.loc
                )
            self.bands[name] = (lo, hi)

    # -- Controls -----------------------------------------------------------

    def _resolve_controls(self) -> None:
        if self.controls_ast is None:
            return
        for stmt in self.controls_ast.body:
            if not isinstance(stmt, A.Assignment):
                raise ResolveError("controls block only allows assignments", loc=stmt.loc)
            if not isinstance(stmt.value, A.BlockExpr) or stmt.value.name is None:
                raise ResolveError(
                    f"control {stmt.target!r} must be a typed block "
                    "(e.g. `frequency {{ ... }}`)",
                    loc=stmt.loc,
                )
            self.controls[stmt.target] = self._resolve_control(stmt.target, stmt.value)
            self._topo.append(f"control/{stmt.target}")
        self._apply_settings()
        # Eagerly validate set placements — they may not be referenced in
        # any montage/requires, but override bindings must still be checked.
        for ctrl_name, ctrl in self.controls.items():
            if ctrl.type_kind == "placement" and ctrl.kind == "set":
                self._bound_placement_value(ctrl_name)

    def _apply_settings(self) -> None:
        """Make each compile-time setting its control's default.

        Runs straight after the controls resolve, before anything reads a
        default, so every slot fixed when compiled (a filter band edge) bakes
        from the setting and every live slot starts at it. A setting for a
        seeded control drops the seed rule: the program's value replaces the
        measured baseline, so there is nothing left to seed or to check
        against the warmup.

        Every refused setting is collected and raised together, one
        `SettingIssue` each, so a caller can show them all at once.
        """
        if not self.settings:
            return
        issues: list[SettingIssue] = []
        blocks = {
            stmt.target: stmt.value
            for stmt in (self.controls_ast.body if self.controls_ast else ())
            if isinstance(stmt, A.Assignment) and isinstance(stmt.value, A.BlockExpr)
        }
        for name, value in self.settings.items():
            issue = self._apply_setting(name, value, blocks.get(name))
            if issue is not None:
                issues.append(issue)
        if issues:
            raise CompileSettingError(issues)

    def _apply_setting(self, name: str, value: object, block) -> SettingIssue | None:
        ctrl = self.controls.get(name)
        if ctrl is None:
            settable = sorted(
                n for n, c in self.controls.items() if c.type_kind in _SETTING_KINDS
            )
            return SettingIssue(
                name, "unknown",
                f"setting {name!r} does not name a declared control; "
                f"settable controls: {settable}",
            )
        if ctrl.type_kind in ("mode", "placement"):
            return SettingIssue(
                name, "mode_or_placement",
                f"setting {name!r} is a {ctrl.type_kind} control; pass it in "
                "`bindings`, not `settings`",
            )
        fields = self._assignments_dict(block.body) if block is not None else {}
        if self._bool_field(fields, "final", default=False):
            return SettingIssue(
                name, "final", f"setting {name!r}: the control is final and cannot be set",
            )
        if ctrl.type_kind == "boolean":
            return self._apply_boolean_setting(name, ctrl, value)
        if (ctrl.type_kind not in _SETTING_KINDS
                or isinstance(value, bool) or not isinstance(value, (int, float))):
            return SettingIssue(
                name, "wrong_type",
                f"setting {name!r} must be a number in the control's unit "
                f"(got {value!r})",
            )
        number = float(value)
        lo, hi = ctrl.range_low, ctrl.range_high
        if isinstance(lo, IRNumberLit) and isinstance(hi, IRNumberLit):
            allowed = (_setting_unit_value(lo), _setting_unit_value(hi))
            if not allowed[0] <= number <= allowed[1]:
                return SettingIssue(
                    name, "out_of_range",
                    f"setting {name!r} = {value!r} is outside its range "
                    f"{allowed[0]:g} to {allowed[1]:g}",
                    allowed=allowed,
                )
        if self.read_controls is not None and name not in self.read_controls:
            return SettingIssue(
                name, "unused",
                f"setting {name!r}: the control is never read by the protocol, "
                "so the value would change nothing that runs",
            )
        self.controls[name] = replace(ctrl, default=self._setting_literal(ctrl, number))
        self._pending_seeds.pop(name, None)
        return None

    def _apply_boolean_setting(self, name: str, ctrl: IRControl, value: object):
        """A switch's compile-time position: `true`/`false`, or exactly 0 or 1
        (the number `set_control` takes and a host may model it as). The
        position becomes the control's default — the position the session
        starts in; the switch stays live at run time either way."""
        if isinstance(value, bool):
            on = value
        elif isinstance(value, (int, float)) and value in (0, 1):
            on = bool(value)
        else:
            return SettingIssue(
                name, "wrong_type",
                f"setting {name!r} is an on/off switch: give true or false, or "
                f"the number 1 or 0 (got {value!r})",
            )
        if self.read_controls is not None and name not in self.read_controls:
            return SettingIssue(
                name, "unused",
                f"setting {name!r}: the control is never read by the protocol, "
                "so the value would change nothing that runs",
            )
        old = ctrl.default
        if not (isinstance(old, IRBoolLit) and old.value == on):
            self.controls[name] = replace(ctrl, default=IRBoolLit(value=on))
        return None

    @staticmethod
    def _setting_literal(ctrl: IRControl, number: float) -> IRNumberLit:
        """The new default, spelled in the unit the old one used.

        A value equal to the declared default yields the declared literal
        itself, so it compiles byte-identically to sending no setting.
        """
        old = ctrl.default
        if isinstance(old, IRNumberLit) and _setting_unit_value(old) == number:
            return old
        if ctrl.dims == TIME:
            return IRNumberLit(value=number, dims=TIME, unit="s")
        unit = old.unit if isinstance(old, IRNumberLit) else None
        if unit is None and ctrl.type_kind in ("frequency", "voltage"):
            unit = "Hz" if ctrl.type_kind == "frequency" else "uV"
        return IRNumberLit(value=number, dims=ctrl.dims, unit=unit)

    def _validate_bindings(self) -> None:
        """Every resolve-time binding must name a declared mode or placement
        control (the only kinds `bindings` can act on). Anything else is
        rejected up front: a silently ignored binding lets a caller believe a
        variant was applied when the default IR was produced instead.
        """
        bindable = ("mode", "placement")
        for name in self.bindings:
            ctrl = self.controls.get(name)
            if ctrl is None:
                declared = sorted(
                    n for n, c in self.controls.items() if c.type_kind in bindable
                )
                raise ResolveError(
                    f"binding {name!r} does not name a declared control; "
                    f"bindable controls: {declared}",
                )
            if ctrl.type_kind == "boolean":
                raise ResolveError(
                    f"binding {name!r}: a boolean control is a run-time on/off "
                    "switch, not a compile-time variant; to fix the position "
                    f"a session starts in, pass it in `settings` (e.g. "
                    f"settings={{{name!r}: True}}), not `bindings`",
                    loc=ctrl.loc,
                )
            if ctrl.type_kind not in bindable:
                raise ResolveError(
                    f"binding {name!r}: {ctrl.type_kind} controls are session "
                    "controls; only mode and placement controls can be bound "
                    "at resolve time",
                    loc=ctrl.loc,
                )
            if self.read_controls is not None and name not in self.read_controls:
                raise ResolveError(
                    f"binding {name!r}: the {ctrl.type_kind} control is never read "
                    "by the protocol, so the binding would change nothing that runs",
                    loc=ctrl.loc,
                )

    def _resolve_control(self, name: str, block: A.BlockExpr) -> IRControl:
        kind = block.name or ""
        dims = _control_kind_dims(kind, block.loc)
        fields = self._assignments_dict(block.body)

        if "autopilot" in fields and kind == "boolean":
            raise ResolveError(
                f"control {name!r} is a boolean switch; autopilot can only adjust "
                "number, percent, voltage or frequency controls",
                loc=fields["autopilot"].loc)
        if "autopilot" in fields:
            ap_ast = fields["autopilot"]
            if kind in ("placement", "mode"):
                raise ResolveError(
                    f"control {name!r} is a {kind!r} control; autopilot can only adjust "
                    "number, percent, voltage or frequency controls", loc=ap_ast.loc)
            if not isinstance(ap_ast, A.BlockExpr) or ap_ast.name is None:
                raise ResolveError(
                    f"control {name!r}.autopilot must be a typed block "
                    "(e.g. `autopilot = fixed_step { ... }`)", loc=ap_ast.loc)
            self._pending_control_ap[name] = _PendingControlAutopilot(
                strategy=ap_ast.name, fields=self._assignments_dict(ap_ast.body), loc=ap_ast.loc)

        if kind == "placement":
            return self._resolve_placement_control(name, fields, block.loc)
        if kind == "mode":
            return self._resolve_mode_control(name, fields, block.loc)
        if kind == "boolean":
            return self._resolve_boolean_control(name, fields, block.loc)

        default = self._resolve_value_expr(fields["default"]) if "default" in fields else None
        if default is not None and contains_switch_ir(default):
            raise ResolveError(
                f"control {name!r}.default must be a value, not a switch "
                "conditional; a switch chooses between values where they are used",
                loc=fields["default"].loc,
            )
        range_low: IRExpr | None = None
        range_high: IRExpr | None = None
        if "range" in fields:
            range_ast = fields["range"]
            if not isinstance(range_ast, A.Tuple) or len(range_ast.elements) != 2:
                raise ResolveError(
                    f"control {name!r}.range must be a 2-tuple",
                    loc=range_ast.loc,
                )
            range_low = self._resolve_value_expr(range_ast.elements[0])
            range_high = self._resolve_value_expr(range_ast.elements[1])
        log_scale = self._bool_field(fields, "log", default=False)
        live_tunable = self._bool_field(fields, "live_tunable", default=False)
        label_expr = fields.get("label")
        label = label_expr.value if isinstance(label_expr, A.StringLit) else None
        tune_strategy_expr = fields.get("tune_strategy")
        tune_strategy = (
            tune_strategy_expr.value
            if isinstance(tune_strategy_expr, A.StringLit)
            else None
        )
        if "seed" in fields:
            self._pending_seeds[name] = self._parse_control_seed(name, fields["seed"])
        return IRControl(
            name=name,
            canonical_name=f"control/{name}",
            type_kind=kind,
            dims=dims,
            default=default,
            range_low=range_low,
            range_high=range_high,
            log_scale=log_scale,
            label=label,
            live_tunable=live_tunable,
            tune_strategy=tune_strategy,
            loc=block.loc,
        )

    def _resolve_boolean_control(self, name: str, fields: dict, loc) -> IRControl:
        """`name = boolean { default = true|false; label; live_tunable; final }`.

        A run-time on/off switch (SPEC §4.9.6). `default` is required and is
        a bool literal; the numeric-control fields mean nothing for a switch
        and are refused by name rather than ignored."""
        extra = sorted(set(fields) - _BOOLEAN_FIELDS)
        if extra:
            raise ResolveError(
                f"control {name!r} is a boolean switch and takes only "
                f"{', '.join(sorted(_BOOLEAN_FIELDS))}; it has no "
                f"{', '.join(repr(e) for e in extra)} (a switch is on or off, "
                "so there is no range, scale, seed, autopilot or tuning strategy)",
                loc=fields[extra[0]].loc or loc,
            )
        default_ast = fields.get("default")
        if not isinstance(default_ast, A.BoolLit):
            raise ResolveError(
                f"control {name!r}: a boolean switch needs `default = true` or "
                "`default = false`",
                loc=getattr(default_ast, "loc", None) or loc,
            )
        label_expr = fields.get("label")
        return IRControl(
            name=name,
            canonical_name=f"control/{name}",
            type_kind="boolean",
            dims=DIMENSIONLESS,
            default=IRBoolLit(value=default_ast.value, loc=default_ast.loc),
            range_low=None,
            range_high=None,
            log_scale=False,
            label=label_expr.value if isinstance(label_expr, A.StringLit) else None,
            live_tunable=self._bool_field(fields, "live_tunable", default=False),
            tune_strategy=None,
            loc=loc,
            final=self._bool_field(fields, "final", default=False),
        )

    def _parse_control_seed(self, name: str, seed_ast: A.Expr) -> _PendingSeed:
        """Parse (but do not validate against derives/session) a control's
        `seed = <statistic> { ... }` sub-block.

        Cross-section checks — the `from` derive existing, resolving
        `target_pct` against a sibling control, baking the window against
        the session's warmup phase — are deferred to a post-pass (Task 6)
        since derives and session phases resolve after controls.
        """
        if not isinstance(seed_ast, A.BlockExpr) or seed_ast.name is None:
            raise ResolveError(
                f"control {name!r}.seed must be a typed block "
                "(e.g. `seed = percentile { ... }`)",
                loc=seed_ast.loc,
            )
        statistic = seed_ast.name
        if statistic != "percentile":
            raise ResolveError(
                f"control {name!r}.seed: unsupported statistic {statistic!r} "
                "(v1 supports only `percentile`)",
                loc=seed_ast.loc,
            )
        fields = self._assignments_dict(seed_ast.body)
        # A field this statistic does not define is refused, not skipped. A
        # dropped `scale` is the case that matters: the rule still resolves,
        # the multiplier silently stays 1.0, and a limit meant to sit at three
        # times the warm-up median sits on the median and mutes half the
        # session. A misspelled `scale` has to stop the compile.
        extra = set(fields) - _SEED_PERCENTILE_FIELDS
        if extra:
            raise ResolveError(
                f"control {name!r}.seed: unexpected field(s) {sorted(extra)}; "
                f"allowed: {', '.join(sorted(_SEED_PERCENTILE_FIELDS))}.",
                loc=seed_ast.loc,
            )
        from_expr = fields.get("from")
        if not isinstance(from_expr, A.StringLit):
            raise ResolveError(
                f"control {name!r}.seed.from must be a quoted derive name",
                loc=seed_ast.loc,
            )
        window_expr = fields.get("window")
        if not isinstance(window_expr, A.NumberLit) or window_expr.unit not in ("ms", "s", "min"):
            raise ResolveError(
                f"control {name!r}.seed.window must be a duration literal (ms/s/min)",
                loc=seed_ast.loc,
            )
        if "target_pct" not in fields:
            raise ResolveError(
                f"control {name!r}.seed needs a `target_pct` field", loc=seed_ast.loc)
        return _PendingSeed(
            statistic=statistic,
            from_raw=from_expr.value,
            window_ms=_to_milliseconds(window_expr),
            target_pct_ast=fields["target_pct"],
            scale=self._parse_seed_scale(name, fields.get("scale"), seed_ast.loc),
            loc=seed_ast.loc,
        )

    def _parse_seed_scale(self, name: str, scale_ast, seed_loc: "Loc | None") -> float:
        """A seed rule's optional `scale` multiplier (SPEC §4.9.4).

        A fixed, dimensionless literal — it follows `dwell_rearm`'s `rearm`
        rather than `dwell`'s `duration`: a live-tunable multiplier on a value
        that is written once, at the warmup->run edge, could only be retuned
        before it had any effect or after it was too late to have one.

        Non-positive is refused rather than clamped. `scale = 0` seeds a
        muscle limit at 0 uV, which makes its inhibit mute the whole session;
        a negative one lands on the control's range floor and reads as a
        working protocol while gating nothing the author asked for.
        """
        if scale_ast is None:
            return 1.0
        if not isinstance(scale_ast, A.NumberLit) or scale_ast.unit is not None:
            raise ResolveError(
                f"control {name!r}.seed.scale must be a plain number with no "
                f"unit (got {_scale_got(scale_ast)}); it multiplies the measured "
                "statistic, so it carries no dimension of its own",
                loc=getattr(scale_ast, "loc", None) or seed_loc,
            )
        scale = float(scale_ast.value)
        if scale <= 0.0:
            raise ResolveError(
                f"control {name!r}.seed.scale must be greater than zero "
                f"(got {scale!r}); a zero or negative multiplier seeds the "
                "control at or below its range floor, which silences the "
                "session instead of calibrating it",
                loc=getattr(scale_ast, "loc", None) or seed_loc,
            )
        return scale

    def _pipeline_exprs(self) -> list:
        """Every expression `_referenced_control_targets` walks, in its order."""
        out: list = [d.expression for d in self.derives.values()]
        out += [t.threshold_call for t in self.thresholds.values()]
        for ih in self.inhibits.values():
            out += [ih.metric, ih.threshold]
        if self.reward_ir is not None:
            out += [self.reward_ir.continuous, self.reward_ir.event]
            for c in self.reward_ir.components:
                out += [c.signal, c.weight]
        for rb in self._reward_bundles.values():
            out += [rb.continuous, rb.event]
        out += list(self.output.values())
        return out

    def _referenced_control_targets(self) -> set[str]:
        """Canonical targets of every control_ref surviving in the resolved
        pipeline (derives/thresholds/inhibits/reward/output/bundles). Mirrors
        the expression walk in `_instantiate_expr`. Seed `target_pct` refs are
        NOT walked (they live inside control blocks), so a seed can't keep its
        own control alive."""
        found: set[str] = set()

        def walk(expr) -> None:
            if expr is None:
                return
            if isinstance(expr, IRControlRef):
                found.add(expr.target)
            elif isinstance(expr, IRCall):
                for a in expr.args:
                    walk(a.value)
            elif isinstance(expr, IRBinaryOp):
                walk(expr.left); walk(expr.right)
            elif isinstance(expr, IRConditional):
                walk(expr.cond); walk(expr.then_branch); walk(expr.else_branch)
            elif isinstance(expr, (IRArray, IRTuple)):
                for e in expr.elements:
                    walk(e)
            elif isinstance(expr, IRBlockExpr):
                for e in expr.fields.values():
                    walk(e)

        for d in self.derives.values():
            walk(d.expression)
        for t in self.thresholds.values():
            walk(t.threshold_call)
        for ih in self.inhibits.values():
            walk(ih.metric); walk(ih.threshold)
        if self.reward_ir is not None:
            walk(self.reward_ir.continuous); walk(self.reward_ir.event)
            for c in self.reward_ir.components:
                walk(c.signal); walk(c.weight)
        for rb in self._reward_bundles.values():
            walk(rb.continuous); walk(rb.event)
        for expr in self.output.values():
            walk(expr)
        return found

    def _resolve_control_seeds(self, session_ir: IRSession) -> None:
        """Post-pass (Task 6): validate each pending seed's `from` derive and
        `target_pct`, and attach the resulting `IRControlSeed` (carrying the
        rate-independent `window_ms`) to its control. The window is baked to
        samples at emit time, exactly like DSP filter windows (`_bake_coeffs`).

        Runs after controls, derives, and session are all resolved so that
        every derive name and every control (including forward-declared
        percent controls used as `target_pct`) can be looked up.
        """
        if not self._pending_seeds:
            return
        referenced = self._referenced_control_targets()
        roots = self._pipeline_exprs()
        for name, pend in self._pending_seeds.items():
            # 1. `from` must name a real derive. `self.derives` is keyed by
            #    the bare derive name (e.g. "env"), not its canonical
            #    "derive/env" form — look it up bare, then read the
            #    canonical name off the resolved IRDerive.
            if pend.from_raw not in self.derives:
                raise ResolveError(
                    f"control {name!r}.seed.from={pend.from_raw!r} is not a "
                    "declared derive",
                    loc=pend.loc,
                )
            from_entity = self.derives[pend.from_raw].canonical_name
            # 2. target_pct is a number or a `percent` control ref (resolved
            #    now, when every control exists — order-independent).
            target_pct = self._resolve_value_expr(pend.target_pct_ast)
            self._validate_seed_target_pct(name, target_pct)
            # 3. A window longer than a timed, output-muted warmup phase 0
            #    can never fill — refuse at compile (phase durations are
            #    numeric literals, so this is always knowable now). Compared
            #    directly in milliseconds — rate-independent.
            phases = session_ir.phases
            first = phases[0] if phases else None
            if first is not None and first.output_muted and first.mode != "open":
                if pend.window_ms > first.duration_ms:
                    raise ResolveError(
                        f"control {name!r}.seed.window "
                        f"({pend.window_ms / 1000:.1f}s) exceeds the warmup phase "
                        f"{first.name!r} ({first.duration_ms / 1000:.1f}s); the "
                        "buffer can never fill",
                        loc=pend.loc,
                    )
            if f"control/{name}" not in referenced:
                continue   # dead seed: control folded out — do not attach
            seed = IRControlSeed(
                statistic=pend.statistic,
                from_entity=from_entity,
                window_ms=pend.window_ms,
                target_pct=target_pct,
                loc=pend.loc,
                scale=pend.scale,
                # A failed seed mutes only while its control is read: None
                # when some reference sits outside every switch conditional.
                live_when=_seed_live_when(roots, f"control/{name}"),
            )
            self.controls[name] = replace(self.controls[name], seed=seed)

    def _validate_seed_target_pct(self, name: str, target_pct: IRExpr) -> None:
        if isinstance(target_pct, IRNumberLit):
            # A percentile is a bare number or a `%` literal. Any other unit
            # is a mistake the evaluator would otherwise read straight past:
            # it takes the literal's value and never looks at its unit, so
            # `target_pct = 50 s` ran as the 50th percentile.
            if target_pct.unit not in (None, "%"):
                raise ResolveError(
                    f"control {name!r}.seed.target_pct is a percentile: write a "
                    f"plain number or a `%` literal, not a value in "
                    f"`{target_pct.unit}`",
                    loc=target_pct.loc,
                )
            return
        if isinstance(target_pct, IRControlRef):
            ref_name = target_pct.target.removeprefix("control/")
            ref = self.controls.get(ref_name)
            if ref is not None and ref.type_kind == "percent":
                return
            got = ref.type_kind if ref is not None else "unknown"
            raise ResolveError(
                f"control {name!r}.seed.target_pct must bind a `percent` control "
                f"(got {got!r})",
                loc=target_pct.loc,
            )
        raise ResolveError(
            f"control {name!r}.seed.target_pct must be a number or a percent control",
            loc=getattr(target_pct, "loc", None),
        )

    # -- Autopilot ------------------------------------------------------

    def _all_check_names(self) -> set[str]:
        rewards = [self.reward_ir, *self._reward_bundles.values()]
        return {n for r in rewards if r is not None for n in r.check_names if n is not None}

    def _resolve_autopilot(self, session_ir) -> IRAutopilot | None:
        """The protocol-wide `autopilot { }` section (SPEC §4.12)."""
        if self.autopilot_ast is None:
            if self._pending_control_ap:
                name, pend = next(iter(self._pending_control_ap.items()))
                raise ResolveError(
                    f"control {name!r} declares an autopilot policy, but the protocol has no "
                    "`autopilot { }` block; add one with evidence, citation and rationale",
                    loc=pend.loc,
                )
            return None
        loc = self.autopilot_ast.loc
        settings: dict[str, A.Expr] = {}
        guards: list[IRGuard] = []
        limiters: list[IRLimiter] = []
        declared: set[str] = set()
        for stmt in self.autopilot_ast.body:
            if not isinstance(stmt, A.Assignment):
                raise ResolveError("autopilot accepts only `name = value` entries", loc=stmt.loc)
            if stmt.target in declared:
                raise ResolveError(
                    f"autopilot declares {stmt.target!r} twice; keep only one", loc=stmt.loc)
            declared.add(stmt.target)
            v = stmt.value
            if isinstance(v, A.BlockExpr) and v.name in ("guard", "limiter"):
                if stmt.target in _AP_SETTINGS:
                    raise ResolveError(
                        f"autopilot entry {stmt.target!r} has the same name as a setting",
                        loc=stmt.loc)
                if v.name == "guard":
                    guards.append(self._ap_guard(stmt.target, v))
                else:
                    limiters.append(self._ap_limiter(stmt.target, v))
                continue
            if stmt.target not in _AP_SETTINGS:
                raise ResolveError(f"unknown autopilot setting {stmt.target!r}", loc=stmt.loc)
            settings[stmt.target] = v

        evidence = self._ap_string(settings, "evidence", loc, required=True)
        if evidence not in _EVIDENCE_LEVELS:
            raise ResolveError(
                f"autopilot.evidence must be one of {list(_EVIDENCE_LEVELS)}, got {evidence!r}",
                loc=settings["evidence"].loc)
        checks = self._all_check_names()
        tighten = (self._ap_string_list(settings["tighten_first"], "autopilot.tighten_first")
                   if "tighten_first" in settings else ())
        for name in tighten:
            if name not in checks:
                raise ResolveError(
                    f"autopilot.tighten_first names {name!r}, which is not a named reward check "
                    '(name checks with `as "..."`)', loc=settings["tighten_first"].loc)
        for lim in limiters:
            if lim.check not in checks:
                raise ResolveError(
                    f"autopilot limiter {lim.check!r} does not name a reward check "
                    '(name checks with `as "..."`)', loc=lim.loc)
        return IRAutopilot(
            evidence=evidence,
            citations=self._ap_citations(settings.get("citation"), "autopilot.citation", loc),
            rationale=self._ap_string(settings, "rationale", loc, required=True),
            reviewed=self._ap_string(settings, "reviewed", loc, required=False),
            reward_target=(self._ap_percent_pair(settings["reward_target"], "autopilot.reward_target")
                           if "reward_target" in settings else None),
            phases=self._ap_phases(settings["phases"], session_ir) if "phases" in settings else None,
            watch_ms=self._ap_duration(settings, "watch"),
            between_moves_ms=self._ap_duration(settings, "between_moves"),
            equipment_settle_ms=self._ap_duration(settings, "equipment_settle"),
            tighten_first=tighten,
            balance_margin=(self._ap_percent(settings["balance_margin"], "autopilot.balance_margin")
                            if "balance_margin" in settings else None),
            guards=tuple(guards),
            limiters=tuple(limiters),
            loc=loc,
        )

    def _ap_string(self, settings, key, loc, *, required):
        v = settings.get(key)
        if v is None:
            if required:
                raise ResolveError(f"autopilot needs `{key}`", loc=loc)
            return None
        if not isinstance(v, A.StringLit) or not v.value.strip():
            raise ResolveError(f"autopilot.{key} must be a non-empty string", loc=v.loc)
        return v.value

    def _ap_citations(self, v, what, loc, *, required=True):
        if v is None:
            if required:
                raise ResolveError(f"{what} is required: cite where these numbers come from",
                                   loc=loc)
            return ()
        items = v.elements if isinstance(v, A.Array) else (v,)
        out = []
        for e in items:
            if not isinstance(e, A.StringLit) or not e.value.strip():
                raise ResolveError(f"{what} must be a string or a list of strings", loc=e.loc)
            out.append(e.value)
        if not out:
            raise ResolveError(f"{what} must name at least one source", loc=v.loc)
        return tuple(out)

    def _ap_percent(self, e, what) -> float:
        if not isinstance(e, A.NumberLit) or e.unit != "%":
            raise ResolveError(f"{what} must be a percent like `15%`", loc=e.loc)
        if not 0 < e.value < 100:
            raise ResolveError(f"{what} must be between 0% and 100%", loc=e.loc)
        return e.value / 100.0

    def _ap_percent_pair(self, v, what) -> tuple[float, float]:
        if not isinstance(v, A.Tuple) or len(v.elements) != 2:
            raise ResolveError(f"{what} must be a pair like `(50%, 75%)`", loc=v.loc)
        lo = self._ap_percent(v.elements[0], what)
        hi = self._ap_percent(v.elements[1], what)
        if lo >= hi:
            raise ResolveError(f"{what}: the low end must be below the high end", loc=v.loc)
        return (lo, hi)

    def _ap_duration_ms(self, v, what) -> float:
        if not isinstance(v, A.NumberLit) or v.unit not in ("ms", "s", "min"):
            raise ResolveError(f"{what} must be a duration like `2 min`", loc=v.loc)
        ms = _to_milliseconds(v)
        if ms <= 0:
            raise ResolveError(f"{what} must be longer than zero", loc=v.loc)
        return ms

    def _ap_duration(self, settings, key) -> float | None:
        return self._ap_duration_ms(settings[key], f"autopilot.{key}") if key in settings else None

    def _ap_string_list(self, v, what) -> tuple[str, ...]:
        if not isinstance(v, A.Array):
            raise ResolveError(f"{what} must be a list of quoted names", loc=v.loc)
        out = []
        for e in v.elements:
            if not isinstance(e, A.StringLit):
                raise ResolveError(f"{what} must be a list of quoted names", loc=e.loc)
            out.append(e.value)
        return tuple(out)

    def _ap_phases(self, v, session_ir) -> tuple[str, ...]:
        names = self._ap_string_list(v, "autopilot.phases")
        by_name = {p.name: p for p in session_ir.phases}
        for n in names:
            p = by_name.get(n)
            if p is None:
                raise ResolveError(
                    f"autopilot.phases names {n!r}, which is not a session phase", loc=v.loc)
            if p.output_muted:
                raise ResolveError(
                    f"autopilot.phases names {n!r}, whose output is muted; advice never runs "
                    "in a muted phase", loc=v.loc)
        return names

    def _ap_guard(self, name, block) -> IRGuard:
        f = self._assignments_dict(block.body)
        if name not in self.inhibits:
            raise ResolveError(
                f"autopilot guard {name!r} does not name a declared inhibit", loc=block.loc)
        extra = set(f) - {"max", "say"}
        if extra:
            raise ResolveError(
                f"autopilot guard {name!r}: unexpected field(s) {sorted(extra)}", loc=block.loc)
        if "max" not in f:
            raise ResolveError(f"autopilot guard {name!r} needs `max` (e.g. `max = 15%`)",
                               loc=block.loc)
        say = f.get("say")
        if say is not None and not isinstance(say, A.StringLit):
            raise ResolveError(f"autopilot guard {name!r}.say must be a string", loc=say.loc)
        return IRGuard(inhibit=name, max_frac=self._ap_percent(f["max"], f"guard {name!r}.max"),
                       say=say.value if say is not None else None, loc=block.loc)

    def _ap_limiter(self, name, block) -> IRLimiter:
        f = self._assignments_dict(block.body)
        say = f.get("say")
        if set(f) != {"say"} or not isinstance(say, A.StringLit):
            raise ResolveError(f"autopilot limiter {name!r} takes exactly `say = \"...\"`",
                               loc=block.loc)
        return IRLimiter(check=name, say=say.value, loc=block.loc)

    def _resolve_placement_control(self, name: str, fields: dict, loc) -> IRControl:
        """Parse and validate a `placement { ... }` control block."""
        # kind: "active" | "bipolar" | "pair" | "set" — required
        kind_expr = fields.get("kind")
        if not isinstance(kind_expr, A.StringLit) or kind_expr.value not in ("active", "bipolar", "pair", "set"):
            raise ResolveError(
                f"placement control {name!r} needs kind = \"active\", \"bipolar\", \"pair\", or \"set\"",
                loc=loc,
            )
        place_kind = kind_expr.value

        # live_tunable = true is forbidden for placement (frozen per session)
        if self._bool_field(fields, "live_tunable", default=False):
            raise ResolveError(
                f"placement control {name!r} cannot be live_tunable (site is frozen per session)",
                loc=loc,
            )

        final = self._bool_field(fields, "final", default=False)

        label_expr = fields.get("label")
        label = label_expr.value if isinstance(label_expr, A.StringLit) else None

        # "set" has its own list-based parsing (not a 2-tuple like pair/bipolar).
        if place_kind == "set":
            return self._resolve_set_placement_control(name, fields, label, final, loc)

        # "pair" reuses bipolar's 2-tuple value parsing (same shape: (a, b)).
        parse_kind = "bipolar" if place_kind == "pair" else place_kind

        allowed_expr = self._expand_group_ref(fields.get("allowed"))
        allowed = self._parse_placement_allowed(name, parse_kind, allowed_expr, loc)
        default = self._parse_placement_value(name, parse_kind, fields.get("default"), loc)

        if default is None:
            raise ResolveError(
                f"placement control {name!r} requires a default",
                loc=loc,
            )

        self._check_placement_in_allowed(name, default, allowed, loc)

        # Store default_placement: active → ("Cz",); bipolar/pair → ("leg_a", "leg_b")
        if place_kind == "active":
            default_placement = (default,)
        else:
            default_placement = default  # already a tuple (plus/a, minus/b)

        return IRControl(
            name=name,
            canonical_name=f"control/{name}",
            type_kind="placement",
            dims=DIMENSIONLESS,
            default=None,
            range_low=None,
            range_high=None,
            log_scale=False,
            label=label,
            live_tunable=False,
            tune_strategy=None,
            kind=place_kind,
            allowed=allowed,
            final=final,
            default_placement=default_placement,
            loc=loc,
        )

    def _resolve_mode_control(self, name: str, fields: dict, loc) -> IRControl:
        """Parse and validate a `mode { ... }` control block.

        A mode control is a categorical, resolve-time-bound selector (like a
        placement, but over abstract string choices instead of channels). It is
        never live_tunable: the value is chosen before the run and folds away
        during resolution.
        """
        if self._bool_field(fields, "live_tunable", default=False):
            raise ResolveError(
                f"mode control {name!r} cannot be live_tunable "
                "(it is bound at resolve time, like a placement)",
                loc=loc,
            )
        choices = self._parse_mode_choices(name, fields.get("choices"), loc)
        default_expr = fields.get("default")
        if not isinstance(default_expr, A.StringLit):
            raise ResolveError(
                f"mode control {name!r} requires a string `default`",
                loc=loc,
            )
        default_mode = default_expr.value
        if default_mode not in choices:
            raise ResolveError(
                f"mode control {name!r}: default {default_mode!r} not in "
                f"choices {list(choices)}",
                loc=loc,
            )
        final = self._bool_field(fields, "final", default=False)
        label_expr = fields.get("label")
        label = label_expr.value if isinstance(label_expr, A.StringLit) else None
        return IRControl(
            name=name,
            canonical_name=f"control/{name}",
            type_kind="mode",
            dims=DIMENSIONLESS,
            default=None,
            range_low=None,
            range_high=None,
            log_scale=False,
            label=label,
            live_tunable=False,
            tune_strategy=None,
            loc=loc,
            final=final,
            choices=choices,
            default_mode=default_mode,
        )

    def _parse_mode_choices(self, name: str, expr, loc) -> tuple:
        """Parse `choices = ["a", "b", ...]` into a tuple of unique strings."""
        if not isinstance(expr, A.Array) or not expr.elements:
            raise ResolveError(
                f"mode control {name!r} needs a non-empty `choices = [...]` of strings",
                loc=loc,
            )
        out: list[str] = []
        for elt in expr.elements:
            if not isinstance(elt, A.StringLit):
                raise ResolveError(
                    f"mode control {name!r}: every choice must be a string literal",
                    loc=loc,
                )
            out.append(elt.value)
        if len(set(out)) != len(out):
            raise ResolveError(
                f"mode control {name!r}: choices must be unique, got {out}",
                loc=loc,
            )
        return tuple(out)

    def _resolve_set_placement_control(
        self, name: str, fields: dict, label: str | None, final: bool, loc
    ) -> IRControl:
        """Parse and validate a `placement { kind = "set"; ... }` control block."""
        # Parse min/max int fields (default min=1, max=None).
        min_expr = fields.get("min")
        max_expr = fields.get("max")
        if min_expr is not None:
            if not isinstance(min_expr, A.NumberLit):
                raise ResolveError(
                    f"placement control {name!r} (set): min must be an integer literal",
                    loc=loc,
                )
            set_min = int(min_expr.value)
        else:
            set_min = 1
        if max_expr is not None:
            if not isinstance(max_expr, A.NumberLit):
                raise ResolveError(
                    f"placement control {name!r} (set): max must be an integer literal",
                    loc=loc,
                )
            set_max = int(max_expr.value)
        else:
            set_max = None

        # Parse allowed: "any" or an A.Array of A.StringLit.
        # Reuse _parse_placement_allowed with place_kind="active" so each
        # element is parsed as a plain channel string.
        allowed_expr = self._expand_group_ref(fields.get("allowed"))
        allowed = self._parse_placement_allowed(name, "active", allowed_expr, loc)

        # Parse default: must be an A.Array of A.StringLit (or a group NameRef).
        default_expr = self._expand_group_ref(fields.get("default"))
        if default_expr is None:
            raise ResolveError(
                f"placement control {name!r} (set) requires a default",
                loc=loc,
            )
        if not isinstance(default_expr, A.Array):
            raise ResolveError(
                f"placement control {name!r} (set): default must be an array of channel strings",
                loc=loc,
            )
        default_channels = []
        for elt in default_expr.elements:
            if not isinstance(elt, A.StringLit):
                raise ResolveError(
                    f"placement control {name!r} (set): default array elements must be string literals",
                    loc=loc,
                )
            default_channels.append(elt.value)
        default_placement = tuple(default_channels)

        # Validate default count within [min, max].
        if len(default_placement) < set_min:
            raise ResolveError(
                f"placement {name!r} (set): default has {len(default_placement)} site(s), "
                f"at least {set_min} required",
                loc=loc,
            )
        if set_max is not None and len(default_placement) > set_max:
            raise ResolveError(
                f"placement {name!r} (set): default has {len(default_placement)} site(s), "
                f"at most {set_max} allowed",
                loc=loc,
            )

        # Validate each default channel is in allowed.
        for ch in default_placement:
            self._check_placement_in_allowed(name, ch, allowed, loc)

        return IRControl(
            name=name,
            canonical_name=f"control/{name}",
            type_kind="placement",
            dims=DIMENSIONLESS,
            default=None,
            range_low=None,
            range_high=None,
            log_scale=False,
            label=label,
            live_tunable=False,
            tune_strategy=None,
            kind="set",
            allowed=allowed,
            final=final,
            default_placement=default_placement,
            set_min=set_min,
            set_max=set_max,
            loc=loc,
        )

    def _expand_group_ref(self, expr):
        """If `expr` is a bare NameRef in allowed/default position, it names a
        group; expand it to an Array of StringLits. Else return it unchanged."""
        if isinstance(expr, A.NameRef):
            if expr.name not in self.groups:
                raise ResolveError(f"unknown group {expr.name!r}", loc=expr.loc)
            return A.Array(
                elements=tuple(A.StringLit(value=c, loc=expr.loc) for c in self.groups[expr.name]),
                loc=expr.loc,
            )
        return expr

    def _parse_placement_value(self, name: str, place_kind: str, expr, loc):
        """Parse a single placement value (default or an element of allowed).

        For active:  expects A.StringLit → returns the channel string.
        For bipolar: expects A.Tuple of two A.StringLit → returns (plus, minus).
        Returns None if expr is None.
        """
        if expr is None:
            return None
        if place_kind == "active":
            if not isinstance(expr, A.StringLit):
                raise ResolveError(
                    f"placement control {name!r} (active): channel value must be a string literal",
                    loc=loc,
                )
            return expr.value
        else:  # bipolar
            if (
                not isinstance(expr, A.Tuple)
                or len(expr.elements) != 2
                or not isinstance(expr.elements[0], A.StringLit)
                or not isinstance(expr.elements[1], A.StringLit)
            ):
                raise ResolveError(
                    f"placement control {name!r} (bipolar): pair value must be a 2-tuple of strings",
                    loc=loc,
                )
            return (expr.elements[0].value, expr.elements[1].value)

    def _parse_placement_allowed(self, name: str, place_kind: str, expr, loc) -> tuple:
        """Parse the `allowed` field of a placement control.

        "any" (StringLit) or absent → () (sentinel meaning any channel is allowed).
        A non-empty array of channel values → tuple of parsed values. An empty
        array is rejected: () is reserved for "any", so `allowed = []` (which would
        otherwise silently mean "accept anything") is almost certainly an authoring
        mistake.
        """
        if expr is None:
            return ()
        if isinstance(expr, A.StringLit) and expr.value == "any":
            return ()
        if isinstance(expr, A.Array):
            if not expr.elements:
                raise ResolveError(
                    f"placement control {name!r}: allowed must be non-empty "
                    "(use \"any\" to allow any channel)",
                    loc=loc,
                )
            result = []
            for elt in expr.elements:
                val = self._parse_placement_value(name, place_kind, elt, loc)
                result.append(val)
            return tuple(result)
        raise ResolveError(
            f"placement control {name!r}: allowed must be \"any\" or an array of channel names",
            loc=loc,
        )

    def _check_placement_in_allowed(self, name: str, value, allowed: tuple, loc) -> None:
        """Raise ResolveError if allowed is non-empty and value is not in it."""
        if allowed and value not in allowed:
            raise ResolveError(
                f"placement {name!r}: {value!r} not in allowed {list(allowed)}",
                loc=loc,
            )

    def _bound_mode_value(self, name: str) -> str:
        """Return the concrete bound choice for a mode control.

        Uses `self.bindings[name]` when present (validated against `choices`,
        forbidden when the control is `final`); otherwise the declared default.
        """
        ctrl = self.controls.get(name)
        if ctrl is None or ctrl.type_kind != "mode":
            raise ResolveError(
                f"internal: _bound_mode_value called for non-mode {name!r}",
            )
        if name in self.bindings:
            if ctrl.final:
                raise ResolveError(
                    f"mode {name!r} is final and cannot be overridden",
                    loc=ctrl.loc,
                )
            value = self.bindings[name]
            if not isinstance(value, str):
                raise ResolveError(
                    f"mode {name!r} binding must be a string, got "
                    f"{type(value).__name__}",
                    loc=ctrl.loc,
                )
            if value not in ctrl.choices:
                raise ResolveError(
                    f"mode {name!r}: {value!r} not in choices {list(ctrl.choices)}",
                    loc=ctrl.loc,
                )
            return value
        return ctrl.default_mode

    def _bound_placement_value(self, name: str):
        """Return the concrete bound value for a placement control.

        Dispatches on ``ctrl.kind``:
          - ``active``  → returns a channel-name string.
          - ``bipolar`` → returns a 2-tuple ``(plus, minus)`` of channel-name strings.

        Looks up ``name`` in ``self.bindings`` (override) or falls back to the
        control's ``default_placement``.  Validates the result against ``allowed``
        and, when an amp profile is set, against the device's channel list.
        Raises ``ResolveError`` if:
          - the control is ``final`` and an override is supplied;
          - the bound value is not in ``allowed`` (non-empty list means restrict);
          - the amp does not have the channel (or either leg for bipolar).
        """
        ctrl = self.controls.get(name)
        if ctrl is None or ctrl.type_kind != "placement":
            raise ResolveError(
                f"internal: _bound_placement_value called for non-placement {name!r}",
            )
        loc = ctrl.loc

        if name in self.bindings:
            if ctrl.final:
                raise ResolveError(
                    f"placement {name!r} is final and cannot be overridden",
                    loc=loc,
                )
            value = self.bindings[name]
            # JSON has no tuple type, so every multi-channel binding — a
            # `set` list, a `pair`/`bipolar` 2-tuple — arrives over /compile
            # as an array. Normalize once here, at the wire boundary, so the
            # per-kind shape checks below see the tuple they specify.
            if isinstance(value, list):
                value = tuple(value)
        else:
            # Use default: active default_placement is a 1-tuple; bipolar/pair is a 2-tuple;
            # set is a tuple of N channel strings.
            if ctrl.kind == "active":
                value = ctrl.default_placement[0]
            else:
                value = ctrl.default_placement  # 2-tuple (plus, minus) OR set tuple

        if ctrl.kind == "set":
            # set: value must be a list or tuple of channel-name strings.
            if not isinstance(value, tuple) or not all(isinstance(ch, str) for ch in value):
                raise ResolveError(
                    f"placement {name!r} (set): binding value must be a list/tuple of "
                    f"channel-name strings, got {value!r}",
                    loc=loc,
                )
            # Count validation: [set_min, set_max].
            set_min = ctrl.set_min if ctrl.set_min is not None else 1
            set_max = ctrl.set_max  # None means unlimited
            if len(value) < set_min:
                raise ResolveError(
                    f"placement {name!r} (set): {len(value)} site(s) provided, "
                    f"at least {set_min} required",
                    loc=loc,
                )
            if set_max is not None and len(value) > set_max:
                raise ResolveError(
                    f"placement {name!r} (set): {len(value)} site(s) provided, "
                    f"at most {set_max} allowed",
                    loc=loc,
                )
            # Per-channel: allowed ∩ device check.
            for ch in value:
                self._check_placement_in_allowed(name, ch, ctrl.allowed, loc)
            if self.amp is not None:
                missing = [ch for ch in value if not self.amp.has_channel(ch)]
                if missing:
                    raise ResolveError(
                        f"amp {self.amp.model!r} is missing required channels: {missing}",
                        loc=loc,
                    )
            return value

        if ctrl.kind == "active":
            if not isinstance(value, str):
                raise ResolveError(
                    f"placement {name!r} (active): binding value must be a channel-name "
                    f"string, got {type(value).__name__}",
                    loc=loc,
                )
            # allowed = () means "any"; only validate when non-empty.
            self._check_placement_in_allowed(name, value, ctrl.allowed, loc)
            # Device check: the amp must have the channel.
            if self.amp is not None and not self.amp.has_channel(value):
                raise ResolveError(
                    f"amp {self.amp.model!r} is missing required channels: [{value!r}]",
                    loc=loc,
                )
            return value
        elif ctrl.kind == "pair":
            # pair: value must be a 2-tuple of strings (a, b) — symmetric legs.
            if (
                not isinstance(value, tuple)
                or len(value) != 2
                or not isinstance(value[0], str)
                or not isinstance(value[1], str)
            ):
                raise ResolveError(
                    f"placement {name!r} (pair): binding value must be a 2-tuple of "
                    f"channel-name strings, got {value!r}",
                    loc=loc,
                )
            # allowed = () means "any"; only validate when non-empty.
            self._check_placement_in_allowed(name, value, ctrl.allowed, loc)
            # Device check: both legs must be present on the amp.
            if self.amp is not None:
                missing = [ch for ch in value if not self.amp.has_channel(ch)]
                if missing:
                    raise ResolveError(
                        f"amp {self.amp.model!r} is missing required channels: {missing}",
                        loc=loc,
                    )
            return value
        else:
            # bipolar: value must be a 2-tuple of strings
            if (
                not isinstance(value, tuple)
                or len(value) != 2
                or not isinstance(value[0], str)
                or not isinstance(value[1], str)
            ):
                raise ResolveError(
                    f"placement {name!r} (bipolar): binding value must be a 2-tuple of "
                    f"channel-name strings, got {value!r}",
                    loc=loc,
                )
            # allowed = () means "any"; only validate when non-empty.
            self._check_placement_in_allowed(name, value, ctrl.allowed, loc)
            # Device check: both legs must be present on the amp.
            if self.amp is not None:
                missing = [ch for ch in value if not self.amp.has_channel(ch)]
                if missing:
                    raise ResolveError(
                        f"amp {self.amp.model!r} is missing required channels: {missing}",
                        loc=loc,
                    )
            return value

    # -- Reward -------------------------------------------------------------

    def _strip_check_labels(self, event_ast, owner: str = "the reward"):
        """Remove `as "<name>"` from a reward dwell's all_of/any_of list.

        Returns the label-free AST (resolved exactly as before) and the names
        aligned with the condition indices the evaluator exposes as
        `reward/condition[i]` (None for an unnamed check; `()` if none named)."""
        if not (isinstance(event_ast, A.Call) and event_ast.callee == "dwell"):
            return event_ast, ()
        names: tuple = ()
        new_args = []
        for i, arg in enumerate(event_ast.args):
            is_condition = arg.name == "condition" or (arg.name is None and i == 0)
            cond = arg.value
            if not (
                is_condition
                and isinstance(cond, A.Call)
                and cond.callee in ("all_of", "any_of")
                and cond.args
                and isinstance(cond.args[0].value, A.Array)
            ):
                new_args.append(arg)
                continue
            arr = cond.args[0].value
            seen: set[str] = set()
            for el in arr.elements:
                if isinstance(el, A.Labeled):
                    if not el.label.strip():
                        raise ResolveError(
                            f"a reward check in {owner} has an empty name; write a name "
                            'inside the quotes (e.g. `as "theta"`) or drop the `as`', loc=el.loc)
                    if el.label in seen:
                        raise ResolveError(
                            f"reward check name {el.label!r} is used twice", loc=el.loc)
                    prev = self._check_name_owner.get(el.label)
                    if prev is not None and prev != owner:
                        raise ResolveError(
                            f"reward check name {el.label!r} is reused: {prev} already has a "
                            f"check with that name, and {owner} uses it again; check names "
                            "must be unique across the whole protocol", loc=el.loc)
                    seen.add(el.label)
            for label in seen:
                self._check_name_owner[label] = owner
            if seen:
                names = tuple(el.label if isinstance(el, A.Labeled) else None
                              for el in arr.elements)
            bare = A.Array(
                elements=tuple(el.expr if isinstance(el, A.Labeled) else el
                               for el in arr.elements),
                loc=arr.loc,
            )
            first = A.Arg(name=cond.args[0].name, value=bare, loc=cond.args[0].loc)
            new_cond = A.Call(callee=cond.callee, args=(first,) + cond.args[1:], loc=cond.loc)
            new_args.append(A.Arg(name=arg.name, value=new_cond, loc=arg.loc))
        return A.Call(callee=event_ast.callee, args=tuple(new_args), loc=event_ast.loc), names

    def _resolve_reward_bundle(self, decl: A.NamedDecl) -> IRReward:
        """Resolve a named, block-selectable reward bundle:
        `reward "<name>" { continuous?, event? }`. Distinguished from a
        weighted component (`signal`/`weight`) by these fields."""
        fields = self._assignments_dict(decl.body)
        extra = set(fields) - {"continuous", "event"}
        if extra:
            raise ResolveError(
                f'reward "{decl.name}" bundle: unexpected field(s) {sorted(extra)}; '
                "a block-selectable bundle uses `continuous` and/or `event`.",
                loc=decl.loc,
            )
        cont = fields.get("continuous")
        event = fields.get("event")
        if cont is None and event is None:
            raise ResolveError(
                f'reward "{decl.name}" bundle must declare `continuous`, `event`, or both',
                loc=decl.loc,
            )
        check_names: tuple = ()
        if event is not None:
            event, check_names = self._strip_check_labels(event, f'reward "{decl.name}"')
        cont_ir = self._resolve_stream_expr(cont) if cont is not None else None
        event_ir = self._resolve_stream_expr(event) if event is not None else None
        if event_ir is not None and not (
            isinstance(event_ir, IRCall) and event_ir.callee == "dwell"
        ):
            raise ResolveError("reward.event requires dwell(...) as its source", loc=event.loc)
        return IRReward(
            continuous=cont_ir, event=event_ir, combine="all", components=(),
            check_names=check_names, loc=decl.loc,
        )

    def _resolve_reward(self) -> None:
        components = tuple(self._reward_components)
        if self.reward_ast is None:
            if components:
                # Components require a `reward { combine = "weighted" }` aggregator.
                self.reward_ir = IRReward(continuous=None, event=None, components=components)
                raise ResolveError(
                    "named reward/suppress components require a top-level "
                    '`reward { combine = "weighted" }` aggregator block',
                    loc=components[0].loc,
                )
            # No top-level reward section. When named bundles exist,
            # `reward.continuous` / `reward.event` references in output resolve
            # against the bundles for their stream TYPE (see _resolve_reward_field);
            # the active bundle is bound per-block at eval time. The default reward
            # stays empty so blockless / muted phases emit nothing.
            self.reward_ir = IRReward(continuous=None, event=None, components=components)
            return
        fields = self._assignments_dict(self.reward_ast.body)
        cont_expr = fields.get("continuous")
        event_expr = fields.get("event")
        combine_expr = fields.get("combine")
        if combine_expr is not None:
            if not isinstance(combine_expr, A.StringLit) or combine_expr.value not in {
                "all", "any", "weighted",
            }:
                raise ResolveError(
                    'reward.combine must be "all", "any", or "weighted"',
                    loc=combine_expr.loc if hasattr(combine_expr, "loc") else None,
                )
            combine = combine_expr.value
        else:
            combine = "all"

        if combine == "weighted":
            if not components:
                raise ResolveError(
                    'reward.combine = "weighted" requires at least one named '
                    "reward/suppress component",
                    loc=self.reward_ast.loc,
                )
            self._check_positive_weight(components)
        elif components:
            raise ResolveError(
                'named reward/suppress components require `combine = "weighted"`',
                loc=self.reward_ast.loc,
            )

        if cont_expr is None and event_expr is None:
            raise ResolveError(
                "reward block must declare `continuous`, `event`, or both",
                loc=self.reward_ast.loc,
            )
        # Set reward_ir before resolving cont/event so reward.composite /
        # reward.<name> member access can see the components.
        self.reward_ir = IRReward(
            continuous=None, event=None, combine=combine, components=components,
            loc=self.reward_ast.loc,
        )
        check_names: tuple = ()
        if event_expr is not None:
            event_expr, check_names = self._strip_check_labels(event_expr, "the top-level reward")
        cont_ir = self._resolve_stream_expr(cont_expr) if cont_expr is not None else None
        event_ir = self._resolve_stream_expr(event_expr) if event_expr is not None else None
        if event_ir is not None and _expr_stream_type(event_ir) != EVENT_STREAM:
            raise ResolveError(
                f"reward.event must produce event_stream, got {_expr_stream_type(event_ir)}",
                loc=event_expr.loc if event_expr else None,
            )
        if event_ir is not None and not (
            isinstance(event_ir, IRCall) and event_ir.callee == "dwell"
        ):
            raise ResolveError("reward.event requires dwell(...) as its source", loc=event_expr.loc)
        self.reward_ir = IRReward(
            continuous=cont_ir, event=event_ir, combine=combine,
            components=components, check_names=check_names, loc=self.reward_ast.loc,
        )

    def _check_positive_weight(self, components: tuple) -> None:
        """At least one component weight must be capable of being > 0.

        Statically reject the case where every component's weight is a
        literal 0 or a control whose default is 0 and whose range upper
        bound is 0 (so it can never be tuned positive). When a weight is a
        control with a positive default or a positive range upper bound,
        treat it as potentially positive and accept. A runtime guard in the
        evaluator handles the dynamic all-zero case.
        """
        def max_weight(comp) -> float:
            w = comp.weight
            if w is None:
                return 1.0  # implicit weight 1.0
            if isinstance(w, IRNumberLit):
                return float(w.value)
            if isinstance(w, IRControlRef):
                ctrl = self.controls.get(w.target.split("/", 1)[-1])
                if ctrl is None:
                    return 1.0
                hi = ctrl.range_high
                default = ctrl.default
                if isinstance(hi, IRNumberLit):
                    return float(hi.value)
                if isinstance(default, IRNumberLit):
                    return float(default.value)
                return 1.0
            return 1.0

        if all(max_weight(c) <= 0.0 for c in components):
            raise ResolveError(
                "reward composite has no positive weight: at least one "
                "component must have a weight that can be > 0",
                loc=components[0].loc,
            )

    # -- Output -------------------------------------------------------------

    def _resolve_output(self) -> dict[str, IRExpr]:
        if self.output_ast is None:
            return {}
        out: dict[str, IRExpr] = {}
        for stmt in self.output_ast.body:
            if not isinstance(stmt, A.Assignment):
                raise ResolveError("output block only allows assignments", loc=stmt.loc)
            # Unknown channels are accepted with a warning emitted only
            # via the IR (the printer can show them). The spec calls
            # custom channels out-of-scope for v0.0; we don't reject.
            out[stmt.target] = self._resolve_stream_expr(stmt.value)
        return out

    def _resolve_feedback(self, output: dict[str, IRExpr]) -> IRFeedback | None:
        if self.feedback_ast is None:
            return None

        section = self.feedback_ast
        settings: dict[str, A.Expr] = {}
        entries: list[IRFeedbackEntry] = []
        names: set[str] = set()
        roles: set[str] = set()
        priorities: set[int] = set()

        def fields_of(body: tuple[A.Statement, ...], where: str) -> dict[str, A.Expr]:
            fields: dict[str, A.Expr] = {}
            for stmt in body:
                if not isinstance(stmt, A.Assignment):
                    raise ResolveError(f"{where} only allows assignments", loc=stmt.loc)
                if stmt.target in fields:
                    raise ResolveError(f"{where} declares {stmt.target!r} twice", loc=stmt.loc)
                fields[stmt.target] = stmt.value
            return fields

        def required_string(fields: dict[str, A.Expr], field: str, loc: Loc | None) -> str:
            expr = fields.get(field)
            if not isinstance(expr, A.StringLit) or not expr.value.strip():
                raise ResolveError(f"feedback {field} must be a nonempty string", loc=expr.loc if expr else loc)
            return expr.value

        def duration(fields: dict[str, A.Expr], field: str, loc: Loc | None) -> float:
            expr = fields.get(field)
            if not isinstance(expr, A.NumberLit) or expr.unit not in ("ms", "s", "min"):
                raise ResolveError(f"feedback {field} must be a duration", loc=expr.loc if expr else loc)
            value = _to_milliseconds(expr)
            if value < 0 or value > 60_000:
                raise ResolveError(f"feedback {field} must be between 0 and 60 s", loc=expr.loc)
            return value

        for stmt in section.body:
            if not isinstance(stmt, A.Assignment):
                raise ResolveError("feedback only allows assignments", loc=stmt.loc)
            if stmt.target in ("version", "external_background"):
                if stmt.target in settings:
                    raise ResolveError(f"feedback declares {stmt.target!r} twice", loc=stmt.loc)
                settings[stmt.target] = stmt.value
                continue
            if stmt.target in names:
                raise ResolveError(f"feedback duplicate entry {stmt.target!r}", loc=stmt.loc)
            names.add(stmt.target)
            block = stmt.value
            if not isinstance(block, A.BlockExpr) or block.name not in ("layer", "event"):
                raise ResolveError(f"feedback {stmt.target!r} must be a layer or event block", loc=stmt.loc)
            fields = fields_of(block.body, f"feedback {stmt.target!r}")
            common = {"output", "role", "label", "priority", "asset_role", "preview",
                      "suppress_on_inhibit", "suppress_on_mute", "reset_on_gap"}
            timing = {"attack", "release"} if block.name == "layer" else {"rearm", "min_interval"}
            extra = set(fields) - common - timing
            if extra:
                raise ResolveError(f"feedback {stmt.target!r} has unknown fields {sorted(extra)}", loc=block.loc)
            channel = required_string(fields, "output", block.loc)
            if channel not in output:
                raise ResolveError(f"feedback {stmt.target!r} references unknown output {channel!r}", loc=fields["output"].loc)
            channel_type = _expr_stream_type(output[channel])
            if block.name == "event" and channel_type != EVENT_STREAM:
                raise ResolveError(f"feedback {stmt.target!r} event requires event-stream output", loc=fields["output"].loc)
            if block.name == "layer" and not (
                channel_type == BOOLEAN_STREAM or channel_type == scalar_stream(DIMENSIONLESS)
            ):
                raise ResolveError(f"feedback {stmt.target!r} layer requires dimensionless or Boolean output", loc=fields["output"].loc)
            role = required_string(fields, "role", block.loc)
            label = required_string(fields, "label", block.loc)
            asset_role = required_string(fields, "asset_role", block.loc)
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", role):
                raise ResolveError("feedback role must be an identifier", loc=fields["role"].loc)
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", asset_role):
                raise ResolveError("feedback asset_role must be an identifier, not a path", loc=fields["asset_role"].loc)
            if role in roles:
                raise ResolveError(f"feedback duplicate role {role!r}", loc=fields["role"].loc)
            roles.add(role)
            priority_expr = fields.get("priority")
            if not isinstance(priority_expr, A.NumberLit) or priority_expr.unit is not None or not priority_expr.value.is_integer():
                raise ResolveError("feedback priority must be an integer", loc=priority_expr.loc if priority_expr else block.loc)
            priority = int(priority_expr.value)
            if priority in priorities:
                raise ResolveError(f"feedback duplicate priority {priority}", loc=priority_expr.loc)
            priorities.add(priority)
            for flag in ("preview", "suppress_on_inhibit", "suppress_on_mute", "reset_on_gap"):
                if flag not in fields:
                    raise ResolveError(f"feedback {stmt.target!r} needs {flag}", loc=block.loc)
            for field in timing:
                if field not in fields:
                    raise ResolveError(f"feedback {stmt.target!r} needs {field}", loc=block.loc)
            entries.append(IRFeedbackEntry(
                name=stmt.target, output=channel, kind=block.name, role=role, label=label,
                priority=priority, asset_role=asset_role,
                preview=self._bool_field(fields, "preview", default=False),
                suppress_on_inhibit=self._bool_field(fields, "suppress_on_inhibit", default=True),
                suppress_on_mute=self._bool_field(fields, "suppress_on_mute", default=True),
                reset_on_gap=self._bool_field(fields, "reset_on_gap", default=True),
                attack_ms=duration(fields, "attack", block.loc) if block.name == "layer" else None,
                release_ms=duration(fields, "release", block.loc) if block.name == "layer" else None,
                rearm_ms=duration(fields, "rearm", block.loc) if block.name == "event" else None,
                min_interval_ms=duration(fields, "min_interval", block.loc) if block.name == "event" else None,
            ))

        version = settings.get("version")
        if not isinstance(version, A.NumberLit) or version.value != 1 or version.unit is not None:
            raise ResolveError("feedback version must be 1", loc=version.loc if version else section.loc)
        if "external_background" not in settings:
            raise ResolveError("feedback needs external_background", loc=section.loc)
        if not entries:
            raise ResolveError("feedback needs at least one entry", loc=section.loc)
        return IRFeedback(
            version=1,
            external_background=self._bool_field(settings, "external_background", default=False),
            entries=tuple(entries),
        )

    # -- Session ------------------------------------------------------------

    def _resolve_session(self) -> IRSession:
        if self.session_ast is None:
            return IRSession(phases=())
        fields = self._assignments_dict(self.session_ast.body)
        extra = set(fields) - _SESSION_FIELDS
        if extra:
            raise ResolveError(
                f"session: unexpected field(s) {sorted(extra)}; allowed: "
                f"{', '.join(sorted(_SESSION_FIELDS))}.",
                loc=self.session_ast.loc,
            )
        phases_ast = fields.get("phases")
        if phases_ast is None:
            return IRSession(phases=(), loc=self.session_ast.loc)
        if not isinstance(phases_ast, A.Array):
            raise ResolveError("session.phases must be an array", loc=phases_ast.loc)
        phases: list[IRPhase] = []
        generated: list[IRPhase] = []
        for elt in phases_ast.elements:
            if isinstance(elt, A.BlockExpr) and elt.name == "repeat":
                expanded = self._expand_repeat(elt)
                phases.extend(expanded)
                generated.extend(expanded)
            else:
                phases.append(self._resolve_phase(elt))
        # A literal protocol may repeat a phase name (nothing has ever
        # refused it), but a name `repeat` generated must be unique: hosts
        # address phases by name, and `block2` meaning two different phases
        # would make "the second block" ambiguous.
        names = [p.name for p in phases]
        for ph in generated:
            if names.count(ph.name) > 1:
                raise ResolveError(
                    f'session: phase name "{ph.name}" is generated by `repeat` and '
                    "is also used by another phase; rename one of them",
                    loc=ph.loc,
                )
        return IRSession(phases=tuple(phases), loc=self.session_ast.loc)

    def _expand_repeat(self, elt: A.BlockExpr) -> list[IRPhase]:
        """Expand `repeat { count; phase; rest? }` into literal phases.

        `phase` is repeated `count` times, numbered `<name>1`, `<name>2`, ...;
        `rest`, when given, follows every repetition but the last, numbered the
        same way. The result is an ordinary flat phase list, so every check
        that reads `session.phases` (seed windows, reseed, staging) sees
        exactly what will run.
        """
        fields = self._assignments_dict(elt.body)
        extra = set(fields) - _REPEAT_FIELDS
        if extra:
            raise ResolveError(
                f"repeat: unexpected field(s) {sorted(extra)}; allowed: "
                f"{', '.join(sorted(_REPEAT_FIELDS))}.",
                loc=elt.loc,
            )
        if "count" not in fields:
            raise ResolveError("repeat needs a `count` (a number control or a whole number)",
                               loc=elt.loc)
        if "phase" not in fields:
            raise ResolveError("repeat needs a `phase = phase { ... }` to repeat", loc=elt.loc)
        for key in ("phase", "rest"):
            sub = fields.get(key)
            if sub is not None and not (isinstance(sub, A.BlockExpr) and sub.name == "phase"):
                raise ResolveError(f"repeat.{key} must be a `phase {{ ... }}` block",
                                   loc=sub.loc)
        count = self._repeat_count(fields["count"])
        block = self._resolve_phase(fields["phase"])
        rest = self._resolve_phase(fields["rest"]) if "rest" in fields else None
        out: list[IRPhase] = []
        for i in range(1, count + 1):
            out.append(replace(block, name=f"{block.name}{i}"))
            if rest is not None and i < count:
                out.append(replace(rest, name=f"{rest.name}{i}"))
        return out

    def _repeat_count(self, expr: A.Expr) -> int:
        """`repeat.count`: a whole-number literal or a compile-time `number` control."""
        bad = "repeat.count must be a whole number of at least 1"
        if isinstance(expr, A.NumberLit) and expr.unit is None:
            value = float(expr.value)
            if value < 1 or not value.is_integer():
                raise ResolveError(f"{bad} (got {expr.value:g})", loc=expr.loc)
            return int(value)
        if not isinstance(expr, A.NameRef):
            raise ResolveError(f"{bad}, or name a number control", loc=expr.loc)
        ctrl = self._compile_time_control(expr, "repeat.count", "number")
        value = (float(ctrl.default.value) if isinstance(ctrl.default, IRNumberLit)
                 else None)
        if value is None or value < 1 or not value.is_integer():
            if expr.name in self.settings:
                raise CompileSettingError([SettingIssue(
                    expr.name, "wrong_type",
                    f"setting {expr.name!r} sets a repeat count, so it must be a "
                    f"whole number of at least 1 (got {self.settings[expr.name]!r})",
                )])
            raise ResolveError(
                f"{bad}: control {expr.name!r} defaults to "
                f"{'nothing' if value is None else f'{value:g}'}",
                loc=expr.loc,
            )
        return int(value)

    def _compile_time_control(self, ref: A.NameRef, slot: str, kind: str) -> IRControl:
        """The control a session slot names, checked to be `kind` and fixed
        when compiled. Session shape is settled before the session runs; a
        live control could be moved mid-session to a value the compiled phase
        list does not reflect."""
        ctrl = self.controls.get(ref.name)
        if ctrl is None:
            raise ResolveError(
                f"{slot} = {ref.name}: {ref.name!r} does not name a declared control",
                loc=ref.loc,
            )
        if ctrl.type_kind != kind:
            raise ResolveError(
                f"{slot} must name a {kind} control; {ref.name!r} is a "
                f"{ctrl.type_kind} control",
                loc=ref.loc,
            )
        if ctrl.live_tunable:
            raise ResolveError(
                f"{slot} names {ref.name!r}, which is live_tunable; session length "
                "is fixed when the protocol is compiled, so the control must not be "
                "live_tunable",
                loc=ref.loc,
            )
        return ctrl

    def _resolve_phase(self, elt: A.Expr) -> IRPhase:
        if not isinstance(elt, A.BlockExpr) or elt.name != "phase":
            raise ResolveError(
                "session.phases entries must be `phase { ... }` or `repeat { ... }` blocks",
                loc=elt.loc,
            )
        phase_fields = self._assignments_dict(elt.body)
        name_expr = phase_fields.get("name")
        if name_expr is None:
            raise ResolveError("session phase needs a `name` field", loc=elt.loc)
        if not isinstance(name_expr, A.StringLit):
            raise ResolveError("phase.name must be a string", loc=name_expr.loc)
        extra = set(phase_fields) - _PHASE_FIELDS
        if extra:
            # A phase cannot bind a parameter (no `set`, no per-phase control
            # override), so a schedule written in the obvious place used to
            # compile clean and run every step identically. Reject it, as
            # `_resolve_block` and the reward-bundle resolver already do.
            raise ResolveError(
                f'phase "{name_expr.value}": unexpected field(s) {sorted(extra)}; '
                f"allowed: {', '.join(sorted(_PHASE_FIELDS))}.",
                loc=elt.loc,
            )
        mode = self._resolve_phase_mode(phase_fields.get("mode"))
        block = self._resolve_phase_block(phase_fields.get("block"))
        duration_ms = self._resolve_phase_duration(phase_fields.get("duration"), mode, elt)
        output_muted = self._bool_field(phase_fields, "output_muted", default=False)
        return IRPhase(
            name=name_expr.value,
            duration_ms=duration_ms,
            output_muted=output_muted,
            mode=mode,
            block=block,
            loc=elt.loc,
        )

    def _resolve_phase_mode(self, mode_expr: A.Expr | None) -> str:
        if mode_expr is None:
            return "timed"
        if isinstance(mode_expr, A.NameRef):
            value = mode_expr.name
        elif isinstance(mode_expr, A.StringLit):
            value = mode_expr.value
        else:
            raise ResolveError(
                "phase.mode must be a bare identifier or string literal",
                loc=mode_expr.loc,
            )
        if value not in _PHASE_MODES:
            raise ResolveError(
                'phase.mode must be "timed", "open", or "timed_with_floor"',
                loc=mode_expr.loc,
            )
        return value

    def _resolve_phase_block(self, block_expr: A.Expr | None) -> str | None:
        if block_expr is None:
            return None
        if isinstance(block_expr, A.StringLit):
            return block_expr.value
        raise ResolveError(
            'phase.block must be a quoted string naming a block (e.g. block = "beta_up")',
            loc=block_expr.loc,
        )

    def _resolve_phase_duration(
        self, duration_expr: A.Expr | None, mode: str, elt: A.Expr
    ) -> float:
        if isinstance(duration_expr, A.NameRef):
            ctrl = self._compile_time_control(duration_expr, "phase.duration", "duration")
            if not isinstance(ctrl.default, IRNumberLit):
                raise ResolveError(
                    f"phase.duration names {duration_expr.name!r}, which has no "
                    "numeric default",
                    loc=duration_expr.loc,
                )
            return _to_milliseconds(ctrl.default)
        if duration_expr is not None:
            if not isinstance(duration_expr, A.NumberLit) or duration_expr.unit not in ("ms", "s", "min"):
                raise ResolveError(
                    "phase.duration must be a numeric literal in ms/s/min, or name a "
                    "duration control that is not live_tunable",
                    loc=duration_expr.loc,
                )
            return _to_milliseconds(duration_expr)
        if mode != "open":
            raise ResolveError(
                "session phase needs a `duration` field (omit only when mode = open)",
                loc=elt.loc,
            )
        return 0.0

    # -- Expression resolution ---------------------------------------------

    def _resolve_value_expr(self, expr: A.Expr) -> IRExpr:
        """Resolve an expression in *value* context — no stream refs expected.

        Used for meta fields, control defaults, range bounds, etc.
        """
        if isinstance(expr, A.Labeled):
            raise ResolveError(
                f'`as "{expr.label}"` names a reward check and is only allowed on an '
                "element of a reward dwell's all_of([...])/any_of([...]) list",
                loc=expr.loc,
            )
        if isinstance(expr, A.NumberLit):
            return IRNumberLit(value=expr.value, dims=unit_dims(expr.unit), unit=expr.unit, loc=expr.loc)
        if isinstance(expr, A.StringLit):
            return IRStringLit(value=expr.value, loc=expr.loc)
        if isinstance(expr, A.BoolLit):
            return IRBoolLit(value=expr.value, loc=expr.loc)
        if isinstance(expr, A.Array):
            return IRArray(
                elements=tuple(self._resolve_value_expr(e) for e in expr.elements),
                loc=expr.loc,
            )
        if isinstance(expr, A.Tuple):
            return IRTuple(
                elements=tuple(self._resolve_value_expr(e) for e in expr.elements),
                loc=expr.loc,
            )
        if isinstance(expr, A.BlockExpr):
            inner: dict[str, IRExpr] = {}
            for s in expr.body:
                if isinstance(s, A.Assignment):
                    inner[s.target] = self._resolve_value_expr(s.value)
            return IRBlockExpr(kind=expr.name, fields=inner, loc=expr.loc)
        if isinstance(expr, A.NameRef):
            # In value context a bare name is unusual; some control
            # bodies reference other controls. Best-effort: treat as a
            # control ref or error.
            if expr.name in self.controls:
                self._refuse_bare_switch(expr)
                return IRControlRef(
                    target=f"control/{expr.name}",
                    dims=self.controls[expr.name].dims,
                    loc=expr.loc,
                )
            raise ResolveError(
                f"unknown identifier {expr.name!r} in value context",
                loc=expr.loc,
            )
        # Fall through: try stream-expression resolution. Some value
        # contexts (like control defaults) accept arithmetic.
        return self._resolve_stream_expr(expr)

    def _resolve_stream_expr(self, expr: A.Expr) -> IRExpr:
        """Resolve an expression in *stream-producing* context.

        String literals that match a known name resolve to references;
        otherwise they're string values (which is fine in some sub-
        positions but produces a type error if a stream was expected).
        """
        expr = self._fold_mode_conditionals(expr)
        if isinstance(expr, A.Labeled):
            raise ResolveError(
                f'`as "{expr.label}"` names a reward check and is only allowed on an '
                "element of a reward dwell's all_of([...])/any_of([...]) list",
                loc=expr.loc,
            )
        if isinstance(expr, A.NumberLit):
            return IRNumberLit(value=expr.value, dims=unit_dims(expr.unit), unit=expr.unit, loc=expr.loc)
        if isinstance(expr, A.BoolLit):
            return IRBoolLit(value=expr.value, loc=expr.loc)
        if isinstance(expr, A.StringLit):
            return self._resolve_string_as_reference(expr)
        if isinstance(expr, A.NameRef):
            return self._resolve_name_ref(expr)
        if isinstance(expr, A.Call):
            return self._resolve_call(expr)
        if isinstance(expr, A.Array):
            return IRArray(
                elements=tuple(self._resolve_stream_expr(e) for e in expr.elements),
                loc=expr.loc,
            )
        if isinstance(expr, A.Tuple):
            return IRTuple(
                elements=tuple(self._resolve_stream_expr(e) for e in expr.elements),
                loc=expr.loc,
            )
        if isinstance(expr, A.BinaryOp):
            return self._resolve_binary(expr)
        if isinstance(expr, A.Conditional):
            return self._resolve_conditional(expr)
        if isinstance(expr, A.MemberAccess):
            return self._resolve_member_access(expr)
        if isinstance(expr, A.BlockExpr):
            inner: dict[str, IRExpr] = {}
            for s in expr.body:
                if isinstance(s, A.Assignment):
                    inner[s.target] = self._resolve_value_expr(s.value)
            return IRBlockExpr(kind=expr.name, fields=inner, loc=expr.loc)
        raise ResolveError(
            f"unhandled expression type {type(expr).__name__}",
            loc=getattr(expr, "loc", None),
        )

    def _resolve_string_as_reference(self, expr: A.StringLit) -> IRExpr:
        """Classify a string-lit per SPEC §5.4 — reference vs value."""
        name = expr.value
        if name in self.inputs:
            return IRStreamRef(
                target=f"input/{name}",
                stream_type=self.inputs[name].stream_type,
                loc=expr.loc,
            )
        if name in self.derives:
            return IRStreamRef(
                target=f"derive/{name}",
                stream_type=self.derives[name].stream_type,
                loc=expr.loc,
            )
        if name in self.thresholds:
            return IRThresholdRef(
                target=f"threshold/{name}",
                stream_type=self.thresholds[name].stream_type,
                loc=expr.loc,
            )
        return IRStringLit(value=name, loc=expr.loc)

    def _resolve_name_ref(self, expr: A.NameRef) -> IRExpr:
        if expr.name == "reward":
            # Without an immediate member-access this is half-formed;
            # but the parent MemberAccess handler is what usually drives
            # this. Return a sentinel that the caller adapts.
            return _RewardSentinel(loc=expr.loc)
        if expr.name in self.controls:
            self._refuse_bare_switch(expr)
            return IRControlRef(
                target=f"control/{expr.name}",
                dims=self.controls[expr.name].dims,
                loc=expr.loc,
            )
        raise ResolveError(
            f"unknown identifier {expr.name!r}",
            loc=expr.loc,
        )

    # -- Switches and control expressions (SPEC §4.9.6) ---------------------

    def _is_switch_ref(self, expr) -> bool:
        return (
            isinstance(expr, A.NameRef)
            and expr.name in self.controls
            and self.controls[expr.name].type_kind == "boolean"
        )

    def _refuse_bare_switch(self, expr: A.NameRef) -> None:
        """A boolean control reached anywhere but a switch condition."""
        if self._is_switch_ref(expr):
            raise ResolveError(
                f"boolean control {expr.name!r} is used as a value: {_SWITCH_USE}. "
                "It cannot be an arithmetic operand, a comparison operand or a "
                "call argument on its own (it is not the number 0 or 1)",
                loc=expr.loc,
            )

    def _refuse_switch_constructor(self, expr, owner: str) -> None:
        """`sw ? absolute(..) : percentile(..)` where a constructor belongs."""
        if isinstance(expr, A.Conditional) and self._is_switch_ref(expr.cond):
            raise ResolveError(
                f"{owner}: switch {expr.cond.name!r} chooses between constructor "
                f"calls, but {_SWITCH_USE}; {_SWITCH_NEEDS_MODE}. A switch can "
                "choose a value inside one constructor instead, e.g. "
                f"`absolute(value: {expr.cond.name} ? limit : 1000000000 uV)`",
                loc=expr.loc,
            )

    def _resolve_switch(self, expr: A.Conditional) -> IRSwitch:
        """`sw ? a : b` with `sw` a boolean control: both branches must be
        control expressions of the same dimensions."""
        name = expr.cond.name
        then_ = self._resolve_control_expr(expr.then_branch, name)
        else_ = self._resolve_control_expr(expr.else_branch, name)
        td, ed = _control_expr_dims(then_), _control_expr_dims(else_)
        if not dims_compatible_for_add(td, ed):
            raise ResolveError(
                f"switch {name!r} chooses between {td} and {ed}; both branches "
                "must have the same dimensions (write the unit on a bare number, "
                "e.g. `1000000000 uV`)",
                loc=expr.loc,
            )
        return IRSwitch(
            cond=IRControlRef(target=f"control/{name}", dims=DIMENSIONLESS, loc=expr.cond.loc),
            then_branch=then_,
            else_branch=else_,
            stream_type=scalar_stream(td),
            loc=expr.loc,
        )

    def _resolve_control_expr(self, expr, switch: str) -> IRExpr:
        """One branch of a switch: number literals, numeric controls,
        `+ - * /` and nested switch conditionals, and nothing else."""
        expr = self._fold_mode_conditionals(expr)
        what = None
        if isinstance(expr, A.NumberLit):
            return IRNumberLit(value=expr.value, dims=unit_dims(expr.unit),
                               unit=expr.unit, loc=expr.loc)
        if isinstance(expr, A.NameRef):
            ctrl = self.controls.get(expr.name)
            if ctrl is None:
                raise ResolveError(f"unknown identifier {expr.name!r}", loc=expr.loc)
            if ctrl.type_kind in _NUMERIC_CONTROL_KINDS:
                return IRControlRef(target=f"control/{expr.name}", dims=ctrl.dims,
                                    loc=expr.loc)
            what = f"the {ctrl.type_kind} control {expr.name!r}"
        elif isinstance(expr, A.BinaryOp):
            if expr.op in ("+", "-", "*", "/"):
                left = self._resolve_control_expr(expr.left, switch)
                right = self._resolve_control_expr(expr.right, switch)
                result_type = _binop_type(expr.op, left, right, expr.loc)
                folded = _fold_arithmetic(expr.op, left, right, result_type, expr.loc)
                if folded is not None:
                    return folded
                return IRBinaryOp(op=expr.op, left=left, right=right,
                                  stream_type=result_type, loc=expr.loc)
            what = f"a comparison (`{expr.op}`)"
        elif isinstance(expr, A.Conditional):
            if self._is_switch_ref(expr.cond):
                return self._resolve_switch(expr)
            what = "a run-time condition that is not a switch"
        elif isinstance(expr, A.StringLit):
            what = f"the stream or name {expr.value!r}"
        elif isinstance(expr, A.Call):
            raise ResolveError(
                f"switch {switch!r} chooses a call to {expr.callee}(...), but "
                f"{_SWITCH_USE}; {_SWITCH_NEEDS_MODE}",
                loc=expr.loc,
            )
        elif isinstance(expr, A.MemberAccess):
            what = "a reward field"
        elif isinstance(expr, A.BoolLit):
            what = "a boolean literal"
        else:
            what = f"a {type(expr).__name__}"
        raise ResolveError(
            f"switch {switch!r} chooses {what}, but {_SWITCH_USE}. A switch "
            "cannot choose between streams, thresholds or reward fields",
            loc=getattr(expr, "loc", None),
        )

    def _resolve_member_access(self, expr: A.MemberAccess) -> IRExpr:
        # Special-case reward fields: `reward.continuous`, `reward.event`,
        # `reward.event.holds`.
        path = _collect_member_path(expr)
        if path is not None and path[0] == "reward":
            return self._resolve_reward_field(path[1:], expr.loc)
        if path is not None and path[0] == "amp":
            return self._resolve_amp_field(path[1:], expr.loc)
        raise ResolveError(
            "member access is only supported on `reward` (e.g. `reward.event.holds`) "
            "and `amp` (e.g. `amp.reference`)",
            loc=expr.loc,
        )

    def _resolve_amp_field(self, parts: tuple[str, ...], loc: Loc | None) -> IRExpr:
        member = ".".join(("amp",) + parts)
        if len(parts) != 1 or parts[0] not in _AMP_ALLOWED_FIELDS:
            raise ResolveError(
                f"{member!r} is not an exposed amp field; "
                f"allowed: {', '.join(_AMP_ALLOWED_FIELDS)}",
                loc=loc,
            )
        if self.amp is None:
            raise ResolveError(
                f"{member!r} requires an amp profile, but resolve() was called "
                f"with amp=None",
                loc=loc,
            )
        value = getattr(self.amp, parts[0])
        if value is None:
            raise ResolveError(
                f"amp profile {self.amp.model!r} declares no {parts[0]!r}",
                loc=loc,
            )
        return IRStringLit(value=value, loc=loc)

    def _bundle_field_expr(self, field: str) -> IRExpr | None:
        """Return a representative declared bundle's `continuous`/`event` expr,
        used only to type `reward.*` references when no top-level reward declares
        the field. Runtime bundle SELECTION is per active block (evaluator)."""
        for bundle in self._reward_bundles.values():
            expr = getattr(bundle, field)
            if expr is not None:
                return expr
        return None

    def _resolve_reward_field(self, parts: tuple[str, ...], loc: Loc | None) -> IRRewardField:
        if self.reward_ir is None:
            raise ResolveError(
                "`reward.*` referenced before reward is declared",
                loc=loc,
            )
        if parts == ("continuous",):
            cont_expr = self.reward_ir.continuous or self._bundle_field_expr("continuous")
            if cont_expr is None:
                raise ResolveError("reward.continuous is not declared in this protocol", loc=loc)
            return IRRewardField(
                field_path="continuous",
                stream_type=_expr_stream_type(cont_expr),
                loc=loc,
            )
        if parts == ("event",):
            if self.reward_ir.event is None and self._bundle_field_expr("event") is None:
                raise ResolveError("reward.event is not declared in this protocol", loc=loc)
            return IRRewardField(field_path="event", stream_type=EVENT_STREAM, loc=loc)
        if parts == ("event", "holds"):
            if self.reward_ir.event is None and self._bundle_field_expr("event") is None:
                raise ResolveError("reward.event is not declared in this protocol", loc=loc)
            return IRRewardField(field_path="event.holds", stream_type=BOOLEAN_STREAM, loc=loc)
        if parts == ("composite",):
            if not self.reward_ir.components and self.reward_ir.combine != "weighted":
                raise ResolveError(
                    "reward.composite is only available with named components "
                    'and combine = "weighted"',
                    loc=loc,
                )
            return IRRewardField(
                field_path="composite",
                stream_type=scalar_stream(DIMENSIONLESS),
                loc=loc,
            )
        if len(parts) == 2 and parts[1] == "signal":
            comp_names = {c.name for c in self.reward_ir.components}
            if parts[0] not in comp_names:
                raise ResolveError(
                    f"unknown reward component {parts[0]!r}; "
                    f"declared components: {sorted(comp_names)}",
                    loc=loc,
                )
            return IRRewardField(
                field_path=f"{parts[0]}.signal",
                stream_type=scalar_stream(DIMENSIONLESS),
                loc=loc,
            )
        raise ResolveError(
            f"unknown reward field path {'.'.join(parts)!r}",
            loc=loc,
        )

    def _resolve_binary(self, expr: A.BinaryOp) -> IRExpr:
        left = self._resolve_stream_expr(expr.left)
        right = self._resolve_stream_expr(expr.right)
        result_type = _binop_type(expr.op, left, right, expr.loc)
        folded = _fold_arithmetic(expr.op, left, right, result_type, expr.loc)
        if folded is not None:
            return folded
        return IRBinaryOp(op=expr.op, left=left, right=right, stream_type=result_type, loc=expr.loc)

    def _resolve_conditional(self, expr: A.Conditional) -> IRConditional:
        if self._is_switch_ref(expr.cond):
            return self._resolve_switch(expr)
        cond = self._resolve_stream_expr(expr.cond)
        cond_type = _expr_stream_type(cond)
        if cond_type != BOOLEAN_STREAM and not (
            isinstance(cond, IRRewardField) and cond.stream_type == BOOLEAN_STREAM
        ):
            # `reward.event.holds` is boolean; everything else must
            # produce a boolean stream too.
            if cond_type.value_kind != "boolean":
                raise ResolveError(
                    f"ternary condition must produce a boolean stream, got {cond_type}",
                    loc=expr.cond.loc,
                )
        then_ = self._resolve_stream_expr(expr.then_branch)
        else_ = self._resolve_stream_expr(expr.else_branch)
        # Result type = then_'s type (assume both branches compatible).
        return IRConditional(
            cond=cond,
            then_branch=then_,
            else_branch=else_,
            stream_type=_expr_stream_type(then_),
            loc=expr.loc,
        )

    def _resolve_call(
        self,
        call: A.Call,
        *,
        _stream_input_hint: StreamType | None = None,
    ) -> IRCall:
        """Resolve a primitive (or custom-primitive) call.

        `_stream_input_hint` is used for pipeline staging and inhibit
        threshold construction — situations where the input stream
        isn't visible from the call's arg list alone.
        """
        spec = P.lookup(call.callee)
        # Resolve args first (children).
        resolved_args: list[IRArg] = []
        for arg in call.args:
            resolved_value = self._resolve_stream_expr(arg.value)
            resolved_args.append(IRArg(name=arg.name, value=resolved_value, loc=arg.loc))

        if spec is None:
            # Custom primitive?
            if call.callee in self.customs:
                # Custom primitives are untyped for now — Phase 0b
                # doesn't parse the type string. Treat as a scalar
                # voltage stream by default.
                output_type = scalar_stream(VOLTAGE)
                return IRCall(
                    callee=call.callee,
                    primitive=None,
                    args=tuple(resolved_args),
                    stream_type=output_type,
                    loc=call.loc,
                )
            raise ResolveError(
                f"unknown primitive {call.callee!r} (not in stdlib or `custom` decls)",
                loc=call.loc,
            )

        # Canonicalize coherence's positional stream inputs to named args, so
        # `coherence("a","b", …)` resolves to the same IR as the named form
        # `coherence(input_a:"a", input_b:"b", …)`. Coherence is the one stdlib
        # primitive that takes two *explicit* stream inputs, and every
        # downstream consumer identifies them by name — the push-mode classifier
        # (`_DYNAMIC_ARG_KEYS["coherence"] = ("input_a","input_b")`), the IR-JSON
        # coherence-coeff emitter, and the Rust core. Without this, a positional
        # call resolves fine but is unrunnable in live/push mode on BOTH backends
        # (Python: CoherenceImpl.step missing x_a/x_b; Rust: missing baked coeffs).
        if call.callee == "coherence":
            sig = _pick_signature(spec, resolved_args, call.loc)
            named_present = {a.name for a in resolved_args if a.name}
            pos_names = iter(
                p.name
                for p in sig.params
                if p.name not in named_present and p.name != "__input__"
            )
            resolved_args = [
                a
                if a.name is not None
                else IRArg(name=next(pos_names, None), value=a.value, loc=a.loc)
                for a in resolved_args
            ]

        # Resolve output type using the matching signature.
        sig, arg_map = _build_arg_map(spec, resolved_args, _stream_input_hint, call.loc)
        output_type = _output_type(sig, arg_map, call.loc)

        if call.callee == "dwell_rearm":
            rearm = next((a.value for a in resolved_args if a.name == "rearm"), None)
            if not isinstance(rearm, IRNumberLit):
                raise ResolveError("dwell_rearm rearm must be a fixed duration", loc=call.loc)
            if rearm.value <= 0:
                raise ResolveError("dwell_rearm rearm must be positive", loc=call.loc)
            duration = next((a.value for a in resolved_args if a.name == "duration"), None)
            if isinstance(duration, IRNumberLit) and duration.value <= 0:
                raise ResolveError("dwell_rearm duration must be positive", loc=call.loc)

        if call.callee in _TOLERANT_HOLDS:
            self._validate_hold_tolerance(call, resolved_args)

        # Per-primitive validation of `kind`-style enumerated string args.
        _validate_kind_args(spec, resolved_args, call.loc)
        # Dimension-check the slots that compare a value against a signal.
        _validate_arg_dims(spec, arg_map, call.loc, _stream_input_hint)
        # Arithmetic on controls in an argument, and the unit of a band slot.
        _validate_control_arithmetic(spec, resolved_args, call.loc)
        _validate_frequency_args(spec, resolved_args, call.loc)
        # Nyquist, before anything is emitted (was evaluator-construction only).
        self._validate_band_nyquist(spec, resolved_args, call.loc)
        # `coherence`: a band too narrow to average, same stage, same reason.
        self._validate_coherence_bins(spec, resolved_args, call.loc)

        # Account budget.
        self._state_kb += spec.budget.state_kb
        self._worst_case_us += spec.budget.worst_case_us

        return IRCall(
            callee=call.callee,
            primitive=spec,
            args=tuple(resolved_args),
            stream_type=output_type,
            loc=call.loc,
        )

    def _validate_hold_tolerance(self, call: A.Call, args: list[IRArg]) -> None:
        """Refuse a `tolerance` the engines could not honour as written.

        Two refusals. First, `tolerance` is a fixed duration literal: a
        control-bound one makes the IR version gate unknowable at emit time,
        and `update_control` on these implementations calls `reset()`, which
        would zero a streak mid-dip. It follows `dwell_rearm`'s `rearm`
        rather than `dwell`'s `duration` for that reason.

        Second, a tolerance at or above the duration makes a hold that never
        drops once satisfied: every dip long enough to end the hold is also
        long enough to have been forgiven first, so `holds` latches true for
        the rest of the session.
        """
        tolerance = next((a.value for a in args if a.name == "tolerance"), None)
        if tolerance is None:
            return
        if not isinstance(tolerance, IRNumberLit) or tolerance.unit not in _TIME_UNITS:
            raise ResolveError(
                f"{call.callee} tolerance must be a fixed duration with a time "
                f"unit, e.g. `tolerance: 100 ms`",
                loc=call.loc,
            )
        if tolerance.value < 0:
            raise ResolveError(
                f"{call.callee} tolerance must not be negative", loc=call.loc
            )
        duration = next((a.value for a in args if a.name == "duration"), None)
        # When `duration` binds a control its value is not knowable here — the
        # host may retune it mid-session — so the comparison is skipped rather
        # than guessed at against the control's default.
        if not isinstance(duration, IRNumberLit) or duration.unit not in _TIME_UNITS:
            return
        if _to_milliseconds(tolerance) >= _to_milliseconds(duration):
            raise ResolveError(
                f"{call.callee} tolerance ({tolerance.value:g} {tolerance.unit}) "
                f"must be shorter than duration "
                f"({duration.value:g} {duration.unit}): a hold that forgives its "
                f"own duration never drops once satisfied",
                loc=call.loc,
            )

    def _validate_band_nyquist(self, spec: P.PrimitiveSpec, args: list[IRArg],
                               loc: Loc | None) -> None:
        """Reject a band edge at or above Nyquist, at resolve time.

        `BandpassImpl` and `CoherenceImpl` already raise on this, but only when
        the evaluator is constructed — so `bandpass(band: (20 Hz, 450 Hz))`
        against a 250 Hz amp used to parse, resolve, type-check and emit
        IR-JSON before failing. The resolver knows the chosen rate before any
        derive is resolved, so it can say so first. The impl-level checks stay
        as a backstop for hosts that build an evaluator at some other rate.
        """
        fs = self.sample_rate_chosen_hz
        if fs is None or spec.name not in _NYQUIST_CHECKED:
            return
        nyq = fs / 2.0

        defaults: dict[str, float] | None = None

        def _hz(expr: IRExpr) -> float | None:
            """The value of a frequency expression, or None if it is not one.

            A literal is its own value. A frequency control, or arithmetic on
            one (`alpha_peak * 2`), is read at the declared defaults — which
            already hold any compile-time `settings` — because that is the
            value the coefficients are designed from: a band is fixed when
            the protocol is compiled, and no run-time `set_control` moves it.
            """
            nonlocal defaults
            if isinstance(expr, IRNumberLit) and expr.dims == FREQUENCY:
                return float(expr.value)
            if (
                expr is not None
                and not isinstance(expr, IRNumberLit)
                and is_control_expr(expr)
                and _control_expr_dims(expr) == FREQUENCY
            ):
                if defaults is None:
                    defaults = self._control_default_values()
                try:
                    return _evaluate_control_expr(expr, defaults)
                except KeyError:
                    return None     # a control with no numeric default yet
            return None

        def _complain(edge: float, what: str) -> None:
            raise ResolveError(
                f"{spec.name}: {what} {edge:g} Hz is at or above the Nyquist "
                f"frequency ({nyq:g} Hz) for this protocol's {fs:g} Hz sample "
                f"rate; raise `requires.sample_rate` or lower the band",
                loc=loc,
            )

        named = {a.name: a.value for a in args if a.name is not None}
        positional = [a.value for a in args if a.name is None]

        # `band: (low Hz, high Hz)` — also accepted positionally by bandpass.
        band = named.get("band")
        if band is None:
            band = next((p for p in positional if isinstance(p, IRTuple)), None)
        if isinstance(band, IRTuple) and len(band.elements) == 2:
            for edge, what in zip(band.elements, ("band low edge", "band high edge")):
                hz = _hz(edge)
                if hz is not None and hz >= nyq:
                    _complain(hz, what)

        # `center: f, bandwidth: w` — the implied high edge is center + w/2.
        center, bandwidth = _hz(named.get("center")), _hz(named.get("bandwidth"))
        if center is not None:
            high = center + (bandwidth / 2.0 if bandwidth is not None else 0.0)
            if high >= nyq:
                _complain(high, "implied band high edge")

    def _control_default_values(self) -> dict[str, float]:
        """Each numeric control's declared default by canonical target, and
        each switch's position as 1.0/0.0 — what a control expression is
        evaluated against at resolve time. Durations are in milliseconds, the
        unit a duration control's value is held in (`eval_.control_defaults`,
        which this mirrors for the controls resolved so far)."""
        out: dict[str, float] = {}
        for name, ctrl in self.controls.items():
            default = ctrl.default
            if isinstance(default, IRNumberLit):
                out[f"control/{name}"] = (
                    _to_milliseconds(default) if default.unit in _TIME_UNITS
                    else float(default.value)
                )
            elif isinstance(default, IRBoolLit):
                out[f"control/{name}"] = 1.0 if default.value else 0.0
        return out

    def _validate_coherence_bins(self, spec: P.PrimitiveSpec, args: list[IRArg],
                                 loc: Loc | None) -> None:
        """Refuse a `coherence` band too narrow to average, at resolve time.

        `coherence()` averages the Welch bins that fall inside the band. The
        segment length is derived from the band so at least
        `MIN_BINS_IN_BAND` land there — but that needs a window long enough
        to hold two such segments, and when it is not, the honest answer is
        an error. The alternative is what used to happen: a band holding one
        bin (or none, which returned exactly 0.0, indistinguishable from "no
        coupling") reported as a band average.

        The impl raises on this too, but only once an evaluator is built, so
        a protocol would resolve, type-check and emit IR-JSON first. This
        check is the one an author sees. Imported lazily because the
        resolver otherwise pulls in no NumPy/SciPy.
        """
        if spec.name != "coherence":
            return
        fs = self.sample_rate_chosen_hz
        if fs is None:
            return

        from .primitive_impls import (
            MIN_BINS_IN_BAND,
            coherence_bins_in_band,
            coherence_default_window_ms,
            coherence_nperseg,
        )

        named = {a.name: a.value for a in args if a.name is not None}
        band = named.get("band")
        if not (isinstance(band, IRTuple) and len(band.elements) == 2):
            return
        edges = []
        for e in band.elements:
            if not (isinstance(e, IRNumberLit) and e.dims == FREQUENCY):
                return  # a control ref or expression — nothing static to check
            edges.append(float(e.value))
        low, high = edges
        if not 0 <= low < high:
            return  # a different complaint; `_validate_band_nyquist` owns it

        window = named.get("window")
        if window is None:
            # Omitted: the impl's own band-derived default, which is never
            # short enough to trip this check. Computed through the same
            # helper so the two cannot drift apart.
            window_ms = coherence_default_window_ms((low, high), fs)
        elif isinstance(window, IRNumberLit) and window.dims == TIME:
            scale = {"ms": 1.0, "s": 1000.0, "min": 60_000.0}.get(window.unit)
            if scale is None:
                return  # an unrecognised duration unit; not this check's call
            window_ms = window.value * scale
        else:
            return  # a control ref or expression — nothing static to check

        nperseg = coherence_nperseg((low, high), fs)
        n_bins = len(coherence_bins_in_band((low, high), fs, nperseg))
        window_samples = max(1, int(round(window_ms / 1000.0 * fs)))
        if window_samples >= nperseg * 2 and n_bins >= MIN_BINS_IN_BAND:
            return

        seg_ms = nperseg / fs * 1000.0
        min_window_ms = 2 * seg_ms
        # The band width whose derived segment would fit twice in this
        # window. Only worth suggesting when the window could hold two
        # segments at all, which the 250 ms floor also bounds.
        widest_band_hz = 2.0 * MIN_BINS_IN_BAND * fs / window_samples
        can_widen = window_samples >= 2 * coherence_nperseg((0.0, fs / 2.0), fs)
        way_out = (
            f"Lengthen `window` to {min_window_ms:.0f} ms or more"
            + (
                f", or widen `band` to at least {widest_band_hz:.3g} Hz so the "
                f"existing window resolves it"
                if can_widen
                else ""
            )
        )
        raise ResolveError(
            f"coherence: averaging the ({low:g}, {high:g}) Hz band needs at "
            f"least {MIN_BINS_IN_BAND} Welch frequency bins inside it, which "
            f"at this protocol's {fs:g} Hz sample rate means {seg_ms:.0f} ms "
            f"segments and so a window of at least {min_window_ms:.0f} ms; "
            f"`window: {window_ms:g} ms` holds "
            f"{'only one such segment' if window_samples >= nperseg else 'none'}"
            f", and a single-segment Welch returns MSC = 1.0 for any input. "
            f"{way_out}",
            loc=loc,
        )

    def _lower_pipeline(self, from_expr: A.StringLit, pipeline: A.Array) -> IRExpr:
        """Desugar `derive "X" { from = "Y"; pipeline = [p1, p2, ...] }`
        into a nested chain `pN(... p2(p1("Y", ...), ...), ...)`."""
        # Stage 0: the input stream reference.
        current: IRExpr = self._resolve_string_as_reference(from_expr)
        if not isinstance(current, IRStreamRef):
            raise ResolveError(
                f"pipeline `from = {from_expr.value!r}` does not name a known stream",
                loc=from_expr.loc,
            )
        # Each stage: synthesise a Call where the first positional arg
        # is the previous stage's output.
        for stage in pipeline.elements:
            if not isinstance(stage, A.Call):
                raise ResolveError(
                    "pipeline entries must be primitive calls",
                    loc=stage.loc,
                )
            current = self._lower_pipeline_stage(stage, current)
        return current

    def _lower_pipeline_stage(self, call: A.Call, prev: IRExpr) -> IRCall:
        """Build an IRCall with `prev` threaded as the implicit first input."""
        spec = P.lookup(call.callee)
        # Resolve the explicit args first.
        resolved_args: list[IRArg] = [IRArg(name=None, value=prev, loc=call.loc)]
        for arg in call.args:
            resolved_args.append(
                IRArg(
                    name=arg.name,
                    value=self._resolve_stream_expr(arg.value),
                    loc=arg.loc,
                )
            )
        if spec is None:
            raise ResolveError(
                f"unknown primitive {call.callee!r} in pipeline",
                loc=call.loc,
            )
        prev_type = _expr_stream_type(prev)
        sig, arg_map = _build_arg_map(
            spec, resolved_args, prev_type, call.loc
        )
        output_type = _output_type(sig, arg_map, call.loc)
        _validate_kind_args(spec, resolved_args, call.loc)
        # A `sigmoid`/`linear` stage inside a pipeline compares its midpoint
        # against the previous stage, so it needs the same check as a call.
        _validate_arg_dims(spec, arg_map, call.loc, prev_type)
        _validate_control_arithmetic(spec, resolved_args, call.loc)
        _validate_frequency_args(spec, resolved_args, call.loc)
        self._validate_band_nyquist(spec, resolved_args, call.loc)
        self._state_kb += spec.budget.state_kb
        self._worst_case_us += spec.budget.worst_case_us
        return IRCall(
            callee=call.callee,
            primitive=spec,
            args=tuple(resolved_args),
            stream_type=output_type,
            loc=call.loc,
        )

    # -- Field-extraction helpers -------------------------------------------

    def _assignments_dict(self, body: tuple) -> dict[str, A.Expr]:
        out: dict[str, A.Expr] = {}
        for s in body:
            if isinstance(s, A.Assignment):
                out[s.target] = s.value
        return out

    def _string_field(
        self,
        fields: dict[str, A.Expr],
        name: str,
        *,
        default: str | None = None,
    ) -> str | None:
        if name not in fields:
            return default
        expr = fields[name]
        if not isinstance(expr, A.StringLit):
            raise ResolveError(f"field {name!r} must be a string literal", loc=expr.loc)
        return expr.value

    def _bool_field(self, fields: dict[str, A.Expr], name: str, *, default: bool) -> bool:
        if name not in fields:
            return default
        expr = fields[name]
        if not isinstance(expr, A.BoolLit):
            raise ResolveError(f"field {name!r} must be a boolean", loc=expr.loc)
        return expr.value


# ---------------------------------------------------------------------------
# Free-standing helpers
# ---------------------------------------------------------------------------


def _has_masked_hold(expr: IRExpr) -> bool:
    """Does `expr` contain a hold whose clock reads the artifact mask?

    The question `exempt` depends on. An exemption frees a hold bound in the
    `output` block; a channel bound to `reward.event` carries no hold of its
    own — the dwell ran in the reward stage, which takes the shared mask — so
    exempting such a channel is a silent no-op, and silent no-ops are what
    the checks around `kind` and `exempt` exist to refuse.

    Traversal mirrors `_walk_calls` in `eval_.py`. Leaves (refs, literals,
    member access such as `reward.event`) hold no call and answer False.
    """
    if isinstance(expr, IRCall):
        return expr.callee in MASKED_HOLD_PRIMITIVES or any(
            _has_masked_hold(arg.value) for arg in expr.args
        )
    if isinstance(expr, IRBinaryOp):
        return _has_masked_hold(expr.left) or _has_masked_hold(expr.right)
    if isinstance(expr, IRConditional):
        return (
            _has_masked_hold(expr.cond)
            or _has_masked_hold(expr.then_branch)
            or _has_masked_hold(expr.else_branch)
        )
    if isinstance(expr, IRArray):
        return any(_has_masked_hold(elt) for elt in expr.elements)
    return False


class _RewardSentinel(IRExpr):
    """Placeholder for a bare `reward` NameRef that's expected to be
    followed by a member-access chain. The MemberAccess handler captures
    this case directly; this sentinel exists only for cases where it
    leaks (which would be a malformed protocol)."""

    __slots__ = ()

    def __init__(self, loc: Loc | None = None):
        object.__setattr__(self, "loc", loc)


def _expr_stream_type(expr: IRExpr) -> StreamType:
    """Best-effort stream type for any IR expression."""
    if hasattr(expr, "stream_type"):
        return expr.stream_type  # type: ignore[attr-defined]
    if isinstance(expr, IRNumberLit):
        return scalar_stream(expr.dims)
    if isinstance(expr, IRBoolLit):
        return BOOLEAN_STREAM
    if isinstance(expr, IRStringLit):
        # Plain strings don't have a stream type per se; return a
        # dimensionless scalar as a soft fallback. Type-mismatch checks
        # higher up catch real mistakes.
        return scalar_stream(DIMENSIONLESS)
    if isinstance(expr, IRControlRef):
        return scalar_stream(expr.dims)
    return scalar_stream(DIMENSIONLESS)


def _output_type(
    sig: P.Signature,
    arg_map: dict[str, ResolvedArg],
    loc: Loc | None,
) -> StreamType:
    """Run a signature's output factory, with its unit complaints located.

    A factory that cannot name its own output type raises `ValueError` —
    `sqrt()` of an odd-powered stream is the case that needs it, since there
    is no half-power to return. The factories live in `primitives.py`, which
    cannot import `ResolveError` without a cycle, so the message is rewrapped
    here with the call's line and column.
    """
    try:
        return sig.output(arg_map)
    except ValueError as exc:
        raise ResolveError(str(exc), loc=loc) from exc


def _build_arg_map(
    spec: PrimitiveSpec,
    args: list[IRArg],
    _stream_input_hint: StreamType | None,
    loc: Loc | None,
) -> tuple[P.Signature, dict[str, ResolvedArg]]:
    """Match `args` against the chosen signature, keyed by parameter name."""
    arg_map: dict[str, ResolvedArg] = {}

    # Map positional args to the signature's positional params.
    sig = spec.signatures[0]  # for overloaded primitives, pick the first
    # for matching by arg name presence
    if len(spec.signatures) > 1:
        sig = _pick_signature(spec, args, loc)

    pos_params = [p for p in sig.params if p.name not in {a.name for a in args if a.name}]
    pos_args = [a for a in args if a.name is None]
    for param, arg in zip(pos_params, pos_args):
        arg_map[param.name] = _to_resolved_arg(arg.value)

    for arg in args:
        if arg.name is not None:
            arg_map[arg.name] = _to_resolved_arg(arg.value)

    # Inject the stream-input hint if no `__input__`/`input` arg explicitly
    # supplied. This handles pipeline-threaded inputs and inhibit thresholds.
    if _stream_input_hint is not None:
        if "__input__" not in arg_map and "input" not in arg_map and pos_args:
            arg_map["__input__"] = ResolvedArg(
                name=None, stream_type=_stream_input_hint, dims=None
            )

    return sig, arg_map


def _compute_call_output(
    spec: PrimitiveSpec,
    args: list[IRArg],
    _stream_input_hint: StreamType | None,
    loc: Loc | None,
) -> StreamType:
    """Run the primitive's output factory with a `ResolvedArg` dict."""
    sig, arg_map = _build_arg_map(spec, args, _stream_input_hint, loc)
    return sig.output(arg_map)


def _pick_signature(spec: PrimitiveSpec, args: list[IRArg], loc: Loc | None) -> P.Signature:
    """Disambiguate overloads by named-arg presence (e.g. bandpass band/center)."""
    named_arg_names = {a.name for a in args if a.name}
    for sig in spec.signatures:
        required_named = {p.name for p in sig.params if p.required and p.name not in {"__input__"}}
        # Crude match: every required named param either appears in
        # named args OR can be filled positionally.
        positional_capacity = len([a for a in args if a.name is None])
        if required_named.issubset(named_arg_names) or len(sig.params) <= positional_capacity + len(named_arg_names):
            return sig
    return spec.signatures[0]


_KIND_ENUMS: dict[str, tuple[str, ...]] = {
    "bandpass": P.BANDPASS_KINDS,
    "hilbert": P.HILBERT_KINDS,
}


def _validate_kind_args(spec: P.PrimitiveSpec, args: list[IRArg], loc: Loc | None) -> None:
    """For primitives that take a `kind: <enum>` parameter, verify the
    value is one of the permitted strings. Catches typos at static-check
    time rather than letting them surface as runtime ValueError in the
    evaluator."""
    allowed = _KIND_ENUMS.get(spec.name)
    if allowed is None:
        return
    for arg in args:
        if arg.name != "kind":
            continue
        if not isinstance(arg.value, IRStringLit):
            raise ResolveError(
                f"{spec.name}(kind: ...) requires a string literal, "
                f"got {type(arg.value).__name__}",
                loc=arg.loc,
            )
        if arg.value.value not in allowed:
            raise ResolveError(
                f"{spec.name}(kind: {arg.value.value!r}) is not a supported "
                f"filter family; allowed: {list(allowed)}",
                loc=arg.loc,
            )


# Parameters whose value is compared against the primitive's reference stream
# and must therefore carry the same dimensions: `param -> reference param`.
# "__input__" is the implicit pipeline-threaded input (or the inhibit/threshold
# stream hint), which is how `sigmoid`, `linear` and `absolute` see their
# subject.
_DIM_CHECKED_PARAMS: dict[str, tuple[tuple[str, str], ...]] = {
    "above":    (("threshold", "signal"),),
    "below":    (("threshold", "signal"),),
    "inside":   (("low", "signal"), ("high", "signal")),
    "sigmoid":  (("midpoint", "__input__"),),
    "linear":   (("midpoint", "__input__"),),
    "absolute": (("value", "__input__"),),
}

# Pure shape knobs: dimensionless whatever the input carries.
_DIMENSIONLESS_PARAMS: dict[str, tuple[str, ...]] = {
    "sigmoid": ("steepness",),
    "linear": ("slope",),
}


def _resolved_arg_dims(arg: ResolvedArg | None) -> Dimensions | None:
    """The dimensions a resolved argument carries, stream or scalar."""
    if arg is None:
        return None
    if arg.dims is not None:
        return arg.dims
    if arg.stream_type is not None:
        return arg.stream_type.dimensions
    return None


def _validate_arg_dims(
    spec: P.PrimitiveSpec,
    arg_map: dict[str, ResolvedArg],
    loc: Loc | None,
    _stream_input_hint: StreamType | None = None,
) -> None:
    """Dimension-check the threshold and condition constructors.

    Binary `>` rejects `"<uV stream>" > 5 Hz`, but `above("<uV stream>", 5 Hz)`
    used to resolve, as did `sigmoid(..., midpoint: 5 Hz)` and
    `absolute(value: 900 uV2)` against a uV signal — so the dimensions Refrain
    does have went unenforced at exactly the points a clinical protocol
    compares quantities.

    A *dimensionless* operand is still **accepted** against any stream, and
    warned about. Bare unit-less numbers are the established spelling
    throughout the corpus (`sigmoid("smr_envelope", midpoint: 5.0, ...)` in
    micro_09_inhibit means 5 uV), so requiring the unit — which is what full
    parity with binary `>` would mean — is an edit to every protocol file for
    no new capability. Decided 2026-10-19: keep taking the bare number, and
    say at resolve time what it was read as. A literal carrying the *wrong*
    unit stays an error.
    """
    for param, ref_param in _DIM_CHECKED_PARAMS.get(spec.name, ()):
        got = _resolved_arg_dims(arg_map.get(param))
        want = _resolved_arg_dims(arg_map.get(ref_param))
        if want is None and ref_param == "__input__" and _stream_input_hint is not None:
            # `absolute(value: 8 uV)` passes its only argument by name, so
            # `_build_arg_map` has no positional arg to hang the stream hint
            # on. The threshold's signal is still what the value is compared
            # against, so take it directly.
            want = _stream_input_hint.dimensions
        if got is None or want is None:
            continue                      # reference stream not visible here
        if got.is_dimensionless and not want.is_dimensionless:
            # The decided case: accepted, and read as the signal's own unit.
            # Only this direction warns. A dimensioned value against a
            # dimensionless signal (`midpoint: 5 uV` on a ratio derive) says
            # something, it is just wrong — but it is not what the corpus is
            # full of, and turning it into an error is a separate decision.
            _warn(
                f"{spec.name}({param}: ...) is a bare number, and the signal it "
                f"is compared against is {want}; it is read as {want}. Write the "
                f"unit to say so.",
                loc,
            )
            continue
        if got.is_dimensionless or want.is_dimensionless:
            continue                      # polymorphic — see the docstring
        if got != want:
            raise ResolveError(
                f"{spec.name}({param}: ...) is {got}, but the signal it is "
                f"compared against is {want}; they must share dimensions "
                f"(binary `>` already enforces this)",
                loc=loc,
            )

    for param in _DIMENSIONLESS_PARAMS.get(spec.name, ()):
        got = _resolved_arg_dims(arg_map.get(param))
        if got is not None and not got.is_dimensionless:
            raise ResolveError(
                f"{spec.name}({param}: ...) must be dimensionless, got {got}",
                loc=loc,
            )


def _arg_slot_values(args: list[IRArg]):
    """Each argument value with the name of its slot and where it was written;
    the two elements of a tuple (`band: (low, high)`) one at a time."""
    for a in args:
        if isinstance(a.value, IRTuple):
            for elt in a.value.elements:
                yield a.name, elt, a.loc
        else:
            yield a.name, a.value, a.loc


def _validate_control_arithmetic(
    spec: P.PrimitiveSpec, args: list[IRArg], loc: Loc | None
) -> None:
    """Refuse argument arithmetic that turns a duration into a frequency, or
    the reverse, or multiplies the two.

    The dimensions of `1 / hold_time` are those of a frequency, so every
    dimension check passes — but a duration control's value is held in
    milliseconds and a frequency's in Hz, so the number that reaches the slot
    is a thousand times off (`1 / 250 ms` would be read as 0.004 Hz, not
    4 Hz). Dimensions here carry no scale, so this is refused rather than
    silently rescaled. Scaling by a plain number, adding an offset in the same
    unit, and a ratio of two like quantities all keep their scale and pass.
    """
    for name, value, at in _arg_slot_values(args):
        if not is_computed_expr(value):
            continue
        signs = {
            node.dims.time > 0
            for node in _iter_subexprs(value)
            if isinstance(node, (IRNumberLit, IRControlRef)) and node.dims.time
        }
        result = _control_expr_dims(value).time
        if len(signs) > 1 or (result and signs and (result > 0) not in signs):
            slot = f"{name}: ..." if name else "..."
            raise ResolveError(
                f"{spec.name}({slot}) turns a duration into a frequency, or "
                "a frequency into a duration, or multiplies the two. A duration "
                "is counted in milliseconds and a frequency in Hz, so the "
                "result would be a thousand times off; declare a control in "
                "the unit the slot needs instead",
                loc=at or loc,
            )


def _validate_frequency_args(
    spec: P.PrimitiveSpec, args: list[IRArg], loc: Loc | None
) -> None:
    """A band centre or edge is a fixed frequency, and says so at resolve time.

    The registry has always declared these slots as frequencies
    (`ParamSpec("center", "frequency")`, `band` with `dims=FREQUENCY`); nothing
    enforced it, so `center: gain_uv` resolved and ran as that many Hz. With
    arithmetic allowed in the slot (`center: alpha_peak / 2`) the unit is the
    one check between an author and a silently wrong band, so it is made here:
    Hz scaled by a plain number is still Hz, Hz plus Hz is Hz, and anything
    else is refused with the line it is on. A bare number is still read as Hz,
    as it always was.

    A stream, a call or a run-time condition is refused too: the coefficients
    are designed once, from one number, when the protocol is compiled.
    """
    # Every signature, not the one `_pick_signature` chose: its match is by
    # argument count, and `bandpass(center:, bandwidth:, order:)` in a pipeline
    # counts as the edge form.
    params = [p for sig in spec.signatures for p in sig.params]
    scalars = {p.name for p in params if p.kind == "frequency"}
    pairs = {
        p.name for p in params
        if p.kind == "tuple_2_numbers" and p.dims == FREQUENCY
    }
    if not scalars and not pairs:
        return
    how = (
        "write a number in Hz, a frequency control, or arithmetic that keeps "
        "the unit (`alpha_peak / 2`, `alpha_peak - 1 Hz`)"
    )

    def check(value: IRExpr, what: str, at: Loc | None) -> None:
        if not is_control_expr(value):
            raise ResolveError(
                f"{what} must be a fixed frequency, set when the protocol is "
                f"compiled: {how}. It cannot be a stream, a call or a run-time "
                "condition",
                loc=at or loc,
            )
        dims = _control_expr_dims(value)
        if not (dims.is_dimensionless or dims == FREQUENCY):
            raise ResolveError(
                f"{what} is {dims}, but it must be a frequency: {how}",
                loc=at or loc,
            )

    pair = next(iter(pairs), None)
    for a in args:
        if a.name in scalars:
            check(a.value, f"{spec.name}({a.name}: ...)", a.loc)
        elif isinstance(a.value, IRTuple) and len(a.value.elements) == 2 and (
            a.name in pairs or (a.name is None and pair is not None)
        ):
            name = a.name or pair
            for elt, edge in zip(a.value.elements, ("low", "high"), strict=True):
                check(elt, f"{spec.name}({name}: ...): the {edge} edge", a.loc)


def _control_expr_dims(expr: IRExpr) -> Dimensions:
    """The dimensions a control expression (literal, ref, op, switch) carries."""
    if isinstance(expr, (IRNumberLit, IRControlRef)):
        return expr.dims
    return expr.stream_type.dimensions  # type: ignore[attr-defined]


def contains_switch_ir(expr) -> bool:
    """True when a switch conditional appears anywhere in `expr`."""
    return any(isinstance(node, IRSwitch) for node in _iter_subexprs(expr))


def _to_resolved_arg(expr: IRExpr) -> ResolvedArg:
    if is_switch_expr(expr):
        # A control expression with a switch in it is a scalar parameter, like
        # the control ref it lowers to — not a stream.
        return ResolvedArg(name=None, stream_type=None, dims=_control_expr_dims(expr))
    if isinstance(expr, (IRStreamRef, IRThresholdRef, IRRewardField)):
        return ResolvedArg(name=None, stream_type=expr.stream_type, dims=None)
    if isinstance(expr, IRCall):
        return ResolvedArg(name=None, stream_type=expr.stream_type, dims=None)
    if isinstance(expr, IRBinaryOp):
        return ResolvedArg(name=None, stream_type=expr.stream_type, dims=None)
    if isinstance(expr, IRNumberLit):
        return ResolvedArg(name=None, stream_type=None, dims=expr.dims)
    if isinstance(expr, IRControlRef):
        return ResolvedArg(name=None, stream_type=None, dims=expr.dims)
    if isinstance(expr, IRBoolLit):
        return ResolvedArg(name=None, stream_type=BOOLEAN_STREAM, dims=None)
    return ResolvedArg(name=None, stream_type=None, dims=None)


def _binop_type(op: str, left: IRExpr, right: IRExpr, loc: Loc | None) -> StreamType:
    lt = _expr_stream_type(left)
    rt = _expr_stream_type(right)
    if op in ("+", "-"):
        if not dims_compatible_for_add(lt.dimensions, rt.dimensions):
            raise ResolveError(
                f"`{op}` requires matching dimensions, got {lt} vs {rt}",
                loc=loc,
            )
        return scalar_stream(lt.dimensions)
    if op == "*":
        return scalar_stream(lt.dimensions * rt.dimensions)
    if op == "/":
        return scalar_stream(lt.dimensions / rt.dimensions)
    if op in ("<", ">", "<=", ">=", "==", "!="):
        if not dims_compatible_for_add(lt.dimensions, rt.dimensions):
            raise ResolveError(
                f"`{op}` requires matching dimensions, got {lt} vs {rt}",
                loc=loc,
            )
        return BOOLEAN_STREAM
    raise ResolveError(f"unknown binary operator {op!r}", loc=loc)


def _fold_arithmetic(
    op: str,
    left: IRExpr,
    right: IRExpr,
    result_type: StreamType,
    loc: Loc | None,
) -> IRNumberLit | None:
    """Collapse arithmetic over two numeric literals to one literal, or
    return None when either side is not a literal.

    Every slot that wants a compile-time constant — `sigmoid(steepness:)`,
    `absolute(value:)`, `smooth(tau:)`, a control default — reads an
    `IRNumberLit` and nothing else. `steepness: 0 - 3` therefore resolved
    cleanly and then died in the evaluator on an `IRBinaryOp` it had no way
    to reduce (refrain#94). Folding at resolve means the arithmetic never
    reaches a slot that cannot hold it, and a host serializing the IR sees
    the number the author meant rather than a tree it would have to
    re-evaluate.

    `result_type` already carries the dimensions `_binop_type` worked out,
    so this only has to decide the *surface* unit, which exists for the
    printer. It is kept only where it is unambiguous; dimensions remain
    authoritative either way.
    """
    if not (isinstance(left, IRNumberLit) and isinstance(right, IRNumberLit)):
        return None
    if op == "+":
        value = left.value + right.value
    elif op == "-":
        value = left.value - right.value
    elif op == "*":
        value = left.value * right.value
    elif op == "/":
        if right.value == 0.0:
            raise ResolveError("division by zero", loc=loc)
        value = left.value / right.value
    else:
        # Comparisons fold to a boolean, not a number. No slot needs that,
        # and `mode == "x"` conditionals are already folded upstream by
        # `_fold_mode_conditionals`.
        return None

    if op in ("+", "-"):
        # Dimensions had to match to get here, so either side's unit names
        # the result.
        unit = left.unit or right.unit
    elif op == "*":
        # `2 * 250 ms` is ms; `3 uV * 2 uV` is uV2, which the printer can
        # spell, but deriving that spelling from two operands is more
        # guessing than it is worth.
        unit = right.unit if left.unit is None else (left.unit if right.unit is None else None)
    else:
        # `60 s / 2` is seconds; `1 uV / 1 s` has no surface spelling.
        unit = left.unit if right.unit is None else None

    return IRNumberLit(value=value, dims=result_type.dimensions, unit=unit, loc=loc)


def _collect_member_path(expr: A.Expr) -> tuple[str, ...] | None:
    """Flatten a chain of MemberAccess back to `(root_name, m1, m2, ...)`.
    Returns None if the root isn't a NameRef."""
    parts: list[str] = []
    current = expr
    while isinstance(current, A.MemberAccess):
        parts.append(current.member)
        current = current.target
    if isinstance(current, A.NameRef):
        parts.append(current.name)
        parts.reverse()
        return tuple(parts)
    return None


def _collect_upstream(expr: IRExpr) -> set[str]:
    """Walk an IR expression collecting canonical names of stream refs."""
    out: set[str] = set()

    def visit(e: IRExpr) -> None:
        if isinstance(e, IRStreamRef):
            out.add(e.target)
        elif isinstance(e, IRThresholdRef):
            out.add(e.target)
        elif isinstance(e, IRControlRef):
            out.add(e.target)
        elif isinstance(e, IRRewardField):
            out.add(f"reward/{e.field_path}")
        elif isinstance(e, IRCall):
            for arg in e.args:
                visit(arg.value)
        elif isinstance(e, IRBinaryOp):
            visit(e.left)
            visit(e.right)
        elif isinstance(e, IRConditional):
            visit(e.cond)
            visit(e.then_branch)
            visit(e.else_branch)
        elif isinstance(e, IRArray) or isinstance(e, IRTuple):
            for elt in e.elements:
                visit(elt)
        elif isinstance(e, IRBlockExpr):
            for v in e.fields.values():
                visit(v)

    visit(expr)
    return out


def _control_kind_dims(kind: str, loc: Loc | None) -> Dimensions:
    if kind == "frequency":
        return FREQUENCY
    if kind == "duration":
        return TIME
    if kind == "voltage":
        return VOLTAGE
    if kind == "temperature":
        # Degrees Celsius. A thermal protocol's target rise is the quantity a
        # practitioner actually sets, and before this kind existed it had to be
        # declared `voltage` and labelled "(deg C)" in prose.
        return TEMPERATURE
    if kind == "percent":
        return DIMENSIONLESS
    if kind == "number":
        # Unitless scalar. The honest kind for relative weights / gains and
        # other dimensionless knobs — same dims as `percent` but without the
        # misleading "%" a host renders for percent controls. Value used raw.
        return DIMENSIONLESS
    if kind in ("boolean", "enum"):
        return DIMENSIONLESS
    if kind == "placement":
        return DIMENSIONLESS   # categorical (channel identifiers); no unit arithmetic
    if kind == "mode":
        return DIMENSIONLESS   # categorical string choices; no unit arithmetic
    raise ResolveError(f"unknown control type {kind!r}", loc=loc)


_PHASE_MODES = ("timed", "open", "timed_with_floor")

# Every field `phase { }` and `session { }` understand. Anything else is
# rejected rather than dropped: a per-phase parameter binding does not exist
# yet, so a rate schedule written inside `phase { }` would otherwise compile
# clean and run every step at the same rate.
_PHASE_FIELDS = frozenset({"name", "duration", "mode", "block", "output_muted"})
_SESSION_FIELDS = frozenset({"phases"})
# `repeat { }` inside `session.phases`: what to repeat, how many times, and an
# optional phase between repetitions.
_REPEAT_FIELDS = frozenset({"count", "phase", "rest"})

# Primitives that take a frequency band and whose impls build filter
# coefficients from it, so an edge at or above Nyquist is unrunnable.
_NYQUIST_CHECKED = frozenset({"bandpass", "bandpower", "coherence"})

# The hold primitives that accept a dip `tolerance`. Also the complete set of
# holds, and therefore of streaks a block re-seed has to reset: a hold is
# exactly a primitive with a streak to forgive.
_TOLERANT_HOLDS = frozenset({"dwell", "dwell_rearm", "hold_for"})


def _iter_subexprs(expr):
    """Every node in `expr`, itself first. Mirrors the expression walk in
    `_Resolver._referenced_control_targets` — one shape, so a node kind that
    hides a control from one of them cannot hide it from the other."""
    if expr is None:
        return
    yield expr
    if isinstance(expr, IRCall):
        children = [a.value for a in expr.args]
    elif isinstance(expr, IRBinaryOp):
        children = [expr.left, expr.right]
    elif isinstance(expr, IRConditional):
        children = [expr.cond, expr.then_branch, expr.else_branch]
    elif isinstance(expr, (IRArray, IRTuple)):
        children = list(expr.elements)
    elif isinstance(expr, IRBlockExpr):
        children = list(expr.fields.values())
    else:
        children = []
    for child in children:
        yield from _iter_subexprs(child)


def _expr_named_targets(expr) -> set[str]:
    """The canonical controls and thresholds this expression names."""
    return {
        node.target
        for node in _iter_subexprs(expr)
        if isinstance(node, (IRControlRef, IRThresholdRef))
    }


def _expr_contains_a_hold(expr) -> bool:
    """True when this expression holds a `dwell`/`dwell_rearm`/`hold_for`."""
    return any(
        isinstance(node, IRCall) and node.callee in _TOLERANT_HOLDS
        for node in _iter_subexprs(expr)
    )


def _reseed_budget_ms(phases: tuple[IRPhase, ...], index: int) -> tuple[float, bool]:
    """Milliseconds of signal a re-seed buffer can hold by the time the phase
    at `index` begins, and whether that number is knowable at compile time.

    Only phases whose output is live contribute, for two different reasons.
    A mid-session output-muted rest is frozen out of re-seed ingestion, as it
    already is for a rolling percentile threshold, so its minutes add no
    samples however long it runs. The warm-up is not frozen — refrain's freeze
    is `output_muted and phase_index > 0` (`eval_.py:1169-1172`), so phase 0
    does feed a rolling percentile — but its samples are spent on the warm-up
    seed: a re-seed measures the signal since the previous seeding, and the
    warm-up seed fires at the end of the warm-up, so warm-up time cannot pay
    for the first re-seed either.

    A live phase with `mode = "open"` has no duration to add — the resolver
    reports 0.0 for it — and the practitioner ends it when they end it, so the
    budget becomes unknown rather than zero. That is the guard the warm-up
    window check makes too (`first.mode != "open"`), and without it an
    open-mode rest before a block phase would refuse every re-seed window in
    a legal staged protocol.
    """
    total = 0.0
    for ph in phases[:index]:
        if ph.output_muted:
            continue
        if ph.mode == "open":
            return (total, False)
        total += ph.duration_ms
    return (total, True)


# Surface units `_to_milliseconds` below can convert.
_TIME_UNITS = frozenset({"ms", "s", "min"})


def _to_milliseconds(n: A.NumberLit | IRNumberLit) -> float:
    if n.unit == "ms":
        return n.value
    if n.unit == "s":
        return n.value * 1000.0
    if n.unit == "min":
        return n.value * 60_000.0
    raise ResolveError(f"unexpected duration unit {n.unit!r}", loc=n.loc)


def _extract_duration_ms(action_call: IRCall, param_name: str) -> float | None:
    for arg in action_call.args:
        if arg.name == param_name and isinstance(arg.value, IRNumberLit):
            n = arg.value
            if n.dims == TIME:
                # Convert based on the original AST unit. We don't have
                # that here; the resolver lost it. Use a heuristic on
                # magnitude — durations under 1.0 are seconds, otherwise
                # they're ms. This will be replaced when IRNumberLit
                # tracks its surface unit.
                # Simpler: store the value in seconds at parse time and
                # multiply here. For now, return value as-is in ms scale.
                return n.value
    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def resolve(
    file_ast: A.File,
    amp: AmpProfile | None = None,
    *,
    bindings: dict[str, object] | None = None,
    settings: dict[str, object] | None = None,
    parent_loader: ParentLoader | None = None,
) -> IRProtocol:
    """Resolve a parsed `File` AST into an `IRProtocol`.

    Pass an `AmpProfile` to validate hardware requirements (§6.3) and
    to compute the chosen sample rate. Pass `None` to skip those checks.

    Pass ``bindings`` to override mode and placement control values at
    resolve time. Keys must name declared mode or placement controls —
    anything else raises ``ResolveError`` (a silently ignored binding would
    let the caller mistake the default IR for the requested variant). For a
    mode control the value is one of its ``choices`` strings. For a placement
    control the value's shape matches the control's ``kind``: a channel string
    for ``active``; a 2-tuple of channel strings for ``bipolar`` and ``pair``;
    a list of channel strings for ``set`` (binding a ``set`` into an input
    montage drives Mode 2a per-site replication). Omitted names fall back to
    the control's declared ``default``. Each bound site is validated against
    the control's ``allowed`` set and the amp's channels, and a ``final``
    control rejects any override. A binding for a control that nothing in
    the protocol reads raises ``ResolveError``: it would change nothing. See ``docs/EMBEDDING.md`` for the host
    deploy-binding recipe.

    Pass ``settings`` to set any other declared control's value at compile
    time: ``{name: number}``, the number in the control's declared unit
    (seconds for a duration, Hz, uV, plain for percent/number). Each value
    becomes that control's ``default`` — slots fixed when compiled bake from
    it, live slots start at it — and a value for a seeded control removes
    its seed rule. Refused settings raise ``CompileSettingError`` (a
    ``ResolveError``) listing every one; a setting for a control nothing in
    the protocol reads is refused with reason ``unused``.

    Pass a `parent_loader` (typically built via
    `refrain.compose.filesystem_loader([...])`) if the protocol uses
    `extends` to inherit from a parent. Composition runs as a pre-pass
    on the AST; the resolver then operates on the merged result.
    """
    try:
        composed = compose(file_ast, parent_loader)
    except ComposeError as exc:
        # Re-raise as ResolveError so callers see a single error type.
        # `exc.args[0]` is the bare message without `ResolveError`'s
        # line-prefix re-wrap; passing `loc` reconstructs it correctly.
        msg = exc.args[0] if exc.args else str(exc)
        if exc.loc is not None and msg.startswith(f"line {exc.loc.line}:{exc.loc.col}: "):
            msg = msg.split(": ", 1)[1]
        raise ResolveError(msg, loc=exc.loc) from exc
    # Mode 2a set-replication fan-out: rewrites a bound `set` placement into a
    # flat per-site protocol AST before resolution. Returns `composed`
    # unchanged when no `set` placement is declared (the single-site path).
    # Imported lazily to avoid a module-load cycle (fanout imports ResolveError).
    from .fanout import band_fan_out, fan_out

    # Band axis first (replicate the per-band subgraph per `bands` entry), then
    # the per-site set axis — composing into the band × channel cross product.
    # Which controls the protocol reads, taken before fan-out rewrites a set
    # placement's name out of its montage. A setting or binding for a control
    # nothing reads is refused rather than silently compiling the default.
    read = _controls_read(composed) if (bindings or settings) else None
    composed = band_fan_out(composed)
    composed = fan_out(composed, bindings or {}, amp=amp)
    return _Resolver(composed, amp, bindings, settings, read_controls=read).resolve()


__all__ = ["resolve", "ResolveError", "CompileSettingError", "SettingIssue"]
