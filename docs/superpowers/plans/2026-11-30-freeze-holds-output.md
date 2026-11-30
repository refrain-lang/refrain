# `freeze` holds the output, as the spec says

Date: 2026-11-30. Branch: `fix/freeze-holds-output` (from v0.28.0).

## Problem

SPEC §4.6 lists `freeze(release: <duration>)` as "hold reward at last value",
and the evaluator section says "Inhibits with `action = freeze` hold the
previous output value". `FreezeAction`'s own docstring says "hold output at
last non-frozen value while inhibit-active, plus hangover. The evaluator
carries the last output per channel."

Neither backend does that. `FreezeAction.gate` is `MuteAction.gate`, the Rust
core builds the same `InhibitGate` for `"mute" | "freeze"`, and both feed one
`muted` mask that zeroes the outputs. A frozen output goes to 0.

Why it matters now: a protocol cannot protect its feedback from an artifact.
A blink (100 uV, 0.3 s) drives a 4-7 Hz `band_envelope` to ~16 uV against ~4,
so a theta-down tone collapses to ~0.08 for half a second on every blink. An
artifact-labelled `flag()` freezes the reward's credit but the tone still
dips; `mute` and `freeze` both silence it. The standard neurofeedback
"artifact inhibit" suspends feedback where it was. `freeze` is that feature,
specified and never built.

## Fix

Make `freeze` do what the spec says, on both backends, bit-identically.

- While a `freeze` inhibit's gate is asserted (active, or within its release
  hangover), every continuous output channel (`kind = value`, e.g.
  `audio_gain`) holds the value it had at the last sample at which no freeze
  gate was asserted. Event outputs (e.g. `audio_chime`) do not fire while
  frozen, as under mute today.
- Precedence, per sample: a phase's `output_muted` and any asserted `mute`
  gate zero the output and win over a freeze. A sample that is frozen and not
  muted holds. The held value is the last value emitted while neither frozen
  nor muted... decide by reading the code which definition composes cleanly,
  state it in the SPEC, and test it: the requirement is that a freeze that
  begins during a mute does not later "hold" the mute's zero when the mute
  releases first, and that a mute during a freeze still silences.
- A freeze asserted before any un-frozen sample exists holds 0.
- Block scoping (`block.inhibits`) applies to freeze exactly as to mute.
- Taps: `muted` must mean "outputs zeroed" from now on, so a freeze no longer
  sets it. Add a tap `frozen` (bool, combined freeze gate) alongside it in
  `last_taps()` and the tap-key listing, on both backends. `inhibit/<name>`
  taps are unchanged. Hosts read `muted` to show an artifact indicator; say in
  the CHANGELOG that `freeze` now reports through `frozen`.
- `kind = "artifact"` on a freeze inhibit keeps its existing meaning for the
  reward (samples unobservable, dwell streak frozen); do not change how the
  artifact mask is computed, only confirm a `freeze` inhibit participates in
  it as a `mute` one does today and pin that with a test.
- No grammar change, no new primitive, no IR wire-version bump unless the IR
  JSON must carry something new (it should not: `action_kind` and
  `release_ms` are already there). If you find it must, STOP and report.
- Out of scope: an `attack`/onset-delay argument on `mute`/`freeze` (a
  separate proposal), hysteresis, anything in protocols.

## Tests (TDD; Python and Rust, plus parity)

1. A protocol whose `audio_gain` follows a derive, with `inhibit … action =
   freeze(release: 200 ms)`: when the inhibit trips, `output/audio_gain` stays
   exactly at its pre-trip value until the gate releases (active span + 200 ms),
   then resumes following. With `mute` in place of `freeze` it is 0 over the
   same span (existing behaviour, unchanged).
2. Chunk-size invariance: one chunk vs 5-sample chunks give identical output,
   including a freeze that straddles chunk boundaries.
3. Precedence: mute + freeze overlapping in each order; `output_muted` phase
   with a freeze.
4. Freeze from the first sample holds 0.
5. Event output does not fire while frozen.
6. Taps: `frozen` true and `muted` false during a freeze; both as today
   during a mute.
7. Artifact-kind freeze: the dwell streak is frozen as with artifact `flag()`.
8. Python-vs-Rust parity on all of the above (extend the existing parity
   suite's pattern; outputs identical to the tolerance that suite already uses).
9. Every existing test still passes; no shipped example or conformance
   fixture uses `freeze` expecting zeros (grep `freeze(` across `examples/`,
   `tests/`, `docs/`, conformance vectors) — if one does, STOP and report.

Mutation checks (report results): make freeze zero the output again → test 1
fails; drop the `frozen` tap → test 6 fails; break precedence → test 3 fails.

## Docs

SPEC §4.6 and the evaluator section: state the hold, the precedence rule and
the `frozen` tap precisely. PRIMITIVES.md / EMBEDDING.md / HOST-PLUGIN-BRIEF.md
wherever `muted` or `freeze` is described. CHANGELOG under Unreleased, as a
behaviour fix: "`freeze` now holds the output as specified; it previously
zeroed it like `mute`", with the `frozen` tap. Do not bump the version or
tag; a release is a separate step.

## Gates

The repo's own: read `.github/workflows/test.yml` and run what it runs
(Python suite, Rust `cargo test`, the Rust wheel build + parity tests,
linters/formatters it enforces), from a venv built inside the worktree.
