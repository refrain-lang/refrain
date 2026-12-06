//! Serde structs mirroring the IR-JSON wire format (`refrain.ir_json`).
//!
//! Only the fields the runtime needs are declared; serde ignores the rest
//! (source locations, dimensions, CRED-nf metadata, ...). Expression nodes
//! are an internally-tagged enum keyed by the `"node"` discriminator.

use std::collections::BTreeMap;

use indexmap::IndexMap;
use serde::Deserialize;

#[derive(Debug, Deserialize)]
pub struct Protocol {
    pub sample_rate_hz: f64,
    pub channels: Vec<String>,
    pub inputs: BTreeMap<String, Input>,
    pub derives: BTreeMap<String, Derive>,
    #[serde(default)]
    pub thresholds: BTreeMap<String, Threshold>,
    #[serde(default)]
    pub inhibits: BTreeMap<String, Inhibit>,
    #[serde(default)]
    pub reward: Option<Reward>,
    /// Output channels in IR declaration order. Serde deserializes JSON
    /// object keys in their wire order; IndexMap preserves that order so
    /// `eval_chunk` emits events in the same sequence as the Python evaluator.
    #[serde(default)]
    pub output: IndexMap<String, Expr>,
    #[serde(default)]
    pub session: Option<Session>,
    /// Named activation blocks (staged protocols), keyed by block name.
    #[serde(default)]
    pub blocks: BTreeMap<String, Block>,
    /// Named, block-selectable reward bundles, keyed by bundle name. Each is a
    /// `Reward` shape (continuous/event); the active block selects which drives
    /// `reward.continuous`/`reward.event`.
    #[serde(default)]
    pub reward_bundles: BTreeMap<String, Reward>,
    #[serde(default)]
    pub topological_order: Vec<String>,
    /// Declared clinician controls, keyed by bare name (`smr_target_pct`).
    /// Only the canonical name is read; the runtime uses the key set to mirror
    /// the Python `set_control`'s "is this a declared control?" check (the live
    /// value/default lives inline as a `control_ref` at each use site).
    #[serde(default)]
    pub controls: BTreeMap<String, ControlDecl>,
    /// The IR-JSON schema version this document was emitted against
    /// (`src/refrain/ir_json.py:56` `_protocol_ir_version` tags it per
    /// protocol). Absent on pre-versioning documents, which are treated as
    /// "0.1".
    #[serde(default)]
    pub refrain_ir_version: Option<String>,
    /// Protocol-wide autopilot settings (IR-JSON 0.4). Absent ⇒ built-in defaults.
    #[serde(default)]
    pub autopilot: Option<AutopilotDecl>,
    /// Typed output presentation contract (IR-JSON 0.5).
    #[serde(default)]
    pub feedback: Option<FeedbackDecl>,
    /// Compiler-synthesised computed controls (IR-JSON 0.10), keyed by bare
    /// name (`@0`, `@1`, ...) in the emitter's first-appearance order. Each is
    /// an expression over DECLARED controls only; a `control_ref` whose target
    /// is `control/@N` reads one. Empty for every document before 0.10.
    #[serde(default)]
    pub computed_controls: IndexMap<String, ComputedControlDecl>,
}

/// One computed control (`computed_controls.<@N>`, IR-JSON 0.10): an
/// expression built from `number`, `control_ref` (declared controls only),
/// `binop` (`+ - * /`) and `conditional` whose `cond` is a `control_ref` to a
/// boolean control. `default` is its value at the declared defaults.
#[derive(Debug, Deserialize, Clone)]
pub struct ComputedControlDecl {
    pub expr: Expr,
    pub default: f64,
}

#[derive(Debug, Deserialize)]
pub struct FeedbackDecl {
    pub version: u32,
    pub external_background: bool,
    pub entries: Vec<FeedbackEntry>,
}

#[derive(Debug, Deserialize)]
pub struct FeedbackEntry {
    pub name: String,
    pub output: String,
    pub kind: String,
    pub role: String,
    pub label: String,
    pub priority: i32,
    pub asset_role: String,
    pub preview: bool,
    pub suppress_on_inhibit: bool,
    pub suppress_on_mute: bool,
    pub reset_on_gap: bool,
    pub attack_ms: Option<f64>,
    pub release_ms: Option<f64>,
    pub rearm_ms: Option<f64>,
    pub min_interval_ms: Option<f64>,
}

/// IR-JSON schema versions this core can honour. SPEC 9.3: a document tagged
/// newer than any of these is refused at load rather than silently
/// misinterpreted. This crate has no `deny_unknown_fields`, so an unknown field
/// is invisible to serde — without this gate, a newer protocol would run with
/// its new semantics dropped and no signal to anyone.
///
/// 0.7 is the case where the fields were never the problem. It carries an
/// inhibit labelled `kind = "artifact"` whose action is `flag()`, and every
/// byte of that is representable in 0.6 — a 0.6 core deserializes it whole and
/// still scores it differently, because it builds `artifact_muted` only from
/// inhibits that gate output and so leaves a hold running through samples the
/// author declared unreadable. The version is the only thing that can carry
/// that difference, which is why 0.7's schema is a copy of 0.6's.
///
/// 0.9 is the first version carrying a new `action_kind`, `"hold"`. A core
/// that predates it would panic building that inhibit; the version turns that
/// into this function's refusal, before anything is built.
///
/// 0.10 adds run-time switches: `computed_controls` and a seed `live_when`.
/// A 0.9 core would read a `control_ref` to `control/@0` as a constant at its
/// default and silently ignore every switch flip, so the version moves.
/// Membership, never ordering: as strings "0.10" sorts before "0.9", so
/// nothing in this crate compares version tags with `<` / `>`.
pub const SUPPORTED_IR_VERSIONS: &[&str] =
    &["0.1", "0.2", "0.3", "0.4", "0.5", "0.6", "0.7", "0.8", "0.9", "0.10"];

/// Refuse a document tagged with an unsupported schema version. Untagged
/// documents predate versioning and are treated as "0.1".
pub fn check_ir_version(p: &Protocol) -> Result<(), String> {
    let tag = p.refrain_ir_version.as_deref().unwrap_or("0.1");
    if SUPPORTED_IR_VERSIONS.contains(&tag) {
        if let Some(feedback) = &p.feedback {
            if feedback.version != 1 {
                return Err(format!("unsupported feedback version {}", feedback.version));
            }
        }
        return Ok(());
    }
    Err(format!(
        "unsupported refrain_ir_version {tag:?}: this runtime supports \
         {SUPPORTED_IR_VERSIONS:?}. Update the runtime, or recompile the \
         protocol against a supported version."
    ))
}

/// A `controls.<name>` declaration. Only the canonical name and the optional
/// baseline-seed rule are needed by the runtime; the rest of the block
/// (default/range/label) is authoring metadata serde ignores.
#[derive(Debug, Deserialize)]
pub struct ControlDecl {
    pub canonical_name: String,
    #[serde(default)]
    pub seed: Option<ControlSeed>,
    /// Declared `range = (low, high)` bounds. Authoring metadata for every
    /// other purpose, but a `scale`d seed is clamped to them (`_step_seeds` /
    /// `step_seeds`), so the runtime needs them.
    #[serde(default)]
    pub range_low: Option<Expr>,
    #[serde(default)]
    pub range_high: Option<Expr>,
    #[serde(default)]
    pub type_kind: String,
    #[serde(default)]
    pub label: Option<String>,
    #[serde(default)]
    pub live_tunable: bool,
    #[serde(default)]
    pub default: Option<Expr>,
    /// Autopilot policy (IR-JSON 0.4).
    #[serde(default)]
    pub autopilot: Option<ControlAutopilot>,
}

/// A control's baseline-seed rule (`_emit_seed`). `target_pct` reuses the
/// closed `Expr` union (a `number` or a `control_ref`) — no new node kind.
#[derive(Debug, Deserialize, Clone)]
pub struct ControlSeed {
    pub statistic: String,
    pub from: String,
    pub window_samples: usize,
    pub target_pct: Expr,
    /// Dimensionless multiplier applied to the statistic before the control is
    /// written (IR-JSON 0.6). The emitter omits the key at 1.0, so an absent
    /// `scale` must mean "the statistic as measured" — hence `default = "one"`
    /// rather than serde's `f64::default()`, which is 0.0 and would seed every
    /// pre-0.6 protocol's control at zero.
    #[serde(default = "one")]
    pub scale: f64,
    /// When a failed (fail-closed) seed mutes the output (IR-JSON 0.10): a
    /// boolean expression over switch `control_ref`s (`conditional`, `bool`).
    /// Absent means always — every seed before 0.10, and every seed whose
    /// control is read outside a switch conditional.
    #[serde(default)]
    pub live_when: Option<Expr>,
}

fn one() -> f64 {
    1.0
}

/// `autopilot { }` (spec §6.2). Durations are pre-baked to samples.
#[derive(Debug, Deserialize, Clone)]
pub struct AutopilotDecl {
    pub evidence: String,
    #[serde(default)]
    pub citation: Vec<String>,
    pub rationale: String,
    #[serde(default)]
    pub reviewed: Option<String>,
    #[serde(default)]
    pub reward_target: Option<Vec<f64>>,
    #[serde(default)]
    pub phases: Option<Vec<String>>,
    #[serde(default)]
    pub watch_samples: Option<u64>,
    #[serde(default)]
    pub between_moves_samples: Option<u64>,
    #[serde(default)]
    pub equipment_settle_samples: Option<u64>,
    #[serde(default)]
    pub tighten_first: Vec<String>,
    /// Emitted only when declared; absent = rebalancing off (spec §7.10.3 step 7).
    #[serde(default)]
    pub balance_margin: Option<f64>,
    #[serde(default)]
    pub guards: BTreeMap<String, GuardDecl>,
    #[serde(default)]
    pub limiters: BTreeMap<String, LimiterDecl>,
}

#[derive(Debug, Deserialize, Clone)]
pub struct GuardDecl {
    pub max: f64,
    #[serde(default)]
    pub say: Option<String>,
}

#[derive(Debug, Deserialize, Clone)]
pub struct LimiterDecl {
    pub say: String,
}

fn default_decimals() -> usize {
    2
}

/// A control's autopilot policy (spec §3.4).
#[derive(Debug, Deserialize, Clone)]
pub struct ControlAutopilot {
    pub strategy: String,
    pub fixes: String,
    pub higher_is: String,
    pub apply: String,
    pub limits: Vec<f64>,
    #[serde(default)]
    pub round_to: Option<f64>,
    #[serde(default = "default_decimals")]
    pub decimals: usize,
    #[serde(default)]
    pub say: Option<String>,
    #[serde(default)]
    pub between_moves_samples: Option<u64>,
    #[serde(default)]
    pub step: Option<f64>,
    #[serde(default)]
    pub from: Option<String>,
    #[serde(default)]
    pub window_samples: Option<u64>,
    #[serde(default)]
    pub percentile: Option<f64>,
    #[serde(default)]
    pub citation: Vec<String>,
}

/// Session timeline (`_emit_session`): an ordered list of phases. The first
/// phase, if `output_muted`, defines the warmup window (see `Evaluator`).
#[derive(Debug, Deserialize)]
pub struct Session {
    #[serde(default)]
    pub phases: Vec<Phase>,
}

#[derive(Debug, Deserialize)]
pub struct Phase {
    pub name: String,
    #[serde(default)]
    pub duration_ms: f64,
    #[serde(default)]
    pub output_muted: bool,
    /// Transition rule: "timed" (auto-advance after duration), "open" (no
    /// clock; host advances), or "timed_with_floor" (auto-advance unless held).
    #[serde(default = "default_phase_mode")]
    pub mode: String,
    /// Name of the block active during this phase, or None (warmup/rest).
    #[serde(default)]
    pub block: Option<String>,
}

fn default_phase_mode() -> String {
    "timed".to_string()
}

/// A named activation set referenced by `phase.block` (`_emit_block`). Selects
/// which named reward bundle / output channels / inhibits are live during a
/// phase. `thresholds` is declarative (telemetry/validation). Empty `output`
/// ⇒ all channels live; empty `inhibits` ⇒ all inhibits gate.
#[derive(Debug, Deserialize)]
pub struct Block {
    pub name: String,
    #[serde(default)]
    pub thresholds: Vec<String>,
    #[serde(default)]
    pub reward: Option<String>,
    #[serde(default)]
    pub output: Vec<String>,
    #[serde(default)]
    pub inhibits: Vec<String>,
    /// Seeded controls that re-measure themselves when this block goes active
    /// (IR-JSON v0.6). Empty, and absent from the wire, for every protocol
    /// that declares no `reseed`.
    #[serde(default)]
    pub reseed: Vec<String>,
    /// The hold sites a re-seed resets, resolved by the Python front end so
    /// both engines reset the same holds instead of each walking the
    /// dependency graph. Each entry is `"reward/event"`,
    /// `"reward_bundle/<name>"` or `"output/<channel>"`; sorted. Emitted with
    /// `reseed` and only with it.
    #[serde(default)]
    pub reseed_holds: Vec<String>,
}

#[derive(Debug, Deserialize)]
pub struct Threshold {
    /// Canonical prefixed name (e.g. `threshold/smr_t`) — used as the tap key.
    pub canonical_name: String,
    pub signal: String, // canonical name of the source stream
    pub threshold_call: Expr,
}

/// `inhibit` block (`_emit_inhibit`): a `metric` expression (typically a
/// `bandpower(...)` call) compared `>` a `threshold` constructor call
/// (`absolute(...)`/`percentile(...)`, the same shape as a threshold block's
/// `threshold_call`). `action_kind` selects the output-gate behaviour;
/// `action_release_ms` is the hangover (null → 200 ms default).
#[derive(Debug, Deserialize)]
pub struct Inhibit {
    /// Canonical prefixed name (e.g. `inhibit/emg`) — used as the tap key.
    pub canonical_name: String,
    pub metric: Expr,
    pub threshold: Expr,
    pub action_kind: String,
    #[serde(default)]
    pub action_release_ms: Option<f64>,
    /// What kind of inhibit this is (IR-JSON 0.6, `docs/SPEC.md` §4.6):
    /// `"artifact"` (the signal is unreadable, so muted time is unobservable
    /// and a hold's clock is held rather than reset), `"trained"` (the
    /// trainee is doing the thing the protocol trains away from, so it resets
    /// the clock) or absent. Absent is *unlabelled*: today's behaviour, but
    /// not an assertion that the condition is a trained one. The emitter
    /// writes the key only when it was declared, and only `"artifact"` pushes
    /// a document to 0.6 — the other two run identically on a 0.24 engine.
    #[serde(default)]
    pub kind: Option<String>,
    /// Output channels this inhibit's artifact label does NOT pause
    /// (IR-JSON 0.8, `docs/SPEC.md` §4.6). Empty — the default, and every
    /// document emitted before 0.8 — means it pauses every channel and the
    /// reward stage, which is the conservative reading: an artifact is an
    /// artifact whoever is listening. A channel named here still has its
    /// audio gated when the action is a mute/freeze; what it loses is only
    /// the hold-clock pause, so a detector bound in `output` can fire through
    /// contamination while the reward criterion still refuses to bank it.
    #[serde(default)]
    pub exempt: Vec<String>,
}

/// `reward { continuous?, event?, combine?, components? }`. For a v0.1
/// single-reward protocol `combine` is absent (defaults to "all") and
/// `components` is empty — byte-identical runtime to before. A v0.2
/// weighted composite carries one `RewardComponent` per named reward/suppress
/// block and `combine == "weighted"`.
#[derive(Debug, Deserialize)]
pub struct Reward {
    #[serde(default)]
    pub continuous: Option<Expr>,
    #[serde(default)]
    pub event: Option<Expr>,
    #[serde(default = "default_combine")]
    pub combine: String,
    #[serde(default)]
    pub components: Vec<RewardComponent>,
    /// Names of the dwell's sub-conditions (IR-JSON 0.4), aligned with
    /// `reward/condition[i]`; empty when no check is named.
    #[serde(default)]
    pub check_names: Vec<Option<String>>,
}

fn default_combine() -> String {
    "all".to_string()
}

/// A named reward/suppress component of a v0.2 weighted composite
/// (`_emit_reward`'s `components[]` entries). `role` is "reward" (contributes
/// `signal`) or "suppress" (contributes `1 - signal`). `weight` is a
/// `control_ref` or `number` Expr; `None` ⇒ implicit weight 1.0. `canonical_name`
/// is in the wire JSON but the runtime keys taps/streams on `name`, so serde
/// ignores it (additionalProperties).
#[derive(Debug, Deserialize)]
pub struct RewardComponent {
    pub name: String,
    pub role: String,
    pub signal: Expr,
    #[serde(default)]
    pub weight: Option<Expr>,
}

#[derive(Debug, Deserialize)]
pub struct Input {
    pub canonical_name: String,
    pub montage: Expr,
}

#[derive(Debug, Deserialize)]
pub struct Derive {
    pub canonical_name: String,
    pub expression: Expr,
    #[serde(default)]
    pub upstream: Vec<String>,
}

#[derive(Debug, Deserialize, Clone)]
pub struct Arg {
    pub name: Option<String>,
    pub value: Expr,
}

/// DSP coefficients baked by the Python front-end so the core never
/// reimplements SciPy filter *design*. Every field is optional; which ones
/// are present depends on the primitive.
#[derive(Debug, Default, Deserialize, Clone)]
pub struct Coeffs {
    #[serde(default)]
    pub sos: Option<Vec<Vec<f64>>>,
    #[serde(default)]
    pub fir_taps: Option<Vec<f64>>,
    /// Complex FIR taps, split into parallel real/imaginary vectors
    /// (`band_envelope`). Always present or absent together, and the same
    /// length as each other. New in IR-JSON v0.5. The split mirrors
    /// `dsp::Signal::Complex`, so the runtime reads them without
    /// deinterleaving; JSON has no complex type, so some split is required.
    #[serde(default)]
    pub fir_taps_re: Option<Vec<f64>>,
    #[serde(default)]
    pub fir_taps_im: Option<Vec<f64>>,
    #[serde(default)]
    pub group_delay: Option<usize>,
    #[serde(default)]
    pub alpha: Option<f64>,
    #[serde(default)]
    pub dt: Option<f64>,
    #[serde(default)]
    pub window_samples: Option<usize>,
    #[serde(default)]
    pub dwell_samples: Option<usize>,
    #[serde(default)]
    pub rearm_samples: Option<usize>,
    /// Dip-forgiveness window of a `dwell`/`dwell_rearm`/`hold_for`, in
    /// samples. New in IR-JSON v0.6. Absent reads as 0 — no forgiveness,
    /// which is what every pre-v0.6 document means — and the emitter omits
    /// it whenever it would be 0, so an absent field and a zero one are the
    /// same document.
    #[serde(default)]
    pub tolerance_samples: Option<usize>,
    #[serde(default)]
    pub nperseg: Option<usize>,
    #[serde(default)]
    pub noverlap: Option<usize>,
    #[serde(default)]
    pub lag_samples: Option<usize>,
}

#[derive(Debug, Deserialize, Clone)]
#[serde(tag = "node")]
pub enum Expr {
    #[serde(rename = "number")]
    Number { value: f64 },
    #[serde(rename = "string")]
    Str { value: String },
    #[serde(rename = "bool")]
    Bool { value: bool },
    #[serde(rename = "stream_ref")]
    StreamRef { target: String },
    #[serde(rename = "threshold_ref")]
    ThresholdRef { target: String },
    #[serde(rename = "control_ref")]
    ControlRef {
        /// Canonical control target (e.g. `control/smr_target_pct`). Preserves
        /// the binding so `set_control` can route a live change to the impl
        /// this ref feeds.
        target: String,
        /// Resolved default value (the value the runtime uses until a
        /// `set_control` arrives). Equals what the emitter would previously
        /// have baked as a literal `number` node, so default behaviour is
        /// unchanged.
        default: f64,
    },
    #[serde(rename = "reward_field")]
    RewardField { field_path: String },
    #[serde(rename = "call")]
    Call {
        callee: String,
        #[serde(default)]
        args: Vec<Arg>,
        #[serde(default)]
        coeffs: Option<Coeffs>,
    },
    #[serde(rename = "array")]
    Array { elements: Vec<Expr> },
    #[serde(rename = "tuple")]
    Tuple { elements: Vec<Expr> },
    #[serde(rename = "binop")]
    Binop {
        op: String,
        left: Box<Expr>,
        right: Box<Expr>,
    },
    #[serde(rename = "conditional")]
    Conditional {
        cond: Box<Expr>,
        then: Box<Expr>,
        #[serde(rename = "else")]
        els: Box<Expr>,
    },
    #[serde(rename = "block")]
    Block {
        kind: Option<String>,
        fields: BTreeMap<String, Expr>,
    },
}
