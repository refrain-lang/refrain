//! uniffi binding: exposes the Rust evaluator to Swift and Kotlin as a thin
//! mobile wrapper. This is deliberately a *thin* layer over `eval::Evaluator`
//! — it owns one evaluator behind a `Mutex` (uniffi objects are `Arc`-shared,
//! and the evaluator's chunk methods take `&mut self`) and forwards calls.
//! It does NOT reimplement any evaluation logic. It mirrors the shape of the
//! pyo3 binding in `python.rs`; the only FFI-specific work is reshaping the
//! flat row-major chunk into rows (uniffi has no 2-D type), which reuses the
//! shared `eval::rows_from_flat` helper rather than carrying its own copy.

use std::sync::Mutex;

use crate::eval::{rows_from_flat, Evaluator, Event as CoreEvent, State};
use crate::ir::Protocol;

// NB: `uniffi::setup_scaffolding!()` lives at the crate root (lib.rs); it
// generates the crate-level `UniFfiTag` the derive macros below resolve to.

/// Errors surfaced across the FFI boundary. Each case carries a
/// human-readable `message`.
//
// `flat_error`: uniffi sends only the variant and its `Display` string across
// the FFI, not the fields. Without it, the Kotlin generator (uniffi 0.29.5)
// emits a `val message` field plus an `override val message` getter on each
// exception class, which Kotlin rejects as conflicting declarations, so the
// Kotlin binding did not compile. Swift's shape is unchanged: a flat error is
// still `case InvalidIr(message: String)`. `Display` therefore prints the bare
// message, so Swift receives the same text it did before `flat_error`.
//
// Keep the doc comments on these variants as they are unless you mean to
// regenerate the bindings: uniffi copies `///` text into the Swift and Kotlin.
#[derive(Debug, uniffi::Error)]
#[uniffi(flat_error)]
pub enum RefrainError {
    /// The IR-JSON string could not be deserialized into a `Protocol`.
    InvalidIr { message: String },
    /// `set_control` was called with a name that is not a declared control
    /// (mirrors the Python evaluator raising `KeyError`).
    UnknownControl { message: String },
    /// An advice operation (`apply_advice`/`dismiss_advice`) failed — mirrors
    /// the Python evaluator raising `AdviceError`.
    Advice { message: String },
    /// `step_chunk_events` was called once the session had stopped, either by
    /// `stop()` or by running past its last phase (mirrors the Python
    /// evaluator raising `RuntimeError`). The session state is unchanged.
    SessionStopped { message: String },
    /// The chunk handed to `step_chunk_events` cannot be split into rows:
    /// `n_channels` is 0, or the buffer length is not a multiple of it.
    InvalidChunk { message: String },
}

impl std::fmt::Display for RefrainError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            RefrainError::InvalidIr { message }
            | RefrainError::UnknownControl { message }
            | RefrainError::Advice { message }
            | RefrainError::SessionStopped { message }
            | RefrainError::InvalidChunk { message } => f.write_str(message),
        }
    }
}

impl std::error::Error for RefrainError {}

/// Mirror of `eval::Event` / `eval_.Event`: one unit of evaluator output.
/// `value` is the per-chunk mean for value channels and `None` for discrete
/// events. Re-exposed as a uniffi record so Swift/Kotlin get a plain value
/// type; the conversion is a field-for-field move, no logic.
#[derive(Clone, Debug, uniffi::Record)]
pub struct Event {
    pub timestamp_s: f64,
    pub channel: String,
    pub kind: String,
    pub value: Option<f64>,
}

impl From<CoreEvent> for Event {
    fn from(e: CoreEvent) -> Self {
        Event { timestamp_s: e.timestamp_s, channel: e.channel, kind: e.kind, value: e.value }
    }
}

/// Mirror of `eval::PhaseSnapshot` / `eval_.Evaluator.current_phase`: the phase
/// the most recent chunk ran under (aligned with `last_taps`). `index == -1`
/// once terminal / before any chunk.
#[derive(Clone, Debug, uniffi::Record)]
pub struct PhaseInfo {
    pub index: i64,
    pub name: Option<String>,
    pub mode: Option<String>,
    pub output_muted: bool,
    pub block: Option<String>,
    pub remaining_s: Option<f64>,
    pub clock_frozen: bool,
    pub held: bool,
}

impl From<crate::eval::PhaseSnapshot> for PhaseInfo {
    fn from(s: crate::eval::PhaseSnapshot) -> Self {
        PhaseInfo {
            index: s.index,
            name: s.name,
            mode: s.mode,
            output_muted: s.output_muted,
            block: s.block,
            remaining_s: s.remaining_s,
            clock_frozen: s.clock_frozen,
            held: s.held,
        }
    }
}

/// Mirror of `eval::SeedReportEntry` / `eval_.Evaluator.seed_report`: one
/// control's baseline-seed outcome (§2.7). Field-for-field move, no logic.
//
// `//`, NOT `///`, and that is the whole point of this note. uniffi copies a
// Record's doc comment verbatim into the generated Swift and Kotlin, so the
// two `///` lines above are published API text and are already committed at
// `bindings/swift/refrain_core.swift` and the Kotlin twin. Adding `///` lines
// here therefore makes those two files stale and `tools/check_bindings.py`
// exit 1 — which is exactly what the first version of this very comment did.
// `cargo check --features uniffi` cannot see it, because it does not run
// bindgen. Maintainer-facing notes go in `//` lines.
//
// `SeedReportEntry::history` (the per-seeding-event trail a block-boundary
// re-seed appends to, refrain 0.25.0) is deliberately NOT carried across
// here: adding it means a second uniffi Record and regenerating the committed
// Swift and Kotlin bindings. A mobile host that wants the trail is a
// follow-up that does both in one change; the fields below are unchanged by
// its absence, and `docs/EMBEDDING.md` carries the host-facing statement that
// the field is absent.
#[derive(Clone, Debug, uniffi::Record)]
pub struct SeedReport {
    pub status: String,
    pub value: Option<f64>,
    pub source: String,
    pub target_pct: f64,
    pub scale: f64,
    pub n_samples: u64,
    pub window_s: f64,
    pub at_time_s: Option<f64>,
}

impl From<crate::eval::SeedReportEntry> for SeedReport {
    fn from(e: crate::eval::SeedReportEntry) -> Self {
        SeedReport {
            status: e.status,
            value: e.value,
            source: e.source,
            target_pct: e.target_pct,
            scale: e.scale,
            n_samples: e.n_samples,
            window_s: e.window_s,
            at_time_s: e.at_time_s,
        }
    }
}

/// Mobile-facing handle that owns one `eval::Evaluator`. Thin wrapper: every
/// method forwards to the evaluator. The `Mutex` provides the interior
/// mutability uniffi's `&self` methods need (the evaluator's chunk methods are
/// `&mut self`) and is safe because uniffi shares this object as an `Arc`.
#[derive(uniffi::Object)]
pub struct RefrainCore {
    inner: Mutex<Evaluator>,
}

#[uniffi::export]
impl RefrainCore {
    /// Build from the IR-JSON wire format plus the host's runtime sample rate
    /// and channel layout. Deserializes the IR via the existing serde
    /// `ir::Protocol`; deserialization errors map to `RefrainError::InvalidIr`.
    #[uniffi::constructor]
    pub fn new(
        ir_json: String,
        sample_rate_hz: f64,
        channel_names: Vec<String>,
    ) -> Result<std::sync::Arc<Self>, RefrainError> {
        let p: Protocol = serde_json::from_str(&ir_json)
            .map_err(|e| RefrainError::InvalidIr { message: e.to_string() })?;
        crate::ir::check_ir_version(&p)
            .map_err(|message| RefrainError::InvalidIr { message })?;
        Ok(std::sync::Arc::new(Self {
            inner: Mutex::new(Evaluator::new(&p, sample_rate_hz, &channel_names)),
        }))
    }

    /// `eval::Evaluator::start`: enter warmup (or run). Call before the first
    /// `step_chunk_events`. `skip_warmup` jumps straight to `run`.
    pub fn start(&self, skip_warmup: bool) {
        self.inner.lock().unwrap().start(skip_warmup);
    }

    /// `eval::Evaluator::stop`: end the session.
    pub fn stop(&self) {
        self.inner.lock().unwrap().stop();
    }

    /// `eval::Evaluator::set_control`: live-retune a clinician control in place,
    /// preserving streaming state. An unknown name yields
    /// `RefrainError::UnknownControl` (the FFI analogue of Python's `KeyError`).
    pub fn set_control(&self, name: String, value: f64) -> Result<(), RefrainError> {
        self.inner
            .lock()
            .unwrap()
            .set_control(&name, value)
            .map_err(|message| RefrainError::UnknownControl { message })
    }

    /// Process one chunk and emit feedback `Event`s. uniffi has no 2-D type, so
    /// the chunk arrives as a flat, row-major `(n_samples * n_channels)` buffer
    /// plus `n_channels`; it is reshaped into rows via the shared
    /// `eval::rows_from_flat` helper (same reshape contract as the pyo3 path)
    /// and forwarded to the unchanged `step_chunk_events`.
    ///
    /// Throws `RefrainError.SessionStopped` once the session has stopped
    /// (after `stop()`, or after it ran past its last phase), and
    /// `RefrainError.InvalidChunk` for a buffer that cannot be split into
    /// `n_channels`-wide rows. Neither changes the session's state.
    pub fn step_chunk_events(
        &self,
        chunk: Vec<f64>,
        n_channels: u32,
    ) -> Result<Vec<Event>, RefrainError> {
        // Both checks happen here, before the evaluator is touched: the
        // evaluator and `rows_from_flat` panic on these inputs, and a panic
        // across the FFI aborts an iOS app.
        let n = n_channels as usize;
        if n == 0 || chunk.len() % n != 0 {
            return Err(RefrainError::InvalidChunk {
                message: format!(
                    "step_chunk_events: buffer length {} is not a whole number of rows of \
                     n_channels {n_channels}",
                    chunk.len()
                ),
            });
        }
        let mut evaluator = self.inner.lock().unwrap();
        if evaluator.state() == State::Stopped {
            return Err(RefrainError::SessionStopped {
                message: "step_chunk_events called after the session stopped".to_string(),
            });
        }
        let rows = rows_from_flat(&chunk, n);
        Ok(evaluator.step_chunk_events(&rows).into_iter().map(Event::from).collect())
    }

    /// `eval::Evaluator::advance_phase`: end the current phase now, enter the
    /// next; past the last phase transitions to `stopped`. Returns false if
    /// already stopped. (Clinician "Next →".)
    pub fn advance_phase(&self) -> bool {
        self.inner.lock().unwrap().advance_phase()
    }

    /// `eval::Evaluator::hold`: extend a `timed_with_floor` phase past its floor
    /// (`hold(false)` re-arms). Returns true if it took effect.
    pub fn hold(&self, held: bool) -> bool {
        self.inner.lock().unwrap().hold(held)
    }

    /// `eval::Evaluator::set_clock_frozen`: freeze/resume the phase clock on any
    /// phase type (transport pause); orthogonal to output muting.
    pub fn set_clock_frozen(&self, frozen: bool) {
        self.inner.lock().unwrap().set_clock_frozen(frozen);
    }

    pub fn reset_held_outputs(&self) {
        self.inner.lock().unwrap().reset_held_outputs();
    }

    /// `eval::Evaluator::current_phase`: snapshot of the phase the most recent
    /// chunk ran under (aligned with the taps).
    pub fn current_phase(&self) -> PhaseInfo {
        self.inner.lock().unwrap().current_phase().into()
    }

    /// `eval::Evaluator::last_taps`: the most recent chunk's internal computed values —
    /// keys like `input/raw`, `derive/<name>`, `threshold/<name>`, `reward/continuous`,
    /// `output/<channel>` (booleans encoded as 0.0/1.0). For clinician observation /
    /// live tuning. Empty before the first chunk. (BTreeMap → HashMap so uniffi maps it
    /// to a Swift `[String: Double]` / Kotlin `Map`.)
    pub fn last_taps(&self) -> std::collections::HashMap<String, f64> {
        self.inner.lock().unwrap().last_taps().into_iter().collect()
    }

    /// `eval::Evaluator::seed_report`: per-control baseline-seed outcome
    /// (§2.7), keyed by bare control name. Empty for a non-seeding protocol.
    /// (BTreeMap → HashMap so uniffi maps it to a Swift `[String: SeedReport]`
    /// / Kotlin `Map`.)
    pub fn seed_report(&self) -> std::collections::HashMap<String, SeedReport> {
        self.inner
            .lock()
            .unwrap()
            .seed_report()
            .into_iter()
            .map(|(k, e)| (k, e.into()))
            .collect()
    }

    /// Current autopilot advice as JSON (spec §5.2).
    pub fn advice(&self) -> String {
        self.inner.lock().unwrap().advice().to_string()
    }

    pub fn apply_advice(&self, advice_id: String, by: String) -> Result<String, RefrainError> {
        self.inner.lock().unwrap().apply_advice(&advice_id, &by)
            .map(|v| v.to_string())
            .map_err(|message| RefrainError::Advice { message })
    }

    pub fn dismiss_advice(&self, advice_id: String) -> Result<String, RefrainError> {
        self.inner.lock().unwrap().dismiss_advice(&advice_id)
            .map(|v| v.to_string())
            .map_err(|message| RefrainError::Advice { message })
    }

    pub fn mark_equipment_change(&self) {
        self.inner.lock().unwrap().mark_equipment_change()
    }

    pub fn drain_advice_events(&self) -> String {
        serde_json::Value::Array(self.inner.lock().unwrap().drain_advice_events()).to_string()
    }

    pub fn autopilot_policy(&self) -> String {
        self.inner.lock().unwrap().autopilot_policy().to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The mobile wrapper (flat-buffer in, `Event`s out) must produce exactly
    /// what the direct `Evaluator` path produces — proving it is a thin pass-
    /// through and that `rows_from_flat` reshapes correctly. Runs only under
    /// `--features uniffi`; the default `cargo test` never sees it.
    #[test]
    fn wrapper_matches_direct_evaluator() {
        let ir = std::fs::read_to_string("tests/fixtures/micro_05_reward.ir.json").unwrap();
        let io: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string("tests/fixtures/micro_05_reward.io.json").unwrap(),
        )
        .unwrap();

        let channels: Vec<String> = io["channels"]
            .as_array()
            .unwrap()
            .iter()
            .map(|c| c.as_str().unwrap().to_string())
            .collect();
        let sample_rate_hz = io["sample_rate_hz"].as_f64().unwrap();
        let chunk_size = io["chunk_size"].as_u64().unwrap() as usize;
        let rows: Vec<Vec<f64>> = io["input"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| r.as_array().unwrap().iter().map(|x| x.as_f64().unwrap()).collect())
            .collect();
        let n_channels = channels.len() as u32;

        // Direct evaluator path (the reference).
        let p: Protocol = serde_json::from_str(&ir).unwrap();
        let mut direct = Evaluator::new(&p, sample_rate_hz, &channels);
        direct.start(true);
        let mut want: Vec<CoreEvent> = Vec::new();
        for chunk in rows.chunks(chunk_size) {
            want.extend(direct.step_chunk_events(chunk));
        }

        // Mobile wrapper path: same chunks, but flattened row-major.
        let core = RefrainCore::new(ir, sample_rate_hz, channels).unwrap();
        core.start(true);
        let mut got: Vec<Event> = Vec::new();
        for chunk in rows.chunks(chunk_size) {
            let flat: Vec<f64> = chunk.iter().flatten().copied().collect();
            got.extend(core.step_chunk_events(flat, n_channels).unwrap());
        }

        assert_eq!(got.len(), want.len(), "event count mismatch");
        assert!(!got.is_empty(), "fixture should produce events");
        for (g, w) in got.iter().zip(&want) {
            assert_eq!(g.channel, w.channel);
            assert_eq!(g.kind, w.kind);
            assert!((g.timestamp_s - w.timestamp_s).abs() <= 1e-12);
            assert_eq!(g.value, w.value);
        }
    }

    /// `micro_05_reward` with a single 500 ms timed phase, so the session
    /// stops itself after 128 samples at 256 Hz.
    fn self_stopping_core() -> std::sync::Arc<RefrainCore> {
        let mut ir: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string("tests/fixtures/micro_05_reward.ir.json").unwrap(),
        )
        .unwrap();
        ir["session"] = serde_json::json!({ "phases": [
            { "name": "only", "duration_ms": 500.0, "output_muted": false }
        ]});
        RefrainCore::new(ir.to_string(), 256.0, vec!["Cz".to_string()]).unwrap()
    }

    /// Stepping a session that stopped itself (ran past its last phase) used
    /// to panic in the evaluator, which aborts an iOS app. It is now an error,
    /// and it leaves the session as it was: still stopped, still erroring.
    #[test]
    fn step_after_self_stop_is_an_error() {
        let core = self_stopping_core();
        core.start(true);
        // 2 x 64 samples finish the 128-sample phase; the evaluator stops at
        // the end of that chunk. (`current_phase()` still reports phase 0:
        // it describes the chunk just run.)
        for _ in 0..2 {
            core.step_chunk_events(vec![1.0; 64], 1).unwrap();
        }
        for _ in 0..2 {
            match core.step_chunk_events(vec![1.0; 64], 1) {
                Err(RefrainError::SessionStopped { .. }) => {}
                other => panic!("expected SessionStopped, got {other:?}"),
            }
        }
        // The mutex is not poisoned: the handle still answers, and the
        // evaluator is stopped (advance_phase is a no-op only when stopped).
        assert_eq!(core.current_phase().index, 0);
        assert!(!core.advance_phase());
    }

    #[test]
    fn step_after_explicit_stop_is_an_error() {
        let core = self_stopping_core();
        core.start(true);
        core.step_chunk_events(vec![1.0; 64], 1).unwrap();
        core.stop();
        assert!(matches!(
            core.step_chunk_events(vec![1.0; 64], 1),
            Err(RefrainError::SessionStopped { .. })
        ));
        // `start` begins a new session; stepping works again.
        core.start(true);
        core.step_chunk_events(vec![1.0; 64], 1).unwrap();
    }

    #[test]
    fn malformed_chunk_is_an_error_and_does_not_advance() {
        let core = self_stopping_core();
        core.start(true);
        for (chunk, n_channels) in [(vec![1.0; 64], 0), (vec![1.0; 63], 2)] {
            assert!(matches!(
                core.step_chunk_events(chunk, n_channels),
                Err(RefrainError::InvalidChunk { .. })
            ));
        }
        // Nothing was consumed: the 500 ms phase still needs its 128 samples.
        core.step_chunk_events(vec![1.0; 64], 1).unwrap();
        assert_eq!(core.current_phase().index, 0);
    }

    /// Across the FFI a flat error carries its `Display` text, so `Display`
    /// is the bare message: Swift sees the text it saw before `flat_error`.
    #[test]
    fn error_display_is_the_bare_message() {
        let e = RefrainError::InvalidIr { message: "bad json".to_string() };
        assert_eq!(e.to_string(), "bad json");
    }
}
