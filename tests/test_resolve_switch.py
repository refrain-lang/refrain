# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Run-time switches at compile time (SPEC §4.9.6): `boolean` controls, switch
conditionals, control expressions, computed controls and IR-JSON 0.10.

The evaluator half lives in `test_eval_switch.py`.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest

from refrain.compile_json import compile_to_ir_json
from refrain.control_expr import lower_protocol
from refrain.ir import IRBoolLit, IRControlRef, IRSwitch
from refrain.ir_json import ir_to_json_obj
from refrain.parser import parse, parse_file
from refrain.resolver import CompileSettingError, ResolveError, resolve
from tests._switch_fixtures import ABS_SITES, BIG, TEMPLATE, literal_variant, switch_variant

REPO = Path(__file__).resolve().parents[1]
SCHEMA_DIR = REPO / "src" / "refrain" / "schema"


def _src(**kw) -> str:
    values = {k: forms[0] for k, forms in ABS_SITES.items()}
    values.update(default="true", mode="on")
    values.update(kw)
    return TEMPLATE % values


def _resolve(src, **kw):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return resolve(parse(src), **kw)


def _obj(src, **kw):
    return ir_to_json_obj(_resolve(src, **kw))


# ---------------------------------------------------------------------------
# The control kind
# ---------------------------------------------------------------------------


def test_a_boolean_control_resolves_with_a_bool_default():
    ir = _resolve(switch_variant())
    guard = ir.controls["guard"]
    assert guard.type_kind == "boolean"
    assert guard.default == IRBoolLit(value=True)
    assert type(guard.default.value) is bool
    assert guard.range_low is None and guard.range_high is None
    assert guard.live_tunable is True and guard.label == "Guard"


@pytest.mark.parametrize("field", [
    "range = (0, 1)", "log = true", "tune_strategy = \"x\"",
    'seed = percentile { from = "emg"; window = 1 s; target_pct = 50 }',
    'autopilot = fixed_step { fixes = "x" }',
])
def test_a_boolean_control_refuses_numeric_fields(field):
    src = switch_variant().replace(
        'guard  = boolean { default = true;',
        f'guard  = boolean {{ {field}; default = true;',
    )
    with pytest.raises(ResolveError, match="boolean switch"):
        _resolve(src)


@pytest.mark.parametrize("default", ["", "default = 1;", 'default = "on";'])
def test_a_boolean_control_needs_a_bool_literal_default(default):
    src = switch_variant().replace("default = true;", default, 1)
    with pytest.raises(ResolveError, match="default = true"):
        _resolve(src)


# ---------------------------------------------------------------------------
# Accepted and refused forms
# ---------------------------------------------------------------------------


def test_every_site_resolves_to_a_switch_that_reads_its_controls():
    ir = _resolve(switch_variant())
    thr = ir.thresholds["smr_t"].threshold_call.args[0].value
    assert isinstance(thr, IRSwitch)
    assert thr.cond == IRControlRef(target="control/guard", dims=thr.cond.dims)
    inhib = ir.inhibits["emg_gate"].threshold.args[0].value
    assert isinstance(inhib, IRSwitch)
    formula = ir.derives["ratio"].expression.right
    assert isinstance(formula, IRSwitch)
    # Upstream bookkeeping sees the declared controls, switch included.
    assert {"control/guard", "control/margin"} <= set(ir.derives["ratio"].upstream)


def test_percentile_target_and_arithmetic_branches_resolve():
    src = _src(thresh="percentile(target_pct: guard ? pct + 10 : pct * 0.5, window: 2 s)")
    _resolve(src)


def test_nested_switches_and_modes_both_ways():
    # A mode choosing between constructors whose arguments hold switches: the
    # main real-world shape.
    src = _src(thresh='style == "on" ? absolute(value: guard ? smr_uv : %s) '
                      ': percentile(target_pct: guard ? pct : 100, window: 2 s)' % BIG)
    on = _resolve(src)
    assert on.thresholds["smr_t"].threshold_call.callee == "absolute"
    off = _resolve(src.replace('default = "on"', 'default = "off"'))
    assert off.thresholds["smr_t"].threshold_call.callee == "percentile"
    # A mode inside a switch branch, and a switch inside a switch.
    _resolve(_src(inhib='guard ? (style == "on" ? emg_uv : smr_uv) : %s' % BIG))
    _resolve(_src(inhib='guard ? (guard ? emg_uv * 2 : smr_uv) : %s' % BIG))


@pytest.mark.parametrize("kw, match", [
    (dict(formula="guard * 2"), "used as a value"),
    (dict(formula="guard + margin"), "used as a value"),
    (dict(inhib="guard"), "used as a value"),
    (dict(formula="guard == true ? 1 : 2"), "used as a value"),
    (dict(formula='guard ? "smr" : 1'), "cannot choose between streams"),
    (dict(formula='guard ? reward.continuous : 1'), "reward field"),
    (dict(formula="guard ? margin > 1 : 2"), "comparison"),
    (dict(formula="guard ? style : 1"), "mode control"),
    (dict(formula="guard ? guard : 1"), "boolean control"),
    (dict(inhib="guard ? emg_uv : 5"), "same dimensions"),
])
def test_refused_forms_say_what_a_switch_can_do(kw, match):
    with pytest.raises(ResolveError, match=match) as exc:
        _resolve(_src(**kw))
    assert "on/off switch" in str(exc.value) or "dimensions" in str(exc.value)


@pytest.mark.parametrize("where", ["thresh", "inhib_threshold", "formula"])
def test_choosing_between_constructors_needs_a_mode(where):
    ctor = "guard ? absolute(value: smr_uv) : percentile(target_pct: pct, window: 2 s)"
    if where == "thresh":
        src = _src(thresh=ctor)
    elif where == "inhib_threshold":
        src = _src().replace(
            "threshold = absolute(value: guard ? emg_uv : %s)" % BIG,
            "threshold = guard ? absolute(value: emg_uv) : absolute(value: %s)" % BIG,
        )
    else:
        src = _src(formula="guard ? bandpower(input: \"raw\", band: (1 Hz, 4 Hz), window: 1 s) : 1")
    with pytest.raises(ResolveError, match="mode") as exc:
        _resolve(src)
    assert "on/off switch" in str(exc.value)


def test_a_switch_is_not_a_control_default():
    src = _src().replace("margin = number { default = 2;", "margin = number { default = guard ? 2 : 1;")
    with pytest.raises(ResolveError):
        _resolve(src)


# ---------------------------------------------------------------------------
# settings / bindings / never-read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value, on", [(True, True), (False, False), (1, True), (0, False),
                                       (1.0, True), (0.0, False)])
def test_a_setting_moves_the_starting_position(value, on):
    ir = _resolve(switch_variant(), settings={"guard": value})
    assert ir.controls["guard"].default == IRBoolLit(value=on)
    obj = ir_to_json_obj(ir)
    assert obj["controls"]["guard"]["default"] == {"node": "bool", "value": on}
    cond = obj["computed_controls"]["@0"]["expr"]["cond"]
    assert cond["default"] == (1.0 if on else 0.0)


@pytest.mark.parametrize("value", [2, 0.5, -1, "on", None, "true"])
def test_a_setting_that_is_not_a_switch_position_is_refused(value):
    with pytest.raises(CompileSettingError) as exc:
        _resolve(switch_variant(), settings={"guard": value})
    (issue,) = exc.value.issues
    assert issue.reason == "wrong_type"
    assert "true or false" in issue.message and "1 or 0" in issue.message


def test_a_setting_equal_to_the_default_compiles_byte_identically():
    base = json.dumps(_obj(switch_variant()))
    for v in (True, 1, 1.0):
        assert json.dumps(_obj(switch_variant(), settings={"guard": v})) == base


def test_a_bool_setting_on_a_numeric_control_is_still_wrong_type():
    with pytest.raises(CompileSettingError, match="must be a number"):
        _resolve(switch_variant(), settings={"emg_uv": True})


def test_a_switch_in_bindings_points_at_settings():
    with pytest.raises(ResolveError, match="settings") as exc:
        _resolve(switch_variant(), bindings={"guard": True})
    assert "run-time" in str(exc.value)


def test_never_read_refuses_an_unread_switch_but_not_a_condition_or_its_branches():
    # Read only as a condition, and its branch controls read only inside it:
    # every one of these settings is accepted.
    _resolve(switch_variant(), settings={"guard": False, "emg_uv": 10, "margin": 3,
                                         "smr_uv": 4})
    unread = switch_variant().replace(
        'guard  = boolean {',
        'spare = boolean { default = false }\n    guard  = boolean {',
    )
    with pytest.raises(CompileSettingError) as exc:
        _resolve(unread, settings={"spare": True})
    assert exc.value.issues[0].reason == "unused"


def test_compile_service_accepts_and_echoes_a_boolean_setting():
    res = compile_to_ir_json(switch_variant(), settings={"guard": False})
    assert not res.errors, res.errors
    assert res.meta["settings"] == {"guard": False}
    assert res.meta["ir_version"] == "0.10"
    assert res.ir_json["controls"]["guard"]["default"] == {"node": "bool", "value": False}
    assert res.schema_error is None


# ---------------------------------------------------------------------------
# Lowering and IR-JSON 0.10
# ---------------------------------------------------------------------------


def test_lowering_names_dedups_and_orders_deterministically():
    # The same switch expression at two sites shares one computed control.
    src = _src(thresh="absolute(value: guard ? emg_uv : %s)" % BIG)
    ir = _resolve(src)
    lowered, computed = lower_protocol(ir)
    assert list(computed) == ["@0", "@1"]     # formula first (derives), then the shared limit
    assert computed["@0"].reads == ("control/guard", "control/margin")
    assert computed["@1"].reads == ("control/guard", "control/emg_uv")
    t = lowered.thresholds["smr_t"].threshold_call.args[0].value
    i = lowered.inhibits["emg_gate"].threshold.args[0].value
    assert t.target == i.target == "control/@1"
    # Stable across compiles.
    assert json.dumps(_obj(src)) == json.dumps(_obj(src))


def test_an_unswitched_protocol_lowers_to_itself():
    ir = _resolve(literal_variant(True))
    lowered, computed = lower_protocol(ir)
    assert lowered is ir and computed == {}


def test_version_0_10_exactly_when_something_lowers():
    assert _obj(switch_variant())["refrain_ir_version"] == "0.10"
    lit = _obj(literal_variant(True))
    assert lit["refrain_ir_version"] == "0.1"
    assert "computed_controls" not in lit
    # A declared boolean nothing lowers stays at its old version.
    declared_only = literal_variant(True)
    assert "guard" in declared_only
    assert _obj(declared_only)["refrain_ir_version"] == "0.1"


def test_a_switched_slot_is_a_control_ref_to_the_computed_control():
    obj = _obj(switch_variant(default="false"))
    arg = obj["inhibits"]["emg_gate"]["threshold"]["args"][0]["value"]
    assert arg["node"] == "control_ref" and arg["target"].startswith("control/@")
    name = arg["target"].removeprefix("control/")
    cc = obj["computed_controls"][name]
    assert arg["default"] == cc["default"] == 1e9     # guard off at the default
    assert cc["expr"]["node"] == "conditional"
    assert cc["expr"]["cond"]["target"] == "control/guard"


def test_durations_in_a_control_expression_are_held_in_ms():
    src = _src().replace(
        "dwell(condition: above(\"smr\", \"smr_t\"), duration: 250 ms)",
        "dwell(condition: above(\"smr\", \"smr_t\"), duration: guard ? 2 s : 250 ms)",
    )
    obj = _obj(src)
    dwell = obj["reward"]["event"]
    dur = next(a["value"] for a in dwell["args"] if a["name"] == "duration")
    cc = obj["computed_controls"][dur["target"].removeprefix("control/")]
    assert cc["default"] == 2000.0
    assert cc["expr"]["then"] == {"node": "number", "value": 2000.0,
                                  "dims": {"time": 1, "voltage": 0}, "unit": "ms"}


def _validator(version):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((SCHEMA_DIR / f"ir-json-v{version}.schema.json").read_text())
    return jsonschema.Draft202012Validator(schema)


def test_the_0_10_schema_validates_switch_documents_and_rejects_them_as_0_9():
    obj = ir_to_json_obj(_resolve_file("switch_guard"))
    assert obj["refrain_ir_version"] == "0.10"
    assert not list(_validator("0.10").iter_errors(obj))
    assert list(_validator("0.9").iter_errors(obj))         # the const differs


def test_the_0_10_schema_refuses_a_computed_control_that_reads_a_stream():
    obj = ir_to_json_obj(_resolve_file("switch_guard"))
    obj["computed_controls"]["@0"]["expr"] = {"node": "stream_ref", "target": "derive/smr"}
    assert list(_validator("0.10").iter_errors(obj))


def _resolve_file(stem):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return resolve(parse_file(REPO / "bench" / "protocols" / f"{stem}.refrain"))


# ---------------------------------------------------------------------------
# Seed liveness
# ---------------------------------------------------------------------------


_SEEDED = 'emg_uv = voltage { default = 6 uV; range = (1 uV, 50 uV); live_tunable = true; ' \
          'seed = percentile { from = "emg"; window = 1 s; target_pct = 50 } }'


def _seeded(src):
    return src.replace(
        "emg_uv = voltage { default = 6 uV; range = (1 uV, 50 uV); live_tunable = true }",
        _SEEDED,
    )


def test_a_seed_read_only_under_a_switch_carries_live_when():
    ir = _resolve(_seeded(switch_variant()))
    lw = ir.controls["emg_uv"].seed.live_when
    assert lw == IRControlRef(target="control/guard", dims=lw.dims)
    seed = ir_to_json_obj(ir)["controls"]["emg_uv"]["seed"]
    assert seed["live_when"]["target"] == "control/guard"


def test_a_seed_read_in_the_else_branch_is_live_when_the_switch_is_off():
    src = _seeded(_src(inhib="guard ? %s : emg_uv" % BIG))
    seed = _obj(src)["controls"]["emg_uv"]["seed"]
    lw = seed["live_when"]
    assert lw["node"] == "conditional"
    assert lw["then"] == {"node": "bool", "value": False}
    assert lw["else"] == {"node": "bool", "value": True}


def test_a_seed_also_read_outside_a_switch_has_no_live_when():
    src = _seeded(switch_variant()).replace(
        'derive "ratio" { formula = "smr" / (guard ? margin : 1) }',
        'derive "ratio" { formula = "smr" / (guard ? margin : 1) }\n'
        '  derive "emg_rel" { formula = "emg" / emg_uv }',
    )
    ir = _resolve(src)
    assert ir.controls["emg_uv"].seed.live_when is None
    # ...which keeps the version predicate honest: still 0.10 via the computed
    # controls, but the seed object carries no `live_when` key.
    assert "live_when" not in ir_to_json_obj(ir)["controls"]["emg_uv"]["seed"]


def test_a_seed_under_a_switch_is_kept_where_a_mode_would_have_dropped_it():
    # The dead-seed rule: a mode in the off position folds the control out and
    # drops its seed. A switch keeps it in both positions.
    off_mode = _seeded(_src(inhib='style == "on" ? emg_uv : %s' % BIG, mode="off"))
    assert _resolve(off_mode).controls["emg_uv"].seed is None
    off_switch = _seeded(switch_variant(default="false"))
    assert _resolve(off_switch).controls["emg_uv"].seed is not None


# ---------------------------------------------------------------------------
# Host-facing surfaces
# ---------------------------------------------------------------------------


def test_the_editor_round_trips_a_switch_inside_a_mode_branch():
    from refrain.editor import describe_protocol, render_protocol
    from tests.test_editor_mode_boolean_controls import MODES_AND_BOOLEAN

    src = MODES_AND_BOOLEAN.replace(
        "absolute(value: smr_threshold_uv)",
        "absolute(value: artifact_guard ? smr_threshold_uv : 1000000000 uV)",
    )
    assert src != MODES_AND_BOOLEAN
    d = describe_protocol(src)
    assert d["ok"] and d["in_subset"], d.get("reason")
    guard = next(c for c in d["model"]["controls"] if c["name"] == "artifact_guard")
    assert guard["kind"] == "boolean" and guard["default"] is True
    rendered = render_protocol(d["model"])
    for bindings in (None, {"threshold_style": "baseline"}):
        assert _obj(rendered, bindings=bindings) == _obj(src, bindings=bindings)
    assert _obj(src, bindings={"threshold_style": "baseline"})["refrain_ir_version"] == "0.10"


def test_compose_extends_overrides_a_boolean_default():
    parent = parse(switch_variant())
    child = '''protocol "switch_child" extends "switch_demo" {
  controls {
    guard = boolean { default = false; label = "Guard"; live_tunable = true }
  }
}'''
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        ir = resolve(parse(child), parent_loader=lambda ref: parent)
    assert ir.controls["guard"].default == IRBoolLit(value=False)
    obj = ir_to_json_obj(ir)
    assert obj["refrain_ir_version"] == "0.10"
    assert obj["computed_controls"]["@0"]["default"] == 1.0     # formula: guard off -> 1
