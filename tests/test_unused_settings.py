"""A setting or binding the protocol never reads is refused.

A compile-time setting or a resolve-time binding must either change what runs
or be refused with a reason. One aimed at a control that nothing in the
protocol reads would compile to exactly the default file, so the caller would
believe a value was applied when it was not.
"""

import pytest

from refrain.compile_json import compile_to_ir_json
from refrain.parser import parse
from refrain.resolver import CompileSettingError, ResolveError, resolve

SRC = '''protocol "unused_demo" {
  meta { version = "1.0.0"; evidence = "demo"; description = "unused demo" }
  requires { sample_rate = ">= 250 Hz"; channels = ["Cz"] }
  controls {
    reward_pct = percent { default = 70; range = (50, 90); live_tunable = true }
    spare_pct  = percent { default = 60; range = (50, 90) }
    chain_pct  = percent { default = 65; range = (50, 90) }
    feeds_pct  = percent { default = 70; range = (50, 90); live_tunable = true
      seed = percentile { from = "env"; window = 60 s; target_pct = chain_pct } }
    style      = mode { choices = ["a", "b"]; default = "a" }
    spare_mode = mode { choices = ["a", "b"]; default = "a" }
    site       = placement { kind = "active"; default = "Cz"; allowed = ["Cz", "C3"] }
    sites      = placement { kind = "set"; default = ["Cz"]; allowed = ["C3", "Cz", "C4"]; min = 1; max = 3 }
  }
  input "raw" { montage = referential(active: site, reference: "linked_ears") }
  derive "env" {
    from = "raw"
    pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude() ]
  }
  threshold "env_t" {
    signal = "env"
    type = style == "b" ? absolute(value: 2 uV) : percentile(target_pct: reward_pct, window: 2 min)
  }
  reward { continuous = sigmoid("env" / "env_t", midpoint: 1.0, steepness: 3) }
  output { audio_gain = reward.continuous }
  session { phases = [
    phase { name = "warmup"; duration = 90 s; output_muted = true },
    phase { name = "run";    duration = 300 s },
  ] }
}'''


def _compile(settings=None, bindings=None):
    return compile_to_ir_json(SRC, sample_rate_hz=250.0, settings=settings, bindings=bindings)


# --- settings ---------------------------------------------------------------


def test_used_setting_still_compiles():
    r = _compile({"reward_pct": 55})
    assert r.errors == []
    assert r.ir_json["controls"]["reward_pct"]["default"]["value"] == 55


def test_unread_setting_is_refused_as_unused():
    r = _compile({"spare_pct": 55})
    assert r.ir_json is None
    (e,) = r.errors
    assert (e.stage, e.setting, e.reason, e.allowed) == ("settings", "spare_pct", "unused", None)
    assert "spare_pct" in e.message and "never read" in e.message


def test_unused_is_refused_even_at_the_default_value():
    # A value equal to the default changes nothing either way, but the caller
    # still asked to set a control that does nothing.
    r = _compile({"spare_pct": 60})
    assert [(e.setting, e.reason) for e in r.errors] == [("spare_pct", "unused")]


def test_unused_is_reported_with_the_other_refused_settings():
    r = _compile({"spare_pct": 55, "reward_pct": 95, "no_such": 1})
    assert sorted((e.setting, e.reason) for e in r.errors) == [
        ("no_such", "unknown"), ("reward_pct", "out_of_range"), ("spare_pct", "unused"),
    ]


def test_control_read_by_another_used_control_counts_as_read():
    # chain_pct is read only by feeds_pct's seed; feeds_pct is itself unread,
    # so neither has any effect on what runs.
    r = _compile({"chain_pct": 70})
    assert [(e.setting, e.reason) for e in r.errors] == [("chain_pct", "unused")]
    used = SRC.replace("target_pct: reward_pct", "target_pct: feeds_pct")
    r = compile_to_ir_json(used, sample_rate_hz=250.0, settings={"chain_pct": 70})
    assert r.errors == []


def test_resolve_raises_compile_setting_error_for_unused():
    with pytest.raises(CompileSettingError) as exc:
        resolve(parse(SRC), settings={"spare_pct": 55})
    assert [(i.setting, i.reason) for i in exc.value.issues] == [("spare_pct", "unused")]


# --- bindings ---------------------------------------------------------------


def test_used_bindings_still_compile():
    r = _compile(bindings={"style": "b", "site": "C3"})
    assert r.errors == []


@pytest.mark.parametrize("binding", [
    {"sites": ["C3", "C4"]},   # a set placement no montage reads
    {"spare_mode": "b"},       # a mode nothing branches on
])
def test_unread_binding_is_refused(binding):
    (name,) = binding
    r = _compile(bindings=binding)
    assert r.ir_json is None
    (e,) = r.errors
    assert e.stage == "resolve"
    assert f"binding {name!r}" in e.message and "never read" in e.message


def test_unread_binding_raises_resolve_error():
    with pytest.raises(ResolveError, match="binding 'sites':.*never read"):
        resolve(parse(SRC), bindings={"sites": ["C3", "C4"]})


_SET_IN_MONTAGE = """protocol "set_demo" {
  meta { version = "1.0"; evidence = "demo"; description = "x" }
  controls { sites = placement { kind = "set"; default = ["Cz"]; allowed = ["C3","Cz","C4"]; min = 1; max = 3 } }
  input "raw" { montage = referential(active: sites, reference: "linked_ears") }
  derive "smr" { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
  threshold "smr_t" { signal = "smr"; type = absolute(8 uV) }
  reward { combine = "all"; event = dwell(condition: above("smr","smr_t"), duration: 100 ms) }
  output { audio_chime = reward.event }
}"""


def test_set_binding_read_by_a_montage_still_compiles():
    # The fan-out rewrites `sites` out of the montage before the resolver runs;
    # the binding still counts as read.
    r = compile_to_ir_json(_SET_IN_MONTAGE, sample_rate_hz=250.0,
                           bindings={"sites": ["C3", "C4"]})
    assert r.errors == []
    assert set(r.ir_json["inputs"]) == {"raw@C3", "raw@C4"}
