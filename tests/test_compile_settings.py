"""Compile-time `settings`: a caller-supplied value for any declared numeric
control becomes that control's default in the compiled file.

Fixed-when-compiled slots (filter band edges) bake from the new value, live
slots start at it, and a value for a seeded control replaces the seed rule.
Bad settings come back as one structured diagnostic per setting.
"""

import json

import pytest
from fastapi.testclient import TestClient

from refrain.cli import main
from refrain.compile_json import compile_to_ir_json
from refrain.server import app

SRC = '''protocol "settings_demo" {
  meta { version = "1.0.0"; evidence = "demo"; description = "settings demo" }
  requires { sample_rate = ">= 250 Hz"; channels = ["Cz"] }
  controls {
    threshold_style = mode { choices = ["adaptive", "baseline"]; default = "adaptive" }
    band_lo_hz = frequency { default = 12 Hz; range = (8 Hz, 16 Hz) }
    band_hi_hz = frequency { default = 15 Hz; range = (12 Hz, 20 Hz) }
    reward_pct = percent { default = 70; range = (50, 90); live_tunable = true }
    thr_uv = voltage {
      default = 2.0 uV; range = (0.5 uV, 10 uV); live_tunable = true
      seed = percentile { from = "env"; window = %(window)s; target_pct = reward_pct }
    }
    guard_pct = percent { default = 95; range = (80, 100); final = true }
  }
  input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
  derive "env" {
    from = "raw"
    pipeline = [ bandpass(band: (band_lo_hz, band_hi_hz), order: 4), hilbert(), magnitude() ]
  }
  threshold "env_t" {
    signal = "env"
    type = threshold_style == "baseline"
             ? absolute(value: thr_uv)
             : percentile(target_pct: reward_pct, window: 2 min)
  }
  inhibit "emg" {
    metric    = bandpower(input: "raw", band: (50 Hz, 100 Hz), window: 100 ms)
    threshold = percentile(target_pct: guard_pct, window: 2 min)
    action    = mute(release: 200 ms)
  }
  reward { continuous = sigmoid("env" / "env_t", midpoint: 1.0, steepness: 3) }
  output { audio_gain = reward.continuous }
  session { phases = [
    phase { name = "warmup"; duration = 90 s; output_muted = true },
    phase { name = "run";    duration = 300 s },
  ] }
}'''

GOOD = SRC % {"window": "60 s"}
# A seed window longer than the 90 s warmup: refused unless a setting
# replaces the seed.
LONG_WINDOW = SRC % {"window": "120 s"}


def _compile(settings=None, src=GOOD, **kw):
    return compile_to_ir_json(
        src, sample_rate_hz=250.0, bindings={"threshold_style": "baseline"},
        settings=settings, **kw,
    )


def _bandpass_coeffs(ir_json):
    pipeline = ir_json["derives"]["env"]["expression"]
    text = json.dumps(pipeline)
    assert "\"bandpass\"" in text and "\"coeffs\"" in text
    return text


def _default_value(ir_json, name):
    return ir_json["controls"][name]["default"]["value"]


def test_setting_overrides_frequency_default_and_bakes_filter():
    base = _compile()
    moved = _compile({"band_lo_hz": 12.5})
    assert base.errors == [] and moved.errors == []
    assert _default_value(moved.ir_json, "band_lo_hz") == 12.5
    # The bandpass is fixed when compiled: its baked coefficients must follow
    # the new edge, not the declared default.
    assert _bandpass_coeffs(base.ir_json) != _bandpass_coeffs(moved.ir_json)


def test_setting_sets_live_control_default():
    r = _compile({"reward_pct": 55})
    assert r.errors == []
    assert _default_value(r.ir_json, "reward_pct") == 55
    assert r.meta["settings"] == {"reward_pct": 55}


def test_setting_unknown_name_is_error():
    r = _compile({"no_such_knob": 1})
    assert r.ir_json is None
    assert [(e.setting, e.reason) for e in r.errors] == [("no_such_knob", "unknown")]
    assert r.errors[0].stage == "settings"


def test_setting_out_of_range_is_error():
    r = _compile({"reward_pct": 95})
    assert r.ir_json is None
    (e,) = r.errors
    assert (e.setting, e.reason, e.allowed) == ("reward_pct", "out_of_range", (50.0, 90.0))


def test_setting_wrong_type_is_error():
    for bad in ("55", True, None, [55]):
        r = _compile({"reward_pct": bad})
        assert r.ir_json is None
        assert [(e.setting, e.reason) for e in r.errors] == [("reward_pct", "wrong_type")]


def test_setting_on_mode_control_is_error():
    r = _compile({"threshold_style": 1})
    assert r.ir_json is None
    assert [(e.setting, e.reason) for e in r.errors] == [
        ("threshold_style", "mode_or_placement")
    ]


def test_setting_on_final_control_is_error():
    r = _compile({"guard_pct": 90})
    assert r.ir_json is None
    assert [(e.setting, e.reason) for e in r.errors] == [("guard_pct", "final")]


def test_every_bad_setting_is_reported_at_once():
    r = _compile({"reward_pct": 95, "no_such_knob": 1, "guard_pct": 90})
    assert r.ir_json is None
    assert sorted((e.setting, e.reason) for e in r.errors) == [
        ("guard_pct", "final"),
        ("no_such_knob", "unknown"),
        ("reward_pct", "out_of_range"),
    ]


def test_setting_on_seeded_control_removes_seed():
    seeded = _compile()
    assert "seed" in seeded.ir_json["controls"]["thr_uv"]
    assert seeded.meta["seeds"] == ["thr_uv"]

    fixed = _compile({"thr_uv": 4.0})
    assert fixed.errors == []
    assert "seed" not in fixed.ir_json["controls"]["thr_uv"]
    assert _default_value(fixed.ir_json, "thr_uv") == 4.0
    assert fixed.meta["seeds"] == []


def test_setting_on_seeded_control_skips_its_warmup_check():
    # The seed window cannot fill in the warmup, so the seed is refused...
    refused = _compile(src=LONG_WINDOW)
    assert refused.ir_json is None
    assert "exceeds the warmup phase" in refused.errors[0].message
    # ...but a fixed value replaces the seed, so there is nothing to fill.
    fixed = _compile({"thr_uv": 4.0}, src=LONG_WINDOW)
    assert fixed.errors == []
    assert "seed" not in fixed.ir_json["controls"]["thr_uv"]


def test_no_settings_is_byte_identical_to_today():
    before = _compile()
    for empty in (None, {}):
        after = _compile(empty)
        assert after.meta["content_hash"] == before.meta["content_hash"]
        assert after.ir_json_text == before.ir_json_text
        assert after.meta["settings"] == {}


def test_setting_equal_to_default_is_byte_identical():
    assert (_compile({"reward_pct": 70}).meta["content_hash"]
            == _compile().meta["content_hash"])


def test_inputs_fingerprint_stable_across_key_order():
    a = _compile({"reward_pct": 55, "band_lo_hz": 12.5})
    b = _compile({"band_lo_hz": 12.5, "reward_pct": 55})
    assert a.meta["inputs_fingerprint"] == b.meta["inputs_fingerprint"]
    assert a.meta["inputs_fingerprint"].startswith("sha256:")


def test_inputs_fingerprint_treats_int_and_float_alike():
    a = _compile({"reward_pct": 55})
    b = _compile({"reward_pct": 55.0})
    assert a.meta["inputs_fingerprint"] == b.meta["inputs_fingerprint"]


@pytest.mark.parametrize("change", [
    {"settings": {"reward_pct": 56}},
    {"bindings": {"threshold_style": "adaptive"}},
    {"sample_rate_hz": 500.0},
    {"amp": "q21"},
    {"src": GOOD.replace("settings demo", "settings demo 2")},
])
def test_inputs_fingerprint_moves_with_every_input(change):
    base = dict(src=GOOD, sample_rate_hz=250.0,
                bindings={"threshold_style": "baseline"},
                settings={"reward_pct": 55}, amp=None)
    a = compile_to_ir_json(base.pop("src"), **base)
    base2 = dict(src=GOOD, sample_rate_hz=250.0,
                 bindings={"threshold_style": "baseline"},
                 settings={"reward_pct": 55}, amp=None)
    base2.update(change)
    b = compile_to_ir_json(base2.pop("src"), **base2)
    assert a.meta["inputs_fingerprint"] != b.meta["inputs_fingerprint"]


def test_inputs_fingerprint_present_on_compile_error():
    r = _compile({"no_such_knob": 1})
    assert r.meta["inputs_fingerprint"].startswith("sha256:")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

client = TestClient(app)


def _post(settings):
    return client.post("/compile", json={
        "refrain": GOOD, "sample_rate_hz": 250.0,
        "bindings": {"threshold_style": "baseline"}, "settings": settings,
    })


def test_http_settings_applied_and_echoed():
    r = _post({"reward_pct": 55})
    assert r.status_code == 200
    body = r.json()
    assert body["errors"] == []
    assert body["ir_json"]["controls"]["reward_pct"]["default"]["value"] == 55
    assert body["meta"]["settings"] == {"reward_pct": 55}
    assert body["meta"]["refrain_version"]
    assert body["meta"]["inputs_fingerprint"].startswith("sha256:")


def test_http_setting_errors_are_structured():
    r = _post({"reward_pct": 95, "no_such_knob": 1})
    assert r.status_code == 200
    body = r.json()
    assert body["ir_json"] is None
    errs = sorted(body["errors"], key=lambda e: e["setting"])
    assert [(e["setting"], e["reason"], e["allowed"]) for e in errs] == [
        ("no_such_knob", "unknown", None),
        ("reward_pct", "out_of_range", [50.0, 90.0]),
    ]
    assert all(e["stage"] == "settings" and e["message"] for e in errs)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_settings_file_applied(tmp_path, capsys):
    proto = tmp_path / "p.refrain"
    proto.write_text(GOOD)
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"reward_pct": 55}))
    rc = main(["compile-json", str(proto), "--sample-rate", "250", "--settings", str(settings)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["controls"]["reward_pct"]["default"]["value"] == 55


def test_cli_refused_setting_exits_1_naming_it(tmp_path, capsys):
    proto = tmp_path / "p.refrain"
    proto.write_text(GOOD)
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"reward_pct": 95}))
    rc = main(["compile-json", str(proto), "--settings", str(settings)])
    assert rc == 1
    err = capsys.readouterr().err
    assert "settings" in err and "reward_pct" in err


def test_cli_settings_must_be_an_object(tmp_path, capsys):
    proto = tmp_path / "p.refrain"
    proto.write_text(GOOD)
    settings = tmp_path / "s.json"
    settings.write_text("[1, 2]")
    assert main(["compile-json", str(proto), "--settings", str(settings)]) == 2
