"""Generate golden-vector fixtures for the Rust core PoC.

For each protocol we emit:
  - `<stem>.ir.json` — the IR-JSON wire format (input to the Rust core)
  - `<stem>.io.json` — a seeded input signal plus the *reference* output
    streams from the Python evaluator (the ground truth the Rust core must
    reproduce within tolerance)

This is the Phase-4 golden-vector strategy: capture (input, IR, output) from
the canonical Python implementation; the Rust core reproduces it. Run from
the worktree venv:  ./.venv/bin/python refrain-core/tools/gen_fixtures.py

This script is the REGENERATE half of the golden-vector gate: running it is a
deliberate act that moves the baseline, and the result is meant to be read in
`git diff` and committed. The VERIFY half is `verify_fixtures.py`, which asks
whether the committed baseline still matches what this script emits — it drives
this script with `--out-dir` so the committed fixtures stay on disk to be
compared against. The gate used to regenerate in place and then compare, which
meant the committed contents were never read by anything (refrain#100).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

from bench.harness.runner import ChunkedRunner
from refrain.amp_profile import load_amp_profile
from refrain.eval_ import Evaluator
from refrain.ir_json import ir_to_json_obj
from refrain.parser import parse_file
from refrain.resolver import resolve

# Let `_gen_advisor_fixtures()` import its sibling `advisor_scenarios` module,
# which lives in this same tools/ directory rather than on the package path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

REPO = Path(__file__).resolve().parents[2]
FIX = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
AMP = load_amp_profile(REPO / "src" / "refrain" / "amp_profiles" / "q21.json")

SAMPLE_RATE_HZ = 256.0
CHANNELS = ("Cz", "A1", "A2")
CHUNK_SIZE = 32
N_SAMPLES = 4096
WARMUP_SAMPLES = 512
SEED = 0


def _reference(
    ir, signal: np.ndarray, *,
    channels: tuple[str, ...] = CHANNELS, sample_rate: float = SAMPLE_RATE_HZ,
    skip_warmup: bool = True,
) -> tuple[dict[str, np.ndarray], list[dict], list[dict]]:
    """Drive the canonical Python evaluator once over `signal`, capturing the
    reference output *streams* (ground truth for `equivalence.rs`), the
    `list[Event]` returned per chunk (ground truth for `events.rs`), and the
    per-chunk `last_taps()` snapshot (ground truth for `taps.rs`). One run,
    same seeded signal/evaluator — no duplicated signal generation or setup.

    `channels`/`sample_rate` default to the corpus-wide constants but may be
    overridden per fixture (e.g. a single-channel `passthrough()` source).

    `skip_warmup` defaults to `True` (the corpus-wide convention — see
    `docs/CONFORMANCE.md` §3) but a baseline-seeding fixture needs warmup
    intact, since the seed fires only during warmup (§2.6)."""
    ev = Evaluator.live(
        ir, sample_rate_hz=sample_rate, channel_names=channels, record_streams=True,
        backend="python"
    )
    ev.start(skip_warmup=skip_warmup)

    events: list[dict] = []
    taps: list[dict] = []

    class _Adapter:
        def step(self, raw_chunk):
            for e in ev.step_chunk(raw_chunk):
                events.append(
                    {
                        "timestamp_s": e.timestamp_s,
                        "channel": e.channel,
                        "kind": e.kind,
                        "value": e.value,
                    }
                )
            # Tap snapshot for this chunk, cast to float so bool → 0.0/1.0 —
            # the single-map form the Rust `last_taps()` golden-vector uses.
            taps.append({k: float(v) for k, v in ev.last_taps().items()})
            return {k: np.asarray(v).copy() for k, v in ev.last_streams().items()}

    streams = ChunkedRunner(chunk_size=CHUNK_SIZE).run(_Adapter(), signal).streams
    return streams, events, taps


# --- set_control (live retuning) scenario ----------------------------------
#
# `realistic_smr`'s SMR/theta thresholds are `percentile(target_pct: <control>)`,
# the canonical live-tunable clinician knob. The scenario runs the same seeded
# signal through the Python evaluator but calls `set_control` partway through,
# proving (a) the retune matches Python and (b) the percentile buffer is NOT
# reset — it keeps filling across the change. The Rust `set_control.rs` test
# replays the SAME schedule at the same chunk and asserts the event/tap streams
# match.
SETCONTROL_STEM = "realistic_smr"
# Apply the retune at this chunk index (0-based): halfway, well after warm-up,
# so the percentile buffer is partially filled when the change lands.
SETCONTROL_AT_CHUNK = 64
# Knobs to retune and their new values. Moving SMR's target percentile up and
# theta's down shifts both adaptive thresholds, so events visibly diverge from
# the static run — making the parity test meaningful.
SETCONTROL_CHANGES = (
    ("smr_target_pct", 55.0),
    ("theta_target_pct", 45.0),
)


def _setcontrol_reference(
    ir, signal: np.ndarray
) -> tuple[list[dict], list[dict]]:
    """Drive the Python evaluator over `signal`, calling `set_control` at
    `SETCONTROL_AT_CHUNK`, and capture per-chunk events + taps across the whole
    run. REUSES the same `Evaluator.live` / `step_chunk` / `last_taps` path as
    `_reference`; the only difference is the mid-run control change."""
    ev = Evaluator.live(
        ir, sample_rate_hz=SAMPLE_RATE_HZ, channel_names=CHANNELS, record_streams=True,
        backend="python"
    )
    ev.start(skip_warmup=True)

    events: list[dict] = []
    taps: list[dict] = []
    n_chunks = signal.shape[0] // CHUNK_SIZE
    for i in range(n_chunks):
        if i == SETCONTROL_AT_CHUNK:
            for name, value in SETCONTROL_CHANGES:
                ev.set_control(name, value)
        chunk = signal[i * CHUNK_SIZE : (i + 1) * CHUNK_SIZE]
        for e in ev.step_chunk(chunk):
            events.append(
                {
                    "timestamp_s": e.timestamp_s,
                    "channel": e.channel,
                    "kind": e.kind,
                    "value": e.value,
                }
            )
        taps.append({k: float(v) for k, v in ev.last_taps().items()})
    return events, taps


def _generate_setcontrol(ir) -> None:
    """Emit `<stem>_setcontrol.events.json` / `.taps.json` plus the schedule
    metadata the Rust test replays."""
    rng = np.random.default_rng(SEED)
    signal = rng.standard_normal((N_SAMPLES, len(CHANNELS))) * 10.0
    events, taps = _setcontrol_reference(ir, signal)

    schedule = {
        "at_chunk": SETCONTROL_AT_CHUNK,
        "changes": [{"name": n, "value": v} for n, v in SETCONTROL_CHANGES],
    }
    (FIX / f"{SETCONTROL_STEM}_setcontrol.events.json").write_text(json.dumps(events))
    (FIX / f"{SETCONTROL_STEM}_setcontrol.taps.json").write_text(json.dumps(taps))
    (FIX / f"{SETCONTROL_STEM}_setcontrol.schedule.json").write_text(json.dumps(schedule))
    print(
        f"{SETCONTROL_STEM}_setcontrol: events+taps+schedule written; "
        f"events = {len(events)}; set_control @ chunk {SETCONTROL_AT_CHUNK} "
        f"-> {list(SETCONTROL_CHANGES)}"
    )


# --- run-time switch flip scenario (IR-JSON 0.10) ---------------------------
#
# `switch_guard` compiles once; this schedule flips its switches mid-session
# and retunes a guarded level while its switch is off. `switch.rs` replays the
# same schedule against the Rust core. Chunks are 32 samples (1/8 s): the
# warm-up is chunks 0-23, the first clench chunks 48-55, the second 88-91.
SWITCH_STEM = "switch_guard"
SWITCH_SCHEDULE = (
    (40, "muscle_guard", 0.0),   # guard off before the first clench
    (60, "emg_limit_uv", 30.0),  # retune the guarded level while it is off
    (80, "muscle_guard", 1.0),   # back on (at 30 uV) before the second clench
    (96, "strict", 1.0),         # percentile target smr_pct -> smr_pct + 10
    (104, "boost", 1.0),         # formula operand 1 -> boost_gain
    (112, "floor_on", 0.0),      # absolute floor -> 0 uV
)


def _generate_switch_flip(ir, signal: np.ndarray) -> None:
    """Emit `switch_guard_flip.events.json` / `.taps.json` / `.schedule.json`:
    the static run's IR and signal, with `SWITCH_SCHEDULE` applied through
    `set_control` before the scheduled chunk. Warm-up intact (the seed fires)."""
    ev = Evaluator.live(
        ir, sample_rate_hz=SAMPLE_RATE_HZ, channel_names=("Cz",), record_streams=True,
        backend="python"
    )
    ev.start(skip_warmup=False)
    events: list[dict] = []
    taps: list[dict] = []
    for i in range(signal.shape[0] // CHUNK_SIZE):
        for at, name, value in SWITCH_SCHEDULE:
            if at == i:
                ev.set_control(name, value)
        for e in ev.step_chunk(signal[i * CHUNK_SIZE : (i + 1) * CHUNK_SIZE]):
            events.append({
                "timestamp_s": e.timestamp_s, "channel": e.channel,
                "kind": e.kind, "value": e.value,
            })
        taps.append({k: float(v) for k, v in ev.last_taps().items()})
    schedule = [{"at_chunk": at, "name": n, "value": v} for at, n, v in SWITCH_SCHEDULE]
    (FIX / f"{SWITCH_STEM}_flip.events.json").write_text(json.dumps(events))
    (FIX / f"{SWITCH_STEM}_flip.taps.json").write_text(json.dumps(taps))
    (FIX / f"{SWITCH_STEM}_flip.schedule.json").write_text(json.dumps(schedule))
    print(f"{SWITCH_STEM}_flip: events+taps+schedule written; events = {len(events)}")


# --- control arithmetic retune scenario (IR-JSON 0.10) ----------------------
#
# `micro_17_control_arith` feeds fixed argument slots with arithmetic on
# controls, each lowered to a computed control. This schedule moves the
# controls mid-session; `control_arith.rs` replays it against the Rust core.
# Chunks are 32 samples (1/8 s) and the run skips warm-up like the rest of the
# micro corpus. The last entry is there to pin what does NOT move: a filter's
# band is fixed when the protocol is compiled, so retuning the peak the three
# bands derive from changes no stream on either engine.
CONTROL_ARITH_STEM = "micro_17_control_arith"
CONTROL_ARITH_SCHEDULE = (
    (40, "floor_uv", 1.0),     # alpha_t 1.6 -> 2.0 uV; sigmoid midpoint 0 -> 0.2 uV
    (56, "reward_pct", 80.0),  # theta target percentile 40 -> 50
    (72, "settle", 200.0),     # alpha smoothing 225 -> 325 ms (a dwell reads its duration once)
    (88, "alpha_peak", 8.0),   # band slots are compile-time: nothing moves
)


def _generate_control_arith_retune(ir, signal: np.ndarray) -> None:
    """Emit `micro_17_control_arith_retune.events.json` / `.taps.json` /
    `.schedule.json`: the static run's IR and signal, with
    `CONTROL_ARITH_SCHEDULE` applied through `set_control` before the
    scheduled chunk."""
    ev = Evaluator.live(
        ir, sample_rate_hz=SAMPLE_RATE_HZ, channel_names=CHANNELS, record_streams=True,
        backend="python"
    )
    ev.start(skip_warmup=True)
    events: list[dict] = []
    taps: list[dict] = []
    for i in range(signal.shape[0] // CHUNK_SIZE):
        for at, name, value in CONTROL_ARITH_SCHEDULE:
            if at == i:
                ev.set_control(name, value)
        for e in ev.step_chunk(signal[i * CHUNK_SIZE : (i + 1) * CHUNK_SIZE]):
            events.append({
                "timestamp_s": e.timestamp_s, "channel": e.channel,
                "kind": e.kind, "value": e.value,
            })
        taps.append({k: float(v) for k, v in ev.last_taps().items()})
    schedule = [
        {"at_chunk": at, "name": n, "value": v} for at, n, v in CONTROL_ARITH_SCHEDULE
    ]
    (FIX / f"{CONTROL_ARITH_STEM}_retune.events.json").write_text(json.dumps(events))
    (FIX / f"{CONTROL_ARITH_STEM}_retune.taps.json").write_text(json.dumps(taps))
    (FIX / f"{CONTROL_ARITH_STEM}_retune.schedule.json").write_text(json.dumps(schedule))
    print(
        f"{CONTROL_ARITH_STEM}_retune: events+taps+schedule written; events = {len(events)}"
    )


# Protocols whose output channels actually emit events (the others are
# pure-DSP micro corpora with no `output` bindings to compare).
EVENT_BEARING = frozenset({
    "micro_05_reward", "realistic_smr", "micro_09_inhibit", "composite_smr_theta",
    "micro_14_tolerance", "micro_15_artifact_gate", "reseed_staged",
    "switch_guard", "micro_17_control_arith",
})

# Tap-rich protocols for the `taps.rs` golden-vector compare. `realistic_smr`
# exercises input/derive/threshold/reward/condition/output taps;
# `micro_09_inhibit` adds inhibit/<name> and the combined `muted` gate;
# `micro_15_artifact_gate` pins that `muted` is unchanged by an inhibit's
# `kind` label — the label moves what a hold scores, not what the gate gates.
# `reseed_staged` adds the staged-protocol tap keyset (two reward bundles, a
# phase cursor) and the one tap a dropped re-seed moves on its own:
# `threshold/thr` steps at the block boundary, and `output/audio_gain` steps
# with it.
TAP_BEARING = frozenset({
    "realistic_smr", "micro_09_inhibit", "micro_15_artifact_gate", "reseed_staged",
    "switch_guard", "micro_17_control_arith",
})


def generate(
    stem: str, *,
    channels: tuple[str, ...] = CHANNELS, sample_rate: float = SAMPLE_RATE_HZ,
    skip_warmup: bool = True, signal: np.ndarray | None = None,
    amp=AMP,
) -> None:
    # `amp` picks the resolver's `sample_rate_chosen_hz` (the highest
    # amp-supported rate satisfying `requires.sample_rate`), which a control
    # seed's `window_samples` is baked at (resolver.py `_resolve_control_seeds`)
    # — unlike filter/DSP coefficients, which `ir_to_json_obj` re-bakes at
    # `sample_rate_hz` below. For a control-seed-bearing protocol, `amp` MUST
    # be chosen so the resolver's chosen rate equals `sample_rate` (the rate
    # this fixture actually runs at), or the baked window won't correspond to
    # the runtime's warmup length. `amp=None` makes the chosen rate exactly
    # the `requires` minimum (`resolver.py::_parse_sample_rate`), matching the
    # corpus-wide `sample_rate=256` default.
    ir = resolve(parse_file(REPO / "bench" / "protocols" / f"{stem}.refrain"), amp)
    # Bake at the rate the runtime actually uses (a host choice >= the
    # protocol minimum), which can differ from the resolver's default.
    # Match the production wire format emitted by `ir_to_json` (sort_keys is
    # intentionally False there so the `output` section keeps declaration
    # order — see ir_json.py). Generating golden vectors with a *different*
    # serialization would let the Rust golden suite drift from the canonical
    # transformation it is meant to pin. `indent` only affects readability.
    (FIX / f"{stem}.ir.json").write_text(
        json.dumps(ir_to_json_obj(ir, sample_rate_hz=sample_rate), indent=2)
    )

    if signal is None:
        rng = np.random.default_rng(SEED)
        signal = rng.standard_normal((N_SAMPLES, len(channels))) * 10.0
    streams, events, taps = _reference(
        ir, signal, channels=channels, sample_rate=sample_rate, skip_warmup=skip_warmup
    )

    io = {
        "sample_rate_hz": sample_rate,
        "channels": list(channels),
        "chunk_size": CHUNK_SIZE,
        "warmup_samples": WARMUP_SAMPLES,
        "n_samples": N_SAMPLES,
        "seed": SEED,
        "input": signal.tolist(),
        # Cast every stream to float64 so boolean event/holds streams compare
        # numerically (0.0/1.0) against the Rust core's f64 output.
        "streams": {
            k: np.asarray(v, dtype=np.float64).tolist() for k, v in streams.items()
        },
    }
    (FIX / f"{stem}.io.json").write_text(json.dumps(io))

    # Event-bearing protocols also capture the feedback Event list the Rust
    # core must reproduce (events.rs).
    if stem in EVENT_BEARING:
        (FIX / f"{stem}.events.json").write_text(json.dumps(events))
        print(
            f"{stem}: ir+io+events written; "
            f"streams = {sorted(streams)}; events = {len(events)}"
        )
    else:
        print(f"{stem}: ir+io written; reference streams = {sorted(streams)}")

    # Tap-rich protocols also capture the per-chunk `last_taps()` snapshots the
    # Rust core must reproduce (taps.rs): a list of {key: float} per chunk.
    if stem in TAP_BEARING:
        (FIX / f"{stem}.taps.json").write_text(json.dumps(taps))
        keyset = sorted({k for chunk in taps for k in chunk})
        print(f"{stem}: taps written; {len(taps)} chunks; tap keys = {keyset}")

    # The live-retuning parity scenario (set_control.rs): same IR / seeded
    # signal, but a mid-run `set_control` on this protocol's percentile knobs.
    # REUSES the just-resolved `ir` and the same chunk size / seed.
    if stem == SETCONTROL_STEM:
        _generate_setcontrol(ir)
    if stem == SWITCH_STEM:
        _generate_switch_flip(ir, signal)
    if stem == CONTROL_ARITH_STEM:
        _generate_control_arith_retune(ir, signal)


def _gen_advisor_fixtures() -> None:
    """Python-reference outputs the Rust advisor must reproduce (advisor_parity.rs)."""
    from refrain import parse
    from refrain.resolver import resolve
    from refrain.advisor import AdviceError, Advisor, facts_from_json
    from refrain.advisor_trace import design_sources, trace_protocol
    from tests._autopilot_fixtures import ap, two_band
    from advisor_scenarios import SCENARIOS  # same directory as this script

    sr = 256.0
    scenarios = {}
    for name, (src, bindings, ops) in SCENARIOS.items():
        ir = ir_to_json_obj(resolve(parse(src), bindings=bindings or None), sample_rate_hz=sr)
        adv = Advisor(ir, sr)
        steps = []
        for o in ops:
            result, error = None, False
            try:
                if o["op"] == "feed":
                    adv.feed(facts_from_json(o))
                elif o["op"] == "apply":
                    result = adv.apply(o["id"], o["by"])[2]
                elif o["op"] == "dismiss":
                    result = adv.dismiss(o["id"])
                elif o["op"] == "note":
                    adv.note_control(o["control"], o["value"], o["source"])
                elif o["op"] == "equipment":
                    adv.mark_equipment_change()
            except (AdviceError, ValueError):
                error = True
            steps.append({"op": o, "result": result, "error": error,
                          "advice": adv.advice(), "events": adv.drain_events()})
        scenarios[name] = {"ir": ir, "sample_rate_hz": sr, "steps": steps}
    (FIX / "advisor_scenarios.json").write_text(json.dumps(scenarios) + "\n")

    # Written before the globs below read the directory, so a second run in
    # place emits exactly what the first did (verify_fixtures.py compares).
    two_ir = ir_to_json_obj(resolve(parse(two_band())), sample_rate_hz=sr)
    (FIX / "advisor_two_band.ir.json").write_text(json.dumps(two_ir, indent=2) + "\n")

    traces = {}
    for path in sorted(FIX.glob("*.ir.json")):
        traces[path.name] = trace_protocol(json.loads(path.read_text()))
    ap_ir = ir_to_json_obj(resolve(parse(ap(emg_thr="100"))), sample_rate_hz=sr)
    (FIX / "advisor_ap.ir.json").write_text(json.dumps(ap_ir, indent=2) + "\n")
    traces["advisor_ap.ir.json"] = trace_protocol(ap_ir)
    (FIX / "advisor_trace.json").write_text(json.dumps(traces, indent=1) + "\n")

    # Design rates (advisor_parity.rs::design_sources_match_python): every
    # protocol fixture plus the two-band one, whose guard echo has none.
    designs = {path.name: design_sources(json.loads(path.read_text()))
               for path in sorted(FIX.glob("*.ir.json"))}
    (FIX / "advisor_design.json").write_text(json.dumps(designs, indent=1) + "\n")
    print(f"advisor: scenarios={len(scenarios)} written; traces={len(traces)} written")


def _gen_advice_session(stem: str = "autopilot_alpha_theta", *, seconds: int = 80,
                        set_control: dict | None = None) -> None:
    """One real session through the Python evaluator, auto-applying whatever
    the protocol permits; the Rust test replays it and must match.

    `set_control` ({"chunk": i, "control": name, "value": v}) scripts one
    manual `set_control` right after chunk i's advice was read and handled;
    it is written into the fixture so the Rust replay makes the same call at
    the same point."""
    from refrain import parse_file
    from refrain.eval_ import Evaluator
    from refrain.ir_json import ir_to_json_obj
    from refrain.resolver import resolve

    sr, chunk = 256.0, 256
    ir = resolve(parse_file(REPO / "bench" / "protocols" / f"{stem}.refrain"))
    (FIX / f"{stem}.ir.json").write_text(
        json.dumps(ir_to_json_obj(ir, sample_rate_hz=sr), indent=2) + "\n")
    n = int(sr) * seconds
    t = np.arange(n) / sr
    rng = np.random.default_rng(7)
    x = (np.sin(2 * np.pi * 6 * t) * (1 + 0.8 * np.sin(2 * np.pi * t / 20))
         + 0.6 * np.sin(2 * np.pi * 10 * t) + 0.05 * rng.standard_normal(n))
    ev = Evaluator.live(ir, sample_rate_hz=sr, channel_names=("Cz",), backend="python")
    ev.start(skip_warmup=False)
    steps = []
    for i in range(0, n, chunk):
        ev.step_chunk(x[i:i + chunk].reshape(-1, 1))
        a = ev.advice()
        applied = None
        if a["state"] == "adjust" and a["control"]["auto_allowed"]:
            applied = ev.apply_advice(a["id"], by="autopilot")
        if set_control is not None and i // chunk == set_control["chunk"]:
            ev.set_control(set_control["control"], set_control["value"])
        steps.append({"advice": a, "applied": applied, "events": ev.drain_advice_events()})
    out = {"sample_rate_hz": sr, "channels": ["Cz"], "chunk_size": chunk,
           "set_control": set_control, "input": [[float(v)] for v in x], "steps": steps}
    (FIX / f"{stem}.advice.json").write_text(json.dumps(out) + "\n")


if __name__ == "__main__":
    _ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    _ap.add_argument(
        "--out-dir",
        metavar="DIR",
        default=None,
        help=(
            "Write fixtures here instead of refrain-core/tests/fixtures. "
            "`verify_fixtures.py` uses this to regenerate into a throwaway "
            "directory, leaving the committed baseline intact."
        ),
    )
    _args = _ap.parse_args()
    if _args.out_dir is not None:
        # Rebinding the module global is enough: every writer looks `FIX` up at
        # call time, including the `*.ir.json` glob `_gen_advisor_fixtures()`
        # reads the advisor traces from.
        FIX = Path(_args.out_dir).resolve()
    FIX.mkdir(parents=True, exist_ok=True)
    # realistic_smr now covered: its percentile thresholds use control-ref
    # target_pct, which the emitter resolves to the control default (and
    # bakes the percentile window). micro_03/04/05 use literal args and cover
    # percentile, threshold, dwell, above/below/all_of, sigmoid, and binop.
    for stem in (
        "micro_01_passthrough",
        "micro_02_bandpass",
        "micro_03_envelope",
        "micro_04_threshold",
        "micro_05_reward",
        "micro_06_coherence",
        "micro_07_ilf",
        "micro_08_bandpower",
        "micro_09_inhibit",
        "micro_10_autocorr",
        "micro_11_control_expr",
        "micro_12_control_param_slots",
        "micro_13_band_envelope",
        "micro_14_tolerance",
        "micro_15_artifact_gate",
        "micro_16_band_envelope_weighted",
        "micro_17_control_arith",
        "realistic_smr",
        "composite_smr_theta",
    ):
        generate(stem)
    # passthrough() is a single-channel identity montage, so it needs a
    # single-channel source (the corpus-wide CHANNELS triple would trip its
    # one-channel guard).
    generate("micro_passthrough_identity", channels=("Cz",))
    # Baseline-seeding conformance fixture (§2.6): the seed fires only during
    # warmup, so this is one of the five stems generated with
    # skip_warmup=False — the others are `seed_exprpos`, `seed_scale_emg`,
    # `reseed_staged` and `switch_guard` below. Every other stem in this file
    # takes the corpus-wide skip_warmup=True. docs/CONFORMANCE.md §3 names the
    # same five as its exception to step 3; add a stem in both places if a
    # sixth appears.
    # A constant-fill signal makes the seeded percentile exact by
    # construction.
    # amp=None so the resolver's chosen rate is exactly 256 Hz (the rate this
    # fixture runs at) — see the `generate()` docstring note on control-seed
    # `window_samples` baking.
    generate(
        "seed_smr_baseline",
        channels=("Cz",),
        skip_warmup=False,
        signal=np.full((N_SAMPLES, 1), 5.0),
        amp=None,
    )
    # Same seeding conformance shape, but the seeded control is consumed in
    # EXPRESSION position (`"env" / thr_uv`) rather than via an impl parameter
    # slot — locks the fire-chunk freshness fix across both backends.
    generate(
        "seed_exprpos",
        channels=("Cz",),
        skip_warmup=False,
        signal=np.full((N_SAMPLES, 1), 5.0),
        amp=None,
    )
    # The worked per-person muscle limit and the golden vector for a seed
    # rule's `scale` multiplier (design §4): a muscle envelope feeding nothing
    # but an artifact gate, a control seeded from that envelope at three times
    # its warm-up median amplitude, and the gate's limit read off that control.
    #
    # `skip_warmup=False` and `amp=None` for the same reasons as the two seeds
    # above. The signal is where this stem departs from them, and it is worth
    # saying why, because two obvious choices are both wrong:
    #
    #   - A constant fill, which the other two use so their percentile is
    #     exact by construction, has no energy at all in 50-100 Hz. The
    #     envelope would sit at the numerical noise floor, the seeded limit
    #     would come out around 1e-65, and the vector would pin nothing.
    #
    #   - Broadband noise alone gives the envelope a realistic spread, but a
    #     gate at three times the median amplitude never trips on it: measured
    #     over this exact signal, 0 of the 3328 run-phase samples reach the
    #     limit. There is no muscle in Gaussian noise. Weakening the
    #     multiplier until noise trips it would make the fixture demonstrate a
    #     number no clinic would use.
    #
    # So the signal is broadband noise plus two clenches: Hann-windowed 70 Hz
    # bursts at 6.0 s (1 s long) and 11.0 s (0.5 s), both inside the run
    # phase, leaving the warm-up clean so the seeded median is the person's
    # resting level. The gate then trips twice and clears twice on muscle that
    # is actually there, with the clinical `scale = 3.0` intact. Hann rather
    # than a hard edge because a square-edged burst is a broadband click: it
    # would leak into the 12-15 Hz trained band and make the vector depend on
    # that leak rather than on the muscle band.
    _emg_rng = np.random.default_rng(SEED)
    _emg_signal = _emg_rng.standard_normal((N_SAMPLES, 1)) * 10.0
    _emg_t = np.arange(N_SAMPLES) / SAMPLE_RATE_HZ
    for _burst_start, _burst_stop in ((1536, 1792), (2816, 2944)):
        _emg_signal[_burst_start:_burst_stop, 0] += (
            40.0
            * np.hanning(_burst_stop - _burst_start)
            * np.sin(2 * np.pi * 70.0 * _emg_t[_burst_start:_burst_stop])
        )
    generate(
        "seed_scale_emg",
        channels=("Cz",),
        skip_warmup=False,
        signal=_emg_signal,
        amp=None,
    )
    # Block-boundary re-seeding (SPEC §4.13): the fourth
    # `skip_warmup=False` stem, for the same reason as the three above — a
    # re-seed measures the signal since the warm-up seed, so the warm-up has
    # to happen. `docs/CONFORMANCE.md` §3 names the same five; add a stem in
    # both places if a sixth appears.
    #
    # The signal is constant within each phase, so every percentile in the
    # vector is exact by construction and nothing depends on filter settling:
    # 4 s of 2 uV warm-up (the warm-up seed writes 2.0), 6 s of 5 uV under
    # block one (the trailing 2 s window at the boundary is all 5.0, so the
    # re-seed writes 5.0), then 8 uV under block two — above the re-seeded
    # threshold, so the restarted dwell earns its chime again 250 ms after the
    # boundary. A single constant fill would have hidden both halves: the
    # re-seed would write the number the warm-up already wrote, and the reward
    # would stop at the boundary instead of marking it.
    _reseed_signal = np.empty((N_SAMPLES, 1), dtype=np.float64)
    _reseed_signal[: 4 * int(SAMPLE_RATE_HZ), 0] = 2.0
    _reseed_signal[4 * int(SAMPLE_RATE_HZ) : 10 * int(SAMPLE_RATE_HZ), 0] = 5.0
    _reseed_signal[10 * int(SAMPLE_RATE_HZ) :, 0] = 8.0
    generate(
        "reseed_staged",
        channels=("Cz",),
        skip_warmup=False,
        signal=_reseed_signal,
        amp=None,
    )
    # Run-time switches (IR-JSON 0.10): a fifth `skip_warmup=False` stem, so
    # the guard's seed fires and its `live_when` is exercised; the same
    # noise-plus-two-clenches signal as `seed_scale_emg`, for the same
    # reasons. `_generate_switch_flip` adds the mid-session flip schedule.
    generate(
        "switch_guard",
        channels=("Cz",),
        skip_warmup=False,
        signal=_emg_signal,
        amp=None,
    )
    # Advisor parity fixtures (advisor_parity.rs): tracer output over every
    # protocol fixture just generated above, plus the scripted advisor
    # scenarios in advisor_scenarios.py.
    _gen_advisor_fixtures()
    # Whole-session advice parity (advisor_parity.rs::whole_session_matches_python):
    # a real DSP run through the Python evaluator, auto-applying advice, that
    # the Rust engine must replay chunk-for-chunk.
    _gen_advice_session()
    # Second whole-session fixture: staged blocks selecting named-check reward
    # bundles, a seeded knob, a rebaseline policy and one scripted manual
    # set_control (advisor_parity.rs::staged_session_matches_python).
    _gen_advice_session("autopilot_staged", seconds=60,
                        set_control={"chunk": 20, "control": "xover", "value": 0.7})
