# A `hold` inhibit action: suspend feedback at its last value

Date: 2026-11-30. Branch: `fix/freeze-holds-output` (to be renamed
`feat/hold-action`). Supersedes `2026-11-30-freeze-holds-output.md`, whose
premise was wrong: since 0.25.0 the SPEC deliberately defines `freeze` as
gating exactly like `mute` (PR #116), and a test pins it. `freeze` is NOT
changed by this work.

## Why

A protocol cannot protect its feedback from an artifact. A blink (100 uV,
0.3 s) drives a 4-7 Hz `band_envelope` to ~16 uV against ~4, so a theta-down
tone collapses to ~0.08 for half a second on every blink. An artifact-labelled
`flag()` freezes the reward's credit but the tone still dips; `mute` and
`freeze` silence it. The standard neurofeedback "artifact inhibit" suspends
feedback where it was. No action does that today.

Decision (project owner, 2026-11-30): add a new, separately named action
rather than reverse the 0.25.0 `freeze` decision a second time. Reasons: no
existing keyword changes meaning; anyone who followed the 0.25.0 guidance is
unaffected; and an engine that does not know the action REFUSES the protocol
instead of silently silencing where a newer engine holds.

## What to build

`action = hold(release: <duration>)` on an inhibit.

- While the hold gate is asserted (inhibit active, or within its release
  hangover — the same gate state machine as mute), every continuous output
  channel (`kind = value`, e.g. `audio_gain`) emits the value it emitted at
  the most recent sample where neither a mute nor a hold gate was asserted
  (0 if there is no such sample yet). Event outputs do not fire while held.
- Precedence per sample: a phase's `output_muted`, an inactive channel, or any
  asserted `mute`/`freeze` gate gives 0 and wins; otherwise an asserted hold
  gives the held value. A mute during a hold silences; a hold that outlasts a
  mute resumes the value from before both began, never the mute's zero.
- Block scoping (`block.inhibits`) applies as it does to mute.
- Taps: `muted` keeps its exact current meaning and values (mute | freeze
  gates). Add `held` (bool, combined hold gate). If adding an always-present
  tap forces committed golden fixtures to be regenerated, that is acceptable:
  regenerate them with the repo's own tool and say so; the diff must show only
  the new key.
- Reward: dwell eligibility and the advisor treat a held sample as they treat
  a muted one today (the combined gate), so scoring rules do not change. With
  `kind = "artifact"` a hold inhibit freezes the dwell streak exactly as an
  artifact `mute` or `flag` does; pin with a test.
- IR / wire format: `action_kind = "hold"` is a new value. Bump the IR wire
  version the way the project did for the artifact label (emit the new version
  ONLY when a protocol uses `hold`; everything else keeps its current
  version), so an older engine refuses a `hold` protocol with its existing
  unknown-version error rather than mis-running it. Verify, with a test, what
  an engine that does not know `hold` does when handed such IR.
- Editor subset: `hold` inhibits are out of subset unless adding them is
  trivial; refuse with a clear reason, as other out-of-subset shapes are.
- Rust and Python bit-identical; parity tests extended.

Out of scope: an `attack`/onset-delay argument on `mute` (separate proposal),
hysteresis, any change to `freeze`, any protocol file.

## Tests (TDD; both backends + parity)

1. Hold keeps `output/audio_gain` exactly at its pre-trip value for the active
   span plus the release, then resumes following. `mute`/`freeze` on the same
   input still give 0 (the existing `test_eval_mute_gating` cases untouched and
   passing).
2. Chunk-size invariance, including a hold straddling chunk boundaries.
3. Precedence: mute then hold, hold then mute, overlapping; `output_muted`
   phase with a hold; hold from the first sample gives 0.
4. Event output does not fire while held.
5. Taps: `held` true and `muted` false during a hold; unchanged during a mute.
6. Artifact-kind hold freezes the dwell streak.
7. Wire version: a `hold` protocol emits the bumped version; a protocol without
   `hold` emits what it did before, byte for byte; an engine pinned to the old
   maximum refuses the new IR.
8. Parity on all of the above.
9. Resolver: `hold` without `release`, or with a bad argument, fails with a
   clear message, like `mute`.

Mutation checks (report): make hold zero the output -> test 1 fails; drop the
`held` tap -> test 5 fails; let hold win over mute -> test 3 fails; emit the
old wire version for a hold protocol -> test 7 fails.

## Docs

SPEC §4.6 and §7.4 (action list, semantics, precedence, the `held` tap, the
wire version), PRIMITIVES.md, IR-JSON.md, EMBEDDING.md / HOST-PLUGIN-BRIEF.md /
RUST-CORE-HOST-BRIEF.md wherever actions or `muted` are described,
CONFORMANCE.md if actions are enumerated there. CHANGELOG under Unreleased as
a feature, stating plainly that `freeze` is unchanged. No version bump, no tag.

## Gates

What `.github/workflows/test.yml` runs: Python suite, `cargo test`, the Rust
wheel build + parity tests, and any enforced linters/formatters.
