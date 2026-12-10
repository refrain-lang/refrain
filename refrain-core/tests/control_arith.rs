//! Arithmetic on controls in fixed argument slots (SPEC §4.9.7; IR-JSON 0.10),
//! against the committed golden vectors.
//!
//! `micro_17_control_arith` writes a band centre, a pair of band edges, a
//! threshold level, a percentile target, a hold duration, a smoothing constant
//! and a sigmoid midpoint as arithmetic on controls. The compiler lowers each
//! to a computed control, so the document this core reads holds an ordinary
//! `control_ref` in every one of those slots and the expressions travel in
//! `computed_controls` — the mechanism `switch.rs` covers for switches, here
//! with no switch in sight.
//!
//! The static run is in `equivalence.rs` / `events.rs` / `taps.rs`. This file
//! adds the retune run (`micro_17_control_arith_retune.*`): a schedule of
//! `set_control` calls the Python reference applied at the same chunks, which
//! pins both halves of the contract — a live slot follows its control through
//! the arithmetic, and a filter's band, fixed when the protocol is compiled,
//! does not move.

use std::collections::{BTreeMap, BTreeSet};

use refrain_core::eval::{Evaluator, Event};
use refrain_core::ir::{check_ir_version, Expr, Protocol};

const STEM: &str = "micro_17_control_arith";

#[derive(serde::Deserialize)]
struct Io {
    sample_rate_hz: f64,
    channels: Vec<String>,
    chunk_size: usize,
    warmup_samples: usize,
    input: Vec<Vec<f64>>,
}

#[derive(serde::Deserialize)]
struct RefEvent {
    timestamp_s: f64,
    channel: String,
    kind: String,
    value: Option<f64>,
}

#[derive(serde::Deserialize)]
struct Retune {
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

fn load_schedule() -> Vec<Retune> {
    serde_json::from_str(&read(&format!("{STEM}_retune.schedule.json"))).unwrap()
}

/// The `bandpass` call at the bottom of a derive's pipeline.
fn bandpass_args(e: &Expr) -> &[refrain_core::ir::Arg] {
    match e {
        Expr::Call { callee, args, .. } if callee == "bandpass" => args,
        Expr::Call { args, .. } => bandpass_args(&args[0].value),
        other => panic!("no bandpass under {other:?}"),
    }
}

fn replay(p: &Protocol, io: &Io, retunes: &[Retune]) -> (Vec<Event>, Vec<BTreeMap<String, f64>>) {
    let mut ev = Evaluator::new(p, io.sample_rate_hz, &io.channels);
    ev.start(true); // skip_warmup=True, same as gen_fixtures.py
    let mut events = Vec::new();
    let mut taps = Vec::new();
    for (ci, chunk) in io.input.chunks(io.chunk_size).enumerate() {
        for r in retunes.iter().filter(|r| r.at_chunk == ci) {
            ev.set_control(&r.name, r.value)
                .unwrap_or_else(|e| panic!("set_control({}, {}): {e}", r.name, r.value));
        }
        events.extend(ev.step_chunk_events(chunk));
        taps.push(ev.last_taps());
    }
    (events, taps)
}

#[test]
fn the_wire_carries_the_arithmetic_as_computed_controls() {
    let p = load_ir();
    assert_eq!(p.refrain_ir_version.as_deref(), Some("0.10"));
    check_ir_version(&p).expect("0.10 is supported");
    // Eight expressions, eight computed controls, in first-appearance order,
    // each holding its value at the declared defaults.
    let defaults: Vec<(&str, f64)> =
        p.computed_controls.iter().map(|(k, c)| (k.as_str(), c.default)).collect();
    assert_eq!(
        defaults,
        [
            ("@0", 225.0), // smooth(tau: settle + 125 ms), in milliseconds
            ("@1", 5.0),   // center: alpha_peak / 2
            ("@2", 2.0),   // band low edge: alpha_peak / 4 - 0.5 Hz
            ("@3", 3.0),   // band high edge: alpha_peak / 4 + 0.5 Hz
            ("@4", 1.6),   // absolute(value: floor_uv * 2)
            ("@5", 40.0),  // percentile(target_pct: reward_pct / 2 + 10)
            ("@6", 0.0),   // sigmoid(midpoint: floor_uv - 0.8 uV)
            ("@7", 200.0), // dwell(duration: settle * 2), in milliseconds
        ]
    );
    // The slot itself is an ordinary control_ref: to the declared control for
    // the plain `center: alpha_peak`, to a computed one for `alpha_peak / 2`.
    let center = |derive: &str| {
        let args = bandpass_args(&p.derives[derive].expression);
        match &args.iter().find(|a| a.name.as_deref() == Some("center")).unwrap().value {
            Expr::ControlRef { target, default } => (target.clone(), *default),
            other => panic!("center: {other:?}"),
        }
    };
    assert_eq!(center("alpha"), ("control/alpha_peak".to_string(), 10.0));
    assert_eq!(center("theta"), ("control/@1".to_string(), 5.0));
}

#[test]
fn retune_schedule_events_and_taps_match_python() {
    let p = load_ir();
    let io = load_io();
    let want_events: Vec<RefEvent> =
        serde_json::from_str(&read(&format!("{STEM}_retune.events.json"))).unwrap();
    let want_taps: Vec<BTreeMap<String, f64>> =
        serde_json::from_str(&read(&format!("{STEM}_retune.taps.json"))).unwrap();
    let (events, taps) = replay(&p, &io, &load_schedule());

    let warmup_s = io.warmup_samples as f64 / io.sample_rate_hz;
    assert_eq!(events.len(), want_events.len(), "event count");
    for (i, (g, w)) in events.iter().zip(&want_events).enumerate() {
        assert_eq!(g.channel, w.channel, "event {i} channel");
        assert_eq!(g.kind, w.kind, "event {i} kind");
        assert!((g.timestamp_s - w.timestamp_s).abs() <= 1e-9, "event {i} timestamp");
        if let (Some(gv), Some(wv)) = (g.value, w.value) {
            if g.timestamp_s >= warmup_s {
                assert!((gv - wv).abs() <= 1e-6, "event {i} value: rust {gv} vs python {wv}");
            }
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
fn a_live_slot_follows_its_control_through_the_arithmetic() {
    // Not a parity check: proves the schedule is not a no-op, so the parity
    // above is about something. The runs agree until the first retune
    // (chunk 40); from there the absolute threshold is twice the new floor,
    // and the percentile threshold leaves the static run's once its target
    // moves (chunk 56).
    let p = load_ir();
    let io = load_io();
    let (_, still) = replay(&p, &io, &[]);
    let (_, moved) = replay(&p, &io, &load_schedule());
    for ci in 0..40 {
        assert_eq!(still[ci], moved[ci], "chunk {ci} differs before any retune");
    }
    assert_eq!(still[39]["threshold/alpha_t"], 1.6);
    assert_eq!(moved[40]["threshold/alpha_t"], 2.0);
    assert_eq!(still[55]["threshold/theta_t"], moved[55]["threshold/theta_t"]);
    assert_ne!(still[60]["threshold/theta_t"], moved[60]["threshold/theta_t"]);
}

#[test]
fn retuning_the_peak_moves_no_band() {
    // The coefficients were designed by the front-end from the computed
    // defaults; this core only runs them. A run-time change to the control
    // the three bands derive from therefore changes nothing at all — for the
    // plain `center: alpha_peak` and for `alpha_peak / 2` alike, so the bands
    // cannot drift apart mid-session.
    let p = load_ir();
    let io = load_io();
    let (still_events, still) = replay(&p, &io, &[]);
    let peak_only = [Retune { at_chunk: 20, name: "alpha_peak".into(), value: 8.0 }];
    let (moved_events, moved) = replay(&p, &io, &peak_only);
    assert_eq!(still, moved);
    assert_eq!(still_events.len(), moved_events.len());
}

#[test]
fn a_computed_name_is_not_a_control_a_host_can_set() {
    let p = load_ir();
    let io = load_io();
    let mut ev = Evaluator::new(&p, io.sample_rate_hz, &io.channels);
    assert!(ev.set_control("@1", 4.0).is_err());
    assert!(ev.set_control("alpha_peak", 9.0).is_ok());
}
