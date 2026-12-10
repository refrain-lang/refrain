# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Arithmetic on controls in a primitive's fixed argument slots (SPEC §4.9.7).

`bandpass(center: alpha_peak / 2, ...)` used to resolve and then die building
the filter, with a `TypeError` naming `IRBinaryOp` — as did the same
arithmetic in every other fixed slot (`absolute(value:)`, a dwell's
`duration:`, `smooth(tau:)`, ...). It now lowers to a computed control, the
mechanism a switch conditional already used, so one control can drive several
related parameters:

- one IR with the arithmetic written in runs sample-identically to the same
  protocol with the computed value written as a literal;
- a slot is exactly as live as it is for a plain control: a filter's band is
  fixed when the protocol is compiled (a compile-time `settings` value moves
  every band derived from the control; a run-time `set_control` moves none),
  while a threshold level, a smoothing constant or a `hold_for` duration
  follows the control mid-session;
- a band slot must be a frequency, so a slip like `center: gain_uv / 2` is
  refused at resolve time with the line it is on.

The file name matches `tests/test_eval_*.py` on purpose: that glob is what the
dual-backend drift gate runs under `REFRAIN_EVAL_BACKEND=rust`.
"""

from __future__ import annotations

import warnings

import numpy as np
import pytest

from refrain.eval_ import Evaluator
from refrain.ir_json import ir_to_json_obj
from refrain.parser import parse
from refrain.resolver import ResolveError, resolve

RATE = 256.0
CHUNK = 64
N = int(RATE * 12)
RETUNE_CHUNK = 24        # 6 s in

TEMPLATE = '''protocol "control_arith" {
  requires { sample_rate = ">= 256 Hz"; channels = ["Cz"] }
  input "raw" { montage = passthrough() }
  derive "alpha" {
    from = "raw"
    pipeline = [ %(alpha)s, hilbert(), magnitude(), smooth(tau: %(tau)s) ]
  }
  derive "theta" {
    from = "raw"
    pipeline = [ %(theta)s, hilbert(), magnitude(), smooth(tau: 250 ms) ]
  }
  derive "delta" {
    from = "raw"
    pipeline = [ %(delta)s, hilbert(), magnitude(), smooth(tau: 250 ms) ]
  }
  threshold "alpha_t" { signal = "alpha"; type = %(thresh)s }
  threshold "theta_t" { signal = "theta"; type = %(pct)s }
  reward {
    event      = dwell(condition: above("alpha", "alpha_t"), duration: %(dur)s)
    continuous = sigmoid("theta", midpoint: %(mid)s, steepness: 1)
  }
  output { audio_gain = reward.continuous; audio_chime = reward.event }
  controls {
    peak  = frequency { default = 10 Hz; range = (7 Hz, 13 Hz) }
    level = voltage { default = 2 uV; range = (0.5 uV, 20 uV); live_tunable = true }
    hold  = duration { default = 125 ms; range = (50 ms, 2 s); live_tunable = true }
    pct   = percent { default = 80; range = (10, 95); live_tunable = true }
  }
}'''

BASE = {
    "alpha": "bandpass(center: 10 Hz, bandwidth: ratio(1.25), order: 4)",
    "theta": "bandpass(center: 5 Hz, bandwidth: ratio(1.25), order: 4)",
    "delta": "bandpass(center: 2.5 Hz, bandwidth: ratio(1.25), order: 4)",
    "tau": "250 ms",
    "thresh": "absolute(value: 4 uV)",
    "pct": "percentile(target_pct: 40, window: 2 s)",
    "dur": "250 ms",
    "mid": "3 uV",
}


def _src(**over) -> str:
    return TEMPLATE % {**BASE, **over}


# The protocol the task describes: one alpha peak, theta at half and delta at
# a quarter of it.
HARMONIC = {
    "alpha": "bandpass(center: peak, bandwidth: ratio(1.25), order: 4)",
    "theta": "bandpass(center: peak / 2, bandwidth: ratio(1.25), order: 4)",
    "delta": "bandpass(center: peak / 4, bandwidth: ratio(1.25), order: 4)",
}
# The same three bands written as explicit edges around the control.
EDGES = {
    "alpha": "bandpass(band: (peak - 1 Hz, peak + 1 Hz), order: 4)",
    "theta": "bandpass(band: (peak * 0.4, peak * 0.6), order: 4)",
    "delta": "bandpass(band: (peak / 4 - 0.5 Hz, peak / 4 + 0.5 Hz), order: 4)",
}
EDGES_LITERAL = {
    "alpha": "bandpass(band: (9 Hz, 11 Hz), order: 4)",
    "theta": "bandpass(band: (4 Hz, 6 Hz), order: 4)",
    "delta": "bandpass(band: (2 Hz, 3 Hz), order: 4)",
}
# Every live slot fed by arithmetic, and the literals they come to at the
# declared defaults.
LIVE = {
    "thresh": "absolute(value: level * 2)",
    "pct": "percentile(target_pct: pct / 2, window: 2 s)",
    "dur": "hold * 2",
    "mid": "level + 1 uV",
    "tau": "hold + 125 ms",
}


def _signal() -> np.ndarray:
    rng = np.random.default_rng(0)
    t = np.arange(N) / RATE
    x = rng.standard_normal(N) * 3.0
    for hz in (10.0, 5.0, 4.0, 2.5, 2.0, 8.0):
        x += 6.0 * np.sin(2 * np.pi * hz * t) * (1.0 + 0.5 * np.sin(2 * np.pi * 0.2 * hz * t))
    return x[:, None]


SIGNAL = _signal()


def _ir(src, **kw):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return resolve(parse(src), **kw)


def _run(src, backend, *, retunes=(), **resolve_kw):
    ev = Evaluator.live(_ir(src, **resolve_kw), sample_rate_hz=RATE, channel_names=("Cz",),
                        record_streams=True, backend=backend)
    ev.start(skip_warmup=True)
    chunks = []
    for ci, i in enumerate(range(0, SIGNAL.shape[0], CHUNK)):
        for at, name, value in retunes:
            if at == ci:
                ev.set_control(name, value)
        events = ev.step_chunk(SIGNAL[i:i + CHUNK])
        chunks.append((
            {k: np.asarray(v).copy() for k, v in ev.last_streams().items()},
            dict(ev.last_taps()),
            [(e.channel, e.kind, e.value) for e in events],
        ))
    return chunks


def _assert_identical(a, b, *, what=""):
    assert len(a) == len(b)
    for ci, ((sa, ta, ea), (sb, tb, eb)) in enumerate(zip(a, b)):
        assert set(sa) == set(sb), f"{what}: chunk {ci} stream keys"
        for k in sa:
            assert np.array_equal(sa[k], sb[k]), f"{what}: chunk {ci} stream {k}"
        assert ta == tb, f"{what}: chunk {ci} taps"
        assert ea == eb, f"{what}: chunk {ci} events"


def _differs(a, b, key) -> bool:
    return any(not np.array_equal(sa[key], sb[key]) for (sa, _, _), (sb, _, _) in zip(a, b))


# ---------------------------------------------------------------------------
# A band centre or edge written as arithmetic on a control
# ---------------------------------------------------------------------------


def test_harmonic_centres_match_the_literals_written_in(backend):
    """`center: peak / 2` is the 5 Hz band, `peak / 4` the 2.5 Hz one."""
    _assert_identical(_run(_src(**HARMONIC), backend), _run(_src(), backend),
                      what="harmonic vs literal")


def test_arithmetic_band_edges_match_the_literals_written_in(backend):
    _assert_identical(_run(_src(**EDGES), backend), _run(_src(**EDGES_LITERAL), backend),
                      what="edges vs literal")


def test_a_compile_time_setting_moves_every_band_derived_from_the_control(backend):
    """One number in, three bands out: the point of deriving them."""
    literal_8 = {
        "alpha": "bandpass(center: 8 Hz, bandwidth: ratio(1.25), order: 4)",
        "theta": "bandpass(center: 4 Hz, bandwidth: ratio(1.25), order: 4)",
        "delta": "bandpass(center: 2 Hz, bandwidth: ratio(1.25), order: 4)",
    }
    at_8 = _run(_src(**HARMONIC), backend, settings={"peak": 8})
    _assert_identical(at_8, _run(_src(**literal_8), backend), what="settings peak=8")
    at_10 = _run(_src(**HARMONIC), backend)
    for key in ("alpha", "theta", "delta"):
        assert _differs(at_8, at_10, key), f"{key} did not move with the setting"


def test_a_run_time_change_moves_no_band(backend):
    """A filter's band is baked when the protocol is compiled, for a plain
    `center: peak` and for `center: peak / 2` alike — so the bands derived
    from one control can never drift apart mid-session."""
    src = _src(**HARMONIC).replace("range = (7 Hz, 13 Hz)",
                                   "range = (7 Hz, 13 Hz); live_tunable = true")
    retuned = _run(src, backend, retunes=((RETUNE_CHUNK, "peak", 8.0),))
    _assert_identical(retuned, _run(src, backend), what="set_control(peak) vs untouched")


# ---------------------------------------------------------------------------
# The other fixed slots: as live as a plain control makes them
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slot", sorted(LIVE))
def test_arithmetic_in_a_live_slot_matches_the_literal_written_in(backend, slot):
    _assert_identical(_run(_src(**{slot: LIVE[slot]}), backend), _run(_src(), backend),
                      what=f"{slot}: arithmetic vs literal")


# Per slot: the control to move, the value to move it to, and the plain
# control ref that — moved to the value the arithmetic then comes to — must
# run identically.
_FOLLOW = {
    "thresh": ("level", 3.0, "absolute(value: big)", "big", 6.0, "alpha_t"),
    "pct": ("pct", 40.0, "percentile(target_pct: half, window: 2 s)", "half", 20.0, "theta_t"),
    "dur": ("hold", 250.0, "long", "long", 500.0, None),
}
_EXTRA_CONTROLS = '''
    big   = voltage { default = 4 uV; range = (0.5 uV, 40 uV); live_tunable = true }
    half  = percent { default = 40; range = (5, 95); live_tunable = true }
    long  = duration { default = 250 ms; range = (50 ms, 4 s); live_tunable = true }
'''


@pytest.mark.parametrize("slot", sorted(_FOLLOW))
def test_a_live_slot_follows_its_control_through_the_arithmetic(backend, slot):
    """`absolute(value: level * 2)` moves when `level` does, mid-session,
    exactly as `absolute(value: big)` does when `big` is set to twice that."""
    name, value, plain, plain_name, plain_value, moved_stream = _FOLLOW[slot]

    def with_extras(**over):
        return _src(**over).replace("    pct   = percent", _EXTRA_CONTROLS + "    pct   = percent")

    arith = _run(with_extras(**{slot: LIVE[slot]}), backend,
                 retunes=((RETUNE_CHUNK, name, value),))
    ref = _run(with_extras(**{slot: plain}), backend,
               retunes=((RETUNE_CHUNK, plain_name, plain_value),))
    _assert_identical(arith, ref, what=f"{slot}: retuned arithmetic vs retuned plain control")
    if moved_stream is not None:
        still = _run(with_extras(**{slot: LIVE[slot]}), backend)
        assert _differs(arith, still, moved_stream), f"{slot}: the retune moved nothing"


_CUE = TEMPLATE.replace(
    "output { audio_gain = reward.continuous; audio_chime = reward.event }",
    "output { audio_gain = reward.continuous; audio_chime = reward.event; cue = %(cue)s }")
_HOLDS = {
    "hold_for": 'hold_for(condition: above("alpha", "alpha_t"), duration: %s)',
    "dwell_rearm": 'dwell_rearm(condition: above("alpha", "alpha_t"), duration: %s, rearm: 500 ms)',
}


@pytest.mark.parametrize("hold", sorted(_HOLDS))
def test_a_hold_duration_follows_its_control_through_the_arithmetic(backend, hold):
    """`hold_for` and `dwell_rearm` take a retuned duration mid-session;
    `duration: hold * 2` does so exactly as a plain control set to twice
    the value does."""
    def src(dur):
        return (_CUE % {**BASE, "thresh": "absolute(value: 1.5 uV)",
                        "cue": _HOLDS[hold] % dur}).replace(
            "    pct   = percent", _EXTRA_CONTROLS + "    pct   = percent")

    arith = _run(src("hold * 2"), backend, retunes=((RETUNE_CHUNK, "hold", 300.0),))
    plain = _run(src("long"), backend, retunes=((RETUNE_CHUNK, "long", 600.0),))
    _assert_identical(arith, plain, what=f"{hold}: retuned arithmetic vs retuned plain control")
    assert _differs(arith, _run(src("hold * 2"), backend), "output/cue")


def test_a_reward_dwell_reads_its_duration_once_either_way(backend):
    """As live as a plain control, no more: a `dwell`'s duration is baked when
    the evaluator is built, for `duration: hold` and `duration: hold * 2`
    alike, so retuning `hold` changes nothing in either."""
    for dur in ("hold", "hold * 2"):
        retuned = _run(_src(dur=dur), backend, retunes=((RETUNE_CHUNK, "hold", 1000.0),))
        _assert_identical(retuned, _run(_src(dur=dur), backend), what=f"dwell duration: {dur}")


def test_a_computed_control_is_not_a_control_a_host_can_set(backend):
    ev = Evaluator.live(_ir(_src(**HARMONIC)), sample_rate_hz=RATE, channel_names=("Cz",),
                        backend=backend)
    ev.start(skip_warmup=True)
    with pytest.raises(KeyError):
        ev.set_control("@0", 5.0)


# ---------------------------------------------------------------------------
# On the wire
# ---------------------------------------------------------------------------


def _bandpass(doc, derive):
    """The one `bandpass` call node inside a derive's emitted expression."""
    def find(node):
        if isinstance(node, dict):
            if node.get("callee") == "bandpass":
                yield node
            for v in node.values():
                yield from find(v)
        elif isinstance(node, list):
            for v in node:
                yield from find(v)

    (call,) = find(doc["derives"][derive]["expression"])
    return call


def test_the_arithmetic_travels_as_a_computed_control():
    doc = ir_to_json_obj(_ir(_src(**HARMONIC)), sample_rate_hz=RATE)
    assert doc["refrain_ir_version"] == "0.10"
    computed = doc["computed_controls"]
    assert list(computed) == ["@0", "@1"]
    assert computed["@0"]["default"] == 5.0
    assert computed["@1"]["default"] == 2.5
    expr = computed["@0"]["expr"]
    assert (expr["node"], expr["op"]) == ("binop", "/")
    assert expr["left"]["target"] == "control/peak"
    assert expr["right"]["value"] == 2.0
    center = next(a["value"] for a in _bandpass(doc, "theta")["args"] if a["name"] == "center")
    assert center == {"node": "control_ref", "target": "control/@0", "default": 5.0,
                      "dims": {"time": -1, "voltage": 0}}
    # The plain `center: peak` beside it is the declared control, as before.
    center = next(a["value"] for a in _bandpass(doc, "alpha")["args"] if a["name"] == "center")
    assert center["target"] == "control/peak"


def test_the_baked_coefficients_are_the_literal_bands():
    def coeffs(doc, name):
        return _bandpass(doc, name)["coeffs"]

    arith = ir_to_json_obj(_ir(_src(**HARMONIC)), sample_rate_hz=RATE)
    literal = ir_to_json_obj(_ir(_src()), sample_rate_hz=RATE)
    for name in ("alpha", "theta", "delta"):
        assert coeffs(arith, name) is not None
        assert coeffs(arith, name) == coeffs(literal, name)
    at_8 = ir_to_json_obj(_ir(_src(**HARMONIC), settings={"peak": 8}), sample_rate_hz=RATE)
    assert at_8["computed_controls"]["@0"]["default"] == 4.0
    assert coeffs(at_8, "theta") != coeffs(literal, "theta")


def test_identical_arithmetic_shares_one_computed_control():
    doc = ir_to_json_obj(
        _ir(_src(theta=HARMONIC["theta"], delta=HARMONIC["theta"])), sample_rate_hz=RATE)
    assert list(doc["computed_controls"]) == ["@0"]


def test_control_arithmetic_in_a_stream_position_is_left_as_it_was():
    """`"alpha" / (pct * 2)` and `above("alpha", level * 2)` already ran on
    both engines as stream arithmetic; they keep their document, byte for
    byte, rather than being bumped to IR-JSON 0.10 for nothing."""
    src = '''protocol "P" {
      requires { sample_rate = ">= 256 Hz"; channels = ["Cz"] }
      input "raw" { montage = passthrough() }
      derive "a" { from = "raw"; pipeline = [ bandpass(band: (8 Hz, 12 Hz), order: 4),
                                              hilbert(), magnitude() ] }
      derive "b" { formula = "a" / (gain * 2) }
      reward {
        event      = dwell(condition: above("a", level * 2), duration: 250 ms)
        continuous = sigmoid("b", midpoint: 2 uV, steepness: 1)
      }
      output { audio_gain = reward.continuous; audio_chime = reward.event }
      controls {
        gain  = number { default = 2; range = (1, 4); live_tunable = true }
        level = voltage { default = 2 uV; range = (0.5 uV, 20 uV); live_tunable = true }
      }
    }'''
    doc = ir_to_json_obj(_ir(src), sample_rate_hz=RATE)
    assert doc["refrain_ir_version"] == "0.1"
    assert "computed_controls" not in doc


# ---------------------------------------------------------------------------
# Units: a band slot is a frequency
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stage, names", [
    ("bandpass(center: level / 2, bandwidth: ratio(1.25))", ("center", "uV")),
    ("bandpass(center: peak * peak, bandwidth: ratio(1.25))", ("center",)),
    ("bandpass(center: peak * hold, bandwidth: ratio(1.25))", ("center",)),
    ("bandpass(center: level, bandwidth: ratio(1.25))", ("center", "uV")),
    ("bandpass(center: 5 uV, bandwidth: ratio(1.25))", ("center", "uV")),
    ("bandpass(band: (peak * 0.8, level))", ("band", "uV")),
    ("bandpass(band: (250 ms, peak))", ("band",)),
])
def test_a_band_slot_that_is_not_a_frequency_is_refused_at_resolve(stage, names):
    with pytest.raises(ResolveError) as exc:
        _ir(_src(theta=stage))
    message = str(exc.value)
    assert "bandpass" in message and "frequency" in message
    for name in names:
        assert name in message
    assert exc.value.loc is not None and exc.value.loc.line == 10


@pytest.mark.parametrize("stage", [
    "bandpass(center: peak / 2, bandwidth: ratio(1.25))",
    "bandpass(center: peak * 0.5, bandwidth: ratio(1.25))",
    "bandpass(center: 0.5 * peak, bandwidth: ratio(1.25))",
    "bandpass(center: peak - 5 Hz, bandwidth: ratio(1.25))",
    "bandpass(center: (peak + 0 Hz) / 2, bandwidth: ratio(pct / 64))",
    "bandpass(center: 5, bandwidth: ratio(1.25))",          # a bare number is still Hz
    "bandpass(band: (4, 6))",
])
def test_frequency_arithmetic_stays_a_frequency(backend, stage):
    """Hz divided or multiplied by a plain number is Hz; Hz plus Hz is Hz."""
    _run(_src(theta=stage), backend)


def test_a_stream_in_a_band_slot_is_refused_at_resolve():
    with pytest.raises(ResolveError, match="fixed frequency") as exc:
        _ir(_src(theta='bandpass(center: "alpha", bandwidth: ratio(1.25))'))
    assert exc.value.loc.line == 10


@pytest.mark.parametrize("over, slot", [
    ({"theta": "bandpass(center: 1 / hold, bandwidth: ratio(1.25))"}, "bandpass(center"),
    ({"theta": "bandpass(band: (peak, peak + 1000 / hold))"}, "bandpass(band"),
    ({"dur": "1 / peak"}, "dwell(duration"),
    ({"dur": "hold * peak"}, "dwell(duration"),
    ({"tau": "250 ms + 1 / peak"}, "smooth(tau"),
])
def test_arithmetic_that_converts_between_durations_and_frequencies_is_refused(over, slot):
    """`1 / hold` has the dimensions of a frequency, but a duration is counted
    in milliseconds and a frequency in Hz: the value would be 1000x off."""
    with pytest.raises(ResolveError) as exc:
        _ir(_src(**over))
    message = str(exc.value)
    assert slot in message and "milliseconds" in message and "thousand" in message
    assert exc.value.loc is not None


@pytest.mark.parametrize("dur", ["hold / 2 + 50 ms", "hold * (pct / 40)", "hold * 2 - hold"])
def test_arithmetic_that_keeps_its_scale_is_accepted(backend, dur):
    _run(_src(dur=dur), backend)


def test_a_band_above_nyquist_at_the_declared_defaults_is_refused_at_resolve():
    """The check a literal edge always had, for an edge that is arithmetic."""
    with pytest.raises(ResolveError, match="Nyquist"):
        _ir(_src(theta="bandpass(center: peak * 20, bandwidth: ratio(1.25))"))
    with pytest.raises(ResolveError, match="Nyquist"):
        _ir(_src(theta="bandpass(band: (peak, peak * 20))"))
    # A compile-time setting is the declared default by the time bands resolve.
    at_10 = _src(theta="bandpass(center: peak * 10, bandwidth: ratio(1.25))")
    _ir(at_10)                                        # 100 Hz, under 128
    with pytest.raises(ResolveError, match="Nyquist"):
        _ir(at_10, settings={"peak": 13})             # 130 Hz


def test_a_setting_reaches_a_control_read_only_through_arithmetic():
    """Nothing reads `peak` on its own here; the setting is still used."""
    only = {"alpha": BASE["alpha"], "theta": HARMONIC["theta"], "delta": HARMONIC["delta"]}
    doc = ir_to_json_obj(_ir(_src(**only), settings={"peak": 8}), sample_rate_hz=RATE)
    assert [c["default"] for c in doc["computed_controls"].values()] == [4.0, 2.0]


# ---------------------------------------------------------------------------
# The other primitives that take a band
# ---------------------------------------------------------------------------

BANDS = '''protocol "bands" {
  requires { sample_rate = ">= 256 Hz"; channels = ["Cz", "Pz"] }
  input "a" { montage = referential(active: "Cz", reference: "device") }
  input "b" { montage = referential(active: "Pz", reference: "device") }
  derive "x" { %(x)s }
  output { audio_gain = 0 }
  controls {
    peak  = frequency { default = 10 Hz; range = (7 Hz, 13 Hz) }
    level = voltage { default = 2 uV; range = (0.5 uV, 20 uV) }
  }
}'''

_BAND_FORMS = {
    "bandpower": 'formula = bandpower(input: "a", band: %s, window: 1 s)',
    "coherence": 'formula = coherence(input_a: "a", input_b: "b", band: %s, window: 2 s)',
    "band_envelope": 'from = "a"; pipeline = [ band_envelope(band: %s, latency: 150 ms) ]',
}


def _run_bands(x, backend):
    rng = np.random.default_rng(1)
    signal = rng.standard_normal((int(RATE * 6), 2)) * 10.0
    ev = Evaluator.live(_ir(BANDS % {"x": x}), sample_rate_hz=RATE,
                        channel_names=("Cz", "Pz"), record_streams=True, backend=backend)
    ev.start(skip_warmup=True)
    out = []
    for i in range(0, signal.shape[0], CHUNK):
        ev.step_chunk(signal[i:i + CHUNK])
        out.append(np.asarray(ev.last_streams()["x"]).copy())
    return np.concatenate(out)


@pytest.mark.parametrize("primitive", sorted(_BAND_FORMS))
@pytest.mark.parametrize("edges", ["(peak - 2 Hz, peak + 2 Hz)", "(peak * 0.8, peak * 1.2)",
                                   "(peak - 2 Hz, 12 Hz)"])
def test_arithmetic_band_edges_in_the_other_band_primitives(backend, primitive, edges):
    """`bandpower`, `coherence` and `band_envelope` take the same `band` and
    the same arithmetic. (The Rust core read only a literal in a coherence
    band; a control there, plain or computed, stopped it at construction.)"""
    form = _BAND_FORMS[primitive]
    arith = _run_bands(form % edges, backend)
    assert np.array_equal(arith, _run_bands(form % "(8 Hz, 12 Hz)", backend))
    assert np.isfinite(arith).all() and np.ptp(arith) > 0


@pytest.mark.parametrize("primitive", sorted(_BAND_FORMS))
def test_a_band_edge_that_is_not_a_frequency_is_refused_in_every_band_primitive(primitive):
    with pytest.raises(ResolveError) as exc:
        _ir(BANDS % {"x": _BAND_FORMS[primitive] % "(level, 12 Hz)"})
    message = str(exc.value)
    assert f"{primitive}(band: ...)" in message and "low edge" in message
    assert "uV" in message and "frequency" in message


def test_a_plain_control_in_a_coherence_band_runs_on_both_engines():
    pytest.importorskip("refrain_core")
    x = _BAND_FORMS["coherence"] % "(peak, 13 Hz)"
    assert np.allclose(_run_bands(x, "python"), _run_bands(x, "rust"), rtol=1e-6, atol=1e-9)


# ---------------------------------------------------------------------------
# A reward component's weight
# ---------------------------------------------------------------------------

WEIGHTED = '''protocol "weighted" {
  requires { sample_rate = ">= 256 Hz"; channels = ["Cz"] }
  input "raw" { montage = passthrough() }
  derive "alpha" {
    from = "raw"
    pipeline = [ bandpass(band: (8 Hz, 12 Hz), order: 4), hilbert(), magnitude(),
                 smooth(tau: 250 ms) ]
  }
  derive "theta" {
    from = "raw"
    pipeline = [ bandpass(band: (4 Hz, 7 Hz), order: 4), hilbert(), magnitude(),
                 smooth(tau: 250 ms) ]
  }
  reward  "up"   { signal = sigmoid("alpha", midpoint: 4 uV, steepness: 1); weight = %(up)s }
  inhibit "down" { signal = sigmoid("theta", midpoint: 4 uV, steepness: 1); weight = 1 }
  reward { combine = "weighted"; continuous = reward.composite }
  output { audio_gain = reward.continuous }
  controls {
    w    = number { default = 1.5; range = (0, 4); live_tunable = true }
    twice = number { default = 3; range = (0, 8); live_tunable = true }
  }
}'''


def test_arithmetic_in_a_reward_weight_matches_the_literal_and_follows_its_control(backend):
    """`weight = w * 2` ran on the Python engine and stopped the Rust core at
    construction; it is a computed control on both now."""
    arith = _run(WEIGHTED % {"up": "w * 2"}, backend)
    _assert_identical(arith, _run(WEIGHTED % {"up": "3"}, backend), what="weight vs literal")
    moved = _run(WEIGHTED % {"up": "w * 2"}, backend, retunes=((RETUNE_CHUNK, "w", 0.5),))
    plain = _run(WEIGHTED % {"up": "twice"}, backend, retunes=((RETUNE_CHUNK, "twice", 1.0),))
    _assert_identical(moved, plain, what="retuned weight vs retuned plain control")
    assert _differs(moved, arith, "reward.continuous")


# ---------------------------------------------------------------------------
# Both engines, side by side
# ---------------------------------------------------------------------------


def _assert_close(a, b, *, what=""):
    for ci, ((sa, ta, ea), (sb, tb, eb)) in enumerate(zip(a, b)):
        for k in set(sa) & set(sb):
            assert np.allclose(np.asarray(sa[k], dtype=float), np.asarray(sb[k], dtype=float),
                               rtol=1e-6, atol=1e-9), f"{what}: chunk {ci} stream {k}"
        assert [(c, k) for c, k, _ in ea] == [(c, k) for c, k, _ in eb], \
            f"{what}: chunk {ci} events"


@pytest.mark.parametrize("over, retunes", [
    (HARMONIC, ()),
    (EDGES, ()),
    (LIVE, ()),
    (LIVE, ((RETUNE_CHUNK, "level", 3.0), (RETUNE_CHUNK + 8, "hold", 250.0),
            (RETUNE_CHUNK + 16, "pct", 40.0))),
], ids=["harmonic", "edges", "live", "live-retuned"])
def test_python_and_rust_agree(over, retunes):
    pytest.importorskip("refrain_core")
    src = _src(**over)
    _assert_close(_run(src, "python", retunes=retunes), _run(src, "rust", retunes=retunes),
                  what="python vs rust")
