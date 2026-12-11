//! Chunk-driven evaluator: compiles the baked IR-JSON into a stateful tree
//! and runs it per chunk, reproducing the Python evaluator's `last_streams()`
//! output. Filter design lives in Python; every rate-dependent coefficient is
//! baked into the IR, so the runtime only needs the channel layout.
//!
//! PoC scope: the micro_03/04/05 corpus — referential montage, the envelope
//! DSP pipeline, windowed-percentile / absolute thresholds, above/below/
//! all_of conditions, the dwell event machine, the sigmoid mapping, and the
//! `/` binop — plus multi-input protocols and the two-input `coherence`
//! primitive (streaming Welch MSC). (Control-ref args and the conditional
//! output remain Phase-B.)

use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex};

use serde_json::Value;

use crate::advisor::{Advisor, ChunkFacts};
use crate::dsp::{
    control_cell, smooth_alpha_from_tau_ms, AutoRange, Autocorr, BandEnvelope, Bandpower, Biquad,
    Coherence, ControlCell,
    Differentiate, Dwell, DwellRearm, HilbertFir, Magnitude, Percentile, Signal, Smooth, Sqrt, Stage, TrackerState,
};
use crate::ir::{Coeffs, Expr, Protocol};

/// One unit of evaluator output, mirroring `eval_.Event`. `value` is the
/// per-chunk mean for value channels and `None` for discrete events.
#[derive(Clone, Debug)]
pub struct Event {
    pub timestamp_s: f64,
    pub channel: String,
    pub kind: String,
    pub value: Option<f64>,
}

/// Reshape a flat, row-major `(n_samples * n_channels)` buffer into the
/// `Vec<Vec<f64>>` of per-sample rows that `step_chunk` / `step_chunk_events`
/// consume. Bindings that can only carry a 1-D buffer (e.g. uniffi, which has
/// no 2-D type) call this so the reshape lives in exactly one place rather than
/// being duplicated per FFI layer. The pyo3 path receives an already-2-D numpy
/// array and reshapes via `outer_iter`, so it does not need this entry point.
pub fn rows_from_flat(flat: &[f64], n_channels: usize) -> Vec<Vec<f64>> {
    assert!(n_channels > 0, "rows_from_flat: n_channels must be > 0");
    assert!(
        flat.len() % n_channels == 0,
        "rows_from_flat: buffer length {} is not a multiple of n_channels {}",
        flat.len(),
        n_channels
    );
    flat.chunks(n_channels).map(<[f64]>::to_vec).collect()
}

/// Lifecycle state, mirroring `Evaluator.state` in `eval_.py`.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum State {
    Ready,
    Warmup,
    Run,
    Stopped,
}

/// A per-chunk stream value: float-valued or boolean.
#[derive(Clone)]
enum Val {
    F(Vec<f64>),
    B(Vec<bool>),
}

impl Val {
    fn as_f(&self) -> &[f64] {
        match self {
            Val::F(v) => v,
            Val::B(_) => panic!("expected a float stream, got boolean"),
        }
    }
    fn as_b(&self) -> &[bool] {
        match self {
            Val::B(v) => v,
            Val::F(_) => panic!("expected a boolean stream, got float"),
        }
    }
    fn into_f(self) -> Vec<f64> {
        match self {
            Val::F(v) => v,
            Val::B(v) => v.iter().map(|&b| if b { 1.0 } else { 0.0 }).collect(),
        }
    }
}

// --- Live control retuning -------------------------------------------------

/// One binding from a clinician control to a controllable stage parameter,
/// mirroring an entry in the Python evaluator's `_control_deps`. Each variant
/// holds a clone of the same shared `ControlCell` the stage reads, so applying
/// a value here is observed by the stage on its next chunk — WITHOUT resetting
/// any buffer/filter state. `apply` mirrors the corresponding Python
/// `update_control`.
enum Control {
    /// `PercentileImpl.update_control`: `target_pct = clamp(value, 0, 100)`.
    Percentile { target_pct: ControlCell },
    /// `SmoothImpl.update_control`: if `value > 0`, recompute `alpha` from the
    /// new tau (ms) at the stage's sample rate. The stage's `prev` state is
    /// preserved (warm-restart).
    Smooth { alpha: ControlCell, sample_rate_hz: f64 },
    /// `SigmoidImpl.update_control`: `midpoint = value`.
    Sigmoid { midpoint: ControlCell },
    /// A reward component's weight (v0.2 composite). `set_control` writes the
    /// new weight into the shared cell; `eval_chunk` reads it fresh each chunk,
    /// mirroring the Python evaluator reading `control_chunks[target]`.
    Weight { value: ControlCell },
    /// `AbsoluteThresholdImpl.update_control`: write the new constant into the
    /// shared cell that `CNode::ConstCell` / `InhibitThreshold::ConstCell`
    /// reads each chunk. Mirrors the Python `update_control` that sets
    /// `self.value`.
    Const { value: ControlCell },
    HoldFor { dwell: Arc<Mutex<Dwell>>, sample_rate_hz: f64 },
    DwellRearm { dwell: Arc<Mutex<DwellRearm>>, sample_rate_hz: f64 },
}

impl Control {
    /// Forward a control change to the bound stage parameter, matching the
    /// Python impl's `update_control`. State other than the targeted parameter
    /// is untouched.
    fn apply(&self, value: f64) {
        match self {
            Control::Percentile { target_pct } => {
                *target_pct.lock().unwrap() = value.clamp(0.0, 100.0);
            }
            Control::Smooth { alpha, sample_rate_hz } => {
                if value > 0.0 {
                    *alpha.lock().unwrap() = smooth_alpha_from_tau_ms(value, *sample_rate_hz);
                }
            }
            Control::Sigmoid { midpoint } => {
                *midpoint.lock().unwrap() = value;
            }
            Control::Weight { value: cell } => {
                *cell.lock().unwrap() = value;
            }
            Control::Const { value: cell } => {
                *cell.lock().unwrap() = value;
            }
            Control::HoldFor { dwell, sample_rate_hz } => {
                if value > 0.0 {
                    dwell.lock().unwrap().set_duration_and_reset(
                        (value / 1000.0 * *sample_rate_hz).round().max(1.0) as usize
                    );
                }
            }
            Control::DwellRearm { dwell, sample_rate_hz } => {
                if value > 0.0 {
                    dwell.lock().unwrap().set_duration_and_reset(
                        (value / 1000.0 * *sample_rate_hz).round().max(1.0) as usize
                    );
                }
            }
        }
    }
}

/// Build-time context threaded through the compilation helpers: the runtime
/// sample rate plus the control registry being assembled. As each controllable
/// stage is built, its binding is recorded under the control's canonical target
/// (`control/<name>`). Mirrors the Python evaluator populating `_control_deps`
/// during `_build_pipeline`.
struct BuildCtx {
    sample_rate_hz: f64,
    controls: HashMap<String, Vec<Control>>,
}

impl BuildCtx {
    fn new(sample_rate_hz: f64) -> Self {
        BuildCtx { sample_rate_hz, controls: HashMap::new() }
    }

    fn register(&mut self, target: &str, ctrl: Control) {
        self.controls.entry(target.to_string()).or_default().push(ctrl);
    }
}

/// Read a numeric argument by `name`, accepting either a literal `number` node
/// or a `control_ref` (using its baked `default`). When the arg is a
/// `control_ref`, the control's canonical `target` is also returned so the
/// caller can register a binding. Returns `(value, Option<target>)`.
fn num_named_controllable(args: &[crate::ir::Arg], name: &str) -> Option<(f64, Option<String>)> {
    args.iter().find_map(|a| match (&a.name, &a.value) {
        (Some(nm), Expr::Number { value }) if nm == name => Some((*value, None)),
        (Some(nm), Expr::ControlRef { target, default }) if nm == name => {
            Some((*default, Some(target.clone())))
        }
        _ => None,
    })
}

// --- Montage --------------------------------------------------------------

enum Montage {
    Referential(Referential),
    Bipolar { plus_idx: usize, minus_idx: usize }, // BipolarImpl: plus - minus
    Passthrough { idx: usize },                    // PassthroughImpl: identity, single channel
}

struct Referential {
    active_idx: usize,
    device: bool,                    // "device" => active as-recorded, no subtraction
    ref_indices: Option<Vec<usize>>, // None => common-average over all channels
}

impl Montage {
    /// `bipolar(plus, minus)` — `samples[:, plus] - samples[:, minus]`
    /// (mirrors `BipolarImpl`).
    fn bipolar(plus: &str, minus: &str, channels: &[String]) -> Self {
        let plus_idx = channels
            .iter()
            .position(|c| c == plus)
            .unwrap_or_else(|| panic!("bipolar: plus {plus:?} not in source"));
        let minus_idx = channels
            .iter()
            .position(|c| c == minus)
            .unwrap_or_else(|| panic!("bipolar: minus {minus:?} not in source"));
        Montage::Bipolar { plus_idx, minus_idx }
    }

    fn referential(active: &str, reference: &str, channels: &[String]) -> Self {
        Montage::Referential(Referential::new(active, reference, channels))
    }

    /// `passthrough()` — identity on a single-channel source (mirrors
    /// `PassthroughImpl`). Requires exactly one source channel.
    fn passthrough(channels: &[String]) -> Self {
        assert!(
            channels.len() == 1,
            "passthrough() requires a single-channel source (got {} channels: {:?})",
            channels.len(),
            channels
        );
        Montage::Passthrough { idx: 0 }
    }

    fn run(&self, chunk: &[Vec<f64>]) -> Vec<f64> {
        match self {
            Montage::Referential(r) => r.run(chunk),
            Montage::Bipolar { plus_idx, minus_idx } => {
                chunk.iter().map(|row| row[*plus_idx] - row[*minus_idx]).collect()
            }
            Montage::Passthrough { idx } => chunk.iter().map(|row| row[*idx]).collect(),
        }
    }
}

impl Referential {
    fn new(active: &str, reference: &str, channels: &[String]) -> Self {
        let active_idx = channels
            .iter()
            .position(|c| c == active)
            .unwrap_or_else(|| panic!("referential: active {active:?} not in source"));
        if reference == "device" {
            // Hardware reference baked into the channel values: no software
            // re-referencing (matches ReferentialImpl's `use_hardware_reference`).
            return Referential { active_idx, device: true, ref_indices: None };
        }
        let ref_indices = match reference {
            "linked_ears" => {
                let mut cand = Vec::new();
                for name in ["A1", "A2", "M1", "M2", "T9", "T10"] {
                    if let Some(i) = channels.iter().position(|c| c == name) {
                        cand.push(i);
                    }
                }
                if cand.len() < 2 {
                    None
                } else {
                    Some(cand)
                }
            }
            "common_average" => None,
            other => {
                let i = channels
                    .iter()
                    .position(|c| c == other)
                    .unwrap_or_else(|| panic!("referential: reference {other:?} not in source"));
                Some(vec![i])
            }
        };
        Referential { active_idx, device: false, ref_indices }
    }

    fn run(&self, chunk: &[Vec<f64>]) -> Vec<f64> {
        chunk
            .iter()
            .map(|row| {
                let active = row[self.active_idx];
                if self.device {
                    return active;
                }
                let refv = match &self.ref_indices {
                    None => row.iter().sum::<f64>() / row.len() as f64,
                    Some(idx) if idx.len() == 1 => row[idx[0]],
                    Some(idx) => idx.iter().map(|&i| row[i]).sum::<f64>() / idx.len() as f64,
                };
                active - refv
            })
            .collect()
    }
}

// --- Compiled expression node ---------------------------------------------

enum CNode {
    Const(f64),
    /// `absolute(value: <control_ref>)` — constant fed by a shared cell so
    /// `set_control` retunes the threshold in-place. The literal-`Number` path
    /// stays on `Const(f64)`.
    ConstCell(ControlCell),
    BoolConst(bool),
    Stream(String),       // bare-name lookup in env (inputs/derives/thresholds)
    Reward(String),       // "reward.<field_path>" lookup in env
    Pipeline(Vec<Box<dyn Stage>>, Box<CNode>), // contiguous DSP chain (handles complex internally)
    Pct(Percentile, Box<CNode>),
    Coherence { coh: Coherence, a: Box<CNode>, b: Box<CNode> }, // 2-input, per-chunk scalar
    Above(Box<CNode>, Box<CNode>),
    AtOrAbove(Box<CNode>, Box<CNode>),
    Below(Box<CNode>, Box<CNode>),
    Inside { input: Box<CNode>, low: f64, high: f64 }, // low <= x <= high
    AllOf(Vec<CNode>),
    AnyOf(Vec<CNode>),
    HoldFor { dwell: Arc<Mutex<Dwell>>, condition: Box<CNode> },
    DwellEvent { dwell: Arc<Mutex<Dwell>>, condition: Box<CNode> },
    DwellRearmEvent { dwell: Arc<Mutex<DwellRearm>>, condition: Box<CNode> },
    Sigmoid { midpoint: ControlCell, steepness: f64, input: Box<CNode> },
    Linear { midpoint: f64, slope: f64, input: Box<CNode> },
    Binop(String, Box<CNode>, Box<CNode>),
    Cond(Box<CNode>, Box<CNode>, Box<CNode>),
}

impl CNode {
    fn reset_holds(&mut self) {
        match self {
            CNode::HoldFor { dwell, condition } | CNode::DwellEvent { dwell, condition } => {
                dwell.lock().unwrap().reset();
                condition.reset_holds();
            }
            CNode::DwellRearmEvent { dwell, condition } => {
                dwell.lock().unwrap().reset();
                condition.reset_holds();
            }
            CNode::Above(a, b) | CNode::AtOrAbove(a, b) | CNode::Below(a, b)
            | CNode::Binop(_, a, b) => {
                a.reset_holds();
                b.reset_holds();
            }
            CNode::Cond(a, b, c) => {
                a.reset_holds(); b.reset_holds(); c.reset_holds();
            }
            CNode::AllOf(items) | CNode::AnyOf(items) => {
                for item in items { item.reset_holds(); }
            }
            CNode::Pipeline(_, input) | CNode::Pct(_, input)
            | CNode::Inside { input, .. } | CNode::Sigmoid { input, .. }
            | CNode::Linear { input, .. } => input.reset_holds(),
            CNode::Coherence { a, b, .. } => { a.reset_holds(); b.reset_holds(); }
            _ => {}
        }
    }

    fn eval(&mut self, env: &HashMap<String, Val>, n: usize) -> Val {
        match self {
            CNode::Const(c) => Val::F(vec![*c; n]),
            CNode::ConstCell(cell) => {
                let v = *cell.lock().unwrap();
                Val::F(vec![v; n])
            }
            CNode::BoolConst(b) => Val::B(vec![*b; n]),
            CNode::Stream(name) => env
                .get(name)
                .unwrap_or_else(|| panic!("stream {name:?} not bound"))
                .clone(),
            CNode::Reward(field) => match env.get(&format!("reward.{field}")) {
                Some(v) => v.clone(),
                // Mirror Python's IRRewardField defaults: an unbound reward
                // field reads as typed zeros. This happens for a staged
                // protocol whose `output` references `reward.continuous`/
                // `reward.event` during a phase with no active block (warmup /
                // rest), where no bundle has bound it.
                None if field == "event" || field == "event.holds" => Val::B(vec![false; n]),
                None => Val::F(vec![0.0; n]),
            },
            CNode::Pipeline(stages, input) => {
                let mut sig = Signal::Real(input.eval(env, n).into_f());
                for s in stages.iter_mut() {
                    sig = s.process(sig);
                }
                Val::F(sig.into_real())
            }
            CNode::Pct(perc, input) => {
                let x = input.eval(env, n).into_f();
                Val::F(perc.step(&x))
            }
            CNode::Coherence { coh, a, b } => {
                let xa = a.eval(env, n).into_f();
                let xb = b.eval(env, n).into_f();
                Val::F(coh.step(&xa, &xb))
            }
            CNode::Above(l, r) => {
                let (a, b) = (l.eval(env, n), r.eval(env, n));
                Val::B(a.as_f().iter().zip(b.as_f()).map(|(x, y)| x > y).collect())
            }
            CNode::AtOrAbove(l, r) => {
                let (a, b) = (l.eval(env, n), r.eval(env, n));
                Val::B(a.as_f().iter().zip(b.as_f()).map(|(x, y)| x >= y).collect())
            }
            CNode::Below(l, r) => {
                let (a, b) = (l.eval(env, n), r.eval(env, n));
                Val::B(a.as_f().iter().zip(b.as_f()).map(|(x, y)| x < y).collect())
            }
            CNode::Inside { input, low, high } => {
                let x = input.eval(env, n).into_f();
                Val::B(x.iter().map(|v| *v >= *low && *v <= *high).collect())
            }
            CNode::AllOf(items) => {
                let parts: Vec<Val> = items.iter_mut().map(|c| c.eval(env, n)).collect();
                Val::B((0..n).map(|i| parts.iter().all(|p| p.as_b()[i])).collect())
            }
            CNode::AnyOf(items) => {
                let parts: Vec<Val> = items.iter_mut().map(|c| c.eval(env, n)).collect();
                Val::B((0..n).map(|i| parts.iter().any(|p| p.as_b()[i])).collect())
            }
            // The three nested-hold arms. Each takes TWO masks, read
            // independently, and the order between them is the point.
            // `__hold_for_eligible` carries the mute, the muted rest and the
            // inactive-channel rules, all of which still zero the streak, so
            // it folds into `clean` as false. `__hold_for_observable` carries
            // only the artifact label, and `Dwell`/`DwellRearm` check it
            // FIRST, before the condition is looked at — which is what makes
            // an artifact-muted sample neither a success nor a failure. An
            // artifact mute is in `muted` too, so such a sample arrives with
            // `clean` already false; were it merely folded in there, an
            // artifact mute longer than `tolerance` would reset the streak
            // through the dip path and the `kind` label would buy nothing.
            //
            // Neither key implies the other, and which are present says which
            // stage is evaluating. Inside an `output` binding: both, so a mute
            // fails the sample and an artifact mute freezes it. Inside a
            // REWARD condition: only the observability mask, because that
            // stage has never folded a mute into its condition and doing so
            // would change what a reward condition means. Anywhere else — a
            // derive, an inhibit metric: neither, and the hold is stepped
            // bare. Mirrors `_eval_call` in `src/refrain/eval_.py`.
            CNode::HoldFor { dwell, condition } => {
                let input = condition.eval(env, n);
                let eligible = env.get("__hold_for_eligible").map(Val::as_b);
                let observable = env.get("__hold_for_observable").map(Val::as_b);
                let clean: Vec<bool> = input.as_b().iter().enumerate().map(|(i, &on)| {
                    on && eligible.map(|mask| mask[i]).unwrap_or(true)
                }).collect();
                let (_, holds) = dwell.lock().unwrap().step(&clean, observable);
                Val::B(holds)
            }
            CNode::DwellEvent { dwell, condition } => {
                let input = condition.eval(env, n);
                let eligible = env.get("__hold_for_eligible").map(Val::as_b);
                let observable = env.get("__hold_for_observable").map(Val::as_b);
                let clean: Vec<bool> = input.as_b().iter().enumerate().map(|(i, &on)| {
                    on && eligible.map(|mask| mask[i]).unwrap_or(true)
                }).collect();
                let (events, _) = dwell.lock().unwrap().step(&clean, observable);
                Val::B(events)
            }
            CNode::DwellRearmEvent { dwell, condition } => {
                let input = condition.eval(env, n);
                let eligible = env.get("__hold_for_eligible").map(Val::as_b);
                let observable = env.get("__hold_for_observable").map(Val::as_b);
                let clean: Vec<bool> = input.as_b().iter().enumerate().map(|(i, &on)| {
                    on && eligible.map(|mask| mask[i]).unwrap_or(true)
                }).collect();
                Val::B(dwell.lock().unwrap().step(&clean, observable))
            }
            CNode::Sigmoid { midpoint, steepness, input } => {
                let x = input.eval(env, n).into_f();
                let midpoint = *midpoint.lock().unwrap();
                Val::F(
                    x.iter()
                        .map(|v| 1.0 / (1.0 + (-*steepness * (v - midpoint)).exp()))
                        .collect(),
                )
            }
            CNode::Linear { midpoint, slope, input } => {
                let x = input.eval(env, n).into_f();
                Val::F(x.iter().map(|v| *slope * (v - *midpoint)).collect())
            }
            CNode::Binop(op, l, r) => {
                let a = l.eval(env, n).into_f();
                let b = r.eval(env, n).into_f();
                Val::F(a.iter().zip(&b).map(|(x, y)| apply_binop(op, *x, *y)).collect())
            }
            CNode::Cond(c, t, e) => {
                let cb = c.eval(env, n);
                let tf = t.eval(env, n).into_f();
                let ef = e.eval(env, n).into_f();
                let cb = cb.as_b();
                Val::F((0..n).map(|i| if cb[i] { tf[i] } else { ef[i] }).collect())
            }
        }
    }

    /// Freeze (false) / resume (true) any windowed-percentile tracker in this
    /// node. Only a top-level `Pct` threshold node carries one; mirrors the
    /// Python evaluator driving `set_ingesting` on percentile threshold impls
    /// to freeze their window during mid-session muted rests (R6).
    fn set_ingesting(&mut self, ingesting: bool) {
        if let CNode::Pct(p, _) = self {
            p.set_ingesting(ingesting);
        }
    }
}

/// `/` mirrors refrain's binop: non-finite results (e.g. 0/0 during warm-up)
/// collapse to 0.0. Other ops are ordinary arithmetic.
fn apply_binop(op: &str, x: f64, y: f64) -> f64 {
    let r = match op {
        "+" => x + y,
        "-" => x - y,
        "*" => x * y,
        "/" => x / y,
        other => panic!("unsupported binop {other:?}"),
    };
    if r.is_finite() {
        r
    } else {
        0.0
    }
}

// --- Inhibit gate ---------------------------------------------------------

/// Output-gate hangover state machine, mirroring `MuteAction`/`FreezeAction`/
/// `HoldAction` in `primitive_impls.py` (all three use the identical gate; a
/// hold differs only in what the output stage does while it is asserted).
/// Modeled on the stateful `Dwell` tracker: per sample, an active inhibit
/// arms the hangover to `release_samples`; thereafter the gate stays asserted
/// while the hangover counts down. State persists across chunks.
struct InhibitGate {
    release_samples: usize,
    hangover: usize,
}

impl InhibitGate {
    fn new(release_ms: f64, sample_rate_hz: f64) -> Self {
        // `max(0, round(...))` — matches MuteAction.__init__.
        let release_samples = (release_ms / 1000.0 * sample_rate_hz).round().max(0.0) as usize;
        InhibitGate { release_samples, hangover: 0 }
    }

    /// Given the per-sample `inhibit_active` stream, return the per-sample
    /// gate (`true` ⇒ output muted): `active OR within release hangover`.
    fn gate(&mut self, active: &[bool]) -> Vec<bool> {
        let n = active.len();
        let mut muted = vec![false; n];
        for i in 0..n {
            if active[i] {
                self.hangover = self.release_samples;
                muted[i] = true;
            } else if self.hangover > 0 {
                self.hangover -= 1;
                muted[i] = true;
            }
        }
        muted
    }
}

/// An inhibit's threshold. The metric chunk is computed once (in `eval_chunk`)
/// and the threshold is derived from it — mirroring the Python evaluator,
/// which feeds the already-computed `metric_chunk` to a percentile tracker
/// (and zeros to an absolute threshold). Holding the percentile tracker here
/// (rather than as a `CNode` wrapping the metric) avoids re-evaluating — and
/// thus double-advancing — the stateful metric pipeline.
enum InhibitThreshold {
    Const(f64),
    /// `absolute(value: <control_ref>)` form: the inhibit's constant fed by a
    /// shared cell so `set_control` retunes it without rebuilding the inhibit.
    ConstCell(ControlCell),
    Pct(Percentile),
}

impl InhibitThreshold {
    /// Threshold values for this chunk, given the metric chunk.
    fn eval(&mut self, metric: &[f64]) -> Vec<f64> {
        match self {
            InhibitThreshold::Const(v) => vec![*v; metric.len()],
            InhibitThreshold::ConstCell(cell) => vec![*cell.lock().unwrap(); metric.len()],
            InhibitThreshold::Pct(p) => p.step(metric),
        }
    }
}

/// One compiled inhibit: its canonical name (tap key, e.g. `inhibit/emg`), its
/// `metric` expression node, the threshold derived from the metric chunk, and
/// the output-gate state. `flag` inhibits set `gate = None` so they contribute
/// nothing to `muted` (telemetry-only, matching `FlagAction`).
struct CompiledInhibit {
    canonical_name: String,
    metric: CNode,
    threshold: InhibitThreshold,
    gate: Option<InhibitGate>,
    /// `action = hold(...)`: the gate feeds `held` (value outputs repeat their
    /// held value) rather than `muted` (outputs zeroed). Mirrors the
    /// `isinstance(action, HoldAction)` split in `_compute_muted`.
    holds: bool,
    /// `Some("artifact")` makes this inhibit's muted samples unobservable to
    /// a hold rather than failing ones (mirrors `IRInhibit.kind`).
    kind: Option<String>,
    /// Output channels this artifact label does NOT pause (mirrors
    /// `IRInhibit.exempt`). Empty is the default and every pre-0.8 document.
    exempt: Vec<String>,
}

// --- Staged-protocol phase cursor -----------------------------------------

/// One compiled session phase (mirrors `IRPhase`). `duration_samples` is the
/// phase's clock in samples (0 for `mode == "open"`).
struct PhaseInfo {
    name: String,
    duration_samples: usize,
    output_muted: bool,
    mode: String, // "timed" | "open" | "timed_with_floor"
    block: Option<String>,
}

/// A named activation block (mirrors `IRBlock`). `reward` selects a reward
/// bundle; empty `outputs`/`inhibits` mean "all live" (back-compat).
struct CompiledBlock {
    reward: Option<String>,
    outputs: Vec<String>,
    inhibits: Vec<String>,
    /// Seeded controls this block re-measures when it goes active, and the
    /// hold sites a re-measurement restarts (IR-JSON 0.6). Both empty for
    /// every block that declares no `reseed`. The site set is the resolver's,
    /// taken as given: an engine that tried to be cleverer than the baked set
    /// would diverge from the wire and from the other engine.
    reseed: Vec<String>,
    reseed_holds: Vec<String>,
}

/// A named, block-selectable reward bundle (continuous and/or event).
struct RewardBundle {
    continuous: Option<CNode>,
    event: Option<RewardEvent>,
}

/// Snapshot of the phase active during the most recently processed chunk,
/// mirroring `eval_.Evaluator.current_phase()`. Kept aligned with `last_taps`
/// (recorder seam #2). The binding layer maps this to a Python dict.
#[derive(Clone)]
pub struct PhaseSnapshot {
    pub index: i64, // -1 once terminal / before any phase
    pub name: Option<String>,
    pub mode: Option<String>,
    pub output_muted: bool,
    pub block: Option<String>,
    pub remaining_s: Option<f64>,
    pub clock_frozen: bool,
    pub held: bool,
}

impl PhaseSnapshot {
    fn terminal() -> Self {
        PhaseSnapshot {
            index: -1,
            name: None,
            mode: None,
            output_muted: false,
            block: None,
            remaining_s: None,
            clock_frozen: false,
            held: false,
        }
    }
}

/// Step a compiled `RewardEvent` for one chunk: evaluate each sub-condition,
/// recombine per `combine`, and advance the dwell. Returns the dwell `events`
/// and `holds` streams plus each sub-condition's last sample (for the
/// `reward/condition[i]` taps). Pure w.r.t. phase state — used for both the
/// default reward and every reward bundle (all bundles step every chunk so
/// their dwell timers stay warm).
///
/// `observable` is false on each sample an inhibit labelled `kind = "artifact"`
/// was gating: the dwell checks it before it looks at the condition, so such a
/// sample is neither a success nor a failure and the reward clock pauses
/// rather than running on through a blind window. `None` means every sample is
/// observable, which is what a protocol with no `"artifact"` label gets.
/// Unlike the `output`-bound hold path, the mute itself is NOT folded into the
/// condition here: this path has never applied an eligibility mask, and giving
/// it one would move what every existing protocol scores. Mirrors
/// `_eval_reward_event` in `src/refrain/eval_.py`.
fn step_reward_event(
    re: &mut RewardEvent,
    env: &HashMap<String, Val>,
    n: usize,
    observable: Option<&[bool]>,
) -> (Vec<bool>, Vec<bool>, Vec<bool>, Vec<Vec<bool>>) {
    let mut sub_streams: Vec<Vec<bool>> = Vec::with_capacity(re.sub_conditions.len());
    let mut sub_lasts: Vec<bool> = Vec::with_capacity(re.sub_conditions.len());
    for sub in re.sub_conditions.iter_mut() {
        let s = sub.eval(env, n).as_b().to_vec();
        sub_lasts.push(s.last().copied().unwrap_or(false));
        sub_streams.push(s);
    }
    let condition: Vec<bool> = (0..n)
        .map(|i| match re.combine {
            SubCombine::All => sub_streams.iter().all(|s| s[i]),
            SubCombine::Any => sub_streams.iter().any(|s| s[i]),
        })
        .collect();
    let (events, holds) = re.dwell.step(&condition, observable);
    (events, holds, sub_lasts, sub_streams)
}

// --- Evaluator ------------------------------------------------------------

// --- Adaptive-tracker seed/export walk (Ask 2) ----------------------------

fn callee_of(st: &TrackerState) -> &'static str {
    match st {
        TrackerState::AutoRange { .. } => "auto_range",
        TrackerState::Percentile { .. } => "percentile",
    }
}

/// `"<entity>.<callee>"`, with a `#<n>` suffix on the 2nd+ same-keyed tracker —
/// the identical scheme as Python's `_collect_stateful_impls`.
fn next_tracker_key(name: &str, callee: &str, counts: &mut HashMap<String, u32>) -> String {
    let base = format!("{name}.{callee}");
    let c = counts.entry(base.clone()).or_insert(0);
    *c += 1;
    if *c == 1 {
        base
    } else {
        format!("{base}#{c}")
    }
}

/// Collect tracker exports under `name`, depth-first (mirrors the Python walk
/// order: derive/threshold entities, stages then upstream input).
fn export_node(
    name: &str,
    node: &CNode,
    counts: &mut HashMap<String, u32>,
    out: &mut BTreeMap<String, TrackerState>,
) {
    match node {
        CNode::Pipeline(stages, input) => {
            for s in stages {
                if let Some(st) = s.tracker_export() {
                    let key = next_tracker_key(name, callee_of(&st), counts);
                    out.insert(key, st);
                }
            }
            export_node(name, input, counts, out);
        }
        CNode::Pct(perc, input) => {
            let st = perc.export_state();
            let key = next_tracker_key(name, "percentile", counts);
            out.insert(key, st);
            export_node(name, input, counts, out);
        }
        CNode::Coherence { a, b, .. } => {
            export_node(name, a, counts, out);
            export_node(name, b, counts, out);
        }
        CNode::Above(l, r) | CNode::AtOrAbove(l, r) | CNode::Below(l, r) => {
            export_node(name, l, counts, out);
            export_node(name, r, counts, out);
        }
        CNode::Binop(_, l, r) => {
            export_node(name, l, counts, out);
            export_node(name, r, counts, out);
        }
        CNode::Inside { input, .. }
        | CNode::Sigmoid { input, .. }
        | CNode::Linear { input, .. } => export_node(name, input, counts, out),
        CNode::HoldFor { condition, .. } | CNode::DwellEvent { condition, .. }
        | CNode::DwellRearmEvent { condition, .. } => export_node(name, condition, counts, out),
        CNode::AllOf(items) | CNode::AnyOf(items) => {
            for c in items {
                export_node(name, c, counts, out);
            }
        }
        CNode::Cond(a, b, c) => {
            export_node(name, a, counts, out);
            export_node(name, b, counts, out);
            export_node(name, c, counts, out);
        }
        _ => {}
    }
}

/// Apply seeds under `name`, walking in the same order/key scheme as
/// `export_node` so keys line up with the host's `export_state()`.
fn seed_node(
    name: &str,
    node: &mut CNode,
    seeds: &HashMap<String, TrackerState>,
    counts: &mut HashMap<String, u32>,
) {
    match node {
        CNode::Pipeline(stages, input) => {
            for s in stages.iter_mut() {
                if let Some(st) = s.tracker_export() {
                    let key = next_tracker_key(name, callee_of(&st), counts);
                    if let Some(seed) = seeds.get(&key) {
                        s.tracker_seed(seed);
                    }
                }
            }
            seed_node(name, input, seeds, counts);
        }
        CNode::Pct(perc, input) => {
            let key = next_tracker_key(name, "percentile", counts);
            if let Some(TrackerState::Percentile { value, n_eff, .. }) = seeds.get(&key) {
                perc.seed(*value, *n_eff);
            }
            seed_node(name, input, seeds, counts);
        }
        CNode::Coherence { a, b, .. } => {
            seed_node(name, a, seeds, counts);
            seed_node(name, b, seeds, counts);
        }
        CNode::Above(l, r) | CNode::AtOrAbove(l, r) | CNode::Below(l, r) => {
            seed_node(name, l, seeds, counts);
            seed_node(name, r, seeds, counts);
        }
        CNode::Binop(_, l, r) => {
            seed_node(name, l, seeds, counts);
            seed_node(name, r, seeds, counts);
        }
        CNode::Inside { input, .. }
        | CNode::Sigmoid { input, .. }
        | CNode::Linear { input, .. } => seed_node(name, input, seeds, counts),
        CNode::HoldFor { condition, .. } | CNode::DwellEvent { condition, .. }
        | CNode::DwellRearmEvent { condition, .. } => seed_node(name, condition, seeds, counts),
        CNode::AllOf(items) | CNode::AnyOf(items) => {
            for c in items {
                seed_node(name, c, seeds, counts);
            }
        }
        CNode::Cond(a, b, c) => {
            seed_node(name, a, seeds, counts);
            seed_node(name, b, seeds, counts);
            seed_node(name, c, seeds, counts);
        }
        _ => {}
    }
}

/// Outcome of a per-control baseline-seed latch (§2.5/§2.6), mirroring the
/// Python `_SeedLatch.status` values. Exposed to the host via `seed_report`.
#[derive(Debug, Clone, Copy, PartialEq)]
enum SeedStatus {
    Pending,
    Seeded,
    InsufficientSamples,
    DisarmedByHost,
}

impl SeedStatus {
    fn as_str(self) -> &'static str {
        match self {
            SeedStatus::Pending => "pending",
            SeedStatus::Seeded => "seeded",
            SeedStatus::InsufficientSamples => "insufficient_samples",
            SeedStatus::DisarmedByHost => "disarmed_by_host",
        }
    }
}

/// Per-seeded-control polled latch (§2.5), mirror of the Python `_SeedLatch`.
/// Ingests its `from` derive's samples during warmup into a reused `Percentile`
/// buffer, then fires exactly once at the warmup->run edge: reads the target
/// percentile at a LIVE `target_pct` (tracking a `control_ref` cell if the seed
/// declares one) and writes the computed value through `apply_control_value`
/// (never `set_control`, so the seed's own write can't self-disarm it).
///
/// `target_pct` is resolved at build time to either a shared cell (a
/// `control_ref` target) or a fixed constant (a literal `number`), NOT a
/// `CNode` — `CNode::eval` takes `&mut self`, but `seed_report` (`&self`) must
/// also read the current target_pct, and a `CNode` can't be read from `&self`.
struct SeedLatch {
    /// Bare control name (e.g. "thr_uv") — for `apply_control_value` and the
    /// `seed_report` key.
    control_name: String,
    /// Canonical control target ("control/thr_uv") — for the `set_control`
    /// disarm-hook lookup.
    control_target: String,
    /// Bare derive name (e.g. "env") — `eval_chunk`'s `env` is keyed by the
    /// BARE derive name, not the canonical `derive/<name>`.
    from_bare: String,
    /// Canonical source entity ("derive/env") — for the `seed_report` `source`
    /// field.
    from_entity: String,
    /// `Some` when `target_pct` is a `control_ref` (tracks a live retune);
    /// `None` when it is a literal `number` (use `target_pct_const`).
    target_pct_cell: Option<ControlCell>,
    target_pct_const: f64,
    /// Dimensionless multiplier applied to the statistic (IR-JSON 0.6).
    /// 1.0 for a seed that declared none.
    scale: f64,
    /// The control's declared range as plain numbers, or `None` on a side the
    /// protocol left open or bound to another control. Consulted only when
    /// `scale != 1.0` — see `step_seeds`.
    range_low: Option<f64>,
    range_high: Option<f64>,
    window_samples: u64,
    buffer: Percentile,
    armed: bool,
    fired: bool,
    status: SeedStatus,
    value: Option<f64>,
    n_samples: u64,
    at_time_s: Option<f64>,
    /// Samples ingested since the control was last measured. A re-seed fires
    /// only when this reaches `window_samples` — buffer length alone would
    /// report a full window of samples the previous seeding already spent,
    /// since `Percentile`'s ring never shrinks. Mirrors `_SeedLatch.fresh`.
    fresh: u64,
    /// One record per seeding event, warm-up included, in order. Mirrors
    /// `_SeedLatch.history`; surfaced by `seed_report`.
    history: Vec<SeedHistoryEntry>,
    /// Set when the warm-up seed fails closed, which is terminal for this
    /// control: the session's output is muted for the rest of its life, so
    /// nothing may re-measure the control afterwards and nothing may rewrite
    /// the `insufficient_samples` status a host reads to explain the silence.
    /// Kept per latch, because the terminal state belongs to the control that
    /// failed, not the session; whether it mutes is `seed_mute()`'s call.
    /// Mirrors `_SeedLatch.failed_closed`.
    failed_closed: bool,
    /// When this latch's failure mutes the output (IR-JSON 0.10): a boolean
    /// expression over switch controls, `None` = always. A failed seed mutes
    /// only while its control is read, so a guard switched off does not
    /// silence the session. Mirrors `_SeedLatch.live_when`.
    live_when: Option<Expr>,
}

/// A control range bound as a plain number, or `None` when there isn't one.
///
/// Mirrors Python's `_literal_bound` (`src/refrain/eval_.py`): only a literal
/// `number` node is a bound the runtime can clamp against. A bound the
/// protocol omitted (`null` on the wire) or bound to another control yields
/// `None`, and that side does not clamp.
fn literal_bound(expr: Option<&Expr>) -> Option<f64> {
    match expr {
        Some(Expr::Number { value }) => Some(*value),
        _ => None,
    }
}

impl SeedLatch {
    /// Current target percentile: the live cell value if `target_pct` is a
    /// `control_ref`, else the baked constant.
    fn current_target_pct(&self) -> f64 {
        self.target_pct_cell
            .as_ref()
            .map(|c| *c.lock().unwrap())
            .unwrap_or(self.target_pct_const)
    }
}

/// One seeding event in a control's history (`seed_report()["history"]`),
/// mirroring `Evaluator._seed_history_record`. `trigger` is `"warmup"` for the
/// warm-up seed or `"block:<name>"` for a boundary re-seed.
///
/// `old_value` is the measurement this event replaced — the latch's own
/// previous value — and not the live control value, which this core keeps in
/// each bound stage's cell rather than in one map, and which a declared
/// default's surface unit never reaches. "The measurement this replaced" is
/// the same number in both engines by construction. `None` for a control's
/// first measurement.
#[derive(Clone, Debug)]
pub struct SeedHistoryEntry {
    pub at_time_s: f64,
    pub old_value: Option<f64>,
    pub new_value: Option<f64>,
    pub source: String,
    pub window_s: f64,
    pub target_pct: f64,
    pub scale: f64,
    pub status: String,
    pub trigger: String,
    pub fresh_samples: u64,
}

/// Per-control baseline-seed outcome (`seed_report()`), mirroring the Python
/// evaluator's report dict shape.
pub struct SeedReportEntry {
    pub status: String,
    pub value: Option<f64>,
    pub source: String,
    pub target_pct: f64,
    pub scale: f64,
    pub n_samples: u64,
    pub window_s: f64,
    pub at_time_s: Option<f64>,
    /// Every seeding event for this control, in order (IR-JSON 0.6 /
    /// refrain 0.25.0). Additive: every field above stays where it was.
    pub history: Vec<SeedHistoryEntry>,
}

pub struct Evaluator {
    inputs: Vec<(String, Montage)>, // (bare input name, montage)
    derives: Vec<(String, CNode)>,
    thresholds: Vec<(String, CNode)>,
    inhibits: Vec<CompiledInhibit>,
    reward_continuous: Option<CNode>,
    reward_event: Option<RewardEvent>,
    /// Compiled v0.2 reward components (empty for v0.1 single-reward protocols).
    /// When non-empty, `eval_chunk` computes the weighted composite and binds
    /// `reward.composite` / `reward.component.<name>` into the env.
    reward_components: Vec<CompiledComponent>,
    outputs: Vec<(String, CNode, bool)>,
    /// `hold` (SPEC §4.6): per output channel, parallel to `outputs`, the
    /// value it emitted at the most recent sample with no mute/freeze and no
    /// hold gate up (0 before there is one). Mirrors `_held_values`.
    hold_values: Vec<f64>,
    /// Whether any inhibit's action is `hold`; when none is, the hold stage
    /// is skipped outright (mirrors `_has_hold_action`).
    has_hold_action: bool,
    /// Canonical tap names per stream entity, parallel to the env's bare names.
    /// `input/<name>`, `derive/<name>`, `threshold/<name>` — the prefixed keys
    /// `last_taps` exposes (the env / streams maps use the bare names).
    input_canon: Vec<String>,
    derive_canon: Vec<String>,
    threshold_canon: Vec<String>,
    sample_rate_hz: f64,
    state: State,
    samples_pushed: usize,
    // --- Staged-protocol N-phase cursor (mirrors the Python evaluator) ---
    /// Compiled session phases in order; empty for protocols with no session
    /// (e.g. the bench micro corpus), where the cursor is inert.
    phases: Vec<PhaseInfo>,
    /// Named activation blocks, keyed by block name.
    blocks: BTreeMap<String, CompiledBlock>,
    /// Named, block-selectable reward bundles, keyed by bundle name. Every
    /// bundle is evaluated each chunk (warm dwell timers); the active block's
    /// bundle drives `reward.continuous` / `reward.event`.
    reward_bundles: BTreeMap<String, RewardBundle>,
    phase_index: usize,
    phase_elapsed: usize,
    held: bool,
    clock_frozen: bool,
    /// The phase occurrence a re-seed has already fired for, or `None`.
    /// Deliberately NOT `phase_elapsed == 0`: `advance` skips the elapsed
    /// increment while the clock is frozen, and freezing the clock is a public
    /// host API, so a practitioner who paused at the start of a re-seeding
    /// phase would re-fire the re-seed and restart every downstream hold on
    /// every chunk of the pause — identically in both engines, so the drift
    /// gate could not see it. Mirrors `Evaluator._reseed_fired_phase`.
    reseed_fired_phase: Option<usize>,
    /// `start(skip_warmup=true)` bypasses the leading warmup phase's output
    /// mute (offline/tests); later muted phases still mute. Mirrors the Python
    /// `_skip_leading_warmup_mute` flag.
    skip_leading_warmup_mute: bool,
    /// Snapshot of the phase the most recent chunk ran under (aligned with
    /// `last_taps`); `index == -1` before any chunk / once terminal.
    phase_snapshot: PhaseSnapshot,
    /// Clinician-observation snapshot from the most recent chunk, mirroring
    /// `Evaluator.last_taps()` / `_capture_taps`. Booleans are stored as
    /// 0.0/1.0 in this single map for the golden-vector compare. Empty before
    /// the first chunk; repopulated by `eval_chunk` in every lifecycle state.
    last_taps: BTreeMap<String, f64>,
    /// Per-chunk stream snapshot cached by `step_chunk_events`, mirroring the
    /// Python `last_streams()` convention. Keys: bare names for inputs/derives/
    /// thresholds (prefix stripped), `reward.continuous`, `reward.event`,
    /// `reward.event.holds`, `output/<channel>`. Empty before the first
    /// `step_chunk_events` call. Repopulated after every call via `coerce_streams`.
    last_streams: BTreeMap<String, Vec<f64>>,
    /// Live-control registry: `control/<name>` → the bound stage parameters
    /// that consumed it at build time. Mirrors `Evaluator._control_deps`;
    /// `set_control` forwards a change to every binding here. Each `Control`
    /// shares the stage's parameter cell, so applying a value retunes the stage
    /// in place without disturbing its buffer/filter state.
    controls: HashMap<String, Vec<Control>>,
    /// Every declared `control/<name>` target (from the IR `controls` block),
    /// so `set_control` can reject an unknown name with the same semantics as
    /// the Python evaluator (KeyError) while still treating a known control
    /// with no bound stages as a no-op success.
    declared_controls: std::collections::HashSet<String>,
    /// One latch per seeded control (§2.5), built unconditionally in `new`.
    /// Empty for protocols with no `seed` blocks (the common case) — inert.
    seed_latches: Vec<SeedLatch>,
    /// Every control named in some block's `reseed`, for the `set_control`
    /// disarm gate. Empty for every protocol that declares no `reseed`, which
    /// is what keeps such a protocol's `seed_report` unchanged.
    reseed_controls: std::collections::HashSet<String>,
    /// Indices into `seed_latches` of the latches whose buffers keep filling
    /// after they fire, in control-name order. Empty — so the per-chunk
    /// ingestion is skipped outright — for every protocol with no `reseed`.
    reseed_ingest: Vec<usize>,
    /// Computed controls (IR-JSON 0.10) in document order. Empty for every
    /// earlier document, which keeps their `apply_control_value` unchanged.
    computed: Vec<CompiledComputed>,
    /// Current value of every declared control a computed control or a seed
    /// `live_when` reads (`control/<name>` -> value; a switch is 1.0/0.0).
    /// The bound stages keep their own cells; this table is only what the
    /// computed expressions are re-evaluated against.
    control_values: HashMap<String, f64>,
    /// Bare names of the declared `boolean` controls: `set_control` accepts
    /// exactly 0.0 (off) or 1.0 (on) for these.
    boolean_controls: std::collections::HashSet<String>,
    /// Protocol autopilot advisor (SPEC §7.10), fed once per chunk from
    /// `eval_chunk`. Inert (always `not_training_phase`/`observing`-style
    /// holds) for protocols with no `autopilot` declarations.
    advisor: Advisor,
}

/// One compiled v0.2 reward component: the bare `name` (tap/stream key), its
/// `signal` node (a sigmoid/linear/pipeline producing a [0,1] success metric),
/// the `role` (reward vs suppress), and the weight cell read each chunk. A
/// `control_ref` weight registers a `Control::Weight` binding so `set_control`
/// retunes it; a literal weight is a fixed cell; an absent weight is 1.0.
struct CompiledComponent {
    name: String,
    role: ComponentRole,
    signal: CNode,
    weight: ControlCell,
}

#[derive(Clone, Copy)]
enum ComponentRole {
    Reward,   // contributes `signal`
    Suppress, // contributes `1 - signal`
}

/// Compiled reward-event source. Mirrors `_eval_reward_event`: a `dwell`
/// machine fed a recombined condition, plus the per-sub-condition nodes the
/// `all_of` / `any_of` expands to (single-condition dwells keep one element,
/// exposed as `reward/condition[0]`). `combine` says how the sub-conditions
/// recombine into the dwell's input.
struct RewardEvent {
    dwell: Dwell,
    sub_conditions: Vec<CNode>,
    combine: SubCombine,
}

impl RewardEvent {
    /// Restart this event's hold clock and every hold nested in its
    /// conditions. The dwell here is the event's own; `sub_conditions` holds
    /// the expanded `all_of` / `any_of` elements, which is where a nested
    /// `hold_for` / `dwell` lives. Together they are the whole expression the
    /// Python side walks for its hold impls, so one baked site resets the
    /// same set in both engines.
    fn reset_holds(&mut self) {
        self.dwell.reset();
        self.reset_condition_holds();
    }

    /// Restart every hold nested in this event's conditions, leaving the
    /// event's own dwell running. This is the set a transport pause
    /// invalidates (`reset_held_outputs`): the Python evaluator resets every
    /// `hold_for` impl in the protocol and the reward event's own `DwellImpl`
    /// is not one, so a freeze restarts a nested hold and not the event dwell
    /// above it. A re-seed is the other case and resets both, via
    /// `reset_holds` — there the control the hold reads has changed under it,
    /// so the event's own streak is stale too.
    fn reset_condition_holds(&mut self) {
        for condition in self.sub_conditions.iter_mut() {
            condition.reset_holds();
        }
    }
}

/// How `RewardEvent` recombines its sub-conditions into the dwell's input
/// (matching `all_of` → AND, `any_of` → OR; a lone condition is `All` over the
/// single element, semantically identical).
#[derive(Clone, Copy)]
enum SubCombine {
    All,
    Any,
}

impl Evaluator {
    pub fn new(p: &Protocol, sample_rate_hz: f64, channels: &[String]) -> Self {
        // Build-time context: carries the sample rate and accumulates the
        // control → stage-parameter bindings as each controllable stage is
        // compiled (mirrors the Python evaluator building `_control_deps`
        // during `_build_pipeline`).
        let mut ctx = BuildCtx::new(sample_rate_hz);

        // One montage per declared input (keyed by its bare name). The single-
        // input protocols use `raw`; coherence uses two referential inputs.
        let inputs: Vec<(String, Montage)> = p
            .inputs
            .iter()
            .map(|(name, inp)| (name.clone(), build_montage(&inp.montage, channels)))
            .collect();

        // Build derives in dependency order. A derive may consume another
        // derive's output (e.g. `auto_range` over a `bandpower` derive), so we
        // honor the resolver's `topological_order` rather than the BTreeMap's
        // alphabetical order; otherwise a downstream derive can be evaluated
        // before its upstream is bound. Any derive missing from the topo list
        // (defensive) is appended in map order.
        let derives = order_derives(p, &mut ctx);

        let thresholds: Vec<(String, CNode)> = p
            .thresholds
            .iter()
            .map(|(name, t)| (name.clone(), build_threshold(t, &mut ctx)))
            .collect();

        // Inhibits (BTreeMap order, matching the Python evaluator's dict
        // iteration / `_compute_muted` OR-fold — order is immaterial for OR
        // but kept deterministic). Each pairs a metric node with a threshold
        // node (built via the SHARED `build_threshold_call`, with the metric
        // as the threshold's tracked signal) and an action gate.
        let inhibits = p.inhibits.values().map(|ih| build_inhibit(ih, &mut ctx)).collect();

        let (mut reward_continuous, mut reward_event) = (None, None);
        let mut reward_components: Vec<CompiledComponent> = Vec::new();
        if let Some(r) = &p.reward {
            // Components first so any control bindings register before the
            // continuous/event nodes (order is immaterial for correctness; this
            // mirrors the Python `_build_pipeline` instantiating component
            // signals alongside the reward expressions).
            reward_components =
                r.components.iter().map(|c| build_component(c, &mut ctx)).collect();
            reward_continuous = r.continuous.as_ref().map(|e| build_node(e, &mut ctx));
            reward_event = r.event.as_ref().map(|e| build_reward_event(e, &mut ctx));
        }

        let outputs = p
            .output
            .iter()
            .map(|(ch, e)| (
                ch.clone(),
                build_node(e, &mut ctx),
                matches!(e, Expr::RewardField { field_path } if field_path == "event")
                    || matches!(e, Expr::Call { callee, .. } if callee == "dwell" || callee == "dwell_rearm"),
            ))
            .collect();

        // Canonical tap names, parallel to each entity's compiled list above
        // (same iteration order — BTreeMap / topo for derives). These are the
        // prefixed keys `last_taps` exposes; the env uses the bare names.
        let input_canon: Vec<String> =
            inputs.iter().map(|(n, _)| p.inputs[n].canonical_name.clone()).collect();
        let derive_canon: Vec<String> =
            derives.iter().map(|(n, _)| p.derives[n].canonical_name.clone()).collect();
        let threshold_canon: Vec<String> =
            thresholds.iter().map(|(n, _)| p.thresholds[n].canonical_name.clone()).collect();

        // Staged-protocol phases (empty for protocols with no session). Each
        // phase's clock is in samples; `open` phases have no clock (0).
        let phases: Vec<PhaseInfo> = p
            .session
            .as_ref()
            .map(|s| {
                s.phases
                    .iter()
                    .map(|ph| PhaseInfo {
                        name: ph.name.clone(),
                        duration_samples: (ph.duration_ms / 1000.0 * sample_rate_hz).round()
                            as usize,
                        output_muted: ph.output_muted,
                        mode: ph.mode.clone(),
                        block: ph.block.clone(),
                    })
                    .collect()
            })
            .unwrap_or_default();

        // Named activation blocks (declarative thresholds are not needed at
        // runtime; bundle selection pulls the block's threshold transitively).
        let blocks: BTreeMap<String, CompiledBlock> = p
            .blocks
            .iter()
            .map(|(name, b)| {
                (
                    name.clone(),
                    CompiledBlock {
                        reward: b.reward.clone(),
                        outputs: b.output.clone(),
                        inhibits: b.inhibits.clone(),
                        reseed: b.reseed.clone(),
                        reseed_holds: b.reseed_holds.clone(),
                    },
                )
            })
            .collect();

        // Named reward bundles, compiled like the top-level reward (all bundles
        // are evaluated every chunk so their dwell timers stay warm; the active
        // block selects which drives reward.continuous/reward.event).
        let reward_bundles: BTreeMap<String, RewardBundle> = p
            .reward_bundles
            .iter()
            .map(|(name, rb)| {
                (
                    name.clone(),
                    RewardBundle {
                        continuous: rb.continuous.as_ref().map(|e| build_node(e, &mut ctx)),
                        event: rb.event.as_ref().map(|e| build_reward_event(e, &mut ctx)),
                    },
                )
            })
            .collect();

        // Baseline-seed latches (§2.5): one per `controls.<name>.seed` block,
        // built unconditionally right after the pipeline/controls so a
        // `control_ref` `target_pct` registers a `Control::Const` binding
        // (tracking a live `reward_pct` retune) in the SAME `ctx.controls`
        // registry every other stage uses.
        let mut seed_latches: Vec<SeedLatch> = Vec::new();
        for (bare, decl) in p.controls.iter() {
            let Some(seed) = &decl.seed else { continue };
            let (target_pct_cell, target_pct_const) = match &seed.target_pct {
                Expr::Number { value } => (None, *value),
                Expr::ControlRef { target, default } => {
                    let cell = control_cell(*default);
                    ctx.register(target, Control::Const { value: cell.clone() });
                    (Some(cell), *default)
                }
                _ => (None, 0.0),
            };
            let from_bare =
                seed.from.strip_prefix("derive/").unwrap_or(&seed.from).to_string();
            seed_latches.push(SeedLatch {
                control_name: bare.clone(),
                control_target: decl.canonical_name.clone(),
                from_bare,
                from_entity: seed.from.clone(),
                target_pct_cell,
                target_pct_const,
                scale: seed.scale,
                range_low: literal_bound(decl.range_low.as_ref()),
                range_high: literal_bound(decl.range_high.as_ref()),
                window_samples: seed.window_samples as u64,
                buffer: Percentile::new(target_pct_const, seed.window_samples),
                armed: true,
                fired: false,
                status: SeedStatus::Pending,
                value: None,
                n_samples: 0,
                at_time_s: None,
                fresh: 0,
                history: Vec::new(),
                failed_closed: false,
                live_when: seed.live_when.clone(),
            });
        }

        // Computed controls (IR-JSON 0.10) and the value table they read. The
        // table is seeded from the `default` each `control_ref` leaf carries,
        // which is the value every bound stage starts at too.
        let mut control_values: HashMap<String, f64> = HashMap::new();
        let computed: Vec<CompiledComputed> = p
            .computed_controls
            .iter()
            .map(|(bare_name, decl)| {
                let mut reads = Vec::new();
                collect_control_refs(&decl.expr, &mut reads, &mut control_values);
                CompiledComputed {
                    target: format!("control/{bare_name}"),
                    expr: decl.expr.clone(),
                    reads,
                    value: decl.default,
                }
            })
            .collect();
        for latch in seed_latches.iter() {
            if let Some(e) = &latch.live_when {
                collect_control_refs(e, &mut Vec::new(), &mut control_values);
            }
        }

        // Block-boundary re-seeding (spec §4.13), baked once: the control set
        // for the `set_control` disarm gate, and the latch indices whose
        // buffers keep filling. Both empty for a protocol that declares no
        // `reseed`, so its per-chunk cost is unchanged. Sorted by control
        // name, matching `_build_reseed_maps`.
        let reseed_controls: std::collections::HashSet<String> =
            p.blocks.values().flat_map(|b| b.reseed.iter().cloned()).collect();
        let mut reseed_names: Vec<&String> = reseed_controls.iter().collect();
        reseed_names.sort();
        let reseed_ingest: Vec<usize> = reseed_names
            .iter()
            .filter_map(|name| seed_latches.iter().position(|l| &&l.control_name == name))
            .collect();

        let hold_values = vec![0.0_f64; p.output.len()];
        let has_hold_action = p.inhibits.values().any(|ih| ih.action_kind == "hold");
        Evaluator {
            inputs,
            derives,
            thresholds,
            inhibits,
            reward_continuous,
            reward_event,
            reward_components,
            outputs,
            hold_values,
            has_hold_action,
            input_canon,
            derive_canon,
            threshold_canon,
            sample_rate_hz,
            state: State::Ready,
            samples_pushed: 0,
            phases,
            blocks,
            reward_bundles,
            phase_index: 0,
            phase_elapsed: 0,
            held: false,
            clock_frozen: false,
            reseed_fired_phase: None,
            skip_leading_warmup_mute: false,
            phase_snapshot: PhaseSnapshot::terminal(),
            last_taps: BTreeMap::new(),
            last_streams: BTreeMap::new(),
            controls: ctx.controls,
            declared_controls: p
                .controls
                .values()
                .map(|c| c.canonical_name.clone())
                .collect(),
            seed_latches,
            reseed_controls,
            reseed_ingest,
            computed,
            control_values,
            boolean_controls: p
                .controls
                .iter()
                .filter(|(_, c)| c.type_kind == "boolean")
                .map(|(n, _)| n.clone())
                .collect(),
            advisor: Advisor::new(p, sample_rate_hz),
        }
    }

    /// Compact adaptive-tracker state for cross-session persistence (Ask 2).
    /// Walks derives then thresholds (the same entities the Python
    /// `Evaluator.export_state` collects), keying each `auto_range`/`percentile`
    /// tracker by `"<entity>.<callee>"`. Parity with Python is structural: the
    /// same key scheme and the same `percentile_linear` math.
    pub fn export_state(&self) -> BTreeMap<String, TrackerState> {
        let mut out = BTreeMap::new();
        let mut counts: HashMap<String, u32> = HashMap::new();
        for (name, node) in self.derives.iter() {
            export_node(name, node, &mut counts, &mut out);
        }
        for (name, node) in self.thresholds.iter() {
            export_node(name, node, &mut counts, &mut out);
        }
        out
    }

    /// Re-prime stateful trackers from a prior session's `export_state()`,
    /// passed as the JSON object the Python host serializes. Unknown keys are
    /// ignored (the protocol may have changed). Applied at construction.
    pub fn seed_from_json(&mut self, json: &str) {
        let raw: HashMap<String, serde_json::Value> = match serde_json::from_str(json) {
            Ok(m) => m,
            Err(_) => return,
        };
        let seeds: HashMap<String, TrackerState> = raw
            .iter()
            .filter_map(|(k, v)| {
                let obj = v.as_object()?;
                let n_eff = obj.get("n_eff").and_then(|x| x.as_u64()).unwrap_or(0);
                if obj.contains_key("low") {
                    Some((
                        k.clone(),
                        TrackerState::AutoRange {
                            low: obj.get("low")?.as_f64()?,
                            high: obj.get("high")?.as_f64()?,
                            n_eff,
                        },
                    ))
                } else if obj.contains_key("value") {
                    Some((
                        k.clone(),
                        TrackerState::Percentile {
                            value: obj.get("value")?.as_f64()?,
                            target_pct: obj.get("target_pct").and_then(|x| x.as_f64()).unwrap_or(0.0),
                            n_eff,
                        },
                    ))
                } else {
                    None
                }
            })
            .collect();
        if seeds.is_empty() {
            return;
        }
        let mut counts: HashMap<String, u32> = HashMap::new();
        for (name, node) in self.derives.iter_mut() {
            seed_node(name, node, &seeds, &mut counts);
        }
        for (name, node) in self.thresholds.iter_mut() {
            seed_node(name, node, &seeds, &mut counts);
        }
    }

    /// Live-retune a clinician control in place, mirroring
    /// `eval_.Evaluator.set_control`. Resolves `name` to its canonical target
    /// `control/<name>` and forwards `value` to every stage parameter that was
    /// built from a call referencing that control. Buffer/filter state is
    /// PRESERVED across the change — only the targeted parameter moves.
    ///
    /// Errors on an unknown control name (`Err(String)`), mirroring the Python
    /// `set_control` raising `KeyError`. A known control with no bound stages
    /// (e.g. only consumed by coefficient baking) is a no-op success, matching
    /// Python updating `_controls` even when `_control_deps` has no entry.
    pub fn set_control(&mut self, name: &str, value: f64) -> Result<(), String> {
        // A host write to an unfired seeded control disarms its latch (a
        // deliberate clinical override, not a failure): the seed never fires
        // for that control, and the session runs normally with the host's
        // value in place. Mirrors the Python `set_control`'s pre-forward
        // disarm check.
        //
        // A control some block RE-SEEDS is disarmed by a write at any time,
        // before or after the warm-up fire, because for that control the
        // engine still intends to write the value again later: without this a
        // re-seed at block three would silently take back a threshold the
        // practitioner set by hand during block one. The gate on
        // `reseed_controls` is what keeps that safe — extending the post-fire
        // disarm to every seeded control would change `seed_report`'s status
        // from "seeded" to "disarmed_by_host" for every existing protocol in
        // which a practitioner retunes a seeded control mid-session, a
        // host-facing change with no new declaration present. Mirrors the same
        // condition in `Evaluator.set_control`.
        let target = format!("control/{name}");
        if self.declared_controls.contains(&target)
            && self.boolean_controls.contains(name)
            && value != 0.0
            && value != 1.0
        {
            return Err(format!(
                "control {name:?} is an on/off switch: set it to 1.0 (on) or 0.0 (off), \
                 got {value}"
            ));
        }
        let reseeding = self.reseed_controls.contains(name);
        if let Some(latch) =
            self.seed_latches.iter_mut().find(|l| l.control_target == target)
        {
            if latch.armed && (!latch.fired || reseeding) {
                latch.armed = false;
                latch.status = SeedStatus::DisarmedByHost;
            }
        }
        self.apply_control_value(name, value)?;
        // "manual" is a fixed literal at this call site (a host-initiated
        // change), never anything else, so `note_control`'s `Result` (which
        // only errs for a source other than "manual"/"seed") can't fail here.
        self.advisor.note_control(name, value, "manual").expect("fixed source");
        Ok(())
    }

    /// Forward a control value to its bound stages. Extracted out of
    /// `set_control` so the seed-fire path (Task 14) can apply a computed
    /// baseline value through the same routing without going through the
    /// public host-facing `set_control` entry point.
    fn apply_control_value(&mut self, name: &str, value: f64) -> Result<(), String> {
        let target = format!("control/{name}");
        if !self.declared_controls.contains(&target) {
            return Err(format!("no control named {name:?}"));
        }
        if let Some(bindings) = self.controls.get(&target) {
            for ctrl in bindings {
                ctrl.apply(value);
            }
        }
        self.recompute_dependents(&target, value);
        Ok(())
    }

    /// After declared control `target` changes, re-evaluate every computed
    /// control that reads it and route each new value to its bound stages
    /// through the same `Control` bindings — with no seed-latch disarm and no
    /// advisor note, since a computed control is nobody's setting. A value that
    /// did not change is not routed, so retuning a guard's level while its
    /// switch is off touches nothing (a `hold_for` binding would otherwise
    /// restart). Mirrors `Evaluator._apply_control`.
    fn recompute_dependents(&mut self, target: &str, value: f64) {
        if self.computed.is_empty() && self.control_values.is_empty() {
            return;
        }
        if let Some(slot) = self.control_values.get_mut(target) {
            *slot = value;
        } else {
            return;
        }
        for i in 0..self.computed.len() {
            if !self.computed[i].reads.iter().any(|r| r == target) {
                continue;
            }
            let new = eval_scalar(&self.computed[i].expr, &self.control_values);
            if new == self.computed[i].value {
                continue;
            }
            self.computed[i].value = new;
            if let Some(bindings) = self.controls.get(&self.computed[i].target) {
                for ctrl in bindings {
                    ctrl.apply(new);
                }
            }
        }
    }

    /// True while some seed latch has failed closed AND its control is read in
    /// the current switch positions (`live_when`, absent = always). Replaces
    /// the old session-wide `seed_failed` flag: flipping a switch on after its
    /// guard's seed failed mutes from then; flipping it off releases.
    fn seed_mute(&self) -> bool {
        self.seed_latches.iter().any(|l| {
            l.failed_closed
                && l.live_when
                    .as_ref()
                    .is_none_or(|e| eval_scalar(e, &self.control_values) != 0.0)
        })
    }

    /// `eval_.Evaluator.start`: enter `warmup` (or directly `run` if the
    /// protocol has no warmup-muted phase). `skip_warmup` jumps straight to
    /// `run`. Call before the first event-emitting chunk.
    pub fn start(&mut self, skip_warmup: bool) {
        self.samples_pushed = 0;
        self.phase_index = 0;
        self.phase_elapsed = 0;
        self.held = false;
        self.clock_frozen = false;
        self.reseed_fired_phase = None;
        self.skip_leading_warmup_mute = skip_warmup;
        let first_muted = self.phases.first().map(|p| p.output_muted).unwrap_or(false);
        self.state = if skip_warmup || self.phases.is_empty() || !first_muted {
            State::Run
        } else {
            State::Warmup
        };
        self.snapshot_current_phase();
    }

    /// `eval_.Evaluator.stop`: end the session.
    pub fn stop(&mut self) {
        self.state = State::Stopped;
    }

    pub fn state(&self) -> State {
        self.state
    }

    /// Seconds of warmup remaining, mirroring `eval_.Evaluator.warmup_remaining_s`.
    /// Returns 0.0 unless the evaluator is in `Warmup` state.
    pub fn warmup_remaining_s(&self) -> f64 {
        if self.state != State::Warmup {
            return 0.0;
        }
        let dur = self.phases.get(self.phase_index).map(|p| p.duration_samples).unwrap_or(0);
        dur.saturating_sub(self.phase_elapsed) as f64 / self.sample_rate_hz
    }

    /// End the current phase now and enter the next; advancing past the last
    /// phase transitions to `stopped`. Returns false if already stopped.
    /// Mirrors `eval_.Evaluator.advance_phase`.
    pub fn advance_phase(&mut self) -> bool {
        if self.state == State::Stopped {
            return false;
        }
        self.goto_next_phase();
        self.snapshot_current_phase();
        true
    }

    /// Extend a `timed_with_floor` phase past its floor (suppress auto-advance);
    /// `hold(false)` re-arms the countdown. Returns true if it took effect
    /// (current phase is timed_with_floor), else false. Mirrors `Evaluator.hold`.
    pub fn hold(&mut self, held: bool) -> bool {
        match self.phases.get(self.phase_index) {
            Some(p) if p.mode == "timed_with_floor" => {
                self.held = held;
                self.snapshot_current_phase();
                true
            }
            _ => false,
        }
    }

    /// Freeze/resume the phase clock on any phase type (transport pause).
    /// Orthogonal to output muting. Mirrors `Evaluator.set_clock_frozen`.
    pub fn set_clock_frozen(&mut self, frozen: bool) {
        self.clock_frozen = frozen;
        if frozen { self.reset_held_outputs(); }
        self.snapshot_current_phase();
    }

    /// Invalidate held feedback streaks after audio mute or a data gap.
    /// Mirrors `Evaluator.reset_held_outputs`, whose set is the reference:
    /// every `hold_for` in the protocol wherever it sits, plus a
    /// `dwell`/`dwell_rearm` bound in `output { }`, and NOT a reward event's
    /// own dwell. A streak accumulated across samples that never arrived is
    /// stale wherever the hold is written, so walking only `self.outputs` —
    /// which is what this did until 0.25.0 — left a hold nested in a reward
    /// condition running through a transport pause in Rust while Python
    /// restarted it: 250 ms apart on a 256 Hz measurement, on the shape
    /// `docs/SPEC.md` §7.4 newly specifies.
    ///
    /// `CNode::reset_holds` is the re-seed walk, reused here rather than
    /// duplicated, and its reach is wider than Python's. Python resets exactly
    /// one `dwell`/`dwell_rearm`: the one that is the WHOLE top-level
    /// expression of an `output { }` binding. This resets any it walks, which
    /// is six further positions, not one:
    ///
    ///   1. nested below the top level of an `output { }` binding
    ///      (`all_of([dwell(...)])`, `hold_for(condition: dwell(...))`);
    ///   2. nested in a reward event's condition;
    ///   3. the whole expression of a derive formula;
    ///   4. the whole expression of `reward { continuous = ... }`;
    ///   5. the whole expression of a reward bundle's `continuous`;
    ///   6. the whole expression of an inhibit's `metric`.
    ///
    /// Positions 3-6 are top-level and the resolver accepts all four today, so
    /// "below the top level" is not the boundary — being an `output` binding
    /// is. No protocol can observe the difference even so: in 3-6 the Python
    /// evaluator raises on the first chunk (`'DwellResult' object has no
    /// attribute 'size'`, or a `TypeError` from the inhibit comparison), and
    /// in 1-2 it either raises or already disagrees with this engine before
    /// any pause is involved. So every shape that reaches the over-reach is
    /// one no session can run, and the refusal belongs in the resolver rather
    /// than here. The reward event's own dwell is the one node that must NOT
    /// be swept in, which is why the reward stage goes through
    /// `reset_condition_holds`;
    /// `test_a_transport_pause_leaves_a_reward_events_own_dwell_running`
    /// pins that, and goes red if this line becomes `reset_holds`.
    pub fn reset_held_outputs(&mut self) {
        // `output { }`: every hold in the binding, the top-level
        // `dwell`/`dwell_rearm` included — the only place a hold other than
        // `hold_for` is reset.
        for (_, node, _) in self.outputs.iter_mut() {
            node.reset_holds();
        }
        // Everywhere else a `hold_for` can legally sit. A derive formula and
        // an inhibit metric are among them (`docs/SPEC.md` §7.4), and both
        // compile to a `CNode` here, so they are walked rather than argued
        // about.
        for (_, node) in self.derives.iter_mut() {
            node.reset_holds();
        }
        for (_, node) in self.thresholds.iter_mut() {
            node.reset_holds();
        }
        for inhibit in self.inhibits.iter_mut() {
            inhibit.metric.reset_holds();
        }
        // The reward stage: the condition holds restart, the event's own
        // dwell does not.
        if let Some(node) = self.reward_continuous.as_mut() {
            node.reset_holds();
        }
        if let Some(event) = self.reward_event.as_mut() {
            event.reset_condition_holds();
        }
        for component in self.reward_components.iter_mut() {
            component.signal.reset_holds();
        }
        // Every bundle, not only the live one: a pause is a pause whichever
        // block is running, which is how the artifact mask treats them too.
        for bundle in self.reward_bundles.values_mut() {
            if let Some(node) = bundle.continuous.as_mut() {
                node.reset_holds();
            }
            if let Some(event) = bundle.event.as_mut() {
                event.reset_condition_holds();
            }
        }
    }

    /// Snapshot of the phase the most recent chunk ran under (aligned with
    /// `last_taps`). Mirrors `eval_.Evaluator.current_phase`.
    pub fn current_phase(&self) -> PhaseSnapshot {
        self.phase_snapshot.clone()
    }

    fn snapshot_current_phase(&mut self) {
        self.phase_snapshot = match self.phases.get(self.phase_index) {
            None => PhaseSnapshot::terminal(),
            Some(p) => {
                let has_clock = (p.mode == "timed" || p.mode == "timed_with_floor")
                    && !self.held
                    && !self.clock_frozen;
                let remaining = if has_clock {
                    Some(
                        p.duration_samples.saturating_sub(self.phase_elapsed) as f64
                            / self.sample_rate_hz,
                    )
                } else {
                    None
                };
                PhaseSnapshot {
                    index: self.phase_index as i64,
                    name: Some(p.name.clone()),
                    mode: Some(p.mode.clone()),
                    output_muted: p.output_muted,
                    block: p.block.clone(),
                    remaining_s: remaining,
                    clock_frozen: self.clock_frozen,
                    held: self.held,
                }
            }
        };
    }

    /// Whether the current phase suppresses patient-facing output (any
    /// `output_muted` phase, except the leading warmup phase when
    /// `skip_warmup` bypassed it). Mirrors `_phase_mutes_output`.
    fn phase_mutes_output(&self) -> bool {
        match self.phases.get(self.phase_index) {
            Some(p) if p.output_muted => {
                !(self.skip_leading_warmup_mute && self.phase_index == 0)
            }
            _ => false,
        }
    }

    fn goto_next_phase(&mut self) {
        if self.state == State::Warmup {
            self.state = State::Run;
        }
        self.phase_index += 1;
        self.phase_elapsed = 0;
        self.held = false;
        if self.phase_index >= self.phases.len() {
            self.state = State::Stopped;
        }
    }

    /// Shared per-chunk computation: runs inputs/derives/thresholds/inhibits/
    /// reward and every output channel, returning the populated `env`, the
    /// combined per-sample `muted` gate, and the per-output channel `Val`
    /// (boolean → event channel, float → value channel). Both `step_chunk`
    /// (streams) and `step_chunk_events` (events) build on this so the
    /// interpreter runs exactly once per output and is never duplicated.
    fn eval_chunk(
        &mut self,
        chunk: &[Vec<f64>],
    ) -> (HashMap<String, Val>, Vec<bool>, Vec<(String, Val)>) {
        let n = chunk.len();
        let mut env: HashMap<String, Val> = HashMap::new();

        // Taps snapshot for this chunk (mirrors `_capture_taps`). Booleans
        // stored as 0.0/1.0; populated identically in warmup and run.
        // Like the Python `_capture_taps`, this UPDATES the previous snapshot
        // in place rather than rebuilding it, so a conditionally-written key
        // (e.g. `reward/continuous`, tapped only while a reward bundle is
        // active) persists with its last value once any chunk has written it.
        // For stable-keyset (blockless) protocols this is identical to a fresh
        // map; for staged protocols it keeps the Rust keyset matching Python's.
        let mut taps: BTreeMap<String, f64> = std::mem::take(&mut self.last_taps);

        // Staged-protocol phase context for this chunk. All values are owned so
        // nothing borrows `self` across the mutable stage iterations below.
        // For blockless protocols (empty phases / no blocks) these are all
        // inert: no muting, no masking, no freeze, no bundle selection.
        let mut mutes_output = self.phase_mutes_output();
        let freeze_ingest = self
            .phases
            .get(self.phase_index)
            .map(|p| p.output_muted && self.phase_index > 0)
            .unwrap_or(false);
        let active_block = self
            .phases
            .get(self.phase_index)
            .and_then(|p| p.block.as_ref())
            .and_then(|bn| self.blocks.get(bn));
        let active_bundle: Option<String> = active_block.and_then(|b| b.reward.clone());
        let output_filter: Option<std::collections::HashSet<String>> = active_block
            .filter(|b| !b.outputs.is_empty())
            .map(|b| b.outputs.iter().cloned().collect());
        let inhibit_filter: Option<std::collections::HashSet<String>> = active_block
            .filter(|b| !b.inhibits.is_empty())
            .map(|b| b.inhibits.iter().cloned().collect());

        for (name, montage) in self.inputs.iter() {
            env.insert(name.clone(), Val::F(montage.run(chunk)));
        }

        for (name, node) in self.derives.iter_mut() {
            let v = node.eval(&env, n);
            env.insert(name.clone(), v);
        }

        // Baseline seeding (§2.5): ingest the `from` derive's tap during
        // warmup; fire at the first `run` chunk BEFORE the thresholds loop so
        // a seeded `thr_uv` is live for this very chunk's threshold step (no
        // one-chunk lag). An incomplete window fails closed (§2.6): mute
        // output for the rest of the session.
        if !self.seed_latches.is_empty() {
            self.step_seeds(&env);
            // Block-boundary re-seeding (spec §4.13), in the same slot and
            // after the warm-up fire: on the chunk a re-seeding block goes
            // active the warm-up seed may still be firing, and a re-seed
            // measures the signal *since* the previous seeding, so warm-up
            // has to be the previous seeding and not a simultaneous one.
            if !self.reseed_controls.is_empty() {
                self.step_reseeds();
            }
            if self.seed_mute() {
                mutes_output = true;
            }
        }

        for (name, node) in self.thresholds.iter_mut() {
            // R6: freeze a percentile threshold's window during mid-session
            // muted rests (no-op for absolute thresholds / non-frozen phases).
            node.set_ingesting(!freeze_ingest);
            let v = node.eval(&env, n);
            env.insert(name.clone(), v);
        }

        // input/derive/threshold taps — last sample of each canonical stream.
        for (i, (name, _)) in self.inputs.iter().enumerate() {
            last_f(&mut taps, &self.input_canon[i], env.get(name));
        }
        for (i, (name, _)) in self.derives.iter().enumerate() {
            last_f(&mut taps, &self.derive_canon[i], env.get(name));
        }
        for (i, (name, _)) in self.thresholds.iter().enumerate() {
            last_f(&mut taps, &self.threshold_canon[i], env.get(name));
        }

        // Inhibits → combined `muted` gate (`_compute_muted`). Evaluated every
        // chunk regardless of warmup so gate/threshold state stays current
        // (only event *emission* is warmup-suppressed). Empty → all-false.
        let mut muted = vec![false; n];
        // `hold` gates (`held` tap): value outputs repeat their held value
        // instead of reading 0. Kept apart from `muted` so `muted` still means
        // exactly "outputs zeroed"; scoring reads the union, `any_gate`.
        let mut held = vec![false; n];
        // The same gate restricted to inhibits labelled `kind = "artifact"`
        // (`_compute_artifact_muted`): the samples the engine could not read,
        // as opposed to the samples it read and scored against the trainee.
        // Accumulated in this same loop, under the same `allowed` filter and
        // off the same `gate.gate(&active)` output — the gate carries the
        // release hangover, so it must be stepped exactly once per chunk.
        let mut artifact_muted = vec![false; n];
        // Each artifact inhibit's OWN contribution, kept only when some
        // channel is exempt from something. Needed because the gate below is
        // stepped exactly once per chunk — it carries the release hangover —
        // so a per-channel mask cannot be had by running the loop again.
        // Python can simply call `_compute_artifact_muted` a second time,
        // because there it reads gate output this loop already recorded.
        let needs_per_channel_observable =
            self.inhibits.iter().any(|ih| !ih.exempt.is_empty());
        let mut artifact_parts: Vec<(String, Vec<bool>)> = Vec::new();
        let mut adv_inhibits: Vec<(String, Vec<bool>)> = Vec::new();
        let mut adv_checks: Vec<Vec<bool>> = Vec::new();
        let mut adv_events: Vec<bool> = vec![false; n];
        for ih in self.inhibits.iter_mut() {
            let metric = ih.metric.eval(&env, n).into_f();
            let thresh = ih.threshold.eval(&metric);
            let active: Vec<bool> =
                metric.iter().zip(&thresh).map(|(m, t)| m > t).collect();
            let bare_name = ih
                .canonical_name
                .split_once('/')
                .map(|(_, s)| s)
                .unwrap_or(ih.canonical_name.as_str())
                .to_string();
            // `inhibit/<name>` tap: last-sample active boolean.
            if let Some(&last) = active.last() {
                taps.insert(ih.canonical_name.clone(), bool_f(last));
            }
            // Active-block inhibit masking: an inhibit not in the active block's
            // (non-empty) inhibit set does not contribute to the mute gate
            // (its gate state is left untouched, mirroring `_compute_muted`'s
            // `continue`). Empty set / no block ⇒ all inhibits gate.
            let allowed = {
                let short = ih
                    .canonical_name
                    .split_once('/')
                    .map(|(_, n)| n)
                    .unwrap_or(ih.canonical_name.as_str());
                inhibit_filter.as_ref().map_or(true, |f| f.contains(short))
            };
            // Advisor guards see exactly the inhibits the mute gate counts
            // (mirrors the `guard_set` filter in `_process_chunk`).
            if allowed {
                adv_inhibits.push((bare_name, active.clone()));
            }
            // flag actions (`gate == None`) contribute nothing to `muted`.
            // With `kind = "artifact"` they still mark the samples
            // UNOBSERVABLE: `action` decides what happens to the audio,
            // `kind` decides how the sample is scored, and the two are
            // independent (SPEC §4.6). No release hangover on that path — a
            // release exists to stop an audio gate chattering and a flag has
            // no audio gate — so `active` is the mask directly, matching
            // `_compute_artifact_muted`'s second loop in `eval_.py`.
            if allowed {
                let is_artifact = ih.kind.as_deref() == Some("artifact");
                let short = ih
                    .canonical_name
                    .split_once('/')
                    .map(|(_, n)| n)
                    .unwrap_or(ih.canonical_name.as_str())
                    .to_string();
                match ih.gate.as_mut() {
                    Some(gate) => {
                        let g = gate.gate(&active);
                        let into = if ih.holds { &mut held } else { &mut muted };
                        for i in 0..n {
                            into[i] |= g[i];
                        }
                        for i in 0..n {
                            if is_artifact {
                                artifact_muted[i] |= g[i];
                            }
                        }
                        if is_artifact && needs_per_channel_observable {
                            artifact_parts.push((short, g));
                        }
                    }
                    None if is_artifact => {
                        for i in 0..n {
                            artifact_muted[i] |= active[i];
                        }
                        if needs_per_channel_observable {
                            artifact_parts.push((short, active.clone()));
                        }
                    }
                    None => {}
                }
            }
        }
        // `muted` tap: combined gate last sample; false when there are no
        // inhibits (the all-false vector's last sample).
        taps.insert("muted".to_string(), bool_f(muted.last().copied().unwrap_or(false)));
        taps.insert("held".to_string(), bool_f(held.last().copied().unwrap_or(false)));
        // What eligibility and the advisor have always read as "gated": every
        // inhibit gate, hold included, so adding the action moved no reward
        // rule (mirrors `any_gate` in `_process_chunk`).
        let any_gate: Vec<bool> = muted.iter().zip(&held).map(|(&m, &h)| m || h).collect();

        // The samples the engine could read, as one vector for the whole
        // chunk. Nothing moved to get it here: this loop and the active-block
        // lookup at the top of `eval_chunk` already ran before the reward
        // stage below. Python had to REORDER for this — its `muted` /
        // `artifact_muted` pair and its active-block lookup used to sit
        // between the reward stage and the output stage — so the Python diff
        // for this is the larger of the two and that is not accidental. Not
        // per-channel and not per-block: an artifact is an artifact whichever
        // block is live and whichever channel is listening, which is why every
        // reward bundle below is stepped with this same mask, not just the
        // active one, and why the output loop reuses the same vector.
        let artifact_observable: Vec<bool> = artifact_muted.iter().map(|&b| !b).collect();

        // Re-seed ingestion, at the point Python's `_process_chunk` reaches
        // it: after the mute gate exists (it reads it) and after the boundary
        // fire above, so a fire reads the trailing window through the PREVIOUS
        // chunk — causal, and needing no reordering of the inhibit stage.
        if !self.reseed_ingest.is_empty() {
            self.ingest_reseed_buffers(&env, &artifact_muted, freeze_ingest);
        }

        // The reward stage's observability mask, in the env for the length of
        // that stage and removed the moment it ends. A `hold_for` / `dwell` /
        // `dwell_rearm` written INSIDE a reward condition is evaluated here,
        // before the output loop runs, so this is the only place it can be
        // handed one — and it must be, or it banks samples the engine has
        // declared unreadable, which is what "a streak of N samples means N
        // samples genuinely above threshold and observable" forbids.
        //
        // `__hold_for_eligible` is deliberately NOT inserted. The three hold
        // arms in `CNode::eval` already `get` the two keys independently, so
        // with only this one present a nested hold is stepped on its raw
        // condition with the observability mask applied — which is the rule
        // this path wants. Eligibility folds a mute into the condition as a
        // FAILURE; this stage has never applied it, and applying it would
        // change what a reward condition means for every protocol with nothing
        // declared. Unobservable freezes; it does not fail. That those arms
        // need no edit at all is why the Rust half of this change is two lines
        // and the Python half is a dispatch rewrite — the same asymmetry as
        // the reorder above, from the same cause.
        env.insert("__hold_for_observable".to_string(),
                   Val::B(artifact_observable.clone()));

        // Weighted composite (v0.2). Computed BEFORE reward.continuous /
        // reward.event so that `continuous = reward.composite` and a
        // `dwell(condition: above(reward.composite, …))` can reference it.
        // Mirrors `_process_chunk`'s composite block EXACTLY: per-component
        // [0,1]-clipped signal, role rule (reward → signal, suppress → 1-signal),
        // weighted average with the all-zero-weight guard → 0.0.
        if !self.reward_components.is_empty() {
            let mut num = vec![0.0_f64; n];
            let mut weight_sum = vec![0.0_f64; n];
            // Collect (name, signal) so we can bind component streams after the
            // borrow of `self.reward_components` ends.
            let mut component_signals: Vec<(String, Vec<f64>)> =
                Vec::with_capacity(self.reward_components.len());
            for comp in self.reward_components.iter_mut() {
                let signal: Vec<f64> = comp
                    .signal
                    .eval(&env, n)
                    .into_f()
                    .iter()
                    .map(|v| v.clamp(0.0, 1.0))
                    .collect();
                let w = *comp.weight.lock().unwrap();
                for i in 0..n {
                    let success = match comp.role {
                        ComponentRole::Reward => signal[i],
                        ComponentRole::Suppress => 1.0 - signal[i],
                    };
                    num[i] += w * success;
                    weight_sum[i] += w;
                }
                component_signals.push((comp.name.clone(), signal));
            }
            let composite: Vec<f64> = (0..n)
                .map(|i| if weight_sum[i] > 0.0 { num[i] / weight_sum[i] } else { 0.0 })
                .collect();

            // Taps: `reward/composite` + `reward/component[<name>]` (last sample),
            // matching `_capture_taps`.
            if let Some(&last) = composite.last() {
                taps.insert("reward/composite".to_string(), last);
            }
            for (name, sig) in component_signals.iter() {
                if let Some(&last) = sig.last() {
                    taps.insert(format!("reward/component[{name}]"), last);
                }
            }

            // env bindings: `reward.composite` (the CNode::Reward("composite")
            // lookup key AND the Python stream key), `reward.<name>.signal`
            // (the CNode::Reward("<name>.signal") lookup key), and
            // `reward.component.<name>` (the Python *stream* key — a value-only
            // binding for `coerce_streams`, never read by a CNode).
            env.insert("reward.composite".to_string(), Val::F(composite));
            for (name, sig) in component_signals {
                env.insert(format!("reward.{name}.signal"), Val::F(sig.clone()));
                env.insert(format!("reward.component.{name}"), Val::F(sig));
            }
        }

        if let Some(node) = self.reward_continuous.as_mut() {
            let v = node.eval(&env, n);
            // `reward/continuous` tap: pre-gating last sample.
            last_f(&mut taps, "reward/continuous", Some(&v));
            env.insert("reward.continuous".to_string(), v);
        }
        if let Some(re) = self.reward_event.as_mut() {
            // Evaluate each sub-condition (the `all_of`/`any_of` elements, or a
            // single condition exposed as `[0]`) and tap its last sample, then
            // recombine into the dwell's input — identical to `_eval_reward_event`.
            // The dwell is stepped with `artifact_observable`, so artifact-gated
            // samples pause the reward clock instead of running it on through a
            // window the engine could not read. See `step_reward_event`.
            let mut sub_streams: Vec<Vec<bool>> = Vec::with_capacity(re.sub_conditions.len());
            for (i, sub) in re.sub_conditions.iter_mut().enumerate() {
                let s = sub.eval(&env, n).as_b().to_vec();
                if let Some(&last) = s.last() {
                    taps.insert(format!("reward/condition[{i}]"), bool_f(last));
                }
                sub_streams.push(s);
            }
            let condition: Vec<bool> = (0..n)
                .map(|i| match re.combine {
                    SubCombine::All => sub_streams.iter().all(|s| s[i]),
                    SubCombine::Any => sub_streams.iter().any(|s| s[i]),
                })
                .collect();
            let (events, holds) = re.dwell.step(&condition, Some(&artifact_observable));
            // `reward/event`: did the dwell fire ANY sample this chunk.
            taps.insert("reward/event".to_string(), bool_f(events.iter().any(|&b| b)));
            // `reward/event.holds`: last sample.
            if let Some(&last) = holds.last() {
                taps.insert("reward/event.holds".to_string(), bool_f(last));
            }
            adv_checks = sub_streams.clone();
            adv_events = events.clone();
            env.insert("reward.event".to_string(), Val::B(events));
            env.insert("reward.event.holds".to_string(), Val::B(holds));
        }

        // Reward bundles (staged protocols): evaluate EVERY bundle each chunk
        // so their dwell timers stay warm; the ACTIVE block's bundle drives
        // reward.continuous / reward.event (overriding the default reward, which
        // is empty for bundle-only protocols). Inert when no bundles exist.
        for (bname, bundle) in self.reward_bundles.iter_mut() {
            let is_active = active_bundle.as_deref() == Some(bname.as_str());
            if let Some(cont) = bundle.continuous.as_mut() {
                let v = cont.eval(&env, n);
                if is_active {
                    last_f(&mut taps, "reward/continuous", Some(&v));
                    env.insert("reward.continuous".to_string(), v);
                }
            }
            if let Some(re) = bundle.event.as_mut() {
                let (events, holds, sub_lasts, sub_streams) =
                    step_reward_event(re, &env, n, Some(&artifact_observable));
                if is_active {
                    for (i, &last) in sub_lasts.iter().enumerate() {
                        taps.insert(format!("reward/condition[{i}]"), bool_f(last));
                    }
                    taps.insert("reward/event".to_string(), bool_f(events.iter().any(|&b| b)));
                    if let Some(&last) = holds.last() {
                        taps.insert("reward/event.holds".to_string(), bool_f(last));
                    }
                    adv_checks = sub_streams.clone();
                    adv_events = events.clone();
                    env.insert("reward.event".to_string(), Val::B(events));
                    env.insert("reward.event.holds".to_string(), Val::B(holds));
                }
            }
        }
        // The reward stage is over, so its mask stops meaning anything. Removed
        // here for the same reason the output loop's pair is removed below, and
        // with the same discipline: a mask left in the env is read by whatever
        // evaluates next. The output loop puts it back for itself.
        env.remove("__hold_for_observable");

        // Per-channel observability (SPEC §4.6), built once per chunk. A
        // channel named in an artifact inhibit's `exempt` list does not pause
        // for that inhibit, so it gets a mask ORed from the OTHER artifact
        // inhibits only. A channel absent from this map takes the shared
        // vector — which is every channel of every protocol that declares no
        // `exempt`, and the same array the reward stage was given above. The
        // reward stage is never in this map: the criterion is the consumer
        // the label exists to protect.
        let mut per_channel_observable: HashMap<String, Vec<bool>> = HashMap::new();
        if needs_per_channel_observable {
            for (ch, _, _) in self.outputs.iter() {
                let exempt_here: Vec<&str> = self
                    .inhibits
                    .iter()
                    .filter(|ih| {
                        ih.kind.as_deref() == Some("artifact")
                            && ih.exempt.iter().any(|e| e == ch)
                    })
                    .map(|ih| {
                        ih.canonical_name
                            .split_once('/')
                            .map(|(_, n)| n)
                            .unwrap_or(ih.canonical_name.as_str())
                    })
                    .collect();
                if exempt_here.is_empty() {
                    continue;
                }
                let mut masked = vec![false; n];
                for (name, part) in artifact_parts.iter() {
                    if exempt_here.contains(&name.as_str()) {
                        continue;
                    }
                    for i in 0..n {
                        masked[i] |= part[i];
                    }
                }
                per_channel_observable
                    .insert(ch.clone(), masked.iter().map(|&b| !b).collect());
            }
        }

        let mut outs: Vec<(String, Val)> = Vec::new();
        for (ch, node, is_event) in self.outputs.iter_mut() {
            let active = !mutes_output
                && output_filter.as_ref().is_none_or(|f| f.contains(ch));
            env.insert("__hold_for_eligible".to_string(), Val::B(
                any_gate.iter().map(|&blocked| active && !blocked).collect()
            ));
            // The second mask (`_hold_for_observable`). It carries ONLY the
            // artifact label: a mid-session rest and an inactive-block
            // channel are reasons the engine scored a sample, not reasons it
            // could not read one. Inserted beside the eligibility mask so the
            // two stay visibly one pair.
            //
            // It varies by channel only where an inhibit named this channel
            // in its `exempt` list. Without that, this is the same vector the
            // reward stage was given — one answer to "could the engine read
            // this sample", whichever stage is asking. With it, the criterion
            // still refuses to bank a contaminated sample while a detector
            // bound here fires through it (mirrors `_observable_for` in
            // `eval_.py`).
            env.insert(
                "__hold_for_observable".to_string(),
                Val::B(
                    per_channel_observable
                        .get(ch.as_str())
                        .unwrap_or(&artifact_observable)
                        .clone(),
                ),
            );
            let v = match (node.eval(&env, n), *is_event) {
                (Val::B(values), false) => Val::F(values.into_iter().map(bool_f).collect()),
                (value, _) => value,
            };
            outs.push((ch.clone(), v));
        }
        env.remove("__hold_for_eligible");
        env.remove("__hold_for_observable");

        // Output activation gate (mirrors `_process_chunk`): silence any channel
        // not in the active block's output set, and silence ALL channels during
        // an output-muted phase — so taps/streams/emission reflect what the
        // patient actually received. Inert for blockless / non-muted phases.
        for (ch, v) in outs.iter_mut() {
            let silence =
                mutes_output || output_filter.as_ref().is_some_and(|f| !f.contains(ch));
            if silence {
                *v = match v {
                    Val::B(b) => Val::B(vec![false; b.len()]),
                    Val::F(f) => Val::F(vec![0.0; f.len()]),
                };
            }
        }

        // `hold` (SPEC §4.6), mirroring the loop at the end of
        // `_process_chunk`'s output stage. Lowest precedence: a sample a
        // mute/freeze gate zeroes is left to the `muted` gating downstream,
        // and a sample the silence step above zeroed stays 0. Every other held
        // sample repeats the channel's held value, which only a sample with
        // neither gate up updates — a silenced one included, at 0. Event
        // channels simply do not fire while held. The held value is stored
        // clamped, as Python stores the clamped output; the downstream clamp
        // is idempotent on it, so both engines emit the same bits.
        if self.has_hold_action {
            for (k, (ch, v)) in outs.iter_mut().enumerate() {
                let silenced =
                    mutes_output || output_filter.as_ref().is_some_and(|f| !f.contains(ch));
                match v {
                    Val::B(b) => {
                        for i in 0..n {
                            if held[i] {
                                b[i] = false;
                            }
                        }
                    }
                    Val::F(f) => {
                        let mut last = self.hold_values[k];
                        for i in 0..n {
                            if muted[i] {
                                continue;
                            }
                            if held[i] {
                                if !silenced {
                                    f[i] = last;
                                }
                            } else {
                                last = f[i].clamp(0.0, 1.0);
                            }
                        }
                        self.hold_values[k] = last;
                    }
                }
            }
        }

        // output taps — post-gate/clamp. Event channels: `any fired this chunk`
        // (after the `& ~muted` gate). Value channels: last sample of the
        // clamped/muted value. Mirrors `_capture_taps`'s per-channel block.
        for (ch, v) in outs.iter() {
            let key = format!("output/{ch}");
            match v {
                Val::B(b) => {
                    if !b.is_empty() {
                        let any = b.iter().enumerate().any(|(i, &x)| x && !muted[i]);
                        taps.insert(key, bool_f(any));
                    }
                }
                Val::F(f) => {
                    if let Some((i, &last)) = f.iter().enumerate().last() {
                        let gated = if muted[i] { 0.0 } else { last.clamp(0.0, 1.0) };
                        taps.insert(key, gated);
                    }
                }
            }
        }

        // Numeric phase taps (recorder per-block telemetry / tap-frame phase
        // stamping). Plain f64 — never coerced to bool.
        taps.insert("phase/index".to_string(), self.phase_index as f64);
        taps.insert(
            "phase/output_muted".to_string(),
            bool_f(self.phases.get(self.phase_index).map(|p| p.output_muted).unwrap_or(false)),
        );

        // Feed the autopilot advisor (SPEC §7.10) once per chunk, mirroring
        // `_process_chunk`'s `self._advisor.feed(ChunkFacts(...))` call:
        // `running`/`output_muted`/`clock_frozen` reflect this chunk's
        // lifecycle state, `checks`/`events` come from whichever reward is
        // active (default reward, or the active block's bundle), and
        // `inhibits` carries every inhibit's per-sample active vector
        // (unfiltered by the active block).
        let sources = self.advisor.rebaseline_sources();
        let derive_samples: Vec<(&str, &[f64])> = sources
            .iter()
            .filter_map(|canon| {
                let bare = canon.split_once('/').map(|(_, s)| s).unwrap_or(canon.as_str());
                match env.get(bare) {
                    Some(Val::F(f)) => Some((canon.as_str(), f.as_slice())),
                    _ => None,
                }
            })
            .collect();
        let phase_name: Option<String> = self.phases.get(self.phase_index).map(|p| p.name.clone());
        let phase_index = if phase_name.is_some() { self.phase_index as i64 } else { -1 };
        let facts = ChunkFacts {
            n,
            running: self.state == State::Run,
            phase_index,
            phase_name: phase_name.as_deref(),
            output_muted: mutes_output,
            clock_frozen: self.clock_frozen,
            bundle: active_bundle.as_deref(),
            muted: &any_gate,
            inhibits: adv_inhibits.iter().map(|(k, v)| (k.as_str(), v.as_slice())).collect(),
            checks: adv_checks.iter().map(|v| v.as_slice()).collect(),
            events: &adv_events,
            derive_samples,
        };
        self.advisor.feed(&facts);

        self.last_taps = taps;
        // Capture the phase snapshot at the SAME point as the taps, reflecting
        // the phase THIS chunk ran under (before `advance` moves the cursor) —
        // keeps current_phase() aligned with last_taps (recorder seam #2).
        self.snapshot_current_phase();
        (env, muted, outs)
    }

    /// Drive every armed `SeedLatch` once per chunk (§2.5), mirroring the
    /// Python `_step_seeds`. During warmup, appends the `from` derive's tap
    /// into the latch's `Percentile` buffer (append-only, NaN-skipping via
    /// `Percentile::ingest`). At the first `run` chunk each still-armed latch
    /// fires exactly once: computes the percentile at a LIVE `target_pct`,
    /// writes it through `apply_control_value` (never `set_control`, so the
    /// seed's own write can't self-disarm it), and holds from then on. An
    /// incomplete window (`n_eff < window_samples`) fails closed: status ->
    /// `insufficient_samples`, `failed_closed` stays set for the rest of the
    /// session and `seed_mute()` mutes while the control is read (§2.6).
    ///
    /// Borrow-safe by construction: every `self.*` read this needs is hoisted
    /// into a local BEFORE the `iter_mut()` loop over `seed_latches`, and the
    /// resulting control writes are collected into `writes` and applied AFTER
    /// the loop ends — `apply_control_value` takes `&mut self`, so it can
    /// never be called while `self.seed_latches` is mutably borrowed.
    fn step_seeds(&mut self, env: &HashMap<String, Val>) {
        let t0_s = self.samples_pushed as f64 / self.sample_rate_hz;
        let warmup = self.state == State::Warmup;
        let sample_rate_hz = self.sample_rate_hz;
        let mut writes: Vec<(String, f64)> = Vec::new();
        for latch in self.seed_latches.iter_mut() {
            if !latch.armed {
                continue;
            }
            // `env` is keyed by the BARE derive name (`eval_chunk` inserts
            // `derives` under their bare name), NOT the canonical
            // `derive/<name>` — look up `from_bare`, not `from_entity`.
            let src: &[f64] = match env.get(&latch.from_bare) {
                Some(Val::F(v)) => v.as_slice(),
                _ => &[],
            };
            if warmup {
                latch.buffer.ingest(src); // append-only, skips non-finite
                // The same count `ingest` keeps, so one rule ("finite samples
                // ingested since the control was last measured") covers the
                // warm-up fire and every re-seed after it. The warm-up ingest
                // does NOT consult the artifact mask and must not start to:
                // that would move the seeded value of a protocol that
                // declared nothing new (mirrors `_step_seeds`).
                latch.fresh += src.iter().filter(|v| v.is_finite()).count() as u64;
                continue;
            }
            if latch.fired {
                continue;
            }
            latch.fired = true;
            let pct = latch.current_target_pct(); // tracks a live reward_pct
            let n = latch.buffer.n_eff();
            latch.n_samples = n;
            latch.at_time_s = Some(t0_s);
            // The measurement this event replaces — None here, since a warm-up
            // seed is by definition the control's first. Captured before the
            // write below either way, so the two call sites read alike.
            let replaced = latch.value;
            if n < latch.window_samples {
                latch.status = SeedStatus::InsufficientSamples;
                latch.failed_closed = true;
                latch.history.push(SeedHistoryEntry {
                    at_time_s: t0_s,
                    old_value: replaced,
                    new_value: None,
                    source: latch.from_entity.clone(),
                    window_s: latch.window_samples as f64 / sample_rate_hz,
                    target_pct: pct,
                    scale: latch.scale,
                    status: SeedStatus::InsufficientSamples.as_str().to_string(),
                    trigger: "warmup".to_string(),
                    fresh_samples: latch.fresh,
                });
                continue;
            }
            // `scale` multiplies the statistic (spec §4.9.4); `* 1.0` is exact
            // in IEEE-754, so an unscaled seed writes the same bits it wrote
            // before this field existed.
            let mut value = latch.buffer.value_at(pct) * latch.scale;
            if latch.scale != 1.0 {
                // The clamp attaches to `scale`, not to seeding in general:
                // there is no range clamp on a seeded value in either engine
                // today, and clamping every seed would move the seeded value
                // of a protocol that declared nothing new. Mirrors the same
                // two comparisons, in the same order, as Python's
                // `_step_seeds`.
                if let Some(low) = latch.range_low {
                    if value < low {
                        value = low;
                    }
                }
                if let Some(high) = latch.range_high {
                    if value > high {
                        value = high;
                    }
                }
            }
            latch.value = Some(value);
            latch.status = SeedStatus::Seeded;
            latch.history.push(SeedHistoryEntry {
                at_time_s: t0_s,
                old_value: replaced,
                new_value: Some(value),
                source: latch.from_entity.clone(),
                window_s: latch.window_samples as f64 / sample_rate_hz,
                target_pct: pct,
                scale: latch.scale,
                status: SeedStatus::Seeded.as_str().to_string(),
                trigger: "warmup".to_string(),
                fresh_samples: latch.fresh,
            });
            // The freshness counter restarts whenever the control is actually
            // written, so a re-seed measures the signal since the last value
            // the trainee was scored against — not since the session started.
            latch.fresh = 0;
            writes.push((latch.control_name.clone(), value));
        }
        // A failed latch mutes through `seed_mute()`, which reads each
        // latch's `failed_closed` and `live_when` afresh every chunk.
        for (name, value) in writes {
            let _ = self.apply_control_value(&name, value); // NOT set_control -> no self-disarm
            // "seed" is a fixed literal here (a baseline-seed write, never
            // anything else), so `note_control`'s `Result` (which only errs
            // for a source other than "manual"/"seed") can't fail.
            self.advisor.note_control(&name, value, "seed").expect("fixed source");
        }
    }

    /// Re-measure the active block's `reseed` controls, once per entry into
    /// that phase (spec §4.13). Mirrors `Evaluator._step_reseeds`.
    ///
    /// Called from `eval_chunk` right after `step_seeds` and before the
    /// thresholds loop, so a re-seeded value is live for this very chunk's
    /// comparison rather than one chunk late — the same position, and the same
    /// reason, as the warm-up fire.
    ///
    /// Three rules differ from warm-up seeding, each deliberately: a window
    /// that has not filled keeps the old value and records the miss instead of
    /// failing the session closed (at a re-seed there IS a known-good value);
    /// a host write disarms it, so a practitioner's number is never taken
    /// back; and the downstream holds restart only when a value was actually
    /// written, because a boundary that changed nothing a streak was measured
    /// against is no reason to take the streak away.
    ///
    /// Borrow discipline as in `step_seeds`: the block's two name lists are
    /// cloned out of `self.blocks` before the latch loop, the control writes
    /// are applied after it, and the hold resets come last.
    fn step_reseeds(&mut self) {
        let t0_s = self.samples_pushed as f64 / self.sample_rate_hz;
        let sample_rate_hz = self.sample_rate_hz;
        let Some(block_name) =
            self.phases.get(self.phase_index).and_then(|p| p.block.clone())
        else {
            return;
        };
        let (names, sites) = match self.blocks.get(&block_name) {
            Some(b) if !b.reseed.is_empty() => (b.reseed.clone(), b.reseed_holds.clone()),
            _ => return,
        };
        if self.reseed_fired_phase == Some(self.phase_index) {
            return;
        }
        self.reseed_fired_phase = Some(self.phase_index);
        let trigger = format!("block:{block_name}");
        let mut writes: Vec<(String, f64)> = Vec::new();
        for name in &names {
            // Duplicate-free by construction: the resolver refuses the same
            // control twice in one `reseed` list.
            let Some(latch) =
                self.seed_latches.iter_mut().find(|l| &l.control_name == name)
            else {
                continue;
            };
            if !latch.armed {
                continue; // a host write took this value over
            }
            if latch.failed_closed {
                // The warm-up seed failed closed, which muted the output for
                // the rest of the session (spec §4.9.4). Re-measuring now
                // would write a real value and flip `status` from
                // `insufficient_samples` to `seeded` while the trainee stays
                // silent, so the one field a host reads to explain the
                // silence would say everything is fine. Skipped silently: no
                // history record either, because `history` records seeding
                // events and a dead latch had no event.
                continue;
            }
            let pct = latch.current_target_pct();
            let replaced = latch.value; // the measurement now standing
            let fresh = latch.fresh;
            if fresh < latch.window_samples {
                latch.history.push(SeedHistoryEntry {
                    at_time_s: t0_s,
                    old_value: replaced,
                    new_value: None,
                    source: latch.from_entity.clone(),
                    window_s: latch.window_samples as f64 / sample_rate_hz,
                    target_pct: pct,
                    scale: latch.scale,
                    status: SeedStatus::InsufficientSamples.as_str().to_string(),
                    trigger: trigger.clone(),
                    fresh_samples: fresh,
                });
                continue;
            }
            // The same three steps as the warm-up fire, in the same order: the
            // statistic over the latch's own buffer, the multiplier, and the
            // clamp `scale` brings with it. Reusing the buffer means the
            // arithmetic is the one baseline seeding already ships, so nothing
            // new has to be proved bit-exact.
            let mut value = latch.buffer.value_at(pct) * latch.scale;
            if latch.scale != 1.0 {
                if let Some(low) = latch.range_low {
                    if value < low {
                        value = low;
                    }
                }
                if let Some(high) = latch.range_high {
                    if value > high {
                        value = high;
                    }
                }
            }
            latch.value = Some(value);
            latch.status = SeedStatus::Seeded;
            latch.n_samples = latch.buffer.n_eff();
            latch.at_time_s = Some(t0_s);
            latch.history.push(SeedHistoryEntry {
                at_time_s: t0_s,
                old_value: replaced,
                new_value: Some(value),
                source: latch.from_entity.clone(),
                window_s: latch.window_samples as f64 / sample_rate_hz,
                target_pct: pct,
                scale: latch.scale,
                status: SeedStatus::Seeded.as_str().to_string(),
                trigger: trigger.clone(),
                fresh_samples: fresh,
            });
            latch.fresh = 0;
            writes.push((latch.control_name.clone(), value));
        }
        let wrote_any = !writes.is_empty();
        for (name, value) in writes {
            let _ = self.apply_control_value(&name, value); // NOT set_control
            self.advisor.note_control(&name, value, "seed").expect("fixed source");
        }
        if wrote_any {
            self.reset_reseed_hold_sites(&sites);
        }
    }

    /// Restart the hold clocks at the sites the resolver baked into
    /// `reseed_holds`. A site is a whole expression, named once, so every hold
    /// in it restarts together — the Python side resets the same set by
    /// walking the same site's expression for its hold impls. An empty list
    /// beside a non-empty `reseed` is a real answer (the control reaches no
    /// hold) and must not be read as "reset everything".
    fn reset_reseed_hold_sites(&mut self, sites: &[String]) {
        for site in sites {
            if site == "reward/event" {
                if let Some(ev) = self.reward_event.as_mut() {
                    ev.reset_holds();
                }
            } else if let Some(name) = site.strip_prefix("reward_bundle/") {
                if let Some(ev) = self.reward_bundles.get_mut(name).and_then(|b| b.event.as_mut())
                {
                    ev.reset_holds();
                }
            } else if let Some(channel) = site.strip_prefix("output/") {
                for (ch, node, _) in self.outputs.iter_mut() {
                    if ch == channel {
                        node.reset_holds();
                    }
                }
            }
        }
    }

    /// Keep a re-seeding control's buffer filling for the rest of the session,
    /// with the two freezes. Mirrors `Evaluator._ingest_reseed_buffers`.
    ///
    /// Only latches that have already fired ingest here: before the fire the
    /// buffer belongs to `step_seeds`, and feeding it twice would make the
    /// warm-up window fill at double rate over duplicated samples.
    ///
    /// `freeze_ingest` is the evaluator's existing mid-session-rest freeze
    /// (`output_muted` and not the first phase). The compile-time window check
    /// leaves output-muted phases out of the time available to fill a window
    /// *because* of this freeze, so the two have to agree: a ten-minute rest
    /// contributes no samples at all.
    ///
    /// `artifact_muted` drops the samples an inhibit labelled
    /// `kind = "artifact"` says the engine could not read. An unlabelled mute
    /// is a sample the engine read and scored against the trainee, so it stays
    /// in the baseline — the same asymmetry the hold paths make.
    fn ingest_reseed_buffers(
        &mut self,
        env: &HashMap<String, Val>,
        artifact_muted: &[bool],
        freeze_ingest: bool,
    ) {
        if freeze_ingest {
            return;
        }
        for k in 0..self.reseed_ingest.len() {
            let i = self.reseed_ingest[k];
            if !self.seed_latches[i].armed
                || !self.seed_latches[i].fired
                || self.seed_latches[i].failed_closed
            {
                // `failed_closed`: nothing will ever read this buffer again
                // (the boundary skips a dead latch), so filling it is waste.
                continue;
            }
            // `env` is keyed by the BARE derive name, as in `step_seeds`.
            let observed: Vec<f64> = match env.get(&self.seed_latches[i].from_bare) {
                Some(Val::F(v)) => v
                    .iter()
                    .zip(artifact_muted)
                    .filter(|(_, &muted)| !muted)
                    .map(|(&x, _)| x)
                    .collect(),
                _ => continue,
            };
            let latch = &mut self.seed_latches[i];
            latch.buffer.ingest(&observed);
            latch.fresh += observed.iter().filter(|v| v.is_finite()).count() as u64;
        }
    }

    /// Per-control baseline-seed outcome report (§2.5), mirroring the Python
    /// `Evaluator.seed_report()`. Keyed by bare control name; empty for
    /// protocols with no `seed` blocks.
    pub fn seed_report(&self) -> BTreeMap<String, SeedReportEntry> {
        let mut out = BTreeMap::new();
        for latch in &self.seed_latches {
            out.insert(
                latch.control_name.clone(),
                SeedReportEntry {
                    status: latch.status.as_str().to_string(),
                    value: latch.value,
                    source: latch.from_entity.clone(),
                    target_pct: latch.current_target_pct(),
                    scale: latch.scale,
                    n_samples: latch.n_samples,
                    window_s: latch.window_samples as f64 / self.sample_rate_hz,
                    at_time_s: latch.at_time_s,
                    history: latch.history.clone(),
                },
            );
        }
        out
    }

    /// Current autopilot advice (spec §5.2).
    pub fn advice(&self) -> Value {
        self.advisor.advice()
    }

    /// Apply the current `adjust` advice; refuses a stale id or a forbidden auto-apply.
    pub fn apply_advice(&mut self, advice_id: &str, by: &str) -> Result<Value, String> {
        let (control, value, event) = self.advisor.apply(advice_id, by)?;
        // Reached only once the advice really applied: `apply` returns `Err`
        // on a stale id, an unknown `by` or a forbidden auto-apply, and `?`
        // takes us out before anything is written or disarmed.
        if by == "practitioner" {
            self.disarm_reseed_on_accepted_advice(&control);
        }
        self.apply_control_value(&control, value)?;
        Ok(event)
    }

    /// The second door a practitioner sets a value by hand through, mirroring
    /// `Evaluator._disarm_reseed_on_accepted_advice`.
    ///
    /// `set_control` is the first: someone types a number, and a re-seed must
    /// not take it back (spec §4.9.4). Accepting the advisor's suggestion is
    /// the same act — the practitioner did not type the number, they took
    /// responsibility for it. A protocol with an advisor is exactly the
    /// sophisticated one where re-seeding gets used, so leaving this door open
    /// would make the promise false precisely where it matters most.
    ///
    /// The asymmetry with `by == "autopilot"` is deliberate, which is why the
    /// caller tests `by` and this does not: an automatic apply has nobody
    /// taking responsibility, and between two automatic mechanisms a fresh
    /// measurement of the person is more authoritative than an inference from
    /// reward rate. The re-seed wins and the advisor resumes from the new
    /// baseline.
    ///
    /// Gated on `reseed_controls` for the same reason as the post-fire half of
    /// `set_control`'s disarm: no protocol in the repository declares a
    /// `reseed`, so no existing protocol's `seed_report` moves. Narrower than
    /// `set_control`, which also disarms a not-yet-fired seed on ANY seeded
    /// control; widening this door to match would change what an existing
    /// protocol with an advisor and a seeded control reports.
    fn disarm_reseed_on_accepted_advice(&mut self, control_name: &str) {
        if !self.reseed_controls.contains(control_name) {
            return;
        }
        let target = format!("control/{control_name}");
        if let Some(latch) =
            self.seed_latches.iter_mut().find(|l| l.control_target == target)
        {
            if latch.armed {
                latch.armed = false;
                latch.status = SeedStatus::DisarmedByHost;
            }
        }
    }

    pub fn dismiss_advice(&mut self, advice_id: &str) -> Result<Value, String> {
        self.advisor.dismiss(advice_id)
    }

    pub fn mark_equipment_change(&mut self) {
        self.advisor.mark_equipment_change();
    }

    pub fn drain_advice_events(&mut self) -> Vec<Value> {
        self.advisor.drain_events()
    }

    pub fn autopilot_policy(&self) -> Value {
        self.advisor.policy()
    }

    /// Clinician-observation snapshot from the most recent `step_chunk` /
    /// `step_chunk_events`, mirroring `Evaluator.last_taps()`. Keys are the
    /// canonical prefixed names (`input/raw`, `derive/<name>`,
    /// `threshold/<name>`, `inhibit/<name>`, `muted`, `reward/...`,
    /// `output/<channel>`); booleans are represented as 0.0/1.0. Empty before
    /// the first chunk. Returns a copy so callers may persist it.
    pub fn last_taps(&self) -> BTreeMap<String, f64> {
        self.last_taps.clone()
    }

    /// Per-chunk stream snapshot cached by `step_chunk_events`, mirroring the
    /// Python `last_streams()` contract. Keys follow the same convention as
    /// `step_chunk`: bare names for inputs/derives/thresholds (prefix stripped),
    /// `reward.continuous`, `reward.event`, `reward.event.holds`, and
    /// `output/<channel>`. Empty before the first `step_chunk_events` call.
    /// Returns a copy so callers may persist it.
    pub fn last_streams(&self) -> BTreeMap<String, Vec<f64>> {
        self.last_streams.clone()
    }

    /// Coerce the `eval_chunk` results into the `last_streams` format and
    /// cache them in `self.last_streams`. Shared by `step_chunk` (which
    /// returns immediately) and `step_chunk_events` (which caches for
    /// `last_streams()` access). Mirrors the Python `_process_chunk`'s
    /// `self._last_streams` population block.
    ///
    /// Keys: bare stream names (prefix stripped via `split_once('/').map(…)`),
    /// `reward.continuous`, `reward.event`, `reward.event.holds`,
    /// `output/<channel>`. Output vals are gated+clamped exactly like
    /// `step_chunk` so both callers see identical per-sample values.
    fn coerce_streams(
        env: HashMap<String, Val>,
        muted: &[bool],
        outs: Vec<(String, Val)>,
    ) -> BTreeMap<String, Vec<f64>> {
        let mut result: BTreeMap<String, Vec<f64>> = BTreeMap::new();
        for (k, v) in env {
            // `reward.<name>.signal` is an internal CNode lookup key (the
            // member-access form). It is NOT part of the last_streams contract:
            // Python exposes a component's signal as `reward.component.<name>`.
            // Skip it so the Rust stream key set matches the Python backend.
            if k.starts_with("reward.") && k.ends_with(".signal") {
                continue;
            }
            result.insert(k, v.into_f());
        }
        for (ch, v) in outs {
            // Gating mirrors `_process_chunk`'s `per_channel_output` (and thus
            // the recorded `output/<channel>` streams): event channels are
            // `values & ~muted`; value channels are `where(muted, 0, clip)`.
            let f = match v {
                Val::B(b) => b
                    .iter()
                    .enumerate()
                    .map(|(i, &x)| if x && !muted[i] { 1.0 } else { 0.0 })
                    .collect(),
                Val::F(f) => f
                    .iter()
                    .enumerate()
                    .map(|(i, &x)| if muted[i] { 0.0 } else { x.clamp(0.0, 1.0) })
                    .collect(),
            };
            result.insert(format!("output/{ch}"), f);
        }
        result
    }

    /// Process one chunk and return `{stream: values}`, matching the Python
    /// evaluator's `last_streams()` contract. Output channels are coerced to
    /// floats (booleans → 0/1, floats clamped to [0, 1]); the streams API is
    /// stateless w.r.t. the warmup lifecycle, mirroring tap capture which
    /// runs in every state.
    ///
    /// NOTE: The bench `ChunkedRunner` uses this method directly. Do NOT remove.
    /// It does NOT advance the lifecycle cursor/state machine and does NOT
    /// cache `last_streams` — call `step_chunk_events` for the
    /// lifecycle-aware path (events + cursor advance + last_streams cache).
    pub fn step_chunk(&mut self, chunk: &[Vec<f64>]) -> BTreeMap<String, Vec<f64>> {
        let (env, muted, outs) = self.eval_chunk(chunk);
        Self::coerce_streams(env, &muted, outs)
    }

    /// Process one chunk and emit feedback `Event`s, mirroring
    /// `eval_.Evaluator.step_chunk` / `_process_chunk`. The same per-chunk
    /// computation runs in every state (so primitive state stays current),
    /// but during `warmup` events are suppressed. Advances `samples_pushed`
    /// and transitions `warmup → run` once the warmup window is satisfied.
    ///
    /// Also caches the per-chunk streams map into `self.last_streams` (via
    /// `coerce_streams`) so `last_streams()` can surface it without a second
    /// `eval_chunk` call — which would double-step DSP state.
    ///
    /// IMPORTANT: events are emitted in IR output-channel declaration order,
    /// interleaving event-kind and value-kind channels exactly as the Python
    /// `_process_chunk` does — do NOT split into separate event/value passes.
    ///
    /// NOTE: pure-Rust callers must not call this after `stop()` — the
    /// Python/FFI layer converts the panic to a RuntimeError before it
    /// reaches user code.
    pub fn step_chunk_events(&mut self, chunk: &[Vec<f64>]) -> Vec<Event> {
        if self.state == State::Ready {
            self.start(false);
        }
        if self.state == State::Stopped {
            panic!("step_chunk_events called after stop()");
        }

        let n = chunk.len();
        let t0_s = self.samples_pushed as f64 / self.sample_rate_hz;
        // Generalized from "is warmup" to "current phase mutes output", so
        // mid-session muted rests suppress emission too (not just the first
        // phase). Output channels are already silenced in eval_chunk for muted
        // phases; this skips the per-channel event emission below.
        let mut suppress_output = self.phase_mutes_output();

        // `muted` is the combined inhibit gate (`_compute_muted`), computed in
        // `eval_chunk`. Inhibit state advances even during warmup; only event
        // emission below is warmup-suppressed.
        let (env, muted, outs) = self.eval_chunk(chunk);
        // Baseline seeding (§2.6): a fail-closed latch mutes output for the
        // REST of the session, not just the phase — fold it in after
        // `eval_chunk` (which is what actually fails a latch closed).
        suppress_output |= self.seed_mute();

        // Clone outs for stream coercion so we can still iterate outs below
        // in IR declaration order for event emission. No second eval_chunk =
        // no double-stepping of DSP state.
        let outs_for_streams: Vec<(String, Val)> =
            outs.iter().map(|(ch, v)| (ch.clone(), v.clone())).collect();
        self.last_streams = Self::coerce_streams(env, &muted, outs_for_streams);

        let mut events: Vec<Event> = Vec::new();
        if suppress_output {
            // Still advance the cursor / transition, but emit nothing.
            self.advance(n);
            return events;
        }

        // Iterate outs in IR declaration order — mirrors Python's
        // `for channel, (out_chunk, is_event) in per_channel_output.items()`.
        for (channel, v) in outs {
            match v {
                Val::B(values) => {
                    // Event channel: gated bool = values & ~muted; one Event
                    // per true sample.
                    for (i, &on) in values.iter().enumerate() {
                        if on && !muted[i] {
                            events.push(Event {
                                timestamp_s: t0_s + i as f64 / self.sample_rate_hz,
                                channel: channel.clone(),
                                kind: "event".to_string(),
                                value: None,
                            });
                        }
                    }
                }
                Val::F(values) => {
                    // Value channel: clamp to [0, 1], zero where muted, emit
                    // one Event per chunk carrying the mean.
                    let gated: Vec<f64> = values
                        .iter()
                        .enumerate()
                        .map(|(i, &x)| if muted[i] { 0.0 } else { x.clamp(0.0, 1.0) })
                        .collect();
                    let mean = if gated.is_empty() {
                        0.0
                    } else {
                        gated.iter().sum::<f64>() / gated.len() as f64
                    };
                    events.push(Event {
                        timestamp_s: t0_s,
                        channel: channel.clone(),
                        kind: "value".to_string(),
                        value: Some(mean),
                    });
                }
            }
        }

        self.advance(n);
        events
    }

    /// Advance the sample + phase cursor at the end of a chunk. Accumulates the
    /// current phase's elapsed clock (unless frozen) and auto-advances per the
    /// phase mode rule (mirrors `_advance_if_due`/`_goto_next_phase`): `timed`
    /// and un-held `timed_with_floor` auto-advance at their duration; `open`
    /// and frozen/held phases never auto-advance.
    fn advance(&mut self, n: usize) {
        self.samples_pushed += n;
        let Some(p) = self.phases.get(self.phase_index) else {
            return;
        };
        if !self.clock_frozen {
            self.phase_elapsed += n;
        }
        let auto = p.mode == "timed" || (p.mode == "timed_with_floor" && !self.held);
        if auto
            && !self.clock_frozen
            && p.mode != "open"
            && self.phase_elapsed >= p.duration_samples
        {
            self.goto_next_phase();
        }
    }
}

/// Compile every derive into a `(bare_name, CNode)` list ordered so each
/// derive's upstreams are bound before it runs. Follows the resolver's
/// `topological_order` (entries like `"derive/<name>"`); derives absent from
/// the topo list are appended in BTreeMap order as a fallback.
fn order_derives(p: &Protocol, ctx: &mut BuildCtx) -> Vec<(String, CNode)> {
    let mut emitted: std::collections::HashSet<String> = std::collections::HashSet::new();
    let mut out: Vec<(String, CNode)> = Vec::new();
    for entry in &p.topological_order {
        let name = bare(entry);
        if let Some(d) = p.derives.get(&name) {
            if emitted.insert(name.clone()) {
                out.push((name.clone(), build_node(&d.expression, ctx)));
            }
        }
    }
    for (name, d) in p.derives.iter() {
        if emitted.insert(name.clone()) {
            out.push((name.clone(), build_node(&d.expression, ctx)));
        }
    }
    out
}

// --- Compilation helpers --------------------------------------------------

/// One computed control (IR-JSON 0.10): its `control/@N` target, the
/// expression over declared controls, the declared targets it reads, and its
/// current value (last routed).
struct CompiledComputed {
    target: String,
    expr: Expr,
    reads: Vec<String>,
    value: f64,
}

/// Record every `control_ref` target in `e` (first-appearance order, no
/// duplicates) and seed `values` with each leaf's baked default.
fn collect_control_refs(e: &Expr, reads: &mut Vec<String>, values: &mut HashMap<String, f64>) {
    match e {
        Expr::ControlRef { target, default } => {
            if !reads.contains(target) {
                reads.push(target.clone());
            }
            values.entry(target.clone()).or_insert(*default);
        }
        Expr::Binop { left, right, .. } => {
            collect_control_refs(left, reads, values);
            collect_control_refs(right, reads, values);
        }
        Expr::Conditional { cond, then, els } => {
            collect_control_refs(cond, reads, values);
            collect_control_refs(then, reads, values);
            collect_control_refs(els, reads, values);
        }
        _ => {}
    }
}

/// Scalar value of a computed control's expression or a seed `live_when`
/// against the current control table. Mirrors `control_expr.evaluate`:
/// booleans are 1.0/0.0, a conditional takes `then` when its condition is
/// non-zero, and a non-finite quotient is 0.0 (as `apply_binop`'s `/`).
fn eval_scalar(e: &Expr, values: &HashMap<String, f64>) -> f64 {
    match e {
        Expr::Number { value } => *value,
        Expr::Bool { value } => bool_f(*value),
        Expr::ControlRef { target, default } => *values.get(target).unwrap_or(default),
        Expr::Conditional { cond, then, els } => {
            if eval_scalar(cond, values) != 0.0 {
                eval_scalar(then, values)
            } else {
                eval_scalar(els, values)
            }
        }
        Expr::Binop { op, left, right } => {
            let (x, y) = (eval_scalar(left, values), eval_scalar(right, values));
            match op.as_str() {
                "+" => x + y,
                "-" => x - y,
                "*" => x * y,
                "/" => {
                    let q = x / y;
                    if q.is_finite() { q } else { 0.0 }
                }
                other => panic!("computed control: unsupported operator {other:?}"),
            }
        }
        other => panic!("computed control: unsupported node {other:?}"),
    }
}

fn bare(canonical: &str) -> String {
    canonical.split_once('/').map(|(_, n)| n).unwrap_or(canonical).to_string()
}

/// bool → tap float (`0.0`/`1.0`), matching the Python taps' `float(bool)`.
fn bool_f(b: bool) -> f64 {
    if b {
        1.0
    } else {
        0.0
    }
}

/// Insert the last sample of `val` (as f64) under `key`, mirroring
/// `_capture_taps`'s `if chunk is not None and chunk.size`. No-op when the
/// stream is absent or empty.
fn last_f(taps: &mut BTreeMap<String, f64>, key: &str, val: Option<&Val>) {
    if let Some(v) = val {
        match v {
            Val::F(f) => {
                if let Some(&last) = f.last() {
                    taps.insert(key.to_string(), last);
                }
            }
            Val::B(b) => {
                if let Some(&last) = b.last() {
                    taps.insert(key.to_string(), bool_f(last));
                }
            }
        }
    }
}

fn is_dsp(callee: &str) -> bool {
    matches!(
        callee,
        "bandpass"
            | "band_envelope"
            | "hilbert"
            | "magnitude"
            | "rectify"
            | "sqrt"
            | "smooth"
            | "differentiate"
            | "auto_range"
            | "bandpower"
            | "autocorr"
    )
}

fn positional(args: &[crate::ir::Arg], idx: usize) -> &Expr {
    args.iter()
        .filter(|a| a.name.is_none())
        .nth(idx)
        .map(|a| &a.value)
        .unwrap_or_else(|| panic!("missing positional arg {idx}"))
}

fn string_arg<'a>(args: &'a [crate::ir::Arg], name: &str) -> Option<&'a str> {
    args.iter().find_map(|a| match (&a.name, &a.value) {
        (Some(nm), Expr::Str { value }) if nm == name => Some(value.as_str()),
        _ => None,
    })
}

/// Read a named 2-tuple/2-array of numbers (e.g. `auto_range`'s
/// `percentile: (low, high)`). Returns None when the arg is absent.
fn tuple2_named(args: &[crate::ir::Arg], name: &str) -> Option<(f64, f64)> {
    let val = args.iter().find(|a| a.name.as_deref() == Some(name)).map(|a| &a.value)?;
    match val {
        Expr::Tuple { elements } | Expr::Array { elements } if elements.len() == 2 => {
            let num = |e: &Expr| match e {
                Expr::Number { value } => *value,
                _ => panic!("{name}: tuple bounds must be numbers"),
            };
            Some((num(&elements[0]), num(&elements[1])))
        }
        _ => panic!("{name}: must be a 2-tuple of numbers"),
    }
}

/// Resolve the upstream input expression for a DSP-pipeline call. Most
/// pipeline stages thread the previous stage as positional arg 0; `bandpower`
/// (used standalone as a derive formula) takes its input as a named `input:`
/// arg.
fn dsp_input<'a>(callee: &str, args: &'a [crate::ir::Arg]) -> &'a Expr {
    if callee == "bandpower" {
        return args
            .iter()
            .find(|a| a.name.as_deref() == Some("input"))
            .map(|a| &a.value)
            .unwrap_or_else(|| panic!("bandpower: missing `input` arg"));
    }
    positional(args, 0)
}

fn build_montage(expr: &Expr, channels: &[String]) -> Montage {
    match expr {
        Expr::Call { callee, args, .. } if callee == "referential" => Montage::referential(
            string_arg(args, "active").expect("referential needs `active`"),
            string_arg(args, "reference").expect("referential needs `reference`"),
            channels,
        ),
        Expr::Call { callee, args, .. } if callee == "bipolar" => Montage::bipolar(
            string_arg(args, "plus").expect("bipolar needs `plus`"),
            string_arg(args, "minus").expect("bipolar needs `minus`"),
            channels,
        ),
        Expr::Call { callee, .. } if callee == "passthrough" => Montage::passthrough(channels),
        _ => panic!("PoC supports only referential, bipolar, and passthrough montages"),
    }
}

fn build_stage(
    callee: &str,
    args: &[crate::ir::Arg],
    coeffs: Option<&Coeffs>,
    ctx: &mut BuildCtx,
) -> Box<dyn Stage> {
    let need = || coeffs.unwrap_or_else(|| panic!("{callee}: missing baked coeffs"));
    match callee {
        "bandpass" => Box::new(Biquad::new(need().sos.as_ref().expect("sos"))),
        "hilbert" => {
            let c = need();
            Box::new(HilbertFir::new(
                c.fir_taps.as_ref().expect("fir_taps"),
                c.group_delay.expect("group_delay"),
            ))
        }
        // One stage where `bandpass -> hilbert -> magnitude -> smooth` stood:
        // complex taps, real output. `group_delay` is baked for reporting and
        // needs no runtime alignment here — unlike `hilbert`, which delays its
        // real branch to meet the FIR'd imaginary one.
        "band_envelope" => {
            let c = need();
            Box::new(BandEnvelope::new(
                c.fir_taps_re.as_ref().expect("band_envelope: fir_taps_re"),
                c.fir_taps_im.as_ref().expect("band_envelope: fir_taps_im"),
            ))
        }
        "magnitude" | "rectify" => Box::new(Magnitude),
        "sqrt" => Box::new(Sqrt),
        "smooth" => {
            // Initial alpha is baked (from the default tau). If `tau` is a
            // control-ref, bind it so a live retune recomputes alpha from the
            // new tau-ms (preserving the running `prev`), matching SmoothImpl.
            let alpha = control_cell(need().alpha.expect("alpha"));
            if let Some((_, Some(target))) = num_named_controllable(args, "tau") {
                ctx.register(
                    &target,
                    Control::Smooth {
                        alpha: alpha.clone(),
                        sample_rate_hz: ctx.sample_rate_hz,
                    },
                );
            }
            Box::new(Smooth::from_cell(alpha))
        }
        "differentiate" => Box::new(Differentiate::new(need().dt.expect("dt"))),
        "auto_range" => {
            // window_samples is baked; low/high percentiles come from the
            // `percentile: (low, high)` call arg (defaults 5/95).
            let window_samples = need().window_samples.expect("auto_range window_samples");
            let (low_pct, high_pct) = tuple2_named(args, "percentile").unwrap_or((5.0, 95.0));
            Box::new(AutoRange::new(window_samples, low_pct, high_pct))
        }
        "bandpower" => {
            // Biquad bandpass (REUSE) + rolling mean-of-squares over window.
            let c = need();
            Box::new(Bandpower::new(
                c.sos.as_ref().expect("sos"),
                c.window_samples.expect("bandpower window_samples"),
            ))
        }
        "autocorr" => {
            // Rolling lag-k Pearson autocorrelation; window + lag baked at rate.
            let c = need();
            Box::new(Autocorr::new(
                c.window_samples.expect("autocorr window_samples"),
                c.lag_samples.expect("autocorr lag_samples"),
            ))
        }
        other => panic!("PoC: unsupported DSP primitive {other:?}"),
    }
}

fn build_node(e: &Expr, ctx: &mut BuildCtx) -> CNode {
    match e {
        Expr::Number { value } => CNode::Const(*value),
        // A `control_ref` in a plain value position (an output binding, a derive
        // formula) is LIVE: it compiles to a shared cell registered as a
        // `Control::Const` binding, so `set_control` moves it mid-session. This
        // mirrors the Python evaluator, which rebuilds `control_chunks` from
        // `self._controls` every chunk (`src/refrain/eval_.py:1399`). Recognised
        // parameter slots (percentile `target_pct`, smooth `tau`, sigmoid
        // `midpoint`, reward `weight`) register their own richer bindings
        // elsewhere.
        Expr::ControlRef { target, default } => {
            let cell = control_cell(*default);
            ctx.register(target, Control::Const { value: cell.clone() });
            CNode::ConstCell(cell)
        }
        Expr::Bool { value } => CNode::BoolConst(*value),
        Expr::StreamRef { target } => CNode::Stream(bare(target)),
        Expr::ThresholdRef { target } => CNode::Stream(bare(target)),
        Expr::RewardField { field_path } => CNode::Reward(field_path.clone()),
        Expr::Binop { op, left, right } => CNode::Binop(
            op.clone(),
            Box::new(build_node(left, ctx)),
            Box::new(build_node(right, ctx)),
        ),
        Expr::Conditional { cond, then, els } => CNode::Cond(
            Box::new(build_node(cond, ctx)),
            Box::new(build_node(then, ctx)),
            Box::new(build_node(els, ctx)),
        ),
        Expr::Call { callee, args, coeffs } if is_dsp(callee) => {
            // Flatten a contiguous DSP chain into one Pipeline; the complex
            // intermediate (hilbert -> magnitude) stays inside the chain.
            let mut stages: Vec<Box<dyn Stage>> = Vec::new();
            let mut cur = e;
            while let Expr::Call { callee, args, coeffs } = cur {
                if !is_dsp(callee) {
                    break;
                }
                stages.push(build_stage(callee, args, coeffs.as_ref(), ctx));
                cur = dsp_input(callee, args);
            }
            let _ = (args, coeffs);
            stages.reverse();
            CNode::Pipeline(stages, Box::new(build_node(cur, ctx)))
        }
        Expr::Call { callee, args, coeffs } => {
            build_compute_call(callee, args, coeffs.as_ref(), ctx)
        }
        _ => panic!("unexpected node in expression"),
    }
}

/// Read a `band: (low, high)` arg — a tuple of two `number` nodes. The band is
/// not baked into `coeffs` (it is cheap to read here), matching the IR-JSON.
///
/// An edge may also be a `control_ref` — a frequency control, or the computed
/// control an edge written as arithmetic lowers to (`band: (f - 2 Hz, f + 2
/// Hz)`, SPEC §4.9.7). It is read at its `default` and no binding is
/// registered: a band is fixed when the protocol is compiled, here as for the
/// filters whose coefficients Python bakes, and the Python `CoherenceImpl`
/// takes its band once at construction too. Before this arm a control in a
/// coherence band ran on the Python engine and stopped this one at
/// construction.
fn band_arg(args: &[crate::ir::Arg]) -> (f64, f64) {
    let tuple = args
        .iter()
        .find(|a| a.name.as_deref() == Some("band"))
        .map(|a| &a.value)
        .expect("coherence: missing `band` arg");
    match tuple {
        Expr::Tuple { elements } | Expr::Array { elements } if elements.len() == 2 => {
            let num = |e: &Expr| match e {
                Expr::Number { value } => *value,
                Expr::ControlRef { default, .. } => *default,
                _ => panic!("coherence: band bounds must be numbers or control refs"),
            };
            (num(&elements[0]), num(&elements[1]))
        }
        _ => panic!("coherence: `band` must be a 2-tuple of numbers"),
    }
}

/// Resolve a coherence input arg by name (`input_a`/`input_b`) or, failing
/// that, the i-th positional arg.
fn coherence_input(args: &[crate::ir::Arg], name: &str, pos: usize, ctx: &mut BuildCtx) -> CNode {
    let expr = args
        .iter()
        .find(|a| a.name.as_deref() == Some(name))
        .map(|a| &a.value)
        .unwrap_or_else(|| positional(args, pos));
    build_node(expr, ctx)
}

fn build_compute_call(
    callee: &str,
    args: &[crate::ir::Arg],
    coeffs: Option<&Coeffs>,
    ctx: &mut BuildCtx,
) -> CNode {
    match callee {
        "dwell_rearm" => {
            let c = coeffs.expect("dwell_rearm: missing baked coefficients");
            let dwell = Arc::new(Mutex::new(DwellRearm::new(
                c.dwell_samples.expect("dwell_rearm: missing dwell_samples"),
                c.rearm_samples.expect("dwell_rearm: missing rearm_samples"),
                // Absent means no forgiveness: the emitter omits the field
                // whenever it would be 0, so this is not a silent default.
                c.tolerance_samples.unwrap_or(0),
            )));
            if let Some((_, Some(target))) = num_named_controllable(args, "duration") {
                ctx.register(&target, Control::DwellRearm {
                    dwell: dwell.clone(), sample_rate_hz: ctx.sample_rate_hz,
                });
            }
            CNode::DwellRearmEvent { dwell, condition: Box::new(build_node(
                &args.iter().find(|a| a.name.as_deref() == Some("condition"))
                    .expect("dwell_rearm needs condition").value,
                ctx,
            )) }
        },
        "dwell" => {
            let dwell = Arc::new(Mutex::new(Dwell::new(
                coeffs.and_then(|c| c.dwell_samples).expect("dwell: missing baked dwell_samples"),
                coeffs.and_then(|c| c.tolerance_samples).unwrap_or(0),
            )));
            CNode::DwellEvent { dwell, condition: Box::new(build_node(
                &args.iter().find(|a| a.name.as_deref() == Some("condition"))
                    .expect("dwell needs condition").value,
                ctx,
            )) }
        },
        "hold_for" => {
            let dwell = Arc::new(Mutex::new(Dwell::new(
                coeffs.and_then(|c| c.dwell_samples).expect("hold_for: missing baked dwell_samples"),
                coeffs.and_then(|c| c.tolerance_samples).unwrap_or(0),
            )));
            if let Some((_, Some(target))) = num_named_controllable(args, "duration") {
                ctx.register(&target, Control::HoldFor {
                    dwell: dwell.clone(), sample_rate_hz: ctx.sample_rate_hz,
                });
            }
            CNode::HoldFor { dwell, condition: Box::new(build_node(
                &args.iter().find(|a| a.name.as_deref() == Some("condition"))
                    .expect("hold_for needs condition").value,
                ctx,
            )) }
        },
        "above" => CNode::Above(
            Box::new(build_node(positional(args, 0), ctx)),
            Box::new(build_node(positional(args, 1), ctx)),
        ),
        "at_or_above" => CNode::AtOrAbove(
            Box::new(build_node(positional(args, 0), ctx)),
            Box::new(build_node(positional(args, 1), ctx)),
        ),
        "below" => CNode::Below(
            Box::new(build_node(positional(args, 0), ctx)),
            Box::new(build_node(positional(args, 1), ctx)),
        ),
        "inside" => CNode::Inside {
            input: Box::new(build_node(positional(args, 0), ctx)),
            // `low`/`high` accept a literal or a control_ref (using the
            // control's baked default). Not live: InsideImpl defines no
            // `update_control` in Python, so `set_control` never touches
            // these slots there — binding them here would diverge from the
            // reference rather than match it.
            low: num_named_controllable(args, "low")
                .map(|(v, _)| v)
                .expect("inside needs `low`"),
            high: num_named_controllable(args, "high")
                .map(|(v, _)| v)
                .expect("inside needs `high`"),
        },
        "all_of" | "any_of" => {
            let arr = positional(args, 0);
            let elements = match arr {
                Expr::Array { elements } => elements,
                _ => panic!("{callee}: expected an array of conditions"),
            };
            let nodes: Vec<CNode> = elements.iter().map(|e| build_node(e, ctx)).collect();
            if callee == "all_of" {
                CNode::AllOf(nodes)
            } else {
                CNode::AnyOf(nodes)
            }
        }
        "sigmoid" => {
            // `midpoint` is the live-tunable parameter (SigmoidImpl). Accept a
            // literal or a control-ref; bind the latter so set_control updates
            // the shared midpoint cell. `steepness` accepts a literal or a
            // control-ref too (using the control's baked default), but is NOT
            // bound live: SigmoidImpl.update_control always assigns midpoint
            // regardless of target, so steepness is never live in Python —
            // binding it here would diverge from the reference rather than
            // match it.
            let (midpoint_v, target) =
                num_named_controllable(args, "midpoint").unwrap_or((0.0, None));
            let midpoint = control_cell(midpoint_v);
            if let Some(target) = target {
                ctx.register(&target, Control::Sigmoid { midpoint: midpoint.clone() });
            }
            CNode::Sigmoid {
                midpoint,
                steepness: num_named_controllable(args, "steepness")
                    .map(|(v, _)| v)
                    .unwrap_or(1.0),
                input: Box::new(build_node(positional(args, 0), ctx)),
            }
        }
        "linear" => CNode::Linear {
            // `midpoint`/`slope` accept a literal or a control_ref (using the
            // control's baked default). Not live: LinearImpl defines no
            // `update_control` in Python, so `set_control` never touches
            // these slots there — binding them here would diverge from the
            // reference rather than match it.
            midpoint: num_named_controllable(args, "midpoint").map(|(v, _)| v).unwrap_or(0.0),
            slope: num_named_controllable(args, "slope").map(|(v, _)| v).unwrap_or(1.0),
            input: Box::new(build_node(positional(args, 0), ctx)),
        },
        "coherence" => {
            let c = coeffs.unwrap_or_else(|| panic!("coherence: missing baked coeffs"));
            let nperseg = c.nperseg.expect("coherence: missing baked nperseg");
            let noverlap = c.noverlap.expect("coherence: missing baked noverlap");
            let window_samples =
                c.window_samples.expect("coherence: missing baked window_samples");
            let band = band_arg(args);
            let sample_rate_hz = ctx.sample_rate_hz;
            CNode::Coherence {
                coh: Coherence::new(sample_rate_hz, nperseg, noverlap, window_samples, band),
                a: Box::new(coherence_input(args, "input_a", 0, ctx)),
                b: Box::new(coherence_input(args, "input_b", 1, ctx)),
            }
        }
        other => panic!("PoC: unsupported compute primitive {other:?}"),
    }
}

fn build_threshold(t: &crate::ir::Threshold, ctx: &mut BuildCtx) -> CNode {
    let signal = CNode::Stream(bare(&t.signal));
    build_threshold_call(&t.threshold_call, signal, ctx)
}

/// Compile one `inhibit` block: a metric node, a threshold node (REUSES
/// `build_threshold_call`, feeding the metric as the threshold's tracked
/// signal — exactly as the Python evaluator does), and an action gate.
/// `flag` → `gate = None` (telemetry-only). `action_release_ms` defaults to
/// 200 ms when null (matching `_build_inhibit_actions`).
fn build_inhibit(ih: &crate::ir::Inhibit, ctx: &mut BuildCtx) -> CompiledInhibit {
    let metric = build_node(&ih.metric, ctx);
    let threshold = build_inhibit_threshold(&ih.threshold, ctx);
    let release_ms = ih.action_release_ms.unwrap_or(200.0);
    let gate = match ih.action_kind.as_str() {
        "mute" | "freeze" | "hold" => Some(InhibitGate::new(release_ms, ctx.sample_rate_hz)),
        "flag" => None,
        other => panic!("PoC: unsupported inhibit action {other:?}"),
    };
    CompiledInhibit {
        canonical_name: ih.canonical_name.clone(),
        metric,
        threshold,
        gate,
        holds: ih.action_kind == "hold",
        kind: ih.kind.clone(),
        exempt: ih.exempt.clone(),
    }
}

/// Parse an inhibit's threshold-constructor call (`absolute(...)` /
/// `percentile(...)`) into an `InhibitThreshold` fed by the metric chunk.
/// Shares the exact constructor parsing (`absolute` value, `percentile`
/// target_pct + baked window_samples) with `build_threshold_call`.
fn build_inhibit_threshold(call: &Expr, ctx: &mut BuildCtx) -> InhibitThreshold {
    match call {
        Expr::Call { callee, args, coeffs } if callee == "percentile" => {
            let (target_pct, target) = num_named_controllable(args, "target_pct")
                .expect("percentile threshold needs a numeric or control-ref target_pct");
            let window_samples = coeffs
                .as_ref()
                .and_then(|c| c.window_samples)
                .expect("percentile: missing baked window_samples");
            let cell = control_cell(target_pct);
            if let Some(target) = target {
                ctx.register(&target, Control::Percentile { target_pct: cell.clone() });
            }
            InhibitThreshold::Pct(Percentile::from_cell(cell, window_samples))
        }
        Expr::Call { callee, args, .. } if callee == "absolute" => {
            let (v, target) = absolute_value(args);
            if let Some(target) = target {
                let cell = control_cell(v);
                ctx.register(&target, Control::Const { value: cell.clone() });
                InhibitThreshold::ConstCell(cell)
            } else {
                InhibitThreshold::Const(v)
            }
        }
        _ => panic!("PoC: unsupported inhibit threshold constructor"),
    }
}

/// Compile a threshold-constructor call (`absolute(...)` / `percentile(...)`)
/// over a pre-built `signal` node, for threshold blocks (signal = the tracked
/// stream). Inhibits parse the same constructors via `build_inhibit_threshold`
/// (sharing `absolute_value` + the same percentile fields) but bind the
/// percentile tracker to the metric chunk rather than re-evaluating a signal
/// node, so a stateful metric pipeline is not double-advanced.
fn build_threshold_call(call: &Expr, signal: CNode, ctx: &mut BuildCtx) -> CNode {
    match call {
        Expr::Call { callee, args, coeffs } if callee == "percentile" => {
            // `target_pct` is the clinician's live-tunable knob. Accept a
            // literal or a control-ref; for a control-ref, register a binding
            // sharing the percentile tracker's `target_pct` cell so set_control
            // retunes it in place (buffer state preserved).
            let (target_pct, target) = num_named_controllable(args, "target_pct")
                .expect("percentile threshold needs a numeric or control-ref target_pct");
            let window_samples = coeffs
                .as_ref()
                .and_then(|c| c.window_samples)
                .expect("percentile: missing baked window_samples");
            let cell = control_cell(target_pct);
            if let Some(target) = target {
                ctx.register(&target, Control::Percentile { target_pct: cell.clone() });
            }
            CNode::Pct(Percentile::from_cell(cell, window_samples), Box::new(signal))
        }
        Expr::Call { callee, args, .. } if callee == "absolute" => {
            let (v, target) = absolute_value(args);
            if let Some(target) = target {
                let cell = control_cell(v);
                ctx.register(&target, Control::Const { value: cell.clone() });
                CNode::ConstCell(cell)
            } else {
                CNode::Const(v)
            }
        }
        _ => panic!("PoC: unsupported threshold constructor"),
    }
}

/// `absolute(value)` — read the constant threshold value (named `value:` or
/// the first positional number). Shared by threshold blocks and inhibits.
///
/// Returns `(value, Option<target>)`: when `value:` is a `control_ref` (the
/// live-tunable form), the canonical control target is returned so the caller
/// can register a `Control::Const` binding sharing the threshold's cell.
fn absolute_value(args: &[crate::ir::Arg]) -> (f64, Option<String>) {
    for a in args.iter() {
        if a.name.as_deref() == Some("value") {
            return match &a.value {
                Expr::Number { value } => (*value, None),
                Expr::ControlRef { target, default } => (*default, Some(target.clone())),
                _ => panic!("absolute: `value:` must be a number or control_ref"),
            };
        }
    }
    // Positional fallback: the `absolute(8 uV)` / `absolute(emg_limit_uv)`
    // form. `absolute` has exactly one parameter, named `value`, so the
    // front-end binds a positional argument to that slot and the Python
    // engine reads the two spellings identically — the arms here therefore
    // have to match the labelled ones above, control refs included.
    //
    // The control-ref arm used to be missing, on the belief (stated in the
    // comment this replaces) that the front-end always emits `value:` for a
    // control binding. It does not: `threshold = absolute(emg_limit_uv)`
    // emits an unnamed `control_ref` arg, which Python runs and this core
    // panicked on. `bench/protocols/seed_scale_emg.refrain` is the protocol
    // that found it.
    match positional(args, 0) {
        Expr::Number { value } => (*value, None),
        Expr::ControlRef { target, default } => (*default, Some(target.clone())),
        _ => panic!("absolute: `value` must be a number or control_ref"),
    }
}

/// Compile a v0.2 reward component (mirrors `_resolve_reward_component` +
/// `_component_weight_chunk`). The `signal` reuses `build_node`; the `weight`
/// reuses the literal-or-control-ref read used for sigmoid `midpoint`. An
/// absent weight is the implicit 1.0.
fn build_component(c: &crate::ir::RewardComponent, ctx: &mut BuildCtx) -> CompiledComponent {
    let role = match c.role.as_str() {
        "reward" => ComponentRole::Reward,
        "suppress" => ComponentRole::Suppress,
        other => panic!("unknown reward component role {other:?}"),
    };
    let signal = build_node(&c.signal, ctx);
    // Weight: a `control_ref` registers a live binding; a literal `number` is a
    // fixed cell; absent ⇒ 1.0.
    let weight = match &c.weight {
        Some(Expr::ControlRef { target, default }) => {
            let cell = control_cell(*default);
            ctx.register(target, Control::Weight { value: cell.clone() });
            cell
        }
        Some(Expr::Number { value }) => control_cell(*value),
        Some(other) => {
            panic!("reward component weight must be a control_ref or number, got {other:?}")
        }
        None => control_cell(1.0),
    };
    CompiledComponent { name: c.name.clone(), role, signal, weight }
}

/// Compile `reward.event` (a `dwell(...)` call) into a `RewardEvent`. Mirrors
/// `_eval_reward_event`: the dwell's `condition` is expanded into its `all_of`
/// / `any_of` sub-conditions (each exposed as a `reward/condition[i]` tap and
/// recombined for the dwell input); a lone condition becomes a single-element
/// `All` (exposed as `reward/condition[0]`). REUSES `build_node` for the
/// sub-condition CNodes — same compiler path as every other expression.
fn build_reward_event(event_expr: &Expr, ctx: &mut BuildCtx) -> RewardEvent {
    let Expr::Call { callee, args, coeffs } = event_expr else {
        panic!("reward.event must be a dwell(...) call");
    };
    assert_eq!(callee, "dwell", "reward.event must be a dwell(...) call");
    let dwell_samples = coeffs
        .as_ref()
        .and_then(|c| c.dwell_samples)
        .expect("dwell: missing baked dwell_samples");
    let condition = args
        .iter()
        .find(|a| a.name.as_deref() == Some("condition"))
        .map(|a| &a.value)
        .expect("dwell needs a `condition` arg");

    // Sub-condition expansion (matches the Python tap API): an `all_of` /
    // `any_of` over an array exposes each element; otherwise the single
    // condition is exposed as `reward/condition[0]`.
    let (sub_conditions, combine) = match condition {
        Expr::Call { callee, args, .. } if callee == "all_of" || callee == "any_of" => {
            if let Expr::Array { elements } = positional(args, 0) {
                let nodes = elements.iter().map(|e| build_node(e, ctx)).collect();
                let combine =
                    if callee == "all_of" { SubCombine::All } else { SubCombine::Any };
                (nodes, combine)
            } else {
                (vec![build_node(condition, ctx)], SubCombine::All)
            }
        }
        _ => (vec![build_node(condition, ctx)], SubCombine::All),
    };

    let tolerance_samples = coeffs.as_ref().and_then(|c| c.tolerance_samples).unwrap_or(0);
    RewardEvent { dwell: Dwell::new(dwell_samples, tolerance_samples), sub_conditions, combine }
}
