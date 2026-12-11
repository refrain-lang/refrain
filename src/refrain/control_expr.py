# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Run-time switches, control expressions and computed controls (SPEC §4.9.6).

A `boolean` control is an on/off switch. Its only use is as the condition of a
*switch conditional*, `sw ? a : b`, whose branches are *control expressions*:
number literals, references to numeric controls, `+ - * /`, and nested switch
conditionals. The resolver builds these as `IRSwitch` / `IRBinaryOp` trees
with `IRControlRef` leaves and keeps them in the in-memory IR, so every walker
that asks "which controls does this read?" sees the declared controls.

Neither engine evaluates such a tree inside a primitive's argument slot.
`lower_protocol` replaces every control expression that contains a switch
with an ordinary `control_ref` to a compiler-synthesised **computed control**
(`control/@0`, `control/@1`, ...), whose expression and default travel beside
the document (`computed_controls` in IR-JSON 0.10). A slot that is live for a
`control_ref` today is therefore live for a control expression with no
per-slot code: the engines only have to re-evaluate a computed control when a
control it reads changes, and route the new value through the same bindings.

Arithmetic on controls with no switch in it (SPEC §4.9.7) is lowered the same
way, but only where it fills a **fixed argument slot** — one a primitive's
constructor reads once, such as `bandpass(center: alpha_peak / 2)` or
`absolute(value: limit * 2)`. Those slots used to resolve and then crash the
engine, which had a tree where it wanted a number. The same arithmetic as an
operand of a stream expression (`"emg" / (margin * 2)`) already ran on both
engines as stream arithmetic and is left exactly as it was, so no document
that worked before changes by a byte.

This module is the one place both the IR-JSON emitter and the pure-Python
evaluator lower a protocol, so the two cannot disagree about names, order,
dedup or default values.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace

import numpy as np

from .ir import (
    IRArg,
    IRArray,
    IRBinaryOp,
    IRBlockExpr,
    IRBoolLit,
    IRCall,
    IRConditional,
    IRControlRef,
    IRExpr,
    IRNumberLit,
    IRProtocol,
    IRSwitch,
    IRTuple,
)
from .types_ import BOOLEAN_STREAM, TIME, Dimensions

# `@` cannot start (or appear in) an identifier, so a computed control's name
# can never collide with a declared one.
COMPUTED_SIGIL = "@"

_ARITH_OPS = ("+", "-", "*", "/")


def is_computed_target(target: str) -> bool:
    """True for a `control/@N` target (a computed control, never declared)."""
    return target.removeprefix("control/").startswith(COMPUTED_SIGIL)


def is_control_expr(expr: IRExpr | None) -> bool:
    """A number literal, a numeric control ref, `+ - * /` over control
    expressions, or a switch conditional over control expressions."""
    if isinstance(expr, (IRNumberLit, IRControlRef)):
        return True
    if isinstance(expr, IRSwitch):
        return is_control_expr(expr.then_branch) and is_control_expr(expr.else_branch)
    if isinstance(expr, IRBinaryOp) and not isinstance(expr, IRConditional):
        return (
            expr.op in _ARITH_OPS
            and is_control_expr(expr.left)
            and is_control_expr(expr.right)
        )
    return False


def contains_switch(expr: IRExpr | None) -> bool:
    """True when a switch conditional appears anywhere in `expr`."""
    return any(isinstance(node, IRSwitch) for node in _walk(expr))


def is_switch_expr(expr: IRExpr | None) -> bool:
    """A control expression that holds a switch: exactly what gets lowered."""
    return is_control_expr(expr) and contains_switch(expr)


def is_computed_expr(expr: IRExpr | None) -> bool:
    """A control expression that computes something: anything but a bare
    literal or a bare control ref. What a fixed argument slot cannot hold as
    written, and so what is lowered there."""
    return is_control_expr(expr) and not isinstance(expr, (IRNumberLit, IRControlRef))


def fixed_slot_values(call: IRCall) -> list[IRExpr]:
    """The argument values of `call` its constructor reads once (the static
    arguments), as opposed to the streams it is stepped with.

    Asks the evaluator's own classifier, so the lowering and the engine
    cannot disagree about which slot is which. The `all_of`/`any_of` array is
    left out with the conditions in it.
    """
    from .eval_ import _classify_call  # lazy: eval_ imports this module

    try:
        _static, dynamic = _classify_call(call)
    except ValueError:
        return []
    stepped = {id(e) for e in dynamic}
    return [
        a.value
        for a in call.args
        if id(a.value) not in stepped
        and not (isinstance(a.value, IRArray)
                 and any(id(e) in stepped for e in a.value.elements))
    ]


def _children(expr: IRExpr) -> list[IRExpr]:
    if isinstance(expr, IRCall):
        return [a.value for a in expr.args]
    if isinstance(expr, IRBinaryOp):
        return [expr.left, expr.right]
    if isinstance(expr, IRConditional):
        return [expr.cond, expr.then_branch, expr.else_branch]
    if isinstance(expr, (IRArray, IRTuple)):
        return list(expr.elements)
    if isinstance(expr, IRBlockExpr):
        return list(expr.fields.values())
    return []


def _walk(expr: IRExpr | None) -> Iterator[IRExpr]:
    if expr is None:
        return
    yield expr
    for child in _children(expr):
        yield from _walk(child)


def control_reads(expr: IRExpr) -> tuple[str, ...]:
    """Declared control targets `expr` reads, in order of first appearance."""
    seen: list[str] = []
    for node in _walk(expr):
        if isinstance(node, IRControlRef) and node.target not in seen:
            seen.append(node.target)
    return tuple(seen)


# ---------------------------------------------------------------------------
# Evaluation (shared by the Python evaluator; mirrored by `eval_scalar` in
# refrain-core/src/eval.rs — change both or neither)
# ---------------------------------------------------------------------------


def evaluate(expr: IRExpr, values: Mapping[str, float]) -> float:
    """The scalar value of a lowered control expression or a seed `live_when`.

    `values` maps canonical control targets to their current value (a switch
    is 1.0 on, 0.0 off). A boolean result is 1.0/0.0. Division follows
    `_apply_binop`: a non-finite quotient is 0.0, so both engines agree on
    `x / 0`.
    """
    if isinstance(expr, IRNumberLit):
        return float(expr.value)
    if isinstance(expr, IRBoolLit):
        return 1.0 if expr.value else 0.0
    if isinstance(expr, IRControlRef):
        return float(values[expr.target])
    if isinstance(expr, IRConditional):
        branch = expr.then_branch if evaluate(expr.cond, values) != 0.0 else expr.else_branch
        return evaluate(branch, values)
    if isinstance(expr, IRBinaryOp):
        left = evaluate(expr.left, values)
        right = evaluate(expr.right, values)
        if expr.op == "+":
            return left + right
        if expr.op == "-":
            return left - right
        if expr.op == "*":
            return left * right
        if expr.op == "/":
            with np.errstate(divide="ignore", invalid="ignore"):
                out = float(np.float64(left) / np.float64(right))
            return out if np.isfinite(out) else 0.0
    raise ValueError(f"not a control expression: {type(expr).__name__}")


# ---------------------------------------------------------------------------
# Lowering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ComputedControl:
    """One compiler-synthesised control: `expr` over declared controls only."""

    name: str                 # "@0"
    target: str               # "control/@0"
    expr: IRExpr              # normalised: durations in ms, the control unit
    dims: Dimensions
    reads: tuple[str, ...]    # declared control targets, first-appearance order
    default: float            # `expr` at the declared defaults


def _normalise(expr: IRExpr) -> IRExpr:
    """Rewrite duration literals into milliseconds, the unit a duration
    control's value is held in (`control_defaults`), so the expression
    evaluates in the same unit as the control refs beside it. Every other
    literal keeps its face value, exactly as a control's default does."""
    if isinstance(expr, IRNumberLit):
        if expr.unit == "s":
            return IRNumberLit(value=expr.value * 1000.0, dims=TIME, unit="ms", loc=expr.loc)
        if expr.unit == "min":
            return IRNumberLit(value=expr.value * 60_000.0, dims=TIME, unit="ms", loc=expr.loc)
        return expr
    if isinstance(expr, IRConditional):
        return replace(
            expr,
            then_branch=_normalise(expr.then_branch),
            else_branch=_normalise(expr.else_branch),
        )
    if isinstance(expr, IRBinaryOp):
        return replace(expr, left=_normalise(expr.left), right=_normalise(expr.right))
    return expr


def _key(expr: IRExpr) -> tuple:
    """Structural identity of a normalised control expression (loc ignored)."""
    if isinstance(expr, IRNumberLit):
        return ("n", float(expr.value), expr.unit, expr.dims)
    if isinstance(expr, IRControlRef):
        return ("c", expr.target)
    if isinstance(expr, IRConditional):
        return ("s", _key(expr.cond), _key(expr.then_branch), _key(expr.else_branch))
    if isinstance(expr, IRBinaryOp):
        return ("b", expr.op, _key(expr.left), _key(expr.right))
    raise ValueError(f"not a control expression: {type(expr).__name__}")


def _dims_of(expr: IRExpr) -> Dimensions:
    if isinstance(expr, IRNumberLit):
        return expr.dims
    if isinstance(expr, IRControlRef):
        return expr.dims
    return expr.stream_type.dimensions  # type: ignore[attr-defined]


class _Lowerer:
    def __init__(self, defaults: Mapping[str, float]):
        self.defaults = defaults
        self.by_key: dict[tuple, ComputedControl] = {}
        self.computed: dict[str, ComputedControl] = {}

    def ref(self, expr: IRExpr) -> IRControlRef:
        norm = _normalise(expr)
        key = _key(norm)
        cc = self.by_key.get(key)
        if cc is None:
            name = f"{COMPUTED_SIGIL}{len(self.computed)}"
            cc = ComputedControl(
                name=name,
                target=f"control/{name}",
                expr=norm,
                dims=_dims_of(expr),
                reads=control_reads(norm),
                default=evaluate(norm, self.defaults),
            )
            self.by_key[key] = cc
            self.computed[name] = cc
        return IRControlRef(target=cc.target, dims=cc.dims, loc=expr.loc)

    def expr(self, expr):
        """`expr` with every maximal switch-holding control expression, and
        every computed control expression in a fixed argument slot, replaced
        by a computed control ref. Returns the SAME object when nothing in it
        changes, so a protocol with neither lowers to itself, node for node."""
        if expr is None:
            return None
        if is_switch_expr(expr):
            return self.ref(expr)
        if isinstance(expr, IRCall):
            fixed = {id(v) for v in fixed_slot_values(expr)}
            args = tuple(self.arg(a, fixed=id(a.value) in fixed) for a in expr.args)
            if all(n is o for n, o in zip(args, expr.args, strict=True)):
                return expr
            return replace(expr, args=args)
        if isinstance(expr, IRConditional):
            c, t, e = (self.expr(x) for x in (expr.cond, expr.then_branch, expr.else_branch))
            if c is expr.cond and t is expr.then_branch and e is expr.else_branch:
                return expr
            return replace(expr, cond=c, then_branch=t, else_branch=e)
        if isinstance(expr, IRBinaryOp):
            left, right = self.expr(expr.left), self.expr(expr.right)
            if left is expr.left and right is expr.right:
                return expr
            return replace(expr, left=left, right=right)
        if isinstance(expr, (IRArray, IRTuple)):
            elements = tuple(self.expr(x) for x in expr.elements)
            if all(n is o for n, o in zip(elements, expr.elements, strict=True)):
                return expr
            return replace(expr, elements=elements)
        if isinstance(expr, IRBlockExpr):
            fields = {k: self.expr(v) for k, v in expr.fields.items()}
            if all(fields[k] is v for k, v in expr.fields.items()):
                return expr
            return replace(expr, fields=fields)
        return expr

    def fixed(self, expr):
        """The value of a fixed argument slot: arithmetic on controls becomes
        a computed control, inside a tuple (`band: (f - 1 Hz, f + 1 Hz)`) as
        well as on its own."""
        if is_computed_expr(expr):
            return self.ref(expr)
        if isinstance(expr, (IRArray, IRTuple)):
            elements = tuple(self.fixed(x) for x in expr.elements)
            if all(n is o for n, o in zip(elements, expr.elements, strict=True)):
                return expr
            return replace(expr, elements=elements)
        return self.expr(expr)

    def arg(self, a: IRArg, *, fixed: bool = False) -> IRArg:
        value = self.fixed(a.value) if fixed else self.expr(a.value)
        return a if value is a.value else replace(a, value=value)


def switch_defaults(ir: IRProtocol) -> dict[str, float]:
    """Every declared control's value at its declared default, switches as
    1.0/0.0 — `control_defaults` for the controls a computed one may read."""
    from .eval_ import control_defaults  # lazy: eval_ imports this module

    return control_defaults(ir)


def lower_protocol(
    ir: IRProtocol, defaults: Mapping[str, float] | None = None
) -> tuple[IRProtocol, dict[str, ComputedControl]]:
    """Replace every switch-holding control expression, and every computed
    control expression in a fixed argument slot, with a computed control.

    Walks the expressions the engines run, in a fixed order (derives,
    thresholds, inhibits — metric then threshold —, the reward's continuous,
    event, components' signal then weight, the reward bundles' continuous then
    event, then the output bindings), naming computed controls `@0`, `@1`, ...
    by first appearance; structurally identical expressions share one entry.
    A protocol with neither comes back as the same object.
    """
    lw = _Lowerer(defaults if defaults is not None else switch_defaults(ir))
    derives = {
        k: (d if (e := lw.expr(d.expression)) is d.expression else replace(d, expression=e))
        for k, d in ir.derives.items()
    }
    thresholds = {
        k: (t if (c := lw.expr(t.threshold_call)) is t.threshold_call
            else replace(t, threshold_call=c))
        for k, t in ir.thresholds.items()
    }
    inhibits = {}
    for k, ih in ir.inhibits.items():
        metric = lw.expr(ih.metric)
        thr = lw.expr(ih.threshold)
        inhibits[k] = (
            ih if metric is ih.metric and thr is ih.threshold
            else replace(ih, metric=metric, threshold=thr)
        )

    def reward(r):
        cont = lw.expr(r.continuous)
        event = lw.expr(r.event)
        comps = []
        for c in r.components:
            sig = lw.expr(c.signal)
            # A weight is a fixed slot too: the Rust core reads a number or a
            # control ref there and nothing else, so `weight = w * 2` ran on
            # the Python engine and stopped the Rust one at construction.
            weight = lw.fixed(c.weight)
            comps.append(c if sig is c.signal and weight is c.weight
                         else replace(c, signal=sig, weight=weight))
        comps_t = tuple(comps)
        if (cont is r.continuous and event is r.event
                and all(n is o for n, o in zip(comps_t, r.components, strict=True))):
            return r
        return replace(r, continuous=cont, event=event, components=comps_t)

    top = reward(ir.reward)
    bundles = {k: reward(rb) for k, rb in ir.reward_bundles.items()}
    output = {k: lw.expr(e) for k, e in ir.output.items()}
    if not lw.computed:
        return ir, {}
    return (
        replace(
            ir,
            derives=derives,
            thresholds=thresholds,
            inhibits=inhibits,
            reward=top,
            reward_bundles=bundles,
            output=output,
        ),
        dict(lw.computed),
    )


# ---------------------------------------------------------------------------
# Seed liveness (SPEC §4.9.4): which switch positions read a control
# ---------------------------------------------------------------------------


def _paths_to(expr: IRExpr | None, target: str, path: tuple, out: list) -> None:
    """Collect, for every `control_ref` to `target`, the switch positions
    (`(switch_ref, taken_branch)` pairs, outermost first) it sits under."""
    if expr is None:
        return
    if isinstance(expr, IRControlRef):
        if expr.target == target:
            out.append(path)
        return
    if isinstance(expr, IRSwitch):
        _paths_to(expr.cond, target, path, out)
        _paths_to(expr.then_branch, target, path + ((expr.cond, True),), out)
        _paths_to(expr.else_branch, target, path + ((expr.cond, False),), out)
        return
    for child in _children(expr):
        _paths_to(child, target, path, out)


def live_when(roots: Iterable[IRExpr | None], target: str) -> IRExpr | None:
    """The condition under which `target` is read, or None when it is read in
    every switch position (or not at all — the caller drops such a seed).

    Built from existing nodes only: a `control_ref` to a switch, `conditional`
    and `bool`. `a AND x` is `a ? x : false` (`a ? false : x` for an else
    branch), `p OR q` is `p ? true : q`.
    """
    paths: list[tuple] = []
    for root in roots:
        _paths_to(root, target, (), paths)
    if not paths or any(not p for p in paths):
        return None
    unique: list[tuple] = []
    keys: list[tuple] = []
    for p in paths:
        k = tuple((ref.target, taken) for ref, taken in p)
        if k not in keys:
            keys.append(k)
            unique.append(p)

    true, false = IRBoolLit(value=True), IRBoolLit(value=False)

    def conj(path: tuple) -> IRExpr:
        (ref, taken), rest = path[0], path[1:]
        sw = IRControlRef(target=ref.target, dims=ref.dims)
        inner = conj(rest) if rest else None
        if inner is None:
            if taken:
                return sw
            return IRConditional(cond=sw, then_branch=false, else_branch=true,
                                 stream_type=BOOLEAN_STREAM)
        if taken:
            return IRConditional(cond=sw, then_branch=inner, else_branch=false,
                                 stream_type=BOOLEAN_STREAM)
        return IRConditional(cond=sw, then_branch=false, else_branch=inner,
                             stream_type=BOOLEAN_STREAM)

    result = conj(unique[-1])
    for p in reversed(unique[:-1]):
        result = IRConditional(cond=conj(p), then_branch=true, else_branch=result,
                               stream_type=BOOLEAN_STREAM)
    return result


__all__ = [
    "COMPUTED_SIGIL",
    "ComputedControl",
    "contains_switch",
    "control_reads",
    "evaluate",
    "fixed_slot_values",
    "is_computed_expr",
    "is_computed_target",
    "is_control_expr",
    "is_switch_expr",
    "live_when",
    "lower_protocol",
]
