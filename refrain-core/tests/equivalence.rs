//! Golden-vector equivalence: the Rust core, running coefficients baked by
//! the Python front-end, must reproduce the Python evaluator's output
//! streams within the same tolerance the bench harness uses
//! (atol=1e-6, rtol=1e-4, after a warmup window).

use std::collections::BTreeMap;

use refrain_core::eval::Evaluator;
use refrain_core::ir::Protocol;
use serde::Deserialize;

#[derive(Deserialize)]
struct Io {
    sample_rate_hz: f64,
    channels: Vec<String>,
    chunk_size: usize,
    warmup_samples: usize,
    input: Vec<Vec<f64>>,
    streams: BTreeMap<String, Vec<f64>>,
}

fn load_ir(stem: &str) -> Protocol {
    let s = std::fs::read_to_string(format!("tests/fixtures/{stem}.ir.json")).unwrap();
    serde_json::from_str(&s).unwrap()
}

fn load_io(stem: &str) -> Io {
    let s = std::fs::read_to_string(format!("tests/fixtures/{stem}.io.json")).unwrap();
    serde_json::from_str(&s).unwrap()
}

/// Mirrors `bench.harness.equivalence.assert_equivalent`: compare the
/// steady-state tail (after `warmup`) within tolerance.
fn check(name: &str, got: &[f64], want: &[f64], warmup: usize, atol: f64, rtol: f64) -> f64 {
    assert_eq!(got.len(), want.len(), "stream {name}: length mismatch");
    let mut max_abs = 0.0_f64;
    for i in warmup..got.len() {
        let d = (got[i] - want[i]).abs();
        assert!(
            d <= atol + rtol * want[i].abs(),
            "stream {name}: divergence at sample {i} (got {}, want {}); |diff|={d:e}",
            got[i], want[i]
        );
        max_abs = max_abs.max(d);
    }
    max_abs
}

fn run_protocol(stem: &str) {
    let p = load_ir(stem);
    let io = load_io(stem);

    let mut ev = Evaluator::new(&p, io.sample_rate_hz, &io.channels);
    let mut out: BTreeMap<String, Vec<f64>> = BTreeMap::new();
    for chunk in io.input.chunks(io.chunk_size) {
        for (k, v) in ev.step_chunk(chunk) {
            out.entry(k).or_default().extend(v);
        }
    }

    // Compare every reference stream the Rust core also produces.
    let mut checked = 0;
    for (name, want) in &io.streams {
        if let Some(got) = out.get(name) {
            let max_abs = check(name, got, want, io.warmup_samples, 1e-6, 1e-4);
            eprintln!("  {stem} :: {name:<20} max|diff| = {max_abs:e}");
            checked += 1;
        }
    }
    assert!(checked >= 2, "{stem}: expected to check multiple streams, got {checked}");
}

#[test]
fn micro_01_passthrough_equivalent() {
    run_protocol("micro_01_passthrough");
}

#[test]
fn micro_passthrough_identity_equivalent() {
    // Ask 4: the first-class passthrough() identity montage (single channel).
    run_protocol("micro_passthrough_identity");
}

#[test]
fn micro_02_bandpass_equivalent() {
    run_protocol("micro_02_bandpass");
}

#[test]
fn micro_03_envelope_equivalent() {
    run_protocol("micro_03_envelope");
}

#[test]
fn micro_04_threshold_equivalent() {
    run_protocol("micro_04_threshold");
}

#[test]
fn micro_05_reward_equivalent() {
    run_protocol("micro_05_reward");
}

#[test]
fn coherence_pair_equivalent() {
    run_protocol("micro_06_coherence");
}

#[test]
fn micro_07_ilf_equivalent() {
    // bipolar montage + differentiate + auto_range + inside reward sub-condition.
    run_protocol("micro_07_ilf");
}

#[test]
fn micro_08_bandpower_equivalent() {
    // bandpower derive (Biquad -> square -> rolling-mean) + auto_range + inside.
    run_protocol("micro_08_bandpower");
}

#[test]
fn micro_09_inhibit_equivalent() {
    // bandpower inhibit metric + absolute threshold + mute action: the gated
    // `output/audio_gain` stream must reproduce Python's muting (zeroed
    // samples while the inhibit is active, plus the release hangover).
    run_protocol("micro_09_inhibit");
}

#[test]
fn micro_10_autocorr_equivalent() {
    // autocorr derive (rolling lag-k Pearson autocorrelation): the `ac1` stream
    // must reproduce the Python AutocorrImpl within tolerance.
    run_protocol("micro_10_autocorr");
}

#[test]
fn micro_11_control_expr_equivalent() {
    // A control_ref in an output binding: the static streams must match Python
    // at the default control value. The LIVE behaviour (set_control moves it)
    // is pinned by set_control.rs::control_ref_in_expression_position_is_live.
    run_protocol("micro_11_control_expr");
}

#[test]
fn micro_12_control_param_slots_equivalent() {
    // A control_ref in a recognised parameter slot (sigmoid steepness, linear
    // midpoint/slope) must take the CONTROL's baked default on both backends.
    // Regression: Rust's num_named matched only Expr::Number, so a control_ref
    // fell through to the primitive's fallback — a 37x error in reward.continuous.
    run_protocol("micro_12_control_param_slots");
}

#[test]
fn micro_13_band_envelope_equivalent() {
    // band_envelope: a complex-tap FIR whose taps are baked by Python and
    // whose output is the magnitude. The pair with micro_03_envelope is
    // deliberate — same band, same channel, four stages vs one.
    run_protocol("micro_13_band_envelope");
}

#[test]
fn micro_16_band_envelope_weighted_equivalent() {
    // The same stage as micro_13 fed a different tap vector: `kind: "weighted"`
    // is a Python-side design choice, baked into `fir_taps_re`/`fir_taps_im`
    // like any other, so the core runs it with no knowledge of the argument.
    // The taps are longer (delay plus three bandwidth-periods rather than
    // 2.2x the delay) and not conjugate-symmetric about the delay tap, which
    // is what this pins: nothing in the stage assumes either.
    run_protocol("micro_16_band_envelope_weighted");
}

#[test]
fn micro_17_control_arith_equivalent() {
    // Arithmetic on controls in fixed argument slots, each lowered to a
    // computed control: a band centre at half the alpha peak and band edges
    // around a quarter of it (coefficients baked from the computed defaults),
    // plus a threshold level, percentile target, hold duration, smoothing
    // constant and sigmoid midpoint. The retune run is in control_arith.rs.
    run_protocol("micro_17_control_arith");
}

#[test]
fn realistic_smr_equivalent() {
    run_protocol("realistic_smr");
}
