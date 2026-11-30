# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""`action = hold(release: ...)`: an inhibit that suspends feedback where it
was, on both backends (SPEC §4.6, §7.4).

`mute` and `freeze` silence a continuous output. `hold` keeps it at the value
it last emitted with no mute or hold gate up, for the inhibit's active span
plus its release, then lets it follow the signal again. Event channels do not
fire while held. A mute, a freeze, an output-muted phase and an inactive
channel all give 0 and win over a hold.

Every expected output below comes from `_model`, a few lines that state the
rule directly, fed with the UNGATED output of the same protocol (both inhibits
set to `flag()`, which modifies nothing) and gate spans written down from the
signal. So each case checks the engine against the rule, sample for sample,
not against a remembered number.

The file name matches `tests/test_eval_*.py` on purpose: that glob is what the
dual-backend gate runs under `REFRAIN_EVAL_BACKEND=rust`.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from tests.test_eval_artifact_mask_reward import PAUSED_ANSWER, RAW_ANSWER
from tests.test_eval_artifact_mask_reward import _run as _reward_run
from refrain.amp_profile import load_amp_profile
from refrain.eval_ import Evaluator
from refrain.parser import parse
from refrain.resolver import resolve

AMP = load_amp_profile(Path(__file__).resolve().parents[1] / "src/refrain/amp_profiles/q21.json")

RATE = 256
N = 6 * RATE
CHANNELS = ("Cz", "Pz", "Fz", "Oz")
# 100 ms at 256 Hz is round(25.6) = 26 samples of release hangover.
RELEASE = 26

# Three inputs, each through `rectify()` alone (`abs()`), so no filter delay
# stands between a written sample and the gate or the output:
#   Cz drives the feedback: `audio_gain` follows it through a sigmoid, so the
#      output differs on every sample and a held value is recognisable;
#   Pz trips inhibit "a", Fz trips inhibit "b" — each at 50 uV, against a
#      column that is either 0 or 100.
#   Oz is a square wave, 16 samples high and 16 low, behind the reward
#      event's 20 ms dwell: it fires once per high half, every 32 samples.
# `audio_chime` is an event channel bound to that reward event, which, being
# in the reward stage, keeps firing under any gate. So a missing event on
# `output/audio_chime` while `reward.event` fires is the output gate and
# nothing else. (A bare `above(...)` would not do: bound directly it is a
# value channel, 0/1, and a hold repeats it like any other value.)
PROTOCOL = '''
protocol "hold action" {
  meta { version = "1.0"; evidence = "experimental"; description = "hold action" }
  input "drive" { montage = referential(active: "Cz", reference: "device") }
  input "araw"  { montage = referential(active: "Pz", reference: "device") }
  input "braw"  { montage = referential(active: "Fz", reference: "device") }
  input "craw"  { montage = referential(active: "Oz", reference: "device") }
  derive "level" { from = "drive"; pipeline = [rectify()] }
  derive "alev"  { from = "araw";  pipeline = [rectify()] }
  derive "blev"  { from = "braw";  pipeline = [rectify()] }
  derive "clev"  { from = "craw";  pipeline = [rectify()] }
  inhibit "a" {
    metric    = sigmoid("alev", midpoint: 50 uV, steepness: 1)
    threshold = absolute(0.5)
    action    = A_ACTION
  }
  inhibit "b" {
    metric    = sigmoid("blev", midpoint: 50 uV, steepness: 1)
    threshold = absolute(0.5)
    action    = B_ACTION
  }
  reward {
    continuous = sigmoid("level", midpoint: 5 uV, steepness: 0.5)
    event      = dwell(condition: above("clev", 0.5 uV), duration: 20 ms)
  }
  output {
    audio_gain  = reward.continuous
    audio_chime = reward.event
  }
SESSION}
'''

# Train 2 s, an output-muted rest from 2 s to 3 s, train again. The rest is
# phase 1, not phase 0, so `start(skip_warmup=True)` does not skip it.
SESSION = '''  session {
    phases = [
      phase { name = "t1";   duration = 2 s },
      phase { name = "rest"; duration = 1 s; output_muted = true },
      phase { name = "t2";   duration = 60 s },
    ]
  }
'''
REST = (2 * RATE, 3 * RATE)

# Two blocks: both channels live for 1 s, then 1 s in which only
# `audio_chime` is, so `audio_gain` is an inactive channel and reads 0, then
# both again. The first second gives the held value something non-zero to be,
# so the test can tell "the inactive samples updated it to 0" from "they were
# skipped and the hold kept the value from before".
BLOCKS = '''  block "chime_only" { output = ["audio_chime"] }
  block "both"       { output = ["audio_gain", "audio_chime"] }
  session {
    phases = [
      phase { name = "p0"; duration = 1 s;  block = "both" },
      phase { name = "p1"; duration = 1 s;  block = "chime_only" },
      phase { name = "p2"; duration = 60 s; block = "both" },
    ]
  }
'''
SWITCH = 2 * RATE


def _action(kind: str) -> str:
    return "flag()" if kind == "flag" else f"{kind}(release: 100 ms)"


def _ir(a: str = "flag", b: str = "flag", *, session: bool | str = False):
    tail = {False: "", True: SESSION, "blocks": BLOCKS}[session]
    src = (PROTOCOL.replace("A_ACTION", _action(a)).replace("B_ACTION", _action(b))
           .replace("SESSION", tail))
    return resolve(parse(src), AMP)


def _signal(a_spans=(), b_spans=()) -> np.ndarray:
    """A rising, wobbling drive on Cz; 100 on Pz/Fz inside the given spans."""
    i = np.arange(N)
    drive = 1.0 + 9.0 * i / N + 0.5 * np.sin(i / 7.0)
    a = np.zeros(N)
    b = np.zeros(N)
    for lo, hi in a_spans:
        a[lo:hi] = 100.0
    for lo, hi in b_spans:
        b[lo:hi] = 100.0
    square = ((i // 16) % 2 == 0).astype(float)
    return np.column_stack((drive, a, b, square))


def _gate(spans) -> np.ndarray:
    """The gate a `release: 100 ms` action asserts for these active spans:
    active, or within RELEASE samples after."""
    g = np.zeros(N, dtype=bool)
    for lo, hi in spans:
        g[lo:min(hi + RELEASE, N)] = True
    return g


def _run(backend, ir, signal, *, chunk=64):
    """Feed `signal` in `chunk`-sample pieces; return per-sample streams and
    the `last_taps()` snapshot after each chunk with its last sample index."""
    ev = Evaluator.live(ir, sample_rate_hz=RATE, channel_names=CHANNELS,
                        record_streams=True, backend=backend)
    ev.start(skip_warmup=True)
    streams: dict[str, list[float]] = {}
    taps = []
    for start in range(0, len(signal), chunk):
        stop = min(start + chunk, len(signal))
        ev.step_chunk(signal[start:stop])
        for k, v in ev.last_streams().items():
            streams.setdefault(k, []).extend(np.asarray(v, dtype=float).tolist())
        taps.append((stop - 1, ev.last_taps()))
    return {k: np.asarray(v) for k, v in streams.items()}, taps


def _model(free, hold, mute, silenced=None):
    """The rule, stated once. `free` is the output with no inhibit acting;
    `hold` the hold gate; `mute` the mute/freeze gate; `silenced` the samples
    an output-muted phase silences. A mute or a silenced sample reads 0 and
    wins. Otherwise a held sample repeats the value emitted at the most recent
    sample with neither a mute/freeze nor a hold gate up — 0 before there is
    one. A silenced sample with no gate up IS such a sample: no gate was up,
    and 0 is what it emitted."""
    silenced = np.zeros(N, dtype=bool) if silenced is None else silenced
    out = np.empty(N)
    held = 0.0
    for i in range(N):
        if mute[i] or silenced[i]:
            out[i] = 0.0
        elif hold[i]:
            out[i] = held
        else:
            out[i] = free[i]
        if not hold[i] and not mute[i]:
            held = out[i]
    return out


def _free(backend, signal, *, session=False):
    streams, _ = _run(backend, _ir(session=session), signal)
    return streams["output/audio_gain"]


NONE = np.zeros(N, dtype=bool)


# ---------------------------------------------------------------------------
# 1. The hold itself, against mute and freeze on the same input.
# ---------------------------------------------------------------------------


def test_a_hold_keeps_the_output_at_its_pre_trip_value_then_resumes(backend):
    spans = [(1 * RATE, 1 * RATE + 77)]
    sig = _signal(a_spans=spans)
    free = _free(backend, sig)
    gate = _gate(spans)
    lo, hi = 1 * RATE, 1 * RATE + 77 + RELEASE
    assert _ir("hold").inhibits["a"].action_kind == "hold"
    out = _run(backend, _ir("hold"), sig)[0]["output/audio_gain"]
    # The span is held at exactly the last pre-trip value, which is not 0 and
    # not any value the free output has inside the span: a hold, not a mute
    # and not a pass-through.
    assert free[lo - 1] > 0.0
    assert np.all(out[lo:hi] == free[lo - 1])
    assert not np.any(free[lo:hi] == free[lo - 1])
    # Outside the gate the output follows the signal, before and after.
    assert np.array_equal(out[~gate], free[~gate])
    assert out[hi] == free[hi] != free[lo - 1]
    assert np.array_equal(out, _model(free, gate, NONE))


@pytest.mark.parametrize("action", ["mute", "freeze"])
def test_mute_and_freeze_still_zero_the_same_span(backend, action):
    spans = [(1 * RATE, 1 * RATE + 77)]
    sig = _signal(a_spans=spans)
    free = _free(backend, sig)
    gate = _gate(spans)
    out = _run(backend, _ir(action), sig)[0]["output/audio_gain"]
    assert np.all(out[gate] == 0.0)
    assert np.array_equal(out[~gate], free[~gate])


# ---------------------------------------------------------------------------
# 2. Chunk-size invariance.
# ---------------------------------------------------------------------------


def test_a_hold_does_not_depend_on_the_chunk_size(backend):
    """The held value is state carried across chunks: a hold that straddles
    several chunk boundaries, and a mute that cuts into it, must give the same
    samples whatever the host's chunking."""
    sig = _signal(a_spans=[(300, 420), (900, 905)], b_spans=[(380, 400)])
    ir = _ir("hold", "mute")
    whole = _run(backend, ir, sig, chunk=N)[0]
    for chunk in (5, 7, 64):
        got = _run(backend, ir, sig, chunk=chunk)[0]
        for key in ("output/audio_gain", "output/audio_chime"):
            assert np.array_equal(got[key], whole[key]), (chunk, key)


# ---------------------------------------------------------------------------
# 3. Precedence.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("zeroing", ["mute", "freeze"])
def test_a_mute_inside_a_hold_silences_and_the_hold_then_resumes(backend, zeroing):
    a_spans = [(300, 600)]
    b_spans = [(400, 450)]
    sig = _signal(a_spans, b_spans)
    free = _free(backend, sig)
    out = _run(backend, _ir("hold", zeroing), sig)[0]["output/audio_gain"]
    assert np.all(out[400:450 + RELEASE] == 0.0)
    # After the mute releases, still inside the hold: the value from before
    # either began, not the mute's zero.
    assert np.all(out[450 + RELEASE:600 + RELEASE] == free[299])
    assert np.array_equal(out, _model(free, _gate(a_spans), _gate(b_spans)))


def test_a_hold_that_outlasts_a_mute_resumes_the_value_before_both(backend):
    """The hold trips during the mute and outlasts it. The mute's zero must
    not become the held value."""
    b_spans = [(300, 400)]
    a_spans = [(350, 600)]
    sig = _signal(a_spans, b_spans)
    free = _free(backend, sig)
    out = _run(backend, _ir("hold", "mute"), sig)[0]["output/audio_gain"]
    assert np.all(out[300:400 + RELEASE] == 0.0)
    assert free[299] > 0.0
    assert np.all(out[400 + RELEASE:600 + RELEASE] == free[299])
    assert np.array_equal(out, _model(free, _gate(a_spans), _gate(b_spans)))


def test_a_mute_that_outlasts_a_hold_silences_until_it_releases(backend):
    a_spans = [(300, 400)]
    b_spans = [(350, 600)]
    sig = _signal(a_spans, b_spans)
    free = _free(backend, sig)
    out = _run(backend, _ir("hold", "mute"), sig)[0]["output/audio_gain"]
    assert np.all(out[300:350] == free[299])
    assert np.all(out[350:600 + RELEASE] == 0.0)
    assert np.array_equal(out, _model(free, _gate(a_spans), _gate(b_spans)))


def test_an_output_muted_phase_wins_over_a_hold(backend):
    """Silence during the rest, hold or no hold. A hold that trips inside the
    rest and runs on past it holds what was emitted at the last sample with no
    gate up — inside the rest, so 0 — and a hold that began before the rest
    and outlasts it holds its pre-trip value again once the rest is over."""
    rest = np.zeros(N, dtype=bool)
    rest[REST[0]:REST[1]] = True
    for a_spans in ([(REST[0] + 100, REST[1] + 50)], [(REST[0] - 50, REST[1] + 50)]):
        sig = _signal(a_spans)
        free = _free(backend, sig, session=True)
        assert np.all(free[rest] == 0.0)
        out = _run(backend, _ir("hold", session=True), sig)[0]["output/audio_gain"]
        assert np.all(out[rest] == 0.0)
        assert np.array_equal(out, _model(free, _gate(a_spans), NONE, rest)), a_spans
        if a_spans[0][0] > REST[0]:
            assert np.all(out[REST[1]:REST[1] + 50 + RELEASE] == 0.0)
    # The second case, stated plainly.
    assert np.all(out[REST[1]:REST[1] + 50 + RELEASE] == free[REST[0] - 51])


def test_a_channel_switched_on_during_a_hold_holds_zero_until_release(backend):
    """An inactive channel is silenced like an output-muted phase: it reads 0,
    and since no gate is up its samples update the held value — to 0. So a
    channel a block change switches on while a hold is up holds 0 until the
    hold releases, then follows the signal."""
    inactive = np.zeros(N, dtype=bool)
    inactive[SWITCH - RATE:SWITCH] = True
    a_spans = [(SWITCH - 100, SWITCH + 60)]
    sig = _signal(a_spans)
    free = _free(backend, sig, session="blocks")
    assert np.all(free[inactive] == 0.0) and np.all(free[~inactive] > 0.0)
    out = _run(backend, _ir("hold", session="blocks"), sig)[0]["output/audio_gain"]
    release = SWITCH + 60 + RELEASE
    assert free[SWITCH - RATE - 1] > 0.0  # what skipping the update would hold
    assert np.all(out[SWITCH - RATE:release] == 0.0)
    assert np.array_equal(out[release:], free[release:])
    assert np.array_equal(out, _model(free, _gate(a_spans), NONE, inactive))


def test_a_hold_from_the_first_sample_holds_zero(backend):
    a_spans = [(0, 100)]
    sig = _signal(a_spans)
    free = _free(backend, sig)
    out = _run(backend, _ir("hold"), sig)[0]["output/audio_gain"]
    assert np.all(out[:100 + RELEASE] == 0.0)
    assert np.array_equal(out[100 + RELEASE:], free[100 + RELEASE:])


# ---------------------------------------------------------------------------
# 4. Events.
# ---------------------------------------------------------------------------


def test_an_event_channel_does_not_fire_while_held(backend):
    a_spans = [(300, 500)]
    sig = _signal(a_spans)
    gate = _gate(a_spans)
    streams = _run(backend, _ir("hold"), sig)[0]
    fired, chime = streams["reward.event"], streams["output/audio_chime"]
    # The reward stage fires through the gate (it is not gated), so silence on
    # the channel inside it is the output gate.
    assert fired[gate].sum() >= 5
    assert np.all(chime[gate] == 0.0)
    assert np.array_equal(chime[~gate], fired[~gate]) and chime[~gate].sum() > 0


# ---------------------------------------------------------------------------
# 5. Taps.
# ---------------------------------------------------------------------------


def _chunk_taps(backend, a, b, a_spans=(), b_spans=()):
    _, taps = _run(backend, _ir(a, b), _signal(a_spans, b_spans))
    return taps


def test_the_held_tap_reports_a_hold_and_muted_does_not(backend):
    a_spans = [(300, 700)]
    gate = _gate(a_spans)
    taps = _chunk_taps(backend, "hold", "flag", a_spans)
    assert any(gate[i] for i, _ in taps) and any(not gate[i] for i, _ in taps)
    for i, t in taps:
        assert t["held"] is bool(gate[i]), i
        assert t["muted"] is False, i


def test_a_mute_reports_through_muted_as_before_and_not_held(backend):
    b_spans = [(300, 700)]
    gate = _gate(b_spans)
    taps = _chunk_taps(backend, "flag", "mute", (), b_spans)
    assert any(gate[i] for i, _ in taps)
    for i, t in taps:
        assert t["muted"] is bool(gate[i]), i
        assert t["held"] is False, i


def test_the_held_tap_is_present_without_any_hold_inhibit(backend):
    _, taps = _run(backend, _ir(), _signal())
    assert all(t["held"] is False for _, t in taps)


# ---------------------------------------------------------------------------
# 6. Scoring: an artifact hold freezes the dwell streak like an artifact mute.
# ---------------------------------------------------------------------------


def test_an_artifact_hold_scores_exactly_as_an_artifact_mute(backend):
    """The shared swallow-inside-a-burst harness from
    `test_eval_artifact_mask_reward.py`: a 250 ms reward dwell over a burst,
    with the "emg" inhibit swallowing part of it."""
    held, _ = _reward_run(backend, kind="artifact", action="hold")
    muted, _ = _reward_run(backend, kind="artifact", action="mute")
    for key in ("reward.event", "reward.event.holds"):
        assert np.array_equal(held[key], muted[key]), key
    # The paused answer, not the raw one: the streak froze under the gate.
    assert np.flatnonzero(held["reward.event"]).tolist() == [PAUSED_ANSWER]
    # Not vacuous: unlabelled, the same hold leaves the reward clock running.
    plain, _ = _reward_run(backend, kind=None, action="hold")
    assert np.flatnonzero(plain["reward.event"]).tolist() == [RAW_ANSWER]
    # And the audio is where the two actions part: the constant `gain`
    # channel reads 0 under the mute and stays 0.5 under the hold.
    assert np.any(muted["output/gain"] == 0.0)
    assert np.all(held["output/gain"] == 0.5)
