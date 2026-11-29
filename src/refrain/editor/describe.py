from __future__ import annotations

from typing import Any

import refrain
from refrain import ast as A
from refrain.editor.catalog import _fmt_num
from refrain.editor.render import RENDERABLE_CONTROL_KINDS
from refrain.ir import IRControlRef, IRNumberLit
from refrain.resolver import resolve


def _num(expr: Any):
    return getattr(expr, "value", None)


def _seed_view(seed: Any) -> dict:
    """Serialize a control's baseline-seed rule for the protocol-model. `from`
    and a bound `target_pct` are emitted as the bare names the surface uses
    (`derive/env` -> `env`, `control/reward_pct` -> `{"bind": "reward_pct"}`);
    a literal target_pct stays a number."""
    tp = seed.target_pct
    if isinstance(tp, IRControlRef):
        target: Any = {"bind": tp.target.removeprefix("control/")}
    elif isinstance(tp, IRNumberLit):
        target = tp.value
    else:                                   # resolver guarantees number | percent-ref
        target = _num(tp)
    view = {
        "statistic": seed.statistic,
        "from": seed.from_entity.removeprefix("derive/"),
        "window_ms": seed.window_ms,
        "target_pct": target,
    }
    # `scale` only when it is doing something. An absent `scale` resolves to
    # 1.0 and the IR omits it at 1.0 too, so emitting the key unconditionally
    # would add it to every seeded model that never declared one.
    if seed.scale != 1.0:
        view["scale"] = seed.scale
    return view


def _seed_view_from_ast(be: A.BlockExpr) -> dict:
    """`_seed_view`'s shape, read straight off the AST instead of the IR.

    The resolver deliberately withholds a seed whose control mode-folding left
    unreferenced ("dead seed: control folded out — do not attach"), which is
    right for the runtime: nothing should compute it. The editor is a different
    audience. `describe_protocol` still lists that control, so taking its seed
    only from the resolved IR showed the control while silently losing its
    seeding rule — and re-rendering then wrote a protocol whose other mode had
    lost it for good.

    Emits the same types the IR path does (floats), so a seed looks identical
    whether or not the active mode happens to reference its control.
    """
    bm = _body_map(be)
    target = _slot_from_expr(bm["target_pct"])
    view = {
        "statistic": be.name,
        "from": bm["from"].value,
        "window_ms": _to_ms(bm["window"]),
        "target_pct": float(target) if isinstance(target, (int, float)) else target,
    }
    # Both paths carry the scale or neither does. This one exists for a seed
    # the resolver folded out, and a protocol that round-tripped through only
    # the other would re-render with its multiplier missing. Gated on 1.0 for
    # the same reason as `_seed_view`, so an explicit `scale = 1.0` and an
    # absent one give the same model.
    scale = bm.get("scale")
    if scale is not None and float(scale.value) != 1.0:
        view["scale"] = float(scale.value)
    return view


def _ast_control_seeds(ast: A.File) -> dict:
    """control name -> its `seed = <statistic> { ... }` block, from the AST."""
    out: dict = {}
    for stmt in ast.protocol.body:
        if not (isinstance(stmt, A.SectionBlock) and stmt.keyword == "controls"):
            continue
        for a in stmt.body:
            if not (isinstance(a, A.Assignment) and isinstance(a.value, A.BlockExpr)):
                continue
            seed = _body_map(a.value).get("seed")
            if isinstance(seed, A.BlockExpr):
                out[a.target] = seed
    return out


def _control_view(name: str, ctl: Any, ast_seed: Any = None) -> dict:
    view = {
        "name": name,
        "kind": ctl.type_kind,
        "default": _num(ctl.default),
        "unit": getattr(ctl.default, "unit", None),
        "range": [_num(ctl.range_low), _num(ctl.range_high)] if ctl.range_low is not None else None,
        "label": ctl.label or name,
        "live_tunable": bool(ctl.live_tunable),
    }
    if getattr(ctl, "seed", None) is not None:
        view["seed"] = _seed_view(ctl.seed)
    elif ast_seed is not None:
        view["seed"] = _seed_view_from_ast(ast_seed)
    return view


def _placement_view(name: str, ctl: Any) -> dict:
    view = {
        "name": name, "kind": ctl.kind,
        "allowed": [list(a) if isinstance(a, tuple) else a for a in ctl.allowed],
        "default": list(ctl.default_placement),
        "label": ctl.label or name, "final": bool(ctl.final),
    }
    if ctl.kind == "set":
        view["set_min"], view["set_max"] = ctl.set_min, ctl.set_max
    return view


def _mode_view(name: str, ctl: Any) -> dict:
    return {
        "name": name,
        "kind": "mode",
        "choices": list(ctl.choices),
        "default": ctl.default_mode,
        "label": ctl.label or name,
        "final": bool(ctl.final),
    }


def _diag(exc: Exception) -> dict:
    loc = getattr(exc, "loc", None)
    return {"severity": "error", "message": str(exc),
            "line": getattr(loc, "line", None), "col": getattr(loc, "col", None)}


def _meta_from_ast(ast: Any) -> dict:
    out: dict = {}
    for stmt in ast.protocol.body:
        if isinstance(stmt, A.SectionBlock) and stmt.keyword == "meta":
            for a in stmt.body:
                v = a.value
                out[a.target] = ([getattr(e, "value", None) for e in v.elements]
                                 if isinstance(v, (A.Array, A.Tuple)) else getattr(v, "value", None))
    return out


class _NotInSubset(Exception):
    pass


def _body_map(stmt) -> dict:
    return {a.target: a.value for a in stmt.body if isinstance(a, A.Assignment)}


def _arg(call: A.Call, name: str):
    for a in call.args:
        if a.name == name:
            return a.value
    return None


def _slot_from_expr(expr):
    if isinstance(expr, A.NumberLit):
        return expr.value
    if isinstance(expr, A.StringLit):
        return expr.value
    if isinstance(expr, A.NameRef):
        return {"bind": expr.name}
    if isinstance(expr, A.MemberAccess):           # pair placement member, e.g. coh.a
        return {"bind": f"{expr.target.name}.{expr.member}"}
    if isinstance(expr, (A.Conditional, A.BinaryOp)):
        # A mode-gated value, e.g. `artifact_guard == "on" ? strictness : 100`.
        # The editor cannot offer this as a slider, so it carries the source
        # text through unchanged and renders it back verbatim; that keeps the
        # protocol authorable in the editor without the editor pretending to
        # understand the expression.
        return {"expr": _expr_to_str(expr)}
    raise _NotInSubset(f"unsupported slot expr {type(expr).__name__}")


def _to_ms(num: A.NumberLit) -> float:
    return num.value * {"ms": 1, "s": 1000, "min": 60000}[num.unit]


def _expr_to_str(e) -> str:
    if isinstance(e, A.NumberLit):
        return _fmt_num(e.value) + (f" {e.unit}" if e.unit else "")
    if isinstance(e, A.StringLit):
        return f'"{e.value}"'
    if isinstance(e, A.BoolLit):
        return "true" if e.value else "false"
    if isinstance(e, A.NameRef):
        return e.name
    if isinstance(e, A.MemberAccess):
        return f"{_expr_to_str(e.target)}.{e.member}"
    if isinstance(e, A.Conditional):
        return f"{_expr_to_str(e.cond)} ? {_expr_to_str(e.then_branch)} : {_expr_to_str(e.else_branch)}"
    if isinstance(e, A.BinaryOp):
        return f"{_expr_to_str(e.left)} {e.op} {_expr_to_str(e.right)}"
    if isinstance(e, (A.Tuple, A.Array)):
        open_, close = ("(", ")") if isinstance(e, A.Tuple) else ("[", "]")
        return open_ + ", ".join(_expr_to_str(x) for x in e.elements) + close
    raise _NotInSubset(f"expr {type(e).__name__}")


def _match_input(decl: A.NamedDecl) -> dict:
    body = _body_map(decl)
    # An `input` carries nothing but its montage through the editor, so a
    # `unit = "<surface unit>"` declaration would be dropped on render and the
    # signal would silently revert to microvolts — a Celsius protocol coming
    # back as a microvolt one with the same numbers. Refuse the protocol
    # instead: out-of-subset is visible, a retyped signal is not.
    if "unit" in body:
        raise _NotInSubset('input carries an explicit unit')
    montage = body.get("montage")
    if isinstance(montage, A.Call) and montage.callee == "referential":
        return {"name": decl.name, "block": "montage.referential",
                "slots": {"active": _slot_from_expr(_arg(montage, "active")),
                          "reference": _slot_from_expr(_arg(montage, "reference"))}}
    if isinstance(montage, A.Call) and montage.callee == "passthrough":
        return {"name": decl.name, "block": "montage.passthrough", "slots": {}}
    if isinstance(montage, A.Call) and montage.callee == "bipolar":
        if _arg(montage, "pair") is not None:
            return {"name": decl.name, "block": "montage.bipolar",
                    "slots": {"pair": _slot_from_expr(_arg(montage, "pair"))}}
        return {"name": decl.name, "block": "montage.bipolar_lit",
                "slots": {"plus": _slot_from_expr(_arg(montage, "plus")),
                          "minus": _slot_from_expr(_arg(montage, "minus"))}}
    raise _NotInSubset("montage not referential/passthrough/bipolar")


def _match_derive(decl: A.NamedDecl) -> dict:
    bm = _body_map(decl)
    if "formula" in bm:
        f = bm["formula"]
        if isinstance(f, A.BinaryOp) and f.op in ("/", "-") \
           and isinstance(f.left, A.StringLit) and isinstance(f.right, A.StringLit):
            block = "derive.ratio" if f.op == "/" else "derive.difference"
            return {"name": decl.name, "block": block,
                    "slots": {"a": f.left.value, "b": f.right.value}}
        if isinstance(f, A.BinaryOp) and f.op == "-" \
           and isinstance(f.left, A.StringLit) and isinstance(f.right, A.NameRef):
            # Right operand is a CONTROL, not a stream -- an unquoted name. The
            # block's template renders it unquoted for exactly that reason, so
            # `derive.difference`'s `"{a}" - "{b}"` cannot stand in: it would
            # emit a reference to a stream that does not exist.
            #
            # This is thermal biofeedback's shape, "rise above the baseline
            # this session seeded and froze". Subtraction only: nothing needs
            # to divide by a control, and an unused block is a block whose
            # round trip nothing exercises.
            return {"name": decl.name, "block": "derive.difference_control",
                    "slots": {"a": f.left.value, "b": f.right.name}}
        if isinstance(f, A.Call) and f.callee == "coherence":
            ia = _arg(f, "input_a") or (f.args[0].value if len(f.args) > 0 else None)
            ib = _arg(f, "input_b") or (f.args[1].value if len(f.args) > 1 else None)
            win = _arg(f, "window")
            if win is None:                       # positional, window-less form
                return {"name": decl.name, "block": "derive.coherence_band",
                        "slots": {"input_a": ia.value, "input_b": ib.value,
                                  "band": _expr_to_str(_arg(f, "band"))}}
            return {"name": decl.name, "block": "derive.coherence",
                    "slots": {"input_a": ia.value, "input_b": ib.value,
                              "band": _expr_to_str(_arg(f, "band")),
                              "window_ms": _to_ms(win)}}
        raise _NotInSubset(f"formula derive '{decl.name}' not in subset")
    pipe = bm.get("pipeline")
    if not isinstance(pipe, A.Array):
        raise _NotInSubset(f"derive '{decl.name}' is not pipeline-form")
    calls = pipe.elements
    names = [c.callee for c in calls if isinstance(c, A.Call)]
    if names == ["rectify"] and len(calls) == 1:  # e.g. |theta - alpha| asymmetry
        return {"name": decl.name, "block": "derive.rectify", "from": bm["from"].value, "slots": {}}
    if names == ["smooth"] and len(calls) == 1:  # tonic level (GSR / temperature)
        # No band anywhere: these signals train a smoothed level, not band power.
        return {"name": decl.name, "block": "derive.level", "from": bm["from"].value,
                "slots": {"smooth_tau": _to_ms(_arg(calls[0], "tau"))}}
    if names == ["bandpass", "hilbert", "magnitude", "smooth"] and len(calls) == 4:
        bp, sm = calls[0], calls[3]
        center, bw, band = _arg(bp, "center"), _arg(bp, "bandwidth"), _arg(bp, "band")
        if center is not None:                              # center + ratio form
            if not (isinstance(bw, A.Call) and bw.callee == "ratio"):
                raise _NotInSubset("envelope needs center + bandwidth: ratio(R)")
            return {"name": decl.name, "block": "derive.envelope", "from": bm["from"].value,
                    "slots": {"center": _slot_from_expr(center),
                              "ratio": bw.args[0].value.value,
                              "smooth_tau_ms": _to_ms(_arg(sm, "tau"))}}
        if isinstance(band, (A.Tuple, A.Array)) and len(band.elements) == 2:
            # Edges may be literals OR paired `frequency` controls — the
            # flagship protocols bind them (smr.refrain:113), so let
            # _slot_from_expr decide what an edge may hold rather than
            # repeating a type list that would drift from it.
            order = _arg(bp, "order")
            return {"name": decl.name, "block": "derive.envelope_band", "from": bm["from"].value,
                    "slots": {"band_low_hz": _slot_from_expr(band.elements[0]),
                              "band_high_hz": _slot_from_expr(band.elements[1]),
                              "order": order.value if order is not None else 4,
                              "smooth_tau_ms": _to_ms(_arg(sm, "tau"))}}
        raise _NotInSubset("envelope needs center + bandwidth: ratio(R), or band: (lo, hi)")
    if names == ["band_envelope"] and len(calls) == 1:   # declared-latency envelope
        be = calls[0]
        band = _arg(be, "band")
        if not (isinstance(band, (A.Tuple, A.Array)) and len(band.elements) == 2):
            raise _NotInSubset("band_envelope needs band: (lo, hi)")
        if _arg(be, "taps") is not None:
            # `taps` sizes the filter and this block has no slot for it, so
            # accepting the derive would drop it on render and quietly change
            # the filter. Out of subset is the honest answer.
            raise _NotInSubset("band_envelope with explicit taps not in subset")
        if _arg(be, "kind") is not None:
            # Same reason as `taps`: the block has no slot for the design, so
            # rendering would drop it and hand back a different filter.
            raise _NotInSubset("band_envelope with explicit kind not in subset")
        return {"name": decl.name, "block": "derive.envelope_declared",
                "from": bm["from"].value,
                "slots": {"band_low_hz": _slot_from_expr(band.elements[0]),
                          "band_high_hz": _slot_from_expr(band.elements[1]),
                          "latency_ms": _to_ms(_arg(be, "latency"))}}
    if names == ["bandpass", "rectify", "smooth"] and len(calls) == 3:  # low-Fs envelope (HRV)
        bp, sm = calls[0], calls[2]
        band = _arg(bp, "band")
        if band is None:
            raise _NotInSubset("lf_envelope bandpass needs a literal band")
        return {"name": decl.name, "block": "derive.lf_envelope", "from": bm["from"].value,
                "slots": {"band": _expr_to_str(band), "smooth_tau": _to_ms(_arg(sm, "tau"))}}
    if names == ["auto_range"] and len(calls) == 1:
        ar = calls[0]
        return {"name": decl.name, "block": "derive.auto_range", "from": bm["from"].value,
                "slots": {"window_ms": _to_ms(_arg(ar, "window")),
                          "percentile": _expr_to_str(_arg(ar, "percentile"))}}
    raise _NotInSubset(f"derive '{decl.name}' pipeline {names} not in subset")


def _match_reward_component(decl: A.NamedDecl) -> dict:
    bm = _body_map(decl)
    if "metric" in bm and "action" in bm:  # artifact-rejection inhibit (bandpower + mute)
        metric, thr, action = bm["metric"], bm["threshold"], bm["action"]
        # `mute` only. The block's template renders `action = mute(release: ...)`
        # unconditionally, so accepting any other action re-rendered it AS a
        # mute: a `freeze` inhibit silently became a muting one, and a `flag`
        # inhibit — which gates nothing at all — became a silencing one.
        #
        # The reason is round-trip fidelity, not runtime behaviour. At runtime
        # `freeze` and `mute` are the same gate: `FreezeAction.gate` is the
        # same hangover state machine as `MuteAction.gate` (same constructor,
        # same loop, differing in a local name and one redundant `else`), the
        # Rust core maps `"mute" | "freeze"` to one `InhibitGate`, and neither
        # engine holds the last value (`docs/SPEC.md` §4.6, §7.4). Measured
        # rather than read off the source:
        # `tests/test_eval_mute_gating.py` now runs the same protocol under
        # both spellings and compares the gated taps on both backends. What
        # differs is the
        # document and the wire: `action_kind` carries `"freeze"`, and the
        # editor's promise is to give back the source the author wrote. Handing
        # back a `mute` where they wrote a `freeze` breaks that promise however
        # the two behave, and would also change the emitted IR. Out of subset
        # is the honest answer, the same call `band_envelope` with explicit
        # `taps` already makes. (`flag` is a behaviour change as well as an
        # IR one — it gates nothing — which is the stronger half of the same
        # case.)
        #
        # `kind` is legal on a mute OR a freeze inhibit, so the label this
        # release adds makes a freeze artifact gate a more attractive thing to
        # write than it was. Nothing in the repository uses one today, so this
        # moves no existing protocol — it moves a future one from silently
        # corrupted to correctly reported.
        act = getattr(action, "callee", None)
        if act != "mute":
            raise _NotInSubset(
                f"artifact inhibit action is {act or type(action).__name__}, not mute; "
                "this block renders only mute(release: ...), so accepting it would "
                "re-render the inhibit as a mute")
        band = _arg(metric, "band")
        # `kind = "artifact" | "trained"` changes what the engine scores, so a
        # model that dropped it would re-render a different protocol. Note the
        # name collision: the model's `kind` key here is the declaration
        # keyword (`reward`/`inhibit`), the *slot* named `kind` is the label.
        label = bm.get("kind")
        kind_slot = {} if label is None else {"kind": label.value}
        # `exempt` has no slot in this block, and the block's promise is to
        # give back the source the author wrote. Dropping it would re-render a
        # protocol whose detector fires through contamination as one whose
        # detector freezes in it — the precise failure the field was added to
        # fix, reintroduced by the tool meant to preserve it. Out of subset is
        # the honest answer, as for `freeze` above.
        #
        # Reachable only through an artifact MUTE: an artifact flag is already
        # refused by the action check above. A mute plus `exempt` is a narrower
        # thing to write (the audio is gated regardless, so the exemption only
        # frees the hold clock) but it resolves, so it can reach here.
        if "exempt" in bm:
            raise _NotInSubset(
                "artifact inhibit declares `exempt`, which this block has no "
                "slot for; accepting it would re-render the inhibit without "
                "the exemption and silently re-freeze the channels it names")
        return {"name": decl.name, "kind": decl.keyword, "block": "inhibit.artifact",
                "slots": {"input": _arg(metric, "input").value,
                          "band_low_hz": _slot_from_expr(band.elements[0]),
                          "band_high_hz": _slot_from_expr(band.elements[1]),
                          "metric_window_ms": _to_ms(_arg(metric, "window")),
                          "target_pct": _slot_from_expr(_arg(thr, "target_pct")),
                          "thr_window_ms": _to_ms(_arg(thr, "window")),
                          "release_ms": _to_ms(_arg(action, "release")),
                          **kind_slot}}
    sig = bm.get("signal")
    if not isinstance(sig, A.Call) or sig.callee != "sigmoid":
        raise _NotInSubset("reward component signal not a sigmoid()")
    ref = sig.args[0].value
    midpoint = _arg(sig, "midpoint")
    if (isinstance(ref, A.BinaryOp) and ref.op == "/"  # graded: sigmoid(<a>/<b>, midpoint: <num>)
            and isinstance(ref.left, A.StringLit) and isinstance(ref.right, A.StringLit)):
        return {"name": decl.name, "kind": decl.keyword, "block": "reward.component_ratio",
                "slots": {"num": ref.left.value, "den": ref.right.value,
                          "midpoint": midpoint.value, "steepness": _arg(sig, "steepness").value,
                          "weight": _slot_from_expr(bm.get("weight"))}}
    if not isinstance(ref, A.StringLit) or midpoint is None or midpoint.unit != "uV":
        raise _NotInSubset("reward component needs sigmoid(<ref>, midpoint: <uV>, steepness:)")
    return {"name": decl.name, "kind": decl.keyword, "block": "reward.component",
            "slots": {"signal": ref.value, "midpoint": midpoint.value,
                      "steepness": _arg(sig, "steepness").value,
                      "weight": _slot_from_expr(bm.get("weight"))}}


def _match_threshold_type(t) -> dict:
    """Match a threshold `type` expression to its `{block, slots}` shape.

    Shared by the plain threshold path and each branch of a mode-conditional
    ternary threshold (`_match_conditional_threshold`) — a percentile/absolute
    call means the same thing, and renders the same way, in either position.
    """
    if isinstance(t, A.Call) and t.callee == "percentile":
        return {"block": "threshold.percentile",
                "slots": {"target_pct": _slot_from_expr(_arg(t, "target_pct")),
                          "window_ms": _to_ms(_arg(t, "window"))}}
    if isinstance(t, A.Call) and t.callee == "absolute":
        named = _arg(t, "value")
        if named is not None:                     # absolute(value: <control|literal>)
            return {"block": "threshold.absolute", "slots": {"value": _slot_from_expr(named)}}
        return {"block": "threshold.absolute_lit",  # positional: absolute(8 uV)
                "slots": {"value": _slot_from_expr(t.args[0].value)}}
    raise _NotInSubset(f"threshold {getattr(t, 'callee', '?')} not in subset")


def _match_conditional_threshold(name: str, signal: str, t: A.Conditional,
                                  mode_decls: dict) -> dict:
    """Match a mode-folded ternary threshold: `type = <mode> == "<choice>"
    ? <call> : <call>`. This is the adaptive/baseline collapse the protocol
    library restructured around (refrain's resolver folds it at resolve time
    via `_fold_mode_conditionals`/`_eval_mode_condition`), so the condition
    must be exactly a mode-control name compared to a string literal — anything
    looser (reversed operands, `!=`, a non-mode name) is left out of subset
    rather than guessed at.
    """
    cond = t.cond
    if not (isinstance(cond, A.BinaryOp) and cond.op == "=="
            and isinstance(cond.left, A.NameRef) and isinstance(cond.right, A.StringLit)):
        raise _NotInSubset("conditional threshold condition not <mode-control> == \"<choice>\"")
    mode_name = cond.left.name
    if mode_name not in mode_decls:
        raise _NotInSubset(f"conditional threshold condition '{mode_name}' not a declared mode")
    return {"name": name, "block": "threshold.conditional", "signal": signal,
            "mode_control": mode_name, "equals": cond.right.value,
            "mode_decl": mode_decls[mode_name],
            "when_true": _match_threshold_type(t.then_branch),
            "when_false": _match_threshold_type(t.else_branch)}


def _match_threshold(decl: A.NamedDecl, mode_decls: dict) -> dict:
    bm = _body_map(decl)
    t = bm["type"]
    if isinstance(t, A.Conditional):
        node = _match_conditional_threshold(decl.name, bm["signal"].value, t, mode_decls)
    else:
        node = {"name": decl.name, "signal": bm["signal"].value, **_match_threshold_type(t)}
    if bool(getattr(bm.get("live_tunable"), "value", False)):  # threshold-level live flag
        node["live_tunable"] = True
    return node


def _mode_decls_by_name(p: A.Protocol) -> dict:
    """Map mode-control name -> {choices, default, label, final, insert_before}
    straight off the AST `controls` section.

    A mode-conditional threshold's condition names a mode control by
    reference; the resolver only folds the ternary (and thus only ever
    resolves) when that control is actually declared as `mode { ... }`
    (`_eval_mode_condition` requires `type_kind == "mode"`). Unlike a
    percent/voltage control, dropping this declaration on render doesn't just
    make it un-editable — it makes the protocol fail to resolve at all.

    This function covers *every* mode decl, not just conditional-referenced
    ones: `_build_model` uses it to fold every mode control (referenced or
    not) into `model["controls"]` at its original position. The
    conditional-threshold node's own `mode_decl` field is redundant with that
    (kept for readability) — `render.py` renders a mode exactly once, from
    `model["controls"]`.

    `insert_before` (the next plain-kind control declared after it in source,
    or None if it trails them all) lets `_build_model` reinsert the mode
    control at its original position — every real protocol declares it before
    the controls whose branch it selects (or, for an unrelated mode, wherever
    it happened to be declared), and the resolver's `topological_order` is
    source-position-sensitive, so appending it at the end would flip that
    order and fail the round-trip IR comparison.
    """
    out: dict = {}
    for stmt in p.body:
        if not (isinstance(stmt, A.SectionBlock) and stmt.keyword == "controls"):
            continue
        assigns = [a for a in stmt.body if isinstance(a, A.Assignment)]
        for i, a in enumerate(assigns):
            if not (isinstance(a.value, A.BlockExpr) and a.value.name == "mode"):
                continue
            fields = _body_map(a.value)
            choices = fields.get("choices")
            default = fields.get("default")
            if not isinstance(choices, A.Array) or not isinstance(default, A.StringLit):
                continue  # malformed mode decl — let the resolver's own error surface
            insert_before = next(
                (later.target for later in assigns[i + 1:]
                 if isinstance(later.value, A.BlockExpr)
                 and later.value.name not in ("mode", "placement")),
                None,
            )
            out[a.target] = {
                "choices": [e.value for e in choices.elements],
                "default": default.value,
                "label": getattr(fields.get("label"), "value", None) or a.target,
                "final": bool(getattr(fields.get("final"), "value", False)),
                "insert_before": insert_before,
            }
    return out


def _placement_anchors(p: A.Protocol) -> dict:
    """Map placement-control name -> the next plain-kind control declared after
    it in source, or None if it trails them all.

    Same anchor, and the same reason, as `_mode_decls_by_name`: the resolver's
    `topological_order` is source-position-sensitive, and `render.py` emits
    `model["placements"]` as its own group. A placement authored *after* the
    plain controls (`smr.refrain:223`, under "Advanced: site") therefore came
    back out at the top of the block, resolving fine but producing a different
    IR. Four of the flagship protocols do exactly that.

    Placements are kept in their own model list rather than folded into
    `controls` the way modes are, because consumers read `model["placements"]`
    directly; this carries the position as data instead of moving the view.
    """
    out: dict = {}
    for stmt in p.body:
        if not (isinstance(stmt, A.SectionBlock) and stmt.keyword == "controls"):
            continue
        assigns = [a for a in stmt.body if isinstance(a, A.Assignment)]
        for i, a in enumerate(assigns):
            if not (isinstance(a.value, A.BlockExpr) and a.value.name == "placement"):
                continue
            out[a.target] = next(
                (later.target for later in assigns[i + 1:]
                 if isinstance(later.value, A.BlockExpr)
                 and later.value.name not in ("mode", "placement")),
                None,
            )
    return out


def _tolerance_slot(ev: A.Call) -> dict:
    """A reward dwell's optional `tolerance:` argument, as the catalog's
    optional `tolerance` slot — `{}` when the source declares none.

    Read in one place and splatted into every arm of `_match_reward` below.
    There are four sites in that function that read the dwell's `duration`,
    and they feed the catalog's eight `kind: "reward"` blocks between them; a
    helper that every arm splats is what stops one family quietly losing its
    tolerance while the round-trip stays green (describe dropping a field that
    render also omits re-renders byte-identically).
    """
    tol = _arg(ev, "tolerance")
    return {} if tol is None else {"tolerance": _expr_to_str(tol)}


def _match_reward(block: A.SectionBlock) -> dict:
    bm = _body_map(block)
    if getattr(bm.get("combine"), "value", None) == "all":   # Mode 2b: set placement, all sites
        ev = bm.get("event")
        cond = _arg(ev, "condition") if isinstance(ev, A.Call) else None
        if not (isinstance(ev, A.Call) and ev.callee == "dwell"
                and isinstance(cond, A.Call) and cond.callee in ("above", "below")):
            raise _NotInSubset("set-all reward event not dwell(above/below)")
        return {"name": None, "block": "reward.set_all",
                "slots": {"direction": cond.callee, "signal": cond.args[0].value.value,
                          "threshold": cond.args[1].value.value,
                          "dwell": _expr_to_str(_arg(ev, "duration")),
                          **_tolerance_slot(ev)}}
    if "combine" in bm:                                   # weighted composite
        cont = bm.get("continuous")
        ev = bm.get("event")
        cond = _arg(ev, "condition") if isinstance(ev, A.Call) else None
        if not (isinstance(cont, A.MemberAccess) and cont.member == "composite"):
            raise _NotInSubset("weighted reward continuous not reward.composite")
        if not (isinstance(ev, A.Call) and ev.callee == "dwell"
                and isinstance(cond, A.Call) and cond.callee == "above"
                and isinstance(cond.args[0].value, A.MemberAccess)
                and cond.args[0].value.member == "composite"):
            raise _NotInSubset("weighted reward event not dwell(above(reward.composite, ..))")
        return {"name": None, "block": "reward.weighted",
                "slots": {"threshold": cond.args[1].value.value,
                          "dwell": _expr_to_str(_arg(ev, "duration")),
                          **_tolerance_slot(ev)}}
    ev, cont = bm.get("event"), bm.get("continuous")
    if not isinstance(ev, A.Call) or ev.callee != "dwell":
        raise _NotInSubset("reward.event not a dwell()")
    cond = _arg(ev, "condition")
    if isinstance(cond, A.Call) and cond.callee in ("all_of", "any_of"):  # compound operant: target + inhibits
        combinator = cond.callee
        arr = cond.args[0].value
        if not isinstance(arr, (A.Array, A.Tuple)):
            raise _NotInSubset(f"{combinator} arg not a list")
        parts = []
        for c in arr.elements:
            if not (isinstance(c, A.Call) and c.callee in ("above", "below")):
                raise _NotInSubset(f"{combinator} condition not above/below")
            if not (isinstance(c.args[0].value, A.StringLit) and isinstance(c.args[1].value, A.StringLit)):
                raise _NotInSubset(f"{combinator} condition args not string refs")
            parts.append(f'{c.callee}("{c.args[0].value.value}", "{c.args[1].value.value}")')
        if not (isinstance(cont, A.Call) and cont.callee == "sigmoid"):
            raise _NotInSubset("compound reward continuous not a sigmoid()")
        carg = cont.args[0].value
        dwell = _expr_to_str(_arg(ev, "duration"))
        tol = _tolerance_slot(ev)
        if (isinstance(carg, A.BinaryOp) and carg.op == "/"
                and isinstance(carg.left, A.StringLit) and isinstance(carg.right, A.StringLit)):
            block = ("reward.operant_compound" if combinator == "all_of"
                     else "reward.operant_compound_anyof")
            return {"name": None, "block": block,
                    "slots": {"conditions": ", ".join(parts),
                              "cont_num": carg.left.value, "cont_den": carg.right.value,
                              "midpoint": _arg(cont, "midpoint").value,
                              "steepness": _arg(cont, "steepness").value, "dwell": dwell,
                              **tol}}
        if isinstance(carg, A.StringLit):         # bare-ref continuous (e.g. coherence)
            if combinator == "any_of":
                raise _NotInSubset("any_of compound with bare-ref continuous not in subset")
            return {"name": None, "block": "reward.operant_compound_abs",
                    "slots": {"conditions": ", ".join(parts), "cont_signal": carg.value,
                              "midpoint": _arg(cont, "midpoint").value,
                              "steepness": _arg(cont, "steepness").value, "dwell": dwell,
                              **tol}}
        raise _NotInSubset("compound sigmoid arg not a ref/ref ratio or bare ref")
    if not isinstance(cond, A.Call) or cond.callee not in ("above", "below"):
        raise _NotInSubset("reward condition not above/below")
    base = {"direction": cond.callee, "signal": cond.args[0].value.value,
            "threshold": cond.args[1].value.value, "dwell": _expr_to_str(_arg(ev, "duration")),
            **_tolerance_slot(ev)}
    if isinstance(cont, A.Call) and cont.callee == "sigmoid":
        arg = cont.args[0].value  # first positional arg of sigmoid
        mid = _arg(cont, "midpoint")
        if (isinstance(arg, A.BinaryOp) and arg.op == "/"
                and isinstance(arg.left, A.StringLit) and isinstance(arg.right, A.StringLit)):
            return {"name": None, "block": "reward.operant",
                    "slots": {**base, "cont_num": arg.left.value, "cont_den": arg.right.value,
                              "midpoint": mid.value, "steepness": _arg(cont, "steepness").value}}
        if isinstance(arg, A.StringLit) and mid is not None and mid.unit == "uV":  # sigmoid(<ref>, <uV>)
            return {"name": None, "block": "reward.operant_abs",
                    "slots": {**base, "cont_signal": arg.value, "midpoint_uv": mid.value,
                              "steepness": _arg(cont, "steepness").value}}
        raise _NotInSubset("sigmoid arg not a ref/ref ratio or bare ref with uV midpoint")
    if isinstance(cont, A.StringLit):                     # bare-ref continuous (HRV)
        return {"name": None, "block": "reward.passthrough",
                "slots": {**base, "cont_ref": cont.value}}
    raise _NotInSubset("reward.continuous not a sigmoid() or a bare ref")


def _match_outputs(block: A.SectionBlock) -> list:
    return [{"channel": a.target, "route": _expr_to_str(a.value)}
            for a in block.body if isinstance(a, A.Assignment)]


def _match_requires(block: A.SectionBlock) -> dict:
    # Preserve every requires field in source order (coupling/impedance/markers,
    # not just sample_rate/channels) so the clone round-trips losslessly.
    out: dict = {}
    for a in block.body:
        if not isinstance(a, A.Assignment):
            continue
        v = a.value
        out[a.target] = ([e.value for e in v.elements] if isinstance(v, (A.Array, A.Tuple))
                         else getattr(v, "value", None))
    out.setdefault("sample_rate", "")
    out.setdefault("channels", [])  # placement protocols declare sites, not a channels list
    return out


def _match_block(decl: A.NamedDecl) -> dict:
    bm = _body_map(decl)
    thr = bm.get("threshold")  # staged block activates a set of thresholds
    if not isinstance(thr, (A.Array, A.Tuple)):
        raise _NotInSubset("block needs threshold = [...]")
    view = {"name": decl.name, "thresholds": [e.value for e in thr.elements]}
    # `reseed` names the seeded controls this block re-measures at its
    # boundary. Emitted only when the source declares one, so a block written
    # before 0.25.0 keeps the model it already had. The resolver's companion
    # `reseed_holds` is deliberately absent: it is a dependency walk over
    # thresholds and hold conditions, baked once so both engines reset an
    # identical hold set, and an editor writing it back would be asserting a
    # walk it never did.
    reseed = bm.get("reseed")
    if isinstance(reseed, (A.Array, A.Tuple)):
        # Non-empty only, matching what `ir_json` does on the IR side
        # (`if b.reseed:`). An authored `reseed = []` is legal and means
        # nothing re-seeds, so emitting the empty list left the model carrying
        # a key that render then dropped — the model was not a fixed point
        # under render-then-describe, while the IR stayed identical and every
        # gate stayed green.
        if reseed.elements:
            view["reseed"] = [e.value for e in reseed.elements]
    elif reseed is not None:
        raise _NotInSubset("block reseed is not a list of control names")
    return view


def _match_session(block: A.SectionBlock) -> dict:
    phases = []
    for ph in _body_map(block)["phases"].elements:
        if getattr(ph, "name", None) == "repeat":
            # Render writes phases out literally; it has no template for a
            # repeated block, so a staged session stays outside the subset
            # rather than being flattened (which would drop the count control).
            raise _NotInSubset("session `repeat` not in subset")
        f = _body_map(ph)
        if isinstance(f.get("duration"), A.NameRef):
            raise _NotInSubset("phase duration set by a control not in subset")
        phase = {"name": f["name"].value,
                 "output_muted": bool(getattr(f.get("output_muted"), "value", False))}
        if "duration" in f:                       # absent for open-ended phases
            phase["duration_ms"] = _to_ms(f["duration"])
        if "block" in f:                          # staged: activates a named block
            phase["block"] = f["block"].value
        if "mode" in f:                           # `mode = timed_with_floor | open | ...`
            m = f["mode"]
            phase["mode"] = getattr(m, "name", None) or getattr(m, "value", None)
        phases.append(phase)
    return {"phases": phases}


def _build_model(ast, controls, placements=(), modes=()) -> dict:
    p = ast.protocol
    if p.extends is not None:                          # inheritance is not modelled
        raise _NotInSubset("extends not in subset")
    for c in list(controls) + list(modes):              # only kinds render can emit
        if c["kind"] not in RENDERABLE_CONTROL_KINDS:
            raise _NotInSubset(f"control kind '{c['kind']}' not renderable")
        if c["kind"] == "boolean" and (c.get("range") is not None or c.get("seed") is not None):
            # The generic control-resolve path doesn't reject range/seed on a
            # boolean kind, but render has no template slot for either — admit
            # only the shape it can reproduce exactly, not a lossy guess.
            raise _NotInSubset(f"boolean control '{c['name']}' has an unsupported range/seed")
    mode_decls = _mode_decls_by_name(p)
    inputs, derives, thresholds, outputs, reward_components, blocks = [], [], [], [], [], []
    reward, requires, session = None, {"sample_rate": "", "channels": []}, {"phases": []}
    for stmt in p.body:
        if isinstance(stmt, A.NamedDecl):
            if stmt.keyword == "input":
                inputs.append(_match_input(stmt))
            elif stmt.keyword == "derive":
                derives.append(_match_derive(stmt))
            elif stmt.keyword == "threshold":
                thresholds.append(_match_threshold(stmt, mode_decls))
            elif stmt.keyword == "block":                # staged: per-phase threshold set
                blocks.append(_match_block(stmt))
            elif stmt.keyword in ("reward", "inhibit"):  # named weighted-composite components
                reward_components.append(_match_reward_component(stmt))
            else:
                raise _NotInSubset(f"named decl '{stmt.keyword}' not in subset")
        elif isinstance(stmt, A.SectionBlock):
            if stmt.keyword == "reward":
                reward = _match_reward(stmt)
            elif stmt.keyword == "output":
                outputs = _match_outputs(stmt)
            elif stmt.keyword == "requires":
                requires = _match_requires(stmt)
            elif stmt.keyword == "session":
                session = _match_session(stmt)
            elif stmt.keyword in ("meta", "controls", "groups"):
                pass  # meta/controls handled by describe_protocol; groups inlined into
                      # placement `allowed` at render time, so the section is dropped
            else:
                raise _NotInSubset(f"section '{stmt.keyword}' not in subset")

    # Carry each placement's authored position so render.py can put it back
    # where it was written (see `_placement_anchors`).
    anchors = _placement_anchors(p)
    placements = [{**pl, "insert_before": anchors.get(pl["name"])} for pl in placements]

    # Fold every declared mode control into the control list at its original
    # source position, using the very same `insert_before` anchor computed
    # for the conditional-threshold case (`_mode_decls_by_name` is not
    # filtered to referenced modes — it always covered every mode decl). This
    # is now the *only* place a mode control gets rendered: a
    # `threshold.conditional` node's `mode_decl` is redundant metadata, kept
    # for readability, not consulted by `render.py` — so a mode referenced by
    # a conditional threshold and an unrelated mode control both flow through
    # this single path, and neither can be emitted twice.
    controls = list(controls)
    modes_by_name = {m["name"]: m for m in modes}
    for name, decl in mode_decls.items():
        m = modes_by_name.get(name)
        if m is None:
            continue  # declared but unresolved — resolve() would already have failed
        idx = len(controls)
        if decl["insert_before"] is not None:
            idx = next((i for i, c in enumerate(controls) if c["name"] == decl["insert_before"]),
                       len(controls))
        controls.insert(idx, m)

    return {"name": p.name, "meta": _meta_from_ast(ast), "requires": requires,
            "inputs": inputs, "derives": derives, "thresholds": thresholds,
            "inhibits": [], "reward_components": reward_components, "reward": reward,
            "outputs": outputs, "controls": controls, "placements": list(placements),
            "blocks": blocks, "session": session}


def describe_protocol(source: str, *, amp: Any = None) -> dict:
    try:
        ast = refrain.parse(source)
    except Exception as e:
        return {"ok": False, "diagnostics": [_diag(e)], "meta": {},
                "in_subset": False, "reason": f"{type(e).__name__}: {e}",
                "controls": [], "placements": [], "modes": [], "model": None}
    try:
        ir = resolve(ast, amp)
    except Exception as e:
        return {"ok": False, "diagnostics": [_diag(e)], "meta": _meta_from_ast(ast),
                "in_subset": False, "reason": f"{type(e).__name__}: {e}",
                "controls": [], "placements": [], "modes": [], "model": None}

    controls, placements, modes = [], [], []
    ast_seeds = _ast_control_seeds(ast)
    for name, ctl in ir.controls.items():
        if ctl.type_kind == "placement":
            placements.append(_placement_view(name, ctl))
        elif ctl.type_kind == "mode":
            modes.append(_mode_view(name, ctl))
        else:
            controls.append(_control_view(name, ctl, ast_seeds.get(name)))

    reason = None
    try:
        model = _build_model(ast, controls, placements, modes)
        in_subset = True
    except (_NotInSubset, KeyError, AttributeError, TypeError, IndexError) as e:
        # Intentional out-of-subset, or a matcher hit an unexpected AST shape:
        # either way degrade gracefully — never crash on a resolvable protocol.
        # `reason` keeps the two distinguishable: a _NotInSubset is a decision
        # and carries its own message, anything else is a bug in a matcher and
        # is named by its exception type. Without this the caller sees the same
        # silent False either way, which is how two of the editor-subset fixes
        # stayed hidden behind a passing fixture count.
        model, in_subset = None, False
        reason = str(e) if isinstance(e, _NotInSubset) else f"{type(e).__name__}: {e}"
    return {"ok": True, "diagnostics": [], "meta": _meta_from_ast(ast),
            "in_subset": in_subset, "reason": reason, "controls": controls,
            "placements": placements, "modes": modes, "model": model}
