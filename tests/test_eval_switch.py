# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Run-time switches in the engines (SPEC §4.9.6, §4.9.4).

One compiled IR with a switch set on (or off) must run sample-identically to
the same protocol with the chosen value written in — and, where a mode can
express the choice, to the mode-folded variant. A flip mid-session moves the
switched slots from that chunk on. A failed seed mutes only while its control
is read.

The file name matches `tests/test_eval_*.py` on purpose: that glob is what the
dual-backend drift gate runs under `REFRAIN_EVAL_BACKEND=rust`. The
cross-backend tests at the bottom run both engines side by side whenever the
`refrain_core` wheel is importable.
"""

from __future__ import annotations

import warnings

import numpy as np
import pytest

from refrain.eval_ import Evaluator
from refrain.parser import parse
from refrain.resolver import resolve
from tests._switch_fixtures import literal_variant, mode_variant, switch_variant

RATE = 256.0
CHUNK = 64
N = int(RATE * 24)       # 96 chunks of 64 samples
FLIP_CHUNK = 40          # 10 s into the session, well after the 2 s warm-up


def _signal() -> np.ndarray:
    rng = np.random.default_rng(0)
    t = np.arange(N) / RATE
    x = rng.standard_normal(N) * 5.0
    x += 20.0 * np.sin(2 * np.pi * 13 * t) * (np.sin(2 * np.pi * 0.3 * t) > 0)
    clench = ((t > 6.0) & (t < 7.5)) | ((t > 14.0) & (t < 15.5))       # two clenches
    x += 15.0 * np.sin(2 * np.pi * 70 * t) * clench
    return x[:, None]


SIGNAL = _signal()


def _ir(src, **kw):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return resolve(parse(src), **kw)


def _run(src, backend, *, flips=(), skip_warmup=False, signal=SIGNAL):
    ev = Evaluator.live(_ir(src), sample_rate_hz=RATE, channel_names=("Cz",),
                        record_streams=True, backend=backend)
    ev.start(skip_warmup=skip_warmup)
    chunks = []
    for ci, i in enumerate(range(0, signal.shape[0], CHUNK)):
        for at, name, value in flips:
            if at == ci:
                ev.set_control(name, value)
        events = ev.step_chunk(signal[i:i + CHUNK])
        chunks.append((
            {k: np.asarray(v).copy() for k, v in ev.last_streams().items()},
            dict(ev.last_taps()),
            [(e.channel, e.kind, e.value) for e in events],
        ))
    return chunks


def _assert_identical(a, b, *, start=0, keys=None, what=""):
    assert len(a) == len(b)
    for ci, ((sa, ta, ea), (sb, tb, eb)) in enumerate(zip(a, b)):
        if ci < start:
            continue
        stream_keys = keys if keys is not None else set(sa) | set(sb)
        for k in stream_keys:
            if k.startswith("tap:"):
                assert ta[k[4:]] == tb[k[4:]], f"{what}: chunk {ci} tap {k[4:]}"
                continue
            assert np.array_equal(sa[k], sb[k]), f"{what}: chunk {ci} stream {k}"
        if keys is None:
            assert ta == tb, f"{what}: chunk {ci} taps"
            assert ea == eb, f"{what}: chunk {ci} events"


# ---------------------------------------------------------------------------
# Equivalence: one IR, either position == the value written in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("percentile", [False, True], ids=["absolute", "percentile"])
def test_switch_on_matches_the_value_written_in_and_the_mode_fold(backend, percentile):
    on = _run(switch_variant(percentile=percentile), backend)
    _assert_identical(on, _run(literal_variant(True, percentile=percentile), backend),
                      what="on vs literal")
    _assert_identical(on, _run(mode_variant(True, percentile=percentile), backend),
                      what="on vs mode")


@pytest.mark.parametrize("percentile", [False, True], ids=["absolute", "percentile"])
def test_switch_off_matches_the_value_written_in_and_the_mode_fold(backend, percentile):
    off = _run(switch_variant(default="false", percentile=percentile), backend)
    _assert_identical(off, _run(literal_variant(False, percentile=percentile), backend),
                      what="off vs literal")
    _assert_identical(off, _run(mode_variant(False, percentile=percentile), backend),
                      what="off vs mode")


@pytest.mark.parametrize("percentile", [False, True], ids=["absolute", "percentile"])
def test_a_host_switching_at_run_time_matches_starting_in_that_position(backend, percentile):
    """`set_control(guard, 0)` before the first chunk == compiled with guard off."""
    flipped = _run(switch_variant(percentile=percentile), backend, flips=[(0, "guard", 0.0)])
    _assert_identical(flipped, _run(literal_variant(False, percentile=percentile), backend),
                      what="flip at 0 vs off literal")


@pytest.mark.parametrize("percentile", [False, True], ids=["absolute", "percentile"])
def test_a_flip_mid_session_switches_every_slot_from_that_chunk(backend, percentile):
    """Before the flip the run is the `on` variant; from the flip chunk on, the
    switched slots — the threshold block, the formula operand and the
    inhibit's limit — equal the `off` variant's sample for sample.

    For `absolute` that is immediate by construction. For `percentile` it
    holds too, and is worth saying why: the rolling buffer ingests the signal
    whatever `target_pct` is, so retargeting reads a different percentile of
    the SAME buffer — the same thing the `off` variant has been reading all
    along. What is NOT asserted here is everything downstream that keeps
    history across the flip (a dwell streak, the mute hangover): those carry
    their state into the new position, exactly as a `set_control` on a plain
    control does.
    """
    flipped = _run(switch_variant(percentile=percentile), backend,
                   flips=[(FLIP_CHUNK, "guard", 0.0)])
    on = _run(switch_variant(percentile=percentile), backend)
    off = _run(literal_variant(False, percentile=percentile), backend)
    switched = {"smr_t", "ratio", "tap:threshold/smr_t", "tap:derive/ratio",
                "tap:inhibit/emg_gate"}
    _assert_identical(flipped[:FLIP_CHUNK], on[:FLIP_CHUNK], what="before the flip")
    _assert_identical(flipped, off, start=FLIP_CHUNK, keys=switched, what="after the flip")
    # The flip is not a no-op: the on and off threshold streams do differ.
    assert any(not np.array_equal(on[c][0]["smr_t"], off[c][0]["smr_t"])
               for c in range(FLIP_CHUNK, len(on)))


def test_retuning_a_guarded_level_while_its_switch_is_off_changes_nothing(backend):
    base = _run(switch_variant(default="false"), backend)
    retuned = _run(switch_variant(default="false"), backend,
                   flips=[(40, "emg_uv", 1.0), (40, "smr_uv", 0.5), (40, "margin", 3.0)])
    _assert_identical(base, retuned, what="retune while off")


def test_retuning_a_guarded_level_while_its_switch_is_on_moves_it(backend):
    retuned = _run(switch_variant(), backend, flips=[(40, "smr_uv", 4.0)])
    want = _run(literal_variant(True).replace("smr_uv = voltage { default = 2 uV",
                                              "smr_uv = voltage { default = 4 uV"), backend)
    _assert_identical(retuned, want, start=40, keys={"smr_t", "tap:threshold/smr_t"},
                      what="retune while on")


def test_set_control_on_a_switch_takes_only_zero_or_one(backend):
    ev = Evaluator.live(_ir(switch_variant()), sample_rate_hz=RATE, channel_names=("Cz",),
                        backend=backend)
    ev.set_control("guard", 0.0)
    ev.set_control("guard", 1.0)
    for bad in (0.5, 2.0, -1.0, float("nan")):
        with pytest.raises(ValueError, match="on/off switch"):
            ev.set_control("guard", bad)
    with pytest.raises(KeyError):
        ev.set_control("@0", 1.0)
    with pytest.raises(KeyError):
        ev.set_control("no_such_control", 1.0)


# ---------------------------------------------------------------------------
# Seeds of switched guards (SPEC §4.9.4)
# ---------------------------------------------------------------------------

SEED_PROTO = '''protocol "switch_seed" {
  meta { version = "1.0.0"; evidence = "clinical"; description = "seeded guard" }
  requires { sample_rate = ">= 256 Hz"; channels = ["Cz"] }
  input "raw" { montage = passthrough() }
  derive "env" { from = "raw"; pipeline = [ magnitude() ] }
  threshold "lim" { signal = "env"; type = absolute(value: guard ? lim_uv : 1000000000 uV) }
  inhibit "gate" {
    metric    = rectify("env")
    threshold = absolute(value: guard ? lim_uv : 1000000000 uV)
    action    = mute(release: 100 ms)
  }
  reward { continuous = sigmoid("env", midpoint: 2 uV, steepness: 3) }
  output {
    audio_gain = reward.continuous
    game_speed = (guard ? lim_uv : 0 uV) / 100 uV
  }
  controls {
    guard  = boolean { default = DEFAULT; label = "Guard"; live_tunable = true }
    lim_uv = voltage {
      default = 12 uV; range = (1 uV, 100 uV); live_tunable = true
      seed = percentile { from = "env"; window = 2 s; target_pct = 50; scale = 3.0 }
    }
  }
  session { phases = [
    phase { name = "warmup"; duration = 3 s; output_muted = true },
    phase { name = "run";    mode = open }
  ] }
}'''


def _seed_ev(backend, *, default: bool):
    src = SEED_PROTO.replace("DEFAULT", "true" if default else "false")
    return Evaluator.live(_ir(src), sample_rate_hz=RATE, channel_names=("Cz",),
                          backend=backend)


def _step(ev, n=1, fill=5.0):
    out = []
    for _ in range(n):
        out.append((ev.step_chunk(np.full((256, 1), fill)), dict(ev.last_taps())))
    return out


def test_switch_off_and_a_skipped_warmup_does_not_mute(backend):
    ev = _seed_ev(backend, default=False)
    ev.start(skip_warmup=True)
    (events, _), = _step(ev)
    assert ev.seed_report()["lim_uv"]["status"] == "insufficient_samples"
    assert events, "a failed seed whose guard is off must not mute the session"


def test_switch_on_and_a_skipped_warmup_fails_closed_as_today(backend):
    ev = _seed_ev(backend, default=True)
    ev.start(skip_warmup=True)
    (events, _), = _step(ev)
    assert ev.seed_report()["lim_uv"]["status"] == "insufficient_samples"
    assert events == []


def test_flipping_on_after_a_failed_seed_mutes_and_off_releases(backend):
    ev = _seed_ev(backend, default=False)
    ev.start(skip_warmup=True)
    assert _step(ev)[0][0]
    ev.set_control("guard", 1.0)
    assert _step(ev)[0][0] == []
    ev.set_control("guard", 0.0)
    assert _step(ev)[0][0]
    # The status a host reads to explain a mute stays what it was.
    assert ev.seed_report()["lim_uv"]["status"] == "insufficient_samples"


def test_a_switched_off_seed_still_measures_and_a_later_switch_on_uses_it(backend):
    ev = _seed_ev(backend, default=False)
    ev.start(skip_warmup=False)
    chunks = _step(ev, 4)                      # 3 s warm-up + the fire chunk
    report = ev.seed_report()["lim_uv"]
    assert report["status"] == "seeded"
    assert report["value"] == pytest.approx(15.0)
    assert chunks[3][1]["threshold/lim"] == pytest.approx(1e9)   # off: the huge limit
    ev.set_control("guard", 1.0)
    (_, taps), = _step(ev)
    assert taps["threshold/lim"] == pytest.approx(15.0)          # on: the measured level


def test_a_seed_fire_updates_its_control_expressions_in_the_same_chunk(backend):
    ev = _seed_ev(backend, default=True)
    ev.start(skip_warmup=False)
    chunks = _step(ev, 4)
    warm, fire = chunks[2][1], chunks[3][1]
    assert warm["threshold/lim"] == pytest.approx(12.0)          # declared default
    # The fire chunk itself reads the seeded value in a slot (the threshold)
    # AND in an expression operand (the output binding), on both engines.
    assert fire["threshold/lim"] == pytest.approx(15.0)
    assert fire["output/game_speed"] == pytest.approx(0.15)


def test_set_control_on_the_guarded_level_while_on_and_off(backend):
    ev = _seed_ev(backend, default=True)
    ev.start(skip_warmup=False)
    _step(ev, 4)
    ev.set_control("lim_uv", 20.0)
    (_, taps), = _step(ev)
    assert taps["threshold/lim"] == pytest.approx(20.0)
    assert taps["output/game_speed"] == pytest.approx(0.2)
    ev.set_control("guard", 0.0)
    ev.set_control("lim_uv", 30.0)
    (_, taps), = _step(ev)
    assert taps["threshold/lim"] == pytest.approx(1e9)
    assert taps["output/game_speed"] == pytest.approx(0.0)
    ev.set_control("guard", 1.0)
    (_, taps), = _step(ev)
    assert taps["threshold/lim"] == pytest.approx(30.0)


# ---------------------------------------------------------------------------
# Python vs Rust, side by side
# ---------------------------------------------------------------------------


def _both():
    pytest.importorskip("refrain_core")


@pytest.mark.parametrize("percentile", [False, True], ids=["absolute", "percentile"])
def test_python_and_rust_agree_across_a_flip_schedule(percentile):
    _both()
    flips = [(30, "guard", 0.0), (50, "emg_uv", 3.0), (70, "guard", 1.0), (90, "margin", 1.5)]
    py = _run(switch_variant(percentile=percentile), "python", flips=flips)
    rs = _run(switch_variant(percentile=percentile), "rust", flips=flips)
    warm = int(2 * RATE) // CHUNK
    for ci, ((sp, tp, ep), (sr, tr, er)) in enumerate(zip(py, rs)):
        if ci < warm:
            continue
        assert set(sp) == set(sr) and set(tp) == set(tr)
        for k in sp:
            np.testing.assert_allclose(np.asarray(sr[k], float), np.asarray(sp[k], float),
                                       rtol=1e-9, atol=1e-9, err_msg=f"chunk {ci} {k}")
        for k in tp:
            assert float(tr[k]) == pytest.approx(float(tp[k]), rel=1e-9, abs=1e-9), (ci, k)
        assert [(c, kd) for c, kd, _ in ep] == [(c, kd) for c, kd, _ in er], ci


def test_python_and_rust_agree_on_seed_liveness():
    _both()
    for backend_pair in (("python", "rust"),):
        results = []
        for backend in backend_pair:
            ev = _seed_ev(backend, default=False)
            ev.start(skip_warmup=True)
            trace = [bool(_step(ev)[0][0])]
            ev.set_control("guard", 1.0)
            trace.append(bool(_step(ev)[0][0]))
            ev.set_control("guard", 0.0)
            trace.append(bool(_step(ev)[0][0]))
            results.append((trace, ev.seed_report()["lim_uv"]["status"]))
        assert results[0] == results[1] == ([True, False, True], "insufficient_samples")
