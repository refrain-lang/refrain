//! Run-time switches (IR-JSON 0.10): computed controls and a seed `live_when`,
//! against the committed golden vectors.
//!
//! `switch_guard` compiles four on/off guards into one document. The static
//! run (`switch_guard.io.json` / `.events.json` / `.taps.json`) is the default
//! positions; the flip run (`switch_guard_flip.*`) replays a schedule of
//! `set_control` calls — a guard off and on again, a guarded level retuned
//! while its switch is off, the other switches flipped late — that the Python
//! reference applied at the same chunks. Driven with `step_chunk_events`, as
//! `seed_scale.rs` is, so the warm-up runs and the guard's seed fires.

use std::collections::{BTreeMap, BTreeSet};

use refrain_core::eval::{Evaluator, Event};
use refrain_core::ir::{check_ir_version, Expr, Protocol};

const STEM: &str = "switch_guard";

#[derive(serde::Deserialize)]
struct Io {
    sample_rate_hz: f64,
    channels: Vec<String>,
    chunk_size: usize,
    warmup_samples: usize,
    input: Vec<Vec<f64>>,
    streams: BTreeMap<String, Vec<f64>>,
}

#[derive(serde::Deserialize)]
struct RefEvent {
    timestamp_s: f64,
    channel: String,
    kind: String,
    value: Option<f64>,
}

#[derive(serde::Deserialize)]
struct Flip {
    at_chunk: usize,
    name: String,
    value: f64,
}

fn read(name: &str) -> String {
    std::fs::read_to_string(format!("tests/fixtures/{name}")).unwrap()
}

fn load_ir() -> Protocol {
    serde_json::from_str(&read(&format!("{STEM}.ir.json"))).unwrap()
}

fn load_io() -> Io {
    serde_json::from_str(&read(&format!("{STEM}.io.json"))).unwrap()
}

#[test]
fn the_wire_carries_computed_controls_live_when_and_version_0_10() {
    let p = load_ir();
    assert_eq!(p.refrain_ir_version.as_deref(), Some("0.10"));
    check_ir_version(&p).expect("0.10 is supported");
    // Four switch sites, four computed controls, in first-appearance order.
    let names: Vec<&String> = p.computed_controls.keys().collect();
    assert_eq!(names, ["@0", "@1", "@2", "@3"]);
    // The inhibit's slot is an ordinary control_ref to a computed control.
    let Expr::Call { args, .. } = &p.inhibits["emg"].threshold else { panic!("call") };
    let Expr::ControlRef { target, .. } = &args[0].value else { panic!("control_ref") };
    assert!(target.starts_with("control/@"));
    // The guard's seed is live only while `muscle_guard` is on.
    let seed = p.controls["emg_limit_uv"].seed.as_ref().unwrap();
    match seed.live_when.as_ref() {
        Some(Expr::ControlRef { target, .. }) => assert_eq!(target, "control/muscle_guard"),
        other => panic!("live_when: {other:?}"),
    }
    assert_eq!(p.controls["muscle_guard"].type_kind, "boolean");
}

#[test]
fn a_core_without_0_10_refuses_the_document() {
    // The refusal a 0.9-only core gives, reproduced on its own terms: a tag
    // outside the supported list is refused by membership. "0.10" < "0.9" as
    // a string, so an ordering comparison would have let it through.
    let mut v: serde_json::Value = serde_json::from_str(&read(&format!("{STEM}.ir.json"))).unwrap();
    let supported_0_9 = ["0.1", "0.2", "0.3", "0.4", "0.5", "0.6", "0.7", "0.8", "0.9"];
    let tag = v["refrain_ir_version"].as_str().unwrap().to_string();
    assert!(!supported_0_9.contains(&tag.as_str()));
    assert!(tag.as_str() < "0.9", "the lexicographic trap this test exists for");
    v["refrain_ir_version"] = serde_json::Value::String("0.11".into());
    let p: Protocol = serde_json::from_value(v).unwrap();
    let err = check_ir_version(&p).unwrap_err();
    assert!(err.contains("0.11") && err.contains("refrain_ir_version"), "{err}");
}

#[test]
fn static_run_streams_match_python() {
    let p = load_ir();
    let io = load_io();
    let mut ev = Evaluator::new(&p, io.sample_rate_hz, &io.channels);
    let mut got: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    for chunk in io.input.chunks(io.chunk_size) {
        ev.step_chunk_events(chunk);
        for (key, values) in ev.last_streams() {
            got.entry(key.clone()).or_default().extend(values.iter().copied());
        }
    }
    assert_eq!(ev.seed_report()["emg_limit_uv"].status, "seeded");
    for (key, want) in &io.streams {
        let mine = got.get(key).unwrap_or_else(|| panic!("missing stream {key}"));
        assert_eq!(mine.len(), want.len(), "stream {key}: length mismatch");
        for (i, (g, w)) in mine.iter().zip(want).enumerate().skip(io.warmup_samples) {
            assert!((g - w).abs() < 1e-9, "{key} @ sample {i}: rust {g} vs python {w}");
        }
    }
}

fn replay_flips(p: &Protocol, io: &Io) -> (Vec<Event>, Vec<BTreeMap<String, f64>>) {
    let flips: Vec<Flip> =
        serde_json::from_str(&read(&format!("{STEM}_flip.schedule.json"))).unwrap();
    replay(p, io, &flips)
}

fn replay(p: &Protocol, io: &Io, flips: &[Flip]) -> (Vec<Event>, Vec<BTreeMap<String, f64>>) {
    let mut ev = Evaluator::new(p, io.sample_rate_hz, &io.channels);
    ev.start(false);
    let mut events = Vec::new();
    let mut taps = Vec::new();
    for (ci, chunk) in io.input.chunks(io.chunk_size).enumerate() {
        for f in flips.iter().filter(|f| f.at_chunk == ci) {
            ev.set_control(&f.name, f.value)
                .unwrap_or_else(|e| panic!("set_control({}, {}): {e}", f.name, f.value));
        }
        events.extend(ev.step_chunk_events(chunk));
        taps.push(ev.last_taps());
    }
    (events, taps)
}

#[test]
fn flip_schedule_events_and_taps_match_python() {
    let p = load_ir();
    let io = load_io();
    let want_events: Vec<RefEvent> =
        serde_json::from_str(&read(&format!("{STEM}_flip.events.json"))).unwrap();
    let want_taps: Vec<BTreeMap<String, f64>> =
        serde_json::from_str(&read(&format!("{STEM}_flip.taps.json"))).unwrap();
    let (events, taps) = replay_flips(&p, &io);

    assert_eq!(events.len(), want_events.len(), "event count");
    for (i, (g, w)) in events.iter().zip(&want_events).enumerate() {
        assert_eq!(g.channel, w.channel, "event {i} channel");
        assert_eq!(g.kind, w.kind, "event {i} kind");
        assert!((g.timestamp_s - w.timestamp_s).abs() <= 1e-9, "event {i} timestamp");
        if let (Some(gv), Some(wv)) = (g.value, w.value) {
            assert!((gv - wv).abs() <= 1e-6, "event {i} value: rust {gv} vs python {wv}");
        }
    }

    let warmup_chunks = io.warmup_samples.div_ceil(io.chunk_size);
    assert_eq!(taps.len(), want_taps.len());
    for (ci, (g, w)) in taps.iter().zip(&want_taps).enumerate() {
        let gk: BTreeSet<&String> = g.keys().collect();
        let wk: BTreeSet<&String> = w.keys().collect();
        assert_eq!(gk, wk, "chunk {ci} tap key set");
        if ci < warmup_chunks {
            continue;
        }
        for (k, wv) in w {
            let d = (g[k] - wv).abs();
            assert!(d <= 1e-6, "chunk {ci} tap {k:?}: rust {} vs python {wv}", g[k]);
        }
    }
}

#[test]
fn the_flips_move_what_they_switch_and_nothing_before_them() {
    // Not a parity check: proves the flip schedule is not a no-op, so the
    // parity above is about something. The static and flipped runs agree
    // until the first flip, and the percentile threshold moves once `strict`
    // comes on (chunk 96) and the floor drops to 0 uV once `floor_on` goes
    // off (chunk 112).
    let p = load_ir();
    let io = load_io();
    let (_, static_taps) = replay(&p, &io, &[]);
    let (_, flip_taps) = replay_flips(&p, &io);
    for ci in 0..40 {
        assert_eq!(static_taps[ci], flip_taps[ci], "chunk {ci} differs before any flip");
    }
    assert_ne!(static_taps[100]["threshold/smr_t"], flip_taps[100]["threshold/smr_t"]);
    assert_eq!(flip_taps[120]["threshold/floor_t"], 0.0);
    assert_eq!(static_taps[120]["threshold/floor_t"], 1.0);
}

#[test]
fn a_boolean_takes_only_zero_or_one_and_a_computed_name_is_unknown() {
    let p = load_ir();
    let mut ev = Evaluator::new(&p, 256.0, &["Cz".to_string()]);
    assert!(ev.set_control("muscle_guard", 0.0).is_ok());
    assert!(ev.set_control("muscle_guard", 1.0).is_ok());
    let err = ev.set_control("muscle_guard", 0.5).unwrap_err();
    assert!(err.contains("on/off switch"), "{err}");
    assert!(ev.set_control("@0", 1.0).is_err());
    assert!(ev.set_control("no_such_control", 1.0).is_err());
}

#[test]
fn a_failed_seed_mutes_only_while_its_guard_is_on() {
    // Skipped warm-up: the guard's seed cannot fill and fails closed. With the
    // guard on the session is muted (output events suppressed); switched off,
    // the same failed seed no longer mutes; switched on again, it does.
    let p = load_ir();
    let io = load_io();
    let mut ev = Evaluator::new(&p, io.sample_rate_hz, &io.channels);
    ev.start(true);
    let chunks: Vec<&[Vec<f64>]> = io.input.chunks(io.chunk_size).collect();
    let audible = |ev: &mut Evaluator, range: std::ops::Range<usize>| -> usize {
        range
            .map(|ci| {
                ev.step_chunk_events(chunks[ci])
                    .iter()
                    .filter(|e| e.channel == "audio_gain" && e.value.unwrap_or(0.0) > 0.0)
                    .count()
            })
            .sum()
    };
    assert_eq!(audible(&mut ev, 0..40), 0, "guard on + failed seed: muted");
    assert_eq!(ev.seed_report()["emg_limit_uv"].status, "insufficient_samples");
    ev.set_control("muscle_guard", 0.0).unwrap();
    assert!(audible(&mut ev, 40..90) > 0, "guard off: the failed seed must not mute");
    ev.set_control("muscle_guard", 1.0).unwrap();
    assert_eq!(audible(&mut ev, 90..128), 0, "guard on again: muted again");
}
