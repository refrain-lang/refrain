# IR-JSON — versioned wire contract

IR-JSON is the boundary between the Python front-end
(`parse` → `resolve` → `refrain.ir_json`) and the portable Rust core
(`refrain-core`). The Python evaluator is the single source of truth for
*authoring*; this format lets any conforming runtime evaluate a protocol
without depending on the Python parser or SciPy.

---

## 1. Overview and version

| Field | Value |
|---|---|
| Baseline version | `"0.1"` (emitted when a protocol uses no composite, staging, or seeding features) |
| Source constant | `IR_JSON_VERSION = "0.1"` in `src/refrain/ir_json.py` |
| Schemas | `src/refrain/schema/ir-json-v0.1.schema.json`, `ir-json-v0.2.schema.json`, `ir-json-v0.3.schema.json`, `ir-json-v0.4.schema.json`, `ir-json-v0.5.schema.json`, `ir-json-v0.6.schema.json`, `ir-json-v0.7.schema.json`, `ir-json-v0.8.schema.json`, `ir-json-v0.9.schema.json`, `ir-json-v0.10.schema.json` |

The emitter tags the wire object with the lowest version whose fields it
actually used, not a single fixed constant: `"0.1"` for most protocols,
rising to `"0.2"` for staged/composite-reward protocols, `"0.3"` for a
protocol with a control baseline-seed rule (§3.1 below), and `"0.4"` for a
protocol using autopilot or named reward checks (§3.2 below; schema at
`src/refrain/schema/ir-json-v0.4.schema.json`), `"0.5"` for a protocol
that declares typed feedback, binds a dwell/rearm output, or bakes complex FIR
taps (§3.3 below covers the last of the three), and `"0.6"` for a protocol
whose hold forgives a dip (§3.4 below), whose inhibit is labelled
`kind = "artifact"` (§3.5 below), whose seed rule carries a `scale` other
than `1.0` (§3.6 below), or whose block re-seeds a control at its boundary
(§3.7 below). `"0.7"` and `"0.8"` carry an artifact-labelled `flag()` and an
inhibit `exempt` list (`docs/SPEC.md` §4.6), `"0.9"` an inhibit whose
action is `hold` (§3.8 below), and `"0.10"` computed controls — a run-time
switch, or arithmetic on controls in a fixed argument slot — or a seed
`live_when` (§3.9 below). Versions are compared by
membership only, never as strings — `"0.10"` sorts before `"0.9"` as text. Each version's schema is a
superset of the previous one's fields. This document otherwise describes the
`"0.1"` shape; §3.1 through §3.7 cover the `"0.3"`, `"0.4"`, `"0.5"` and
`"0.6"` additions.

### Compatibility policy

- **Minor-compatible:** adding new optional top-level fields or new optional
  fields inside existing objects. Consumers MUST ignore unknown fields.
  The Rust core does this — its serde structs are not `deny_unknown_fields`.
- **Breaking (major version bump required):** changing a `node` discriminator
  value; removing or renaming a required field; changing the semantics of any
  coefficient field.

The schema root declares `"additionalProperties": true`, formalizing the
ignore-unknown-fields contract at the structural-validation level.

### Version enforcement

A runtime refuses at load any document whose `refrain_ir_version` is not in the
set it supports (`SUPPORTED_IR_VERSIONS`, `refrain-core/src/ir.rs`), with a
diagnostic naming the offending version. A document with no tag is treated as
`0.1`. This is what makes adding a new IR field safe: an old runtime cannot
silently ignore semantics it does not implement, because it will not load the
document at all.

The gate keys only on `refrain_ir_version`, not on which fields are present —
so this protection applies only to fields shipped under a version bump. A new
field carrying semantics that is added without bumping the version is silently
ignored by old runtimes exactly as §Compatibility policy describes; only
semantically-inert additions (fields an old runtime can safely disregard) may
ride an existing version.

---

## 2. Two host rules

These rules are enforced by the wire format and must not be violated.

### Rule 1 — sample rate is baked

Coefficients in IR-JSON are designed for the runtime sample rate the host
chooses, which may differ from `requires.sample_rate_chosen_hz`. For example,
a protocol that declares `sample_rate_chosen_hz: 2048` can be baked at 256 Hz
for an amp that streams at that rate; the realistic_smr fixture demonstrates
this exactly (`requires.sample_rate_chosen_hz = 2048`, `sample_rate_hz = 256`
in the baked fixture).

The protocol's `requires` block declares only a *minimum* (`sample_rate_min_hz`).
The host chooses any rate at or above that minimum, bakes the IR-JSON at that
chosen rate, and passes that same rate to the runtime constructor. Shipping a
mismatched rate silently mis-tunes every IIR/FIR filter.

### Rule 2 — the runtime channel layout is a host input, not the wire `channels`

Two channel lists exist and are easy to confuse:

- The IR-JSON **`channels`** field is the protocol's *required* (logical)
  channels. For `realistic_smr` this is `["Cz"]`. It is `ir.requires.channels`
  when the protocol declares one; a protocol may legally omit that declaration
  (a `placement` control substitutes its bound electrodes into the montage at
  resolve time, so the BrainBit `placement_*` protocols declare none at all),
  and the field then lists the electrodes the input montages name. Either way it
  is never empty — the schema pins it to `minItems: 1`. The `requires.channels`
  sub-field always echoes the declaration verbatim, so it *may* be empty; read
  top-level `channels` for the effective list.
- The **physical acquisition layout** the host passes to the runtime constructor
  (`Evaluator.live(..., channel_names=...)` / `RustEvaluator(ir_json,
  sample_rate_hz, channels)`) is the complete electrode set, *including reference
  electrodes*. A protocol that requires only `["Cz"]` but uses
  `referential(active: "Cz", reference: "linked_ears")` needs A1 and A2 present, so
  the host passes `["Cz", "A1", "A2"]`. Montages resolve electrode names against
  this *runtime* layout; passing only the protocol's logical channels causes a
  name-resolution failure.

The physical layout is **not** stored in the `.ir.json` wire object — it is a
runtime input. The conformance vectors record it separately in the `.io.json`
`channels` field (see `docs/CONFORMANCE.md`).

---

## 3. Top-level object

The keys below are emitted by `refrain.ir_json.ir_to_json_obj`. All are
present in the serialized output (verified against `realistic_smr.ir.json`):

| Key | JSON type | Meaning |
|---|---|---|
| `refrain_ir_version` | `"0.1"` \| `"0.2"` \| `"0.3"` \| `"0.4"` \| `"0.5"` \| `"0.6"` \| `"0.7"` \| `"0.8"` \| `"0.9"` \| `"0.10"` (string) | Wire-format version. Emitted by `_protocol_ir_version()` (`src/refrain/ir_json.py`) as the lowest version that represents the protocol: `"0.10"` when the document carries `computed_controls` or any seed carries a `live_when` (§3.9); else `"0.9"` when some inhibit's action is `hold` (§3.8); `"0.8"` / `"0.7"` for an inhibit `exempt` list / an artifact-labelled `flag()`; else `"0.6"` when any one of four things is true — some hold's `tolerance` bakes to **one or more samples** at this document's rate (a tolerance that rounds to zero forgives nothing, emits no field, and does not bump the version), some inhibit's `kind` is `"artifact"` (`"trained"` and unlabelled do not bump it), some seed rule's `scale` differs from `1.0` (an omitted `scale`, and an explicit `1.0`, do not), or some block's `reseed` is non-empty (an absent `reseed` emits no key and does not bump it) — else `"0.5"` for complex FIR taps, else `"0.4"` for autopilot/named-check features, else `"0.3"` for a control baseline-seed rule, else `"0.2"` for composite/staging features, else `"0.1"`. Runtimes accept `SUPPORTED_IR_VERSIONS`: `"0.1"` through `"0.10"`. |
| `name` | `string \| null` | Protocol name (`smr_cz_v1`, etc.). |
| `extends` | `string \| null` | Parent protocol name, if any. |
| `sample_rate_hz` | number | Baked runtime sample rate (host choice, ≥ `requires.sample_rate_min_hz`). |
| `channels` | array of string (non-empty) | Protocol's *required* channels, e.g. `["Cz"]` — `ir.requires.channels`, or the electrodes the montages name when the protocol declares none (see Rule 2). NOT the host's physical electrode layout (that is a runtime input). |
| `requires` | object | Hardware requirements block (`coupling`, `sample_rate_min_hz`, `sample_rate_chosen_hz`, `channels`, `impedance`, `markers`). Its `channels` echoes the author's declaration verbatim and may be empty; top-level `channels` is the effective list. |
| `meta` | object | Authoring metadata; values are `Expr` nodes (typically `string` or `array`). |
| `inputs` | object | Named `Input` objects, keyed by user name. |
| `derives` | object | Named `Derive` objects, keyed by user name. |
| `thresholds` | object | Named `Threshold` objects, keyed by user name. |
| `inhibits` | object | Named `Inhibit` objects, keyed by user name. |
| `reward` | object or null | Single `Reward` object (`continuous`/`event` exprs) or null. |
| `output` | object | Named `Expr` output bindings. **Declaration order is preserved** (insertion order = event-emission order). |
| `controls` | object | Named `ControlDecl` objects, keyed by bare control name. |
| `session` | object or null | `Session` with `phases` array, or null. |
| `computed_controls` | object (v0.10, only when non-empty) | Compiler-synthesised controls keyed `@0`, `@1`, ... — see §3.9. |
| `topological_order` | array of string | Evaluation order of all named nodes (canonical prefixed names, e.g. `control/smr_target_pct`, `input/raw`, `derive/smr_envelope`, `threshold/smr_t`). Drives derive evaluation in the runtime. |

**Order semantics:**
- `output` must be deserialized in wire order; the Rust core uses `IndexMap`
  to preserve it, and `eval_chunk` emits events in that same sequence.
- `topological_order` governs when each derive is evaluated relative to its
  upstream inputs and thresholds.

**Compile-time settings do not change the wire.** A compile with `settings`
(see [refrain-compiler.md](refrain-compiler.md)) emits the same shape: each set
control's `default` carries the setting (a `duration` setting as a `"s"` literal),
coefficients baked from it follow, and a set seeded control has no `seed` key.
A host cannot tell a setting from an authored default, and does not need to.

**Session length controls do not change the wire either.** A protocol whose phases
use `repeat { }` or a `duration` control (SPEC §4.10.1) compiles to the same flat
`session.phases` of literal `duration_ms` entries as one that writes every phase
out; the repeated phases arrive already numbered (`block1`, `rest1`, ...).

### 3.1 Control `seed` (v0.3)

An entry in `controls` may carry an optional `seed` object, present only
when the source protocol declared a `seed = percentile { ... }` rule on
that control (`docs/SPEC.md` §4.9.4). Presence of `seed` on any control is
what bumps `refrain_ir_version` to `"0.3"` for the whole document; a
protocol with no seeded controls never emits it and stays at `"0.1"` /
`"0.2"`.

```json
"controls": {
  "smr_target_pct": {
    "canonical_name": "control/smr_target_pct",
    "type_kind": "percent",
    "default": { "node": "number", "value": 70.0 },
    "live_tunable": true,
    "seed": {
      "statistic": "percentile",
      "from": "derive/smr_envelope",
      "window_samples": 30720,
      "target_pct": { "node": "number", "value": 70.0 }
    }
  }
}
```

| Field | JSON type | Meaning |
|---|---|---|
| `statistic` | `"percentile"` (string const) | The statistic used to derive the seeded value. v0.3's only value. |
| `from` | string | Canonical name of the source derive (e.g. `"derive/smr_envelope"`), already resolved — not the bare protocol-source name. |
| `window_samples` | integer, ≥ 1 | The trailing measurement window, baked to samples **at this document's `sample_rate_hz`** (top-level field), not at the resolver's `requires.sample_rate_chosen_hz`. Recompiling the same protocol at a different emitted rate produces a different `window_samples` for an unchanged source-level `window`. |
| `target_pct` | `Expr` (§4) | The percentile to measure — either a `number` node or a `control_ref` node targeting a sibling `percent`-kind control. |

A fifth key, `scale`, arrived in v0.6 and appears only when it differs from
`1.0` — see §3.6. A v0.3 seed object has exactly the four fields above.

A consumer that understands `"0.3"` measures `from`'s samples into a buffer of `window_samples` during warmup, and at the warmup→run boundary writes the `target_pct` percentile of that buffer into the control once, then holds it. A consumer that only understands `"0.1"`/`"0.2"` never sees a `"0.3"`-tagged document at all — SPEC §9.3's version gate refuses it at load, since silently ignoring `seed` would run the control unbaselined instead of failing loudly.

### 3.2 Autopilot (v0.4)

Three keys, each present only when the source protocol actually uses the
corresponding feature (the wire format's omit-when-unused idiom): a top-level
`autopilot` object (from `autopilot { }`, `docs/SPEC.md` §4.12), an
`autopilot` object inside a `controls.<name>` entry (from that control's
`autopilot = <strategy> { ... }` field, §4.9.5), and `check_names` inside a
`reward` (or `reward_bundles.<name>`) object (from naming checks with
`as "..."`, §4.7). A protocol using **any** of the three is tagged
`refrain_ir_version: "0.4"`; a protocol using none of them never emits them
and stays at whatever version its other features already put it at.

```json
"autopilot": {
  "evidence": "exploratory",
  "citation": [
    "Peniston & Kulkosky 1989, 1991 (protocol)",
    "Peak Mind practice team 2026: step sizes and target band adapted from Coherence Recorder guidance v1"
  ],
  "rationale": "Crossover is rare by nature; a 50-75% target would drive the ratio target to its floor. Tighten crossover first, one 0.05 step at a time.",
  "reviewed": null,
  "reward_target": [0.1, 0.35],
  "phases": ["deep1", "deep2"],
  "watch_samples": 30720,
  "between_moves_samples": 46080,
  "equipment_settle_samples": null,
  "tighten_first": ["crossover", "theta"],
  "guards": {
    "delta": { "max": 0.15, "say": "Slow activity rising; may be drifting toward sleep. Check alertness." },
    "emg":   { "max": 0.15, "say": "Muscle artifact; check jaw/neck tension or the electrode." }
  },
  "limiters": {}
}
```

| Field | JSON type | Meaning |
|---|---|---|
| `evidence` | string (closed enum) | `"established"` \| `"probable"` \| `"exploratory"` — the protocol library's `meta.evidence` tiers. |
| `citation` | array of string, non-empty | Always emitted as an array, even when the source declared a single string. |
| `rationale` | string | |
| `reviewed` | string \| null | |
| `reward_target` | `[number, number]` \| null | Fractions (0..1), not percents — `10%` in the source becomes `0.1` on the wire. |
| `phases` | array of string \| null | `null` means "use the built-in default" (every non-muted phase), not "no phases". |
| `watch_samples`, `between_moves_samples`, `equipment_settle_samples` | integer ≥ 1, or null | Durations baked to samples **at this document's `sample_rate_hz`**, the same rebaking discipline as `seed`'s `window_samples`. `null` means "use the engine's built-in default in real time," which is itself baked to samples against whatever rate the engine runs at — not a wire-carried number. |
| `tighten_first` | array of string | Empty array, not null, when the source omitted it. |
| `balance_margin` | number (fraction, 0..1), **optional key** | Emitted only when the source declares `balance_margin` (`10%` becomes `0.1`); absent otherwise, so every autopilot object written before the setting existed is byte-identical and keeps its `content_hash`. Advice-only: an engine that predates it ignores the key (the object is open) and never rebalances, which is the advice it always gave, so it bumps no `refrain_ir_version`. |
| `guards` | object, keyed by inhibit name | One entry per *declared* inhibit that has an explicit `guard { }` entry — an inhibit with no entry (using the built-in 15%/no-message default) has no key here at all; the advisor fills the default at runtime. |
| `limiters` | object, keyed by check name | One entry per declared `limiter { }` entry. `{}` when none are declared. |

A control's `autopilot` object (present only on a control that declared the
field and survived any `only_when` filtering — a dropped `only_when` branch
emits nothing for that control):

```json
"controls": {
  "crossover_target": {
    "canonical_name": "control/crossover_target",
    "type_kind": "number",
    "default": { "node": "number", "value": 0.6 },
    "live_tunable": true,
    "autopilot": {
      "strategy": "fixed_step",
      "fixes": "crossover",
      "higher_is": "harder",
      "apply": "auto",
      "limits": [0.5, 1.0],
      "round_to": 0.01,
      "decimals": 2,
      "say": "Crossover target",
      "between_moves_samples": null,
      "step": 0.05,
      "from": null,
      "window_samples": null,
      "percentile": null,
      "citation": []
    }
  }
}
```

| Field | JSON type | Meaning |
|---|---|---|
| `strategy` | string (closed enum) | `"fixed_step"` \| `"proportional_step"` \| `"rebaseline"` — the block kind. |
| `fixes` | string | The named reward check this knob addresses. |
| `higher_is` | string | `"harder"` \| `"easier"`. |
| `apply` | string | `"auto"` \| `"suggest"`. |
| `limits` | `[number, number]` | In the knob's own units. |
| `round_to` | number \| null | In the knob's own units. |
| `decimals` | integer ≥ 0 | Digits after the decimal point to display a value snapped to `round_to` — `2` when `round_to` is null (the display default), otherwise the number of digits after the point in `round_to` as written in decimal (`0.1` → `1`, `0.25` and `0.05` → `2`, `1` and `5` → `0`). Computed once at emit time so every consumer displays the same precision without reimplementing the formula. |
| `say` | string \| null | |
| `between_moves_samples` | integer ≥ 1, or null | A per-knob override of the protocol-wide `between_moves_samples`, baked the same way; `null` means "use the protocol-wide value (or its default)." |
| `step` | number \| null | Knob units for `fixed_step`; a fraction (0..1, not a percent) for `proportional_step`; `null` for `rebaseline`. |
| `from` | string \| null | `rebaseline` only: canonical derive name (e.g. `"derive/theta_envelope"`). |
| `window_samples` | integer ≥ 1, or null | `rebaseline` only, baked the same way as `seed.window_samples`. |
| `percentile` | number \| null | `rebaseline` only, 1–99. |
| `citation` | array of string | A source specific to this knob, distinct from the block-level `autopilot.citation`; empty array when the knob declares none of its own. |

`reward.check_names` (and identically, `reward_bundles.<name>.check_names`):
an array aligned with the dwell's condition indices — the same indices
`reward/condition[i]` (§7.8 of `SPEC.md`) already exposes — `null` for an
unnamed element, omitted entirely (not `[]`) when no element in the bundle is
named:

```json
"reward": {
  "event": { "...": "..." },
  "check_names": ["theta", "crossover"]
}
```

**Version gate.** `_protocol_ir_version()` returns `"0.4"` iff the protocol
declares a top-level `autopilot` object, any control's `autopilot` object, or
any `check_names` (top-level or in a reward bundle). `SUPPORTED_IR_VERSIONS`
in `refrain-core/src/ir.rs` includes `"0.4"`. A runtime built without
autopilot support refuses a `"0.4"`-tagged document at load (SPEC §9.3),
exactly as an older runtime refuses `"0.3"` — silently ignoring these fields
would run the protocol with no advisor at all rather than failing loudly.

A protocol using none of the three features keeps a byte-identical IR-JSON,
`content_hash`, and `refrain_ir_version` to what it emitted before autopilot
existed.

### 3.3 Complex FIR taps (v0.5)

Two coefficient fields inside a `coeffs` object: `fir_taps_re` and
`fir_taps_im`, the real and imaginary parts of a complex FIR's taps. They are
always present or absent together and always the same length — the v0.5 schema
enforces the pairing with `dependentRequired`, because a document carrying one
without the other would design a different filter than the emitter intended
and the only symptom would be a wrong envelope.

**`band_envelope(kind:)` does not bump the version.** `kind` (added in 0.27.0)
selects which filter Python designs, and the result is on the wire as
`fir_taps_re` / `fir_taps_im` like any other. A runtime needs no knowledge of
the argument and one that ignores it runs the identical filter, so there is no
dropped-key hazard for a version to guard — the opposite case from a hold's
`tolerance` or an inhibit's `exempt`, where ignoring the key runs a different
protocol. The argument appears in the call's `args` as a string literal only
when the source writes it; a protocol that does not emits what it always did.
A consumer that *re-derives* taps from `args` instead of reading `coeffs`
would be wrong for `kind: "weighted"`, as it already would be for any band or
latency it derived differently; no such consumer exists in this repository.

`band_envelope` is the only primitive that bakes them. The split into two real
arrays is not an encoding workaround looking for a better option: JSON has no
complex type, and the pair mirrors the runtime's own complex-signal layout
(parallel real/imaginary vectors, `refrain-core/src/dsp.rs`), so the core reads
them without a deinterleaving pass.

**Version gate.** Complex taps are one of three independent reasons a
protocol emits `"0.5"` — the others are a typed `feedback` declaration and a
dwell/rearm output binding — and `_protocol_ir_version()` returns `"0.5"` if
any of them applies. For this one the trigger is a stream expression calling a
primitive in `_COMPLEX_FIR_PRIMITIVES`. Riding the existing bump is correct
rather than lazy: all three shipped in the same unreleased version, so no
consumer is pinned to a v0.5 without these fields. They could not go in v0.4
regardless — its `Coeffs` definition sets
`"additionalProperties": false`, so a document carrying these fields does not
validate against v0.4 at all. `SUPPORTED_IR_VERSIONS` in
`refrain-core/src/ir.rs` includes `"0.5"`; an older core refuses a
`"0.5"`-tagged document at load rather than running the pipeline with the
stage's coefficients silently dropped.

A protocol using none of the three v0.5 features keeps a byte-identical
IR-JSON, `content_hash`, and `refrain_ir_version` to what it emitted before
v0.5 existed.

### 3.4 Hold dip tolerance (v0.6)

One coefficient field inside a `coeffs` object: `tolerance_samples`, the
dip-forgiveness window of a `dwell`, `dwell_rearm` or `hold_for`. A false run
no longer than this many samples leaves the hold's streak exactly where it
was instead of resetting it, so a momentary dip below threshold does not throw
away a hold the trainee had earned, and gated audio does not stutter. The
authored `tolerance` is a duration; the emitter bakes it to samples at the
session rate, the same way `dwell_samples` is baked, so the runtime never
converts milliseconds and the two engines cannot round differently.

**The field is emitted only when it is at least 1.** `tolerance_samples` is
not floored at 1 the way `dwell_samples` is: a tolerance too short to reach a
whole sample at the session rate forgives nothing, which is what it asked for,
and flooring it would invent forgiveness. The v0.6 schema states the same
thing as `"minimum": 1`.

**Version gate.** `_protocol_ir_version()` returns `"0.6"` when some hold's
*baked* `tolerance_samples` is at least 1 — behaviour at the session rate, not
syntax. The predicate asks the same `_bake_coeffs` call the emitter asks, so
the tag and the coefficient can never disagree about what a tolerance bakes
to. The consequence is worth stating plainly: `tolerance: 1 ms` is `"0.1"` at
256 Hz and `"0.6"` at 2000 Hz, because at the first rate it rounds to 0
samples and emits no field at all. Tagging that document `"0.6"` would get it
refused by a 0.5 engine in exchange for nothing.

The field could not ride v0.5: that schema's `Coeffs` definition sets
`"additionalProperties": false`, so a document carrying `tolerance_samples`
does not validate against v0.5 at all. `SUPPORTED_IR_VERSIONS` in
`refrain-core/src/ir.rs` includes `"0.6"`; an older core refuses a
`"0.6"`-tagged document at load rather than running a hold that forgives
nothing while the author believes it forgives a third of a second.

A protocol that declares no `tolerance`, or one whose tolerance bakes to zero
samples, keeps a byte-identical IR-JSON, `content_hash`, and
`refrain_ir_version` to what it emitted before v0.6 existed.

### 3.5 Inhibit kind (v0.6)

One string field on an `inhibits.<name>` object: `kind`, which says what sort
of thing the inhibit is watching for. `"artifact"` means "this is not the
trainee's brain" — muscle, a loose electrode, a swallow — and the time such a
gate mutes is time the engine could not read, so a hold's clock neither
advances nor resets across it. `"trained"` means the opposite: drifting toward
sleep is the thing the protocol trains against, so that time is scored, and
muting on it resets a hold exactly as it did before the label existed
(`docs/SPEC.md` §4.6).

```json
"inhibits": {
  "emg": {
    "canonical_name": "inhibit/emg",
    "metric": { "node": "call", "callee": "rectify", "args": [ "..." ] },
    "threshold": { "node": "call", "callee": "absolute", "args": [ "..." ] },
    "action_kind": "mute",
    "action_release_ms": 350.0,
    "final": false,
    "kind": "artifact"
  }
}
```

| Field | JSON type | Meaning |
|---|---|---|
| `kind` | `"artifact"` \| `"trained"` | What the inhibit watches for. The v0.6 schema states the closed pair as an `enum`. |

**The key is emitted only when the source declared it.** An unlabelled inhibit
has no `kind` key at all, rather than `"kind": null` — an unconditional null
would be a new key in every document in the corpus and would move every pinned
IR hash for a field that says nothing. Both labels are legal on an inhibit
whose action is `mute`, `freeze` or `hold` (v0.9, §3.8). On `flag`,
`"artifact"` is legal from v0.7 — it marks the samples unobservable without
gating the output — and `"trained"` is refused at resolve time, because a flag
neither gates the output nor changes scoring, so that label would do nothing.

**Version gate.** `_protocol_ir_version()` returns `"0.6"` when any inhibit's
`kind` is `"artifact"`. `"trained"` and an absent label do **not** bump the
version: both run identically on a 0.24 engine, and refusing such a document
at load would be a refusal for documentation. `"artifact"` is different —
the label changes what the engine scores, so an engine that dropped the key
would run a different protocol than the author wrote and the only symptom
would be a trainee losing earned hold time to their own jaw.

A protocol with no labelled inhibit, or one labelled only `"trained"`, keeps a
byte-identical IR-JSON, `content_hash`, and `refrain_ir_version` to what it
emitted before v0.6 existed.

### 3.6 Seed scale (v0.6)

One number field inside a `controls.<name>.seed` object: `scale`, a
dimensionless multiplier applied to the statistic's result before the control
is written. `target_pct = 50` with `scale = 3.0` reads as "three times this
person's warm-up median", which is what makes a per-person limit robust — a
percentile is its own trip rate, so a gate seeded at the 95th percentile of
warm-up trips on 5 % of warm-up by construction (`docs/SPEC.md` §4.9.4).

```json
"controls": {
  "emg_limit_uv": {
    "canonical_name": "control/emg_limit_uv",
    "type_kind": "voltage",
    "default": { "node": "number", "value": 12.0 },
    "seed": {
      "statistic": "percentile",
      "from": "derive/emg_envelope",
      "window_samples": 512,
      "target_pct": { "node": "number", "value": 50.0 },
      "scale": 3.0
    }
  }
}
```

| Field | JSON type | Meaning |
|---|---|---|
| `scale` | number, > 0 | Multiplier on the statistic's result. The v0.6 schema states the positivity as `"exclusiveMinimum": 0`; the resolver refuses a non-positive value outright, since `scale = 0` seeds a muscle limit at 0 µV and so mutes the whole session. |

**The key is emitted only when it differs from `1.0`.** An omitted `scale`
means 1.0, and an explicit `scale = 1.0` emits nothing either — multiplying by
one changes no value, so writing the default out longhand must not move the
document's bytes or its version. A consumer that understands this field
multiplies the percentile by `scale` and then clamps the product to the
control's declared `range_low`/`range_high`; a seed with no `scale` is written
through unclamped, which is what it has always done, and that asymmetry is
deliberate (`docs/SPEC.md` §4.9.4). Note that `range_low`/`range_high` were
already emitted on every control — v0.6 adds no key for them, it just gives
the runtime a reason to read them.

**Version gate.** `_protocol_ir_version()` returns `"0.6"` when any seed
rule's `scale` differs from `1.0`. An engine that dropped the key would seed
the control at the bare statistic, so a limit meant to sit at three times the
warm-up median would sit at the median itself and gate most of the session —
loudly wrong in the clinic and silent on the wire, which is exactly what the
version tag exists to prevent. `SUPPORTED_IR_VERSIONS` in
`refrain-core/src/ir.rs` includes `"0.6"`; an older core refuses the document
at load instead.

A protocol whose seeds declare no `scale` keeps a byte-identical IR-JSON,
`content_hash`, and `refrain_ir_version` to what it emitted before v0.6
existed.

### 3.7 Block reseed (v0.6)

Two array fields on a `blocks.<name>` object: `reseed`, the seeded controls
that re-measure themselves from a trailing window when this block goes active,
and `reseed_holds`, the hold sites a re-seed resets (`docs/SPEC.md` §4.13).

```json
"blocks": {
  "alpha_up": {
    "name": "alpha_up",
    "thresholds": ["alpha_t"],
    "reward": "alpha_reward",
    "output": ["audio_gain", "audio_chime"],
    "inhibits": [],
    "reseed": ["alpha_uv"],
    "reseed_holds": ["reward_bundle/alpha_reward"]
  }
}
```

| Field | JSON type | Meaning |
|---|---|---|
| `reseed` | array of string | Bare control names, in declaration order. Each names a control with a `seed` rule that survived dead-seed elimination; the resolver refuses anything else, so a consumer can look every entry up in `controls` and find a `seed` object there. |
| `reseed_holds` | array of string | The hold sites whose streak a re-seed restarts, sorted. Each entry is `"reward/event"` (the top-level reward event), `"reward_bundle/<name>"` (that bundle's event), or `"output/<channel>"` (a hold bound directly in that output channel). May be empty: a block that re-seeds a control no hold reads has nothing to reset. |

**Both keys are emitted together, and only when `reseed` is non-empty.** The
v0.6 schema states that with `dependentRequired`, in both directions. A block
with no `reseed` emits neither key, so every staged document written before
this field existed keeps its bytes, its `content_hash` and its version.

**Why the hold set travels on the wire instead of being recomputed.** The set
is the answer to a dependency walk — from the control, through the thresholds
it sets, to the hold conditions that read them — and the two engines must reset
*the same* holds or they diverge the first time a streak straddles a boundary.
Resolving it once, in the front end, is what makes that a wire fact rather than
a reimplementation each runtime gets a chance to get wrong. A consumer resets
the holds it is told to reset; it does not go looking for more.

**How far the walk reaches**, stated as reach rather than as a list of shapes,
because a list goes stale as the language grows. The set starts at the
re-seeded control and adds every threshold whose own level expression names
something already in it — transitively, since a threshold's level may itself be
a threshold, so a chain of any length is followed to its end. From there it
names each hold-bearing expression that reads anything in the set. It follows
nothing else: a control reaching a hold only through a derive is not in the
set; a site is a whole expression, so two holds in one reward event or one
output channel are reset together even if only one of them reads the control;
and the sites are the reward events and the output bindings, so a hold written
into a reward's `continuous` is not a site at all. Nothing in the library is
affected yet — the controls that derives read there carry no `seed`, so none of
them can be re-seeded — and `docs/SPEC.md` §4.13 states the same reach
normatively, with the one case that would bite first.

**Version gate.** `_protocol_ir_version()` returns `"0.6"` when any block's
`reseed` is non-empty. An engine that dropped the keys would run the whole
session on the warm-up value, so a protocol whose later blocks depend on
re-measuring would train against a threshold set from a state the trainee has
since left — and it would hold streaks banked against the old threshold across
the boundary. `SUPPORTED_IR_VERSIONS` in `refrain-core/src/ir.rs` includes
`"0.6"`; an older core refuses the document at load instead.

### 3.8 Hold action (v0.9)

No new field: a new value, `"hold"`, for an inhibit's existing `action_kind`,
with its release in the existing `action_release_ms`.

```json
"inhibits": {
  "blink": {
    "canonical_name": "inhibit/blink",
    "metric": { "node": "call", "callee": "rectify", "args": [ "..." ] },
    "threshold": { "node": "call", "callee": "absolute", "args": [ "..." ] },
    "action_kind": "hold",
    "action_release_ms": 200.0,
    "final": false
  }
}
```

While the gate is up (active, or within `action_release_ms` after) every
value output repeats the value it emitted at the most recent sample with no
`mute`/`freeze` and no `hold` gate up, instead of reading 0; event outputs do
not fire. `docs/SPEC.md` §4.6 has the precedence rules.

**Version gate.** `_protocol_ir_version()` returns `"0.9"` when any inhibit's
`action_kind` is `"hold"`, ahead of every other test. `action_kind` is a free
string in every schema, so a 0.8 document could carry the value byte for
byte; the version moves because no 0.8 engine runs it as written. A 0.28 Rust
core refuses the `"0.9"` tag at load, and handed the same document re-tagged
`"0.8"` it fails to construct the evaluator (`unsupported inhibit action
"hold"`). The v0.9 schema is a copy of v0.8's but for the version string.
Every protocol without a `hold` keeps a byte-identical IR-JSON and version.

### 3.9 Run-time switches (v0.10)

A `boolean` control is an on/off switch (`docs/SPEC.md` §4.9.6). The compiler
lowers every *control expression* that holds a switch conditional
(`guard ? limit : 1000000000 uV`) into a reference to a **computed control**.
Three things appear on the wire, all from `bench/protocols/switch_guard.refrain`
(golden vector `refrain-core/tests/fixtures/switch_guard.ir.json`):

**1. The slot** holds an ordinary `control_ref` whose `target` names the
computed control and whose `default` is the expression's value at the declared
defaults. An engine that already routes `set_control` to a `control_ref` slot
needs nothing new to bind it:

```json
"threshold": { "node": "call", "callee": "absolute", "args": [
  { "name": "value",
    "value": { "node": "control_ref", "target": "control/@3", "default": 12.0,
               "dims": { "time": 0, "voltage": 1 } } } ] }
```

**2. `computed_controls`**, top level, keyed by bare name in the emitter's
order of first appearance (derives, thresholds, inhibits — metric then
threshold —, the reward's continuous, event, components, the reward bundles,
then the outputs). Structurally identical expressions share one entry. Each
has `expr`, `default` (number) and `dims`. `expr` uses only `number`,
`control_ref` to a **declared** control (a computed control never reads
another — nested expressions are inlined), `binop` with `+ - * /`, and
`conditional` whose `cond` is a `control_ref` to a `boolean` control. Duration
literals arrive in milliseconds (`unit: "ms"`), the unit a duration control's
value is held in. A switch's `control_ref` carries `default` `1.0` (on) or
`0.0` (off).

```json
"computed_controls": {
  "@3": {
    "expr": {
      "node": "conditional",
      "cond": { "node": "control_ref", "target": "control/muscle_guard", "default": 1.0,
                "dims": { "time": 0, "voltage": 0 } },
      "then": { "node": "control_ref", "target": "control/emg_limit_uv", "default": 12.0,
                "dims": { "time": 0, "voltage": 1 } },
      "else": { "node": "number", "value": 1000000000.0,
                "dims": { "time": 0, "voltage": 1 }, "unit": "uV" },
      "stream_type": { "value_kind": "scalar",
                       "dimensions": { "time": 0, "voltage": 1 }, "vector_size": null }
    },
    "default": 12.0,
    "dims": { "time": 0, "voltage": 1 }
  }
}
```

**3. A seed `live_when`** (optional): when a failed (fail-closed) seed mutes
the output. A boolean expression built from `control_ref` to switches,
`conditional` and `bool` — `a AND x` is `a ? x : false`, `p OR q` is
`p ? true : q`, "not `a`" is `a ? false : true`. Absent means always, which is
every seed whose control has a reference outside a switch conditional:

```json
"seed": { "statistic": "percentile", "from": "derive/emg_envelope", "window_samples": 512,
          "target_pct": { "node": "number", "value": 50.0, "dims": { "time": 0, "voltage": 0 }, "unit": null },
          "scale": 3.0,
          "live_when": { "node": "control_ref", "target": "control/muscle_guard", "default": 1.0,
                         "dims": { "time": 0, "voltage": 0 } } }
```

**The switch itself** is an ordinary `controls` entry with `type_kind:
"boolean"`, a `bool` node default, null ranges:

```json
"muscle_guard": { "canonical_name": "control/muscle_guard", "type_kind": "boolean",
                  "dims": { "time": 0, "voltage": 0 },
                  "default": { "node": "bool", "value": true },
                  "range_low": null, "range_high": null, "log_scale": false,
                  "label": "Muscle guard", "live_tunable": true, "tune_strategy": null }
```

**Runtime contract.** Keep the current value of every declared control a
computed control or a `live_when` reads (a switch is 1.0/0.0). After applying a
declared control — host `set_control`, a seed firing, a block re-seed, an
applied advice — re-evaluate every computed control that reads it (a
conditional takes `then` when its `cond` is non-zero; a non-finite quotient is
0.0) and, if the value moved, apply it to the computed control's bound stages
through the same routing, in the same chunk, with no seed-latch disarm and no
advisor note. `set_control` on a `boolean` accepts exactly 1.0 or 0.0; on a
computed name (`@N`) it is an unknown-control error. Output is muted while any
seed latch has failed closed **and** its `live_when` (absent = true) evaluates
non-zero now.

**Arithmetic with no switch.** The same lowering applies to arithmetic
on controls in a fixed argument slot (`docs/SPEC.md` §4.9.7):
`bandpass(center: alpha_peak / 2, ...)`, `absolute(value: floor_uv * 2)`, a
reward `weight`. The slot is the same `control_ref` to `control/@N`, and the
entry's `expr` is a `binop` tree with no `conditional` in it — nothing an
engine that implements this section has not already met inside a switch's
branch, so the version stays `"0.10"` and a 0.31 core runs such a document
unchanged. (One exception: a 0.31 core reads a `coherence` band's edges as
`number` nodes only and refuses a `control_ref` there, computed or declared;
later cores read it at its `default`.) From `bench/protocols/micro_17_control_arith.refrain`:

```json
"computed_controls": {
  "@1": {
    "expr": {
      "node": "binop", "op": "/",
      "left":  { "node": "control_ref", "target": "control/alpha_peak", "default": 10.0,
                 "dims": { "time": -1, "voltage": 0 } },
      "right": { "node": "number", "value": 2.0, "dims": { "time": 0, "voltage": 0 }, "unit": null },
      "stream_type": { "value_kind": "scalar",
                       "dimensions": { "time": -1, "voltage": 0 }, "vector_size": null }
    },
    "default": 5.0,
    "dims": { "time": -1, "voltage": 0 }
  }
}
```

Where the slot is baked into coefficients — a filter's band — the `coeffs`
beside it are designed from the computed control's `default`, and the runtime
contract below changes nothing about that: re-evaluating `@1` after
`set_control("alpha_peak", ...)` routes a new value to a stage that has no
live binding for it, exactly as for a plain `center: alpha_peak`. A band moves
only when the document is compiled again.

**Version gate.** `_protocol_ir_version()` returns `"0.10"` ahead of every other
test when `computed_controls` is non-empty or some seed has a `live_when`. A
0.9 core refuses the tag at load; were it to load the document, it would read
`control/@3` as a constant at its default and never follow a switch flip. A
`boolean` control that nothing lowers (declared but unread) leaves the version
where it was. The v0.10 schema adds `computed_controls` (closed to the node
kinds above) and the seed's `live_when` to v0.9's.

---

## 4. The `Expr` tagged union

Every expression node is a JSON object with a `"node"` field that acts as the
discriminator. The Rust side deserializes this with `#[serde(tag = "node")]`
on the `Expr` enum.

The full list of variants, taken from the schema `$defs` and confirmed against
`src/refrain/ir_json.py` and `refrain-core/src/ir.rs`:

| `"node"` value | Required fields | Optional fields | Notes |
|---|---|---|---|
| `number` | `value` (number) | `dims`, `unit` | Numeric literal with dimensional annotation. |
| `string` | `value` (string) | — | String literal. |
| `bool` | `value` (boolean) | — | Boolean literal. |
| `stream_ref` | `target` (string) | `stream_type` | Reference to a named input or derive stream by canonical name (e.g. `"input/raw"`, `"derive/smr_envelope"`). |
| `threshold_ref` | `target` (string) | `stream_type` | Reference to a named threshold by canonical name (e.g. `"threshold/smr_t"`). |
| `control_ref` | `target` (string), `default` (number) | `dims` | Reference to a practitioner control. `target` is the canonical name (e.g. `"control/smr_target_pct"`); `default` is the value used until `set_control` arrives. Preserves the binding so the runtime can route live updates. |
| `reward_field` | `field_path` (string) | `stream_type` | Accesses a named field of the reward block (e.g. `"event.holds"`). |
| `call` | `callee` (string) | `args` (array of `Arg`), `coeffs` (`Coeffs` or null), `stream_type` | Primitive call. Each `Arg` has `name` (string or null) and `value` (Expr). `coeffs` is present when Python successfully baked coefficients at emit time. |
| `array` | `elements` (array of Expr) | — | Homogeneous array literal. |
| `tuple` | `elements` (array of Expr) | — | Heterogeneous tuple literal (e.g. frequency band `(12.0, 15.0)`). |
| `binop` | `op` (string), `left` (Expr), `right` (Expr) | `stream_type` | Binary operator. `op` is `"/"`, `"+"`, `"-"`, or `"*"`. |
| `conditional` | `cond` (Expr), `then` (Expr), `else` (Expr) | `stream_type` | Ternary conditional. The key is literally `"else"` in the JSON; the Rust field is renamed `els` due to keyword conflict. |
| `block` | `fields` (object: string → Expr) | `kind` (string or null) | Structured block used internally; `kind` names the block type. |

---

## 5. Baked-coefficient fields (`Coeffs`)

When a `call` node's primitive has precomputable coefficients, the emitter
instantiates the Python impl and reads its computed attributes, then includes
them as a `"coeffs"` object. This means Python owns filter *design* (via SciPy)
and the wire format carries the *designed* coefficients; the runtime only runs
the deterministic recurrence or convolution — it never reimplements SciPy.

All fields are optional; which are present depends on the primitive:

| Field | JSON type | Populated by |
|---|---|---|
| `sos` | array of `[number × 6]` rows | `bandpass` (biquad SOS cascade). Each row is `[b0, b1, b2, a0, a1, a2]`. |
| `fir_taps` | array of number | `hilbert` (FIR Hilbert transformer coefficients). |
| `fir_taps_re` | array of number | `band_envelope` (real part of the complex FIR taps). Paired with `fir_taps_im`; same length. **v0.5+.** |
| `fir_taps_im` | array of number | `band_envelope` (imaginary part of the complex FIR taps). Paired with `fir_taps_re`; same length. **v0.5+.** |
| `group_delay` | integer | `hilbert` (half the FIR length; used to compensate latency); `band_envelope` (the declared latency in samples). |
| `alpha` | number | `smooth` (exponential decay coefficient `α = dt / (τ + dt)`). |
| `dt` | number | `smooth` (sample period in seconds). |
| `window_samples` | integer | `percentile` (rolling window length in samples). |
| `lag_samples` | integer | `autocorr` (lag in samples). |
| `dwell_samples` | integer | `dwell` (minimum dwell duration in samples). |
| `rearm_samples` | integer | `dwell_rearm` (continuous false interval required before another cue, in samples). |
| `tolerance_samples` | integer | `dwell`, `dwell_rearm`, `hold_for` (dip-forgiveness window in samples). Emitted only when at least 1; see §3.4. **v0.6+.** |
| `nperseg` | integer | `coherence` (Welch segment length). |
| `noverlap` | integer | `coherence` (Welch segment overlap). |

The schema declares `"additionalProperties": false` on `Coeffs` — this is the
one object in the format that is closed to extension, so runtimes can rely on
the exact field set above.

---

## 6. Worked example

The following is an annotated excerpt of
`refrain-core/tests/fixtures/realistic_smr.ir.json`, showing the flow from a
montage input through a DSP derive carrying baked coefficients, a percentile
threshold, reward, and conditional output expressions.

```json
{
  "refrain_ir_version": "0.1",
  "name": "smr_cz_v1",
  "sample_rate_hz": 256.0,
  "channels": ["Cz"],              // electrodes to acquire, in channel-index order
                                   // (ir.requires.channels; falls back to the
                                   // electrodes the montages name — see below)
  ...

  // Physical montage: Cz re-referenced to linked ears (the host passes the
  // physical layout ["Cz","A1","A2"] to the runtime constructor — not shown here)
  "inputs": {
    "raw": {
      "canonical_name": "input/raw",
      "montage": {
        "node": "call",
        "callee": "referential",
        "args": [
          { "name": "active",    "value": { "node": "string", "value": "Cz" } },
          { "name": "reference", "value": { "node": "string", "value": "linked_ears" } }
        ]
      }
    }
  },

  // Derive: bandpass(12-15 Hz) → hilbert → magnitude → smooth
  // Each stage carries its baked coefficients
  "derives": {
    "smr_envelope": {
      "canonical_name": "derive/smr_envelope",
      "expression": {
        "node": "call", "callee": "smooth",
        "args": [
          { "name": null, "value": {
              "node": "call", "callee": "magnitude",
              "args": [{ "name": null, "value": {
                  "node": "call", "callee": "hilbert",
                  "args": [{ "name": null, "value": {
                      "node": "call", "callee": "bandpass",
                      "args": [
                        { "name": null,   "value": { "node": "stream_ref", "target": "input/raw" } },
                        { "name": "band", "value": { "node": "tuple", "elements": [
                            { "node": "number", "value": 12.0, "unit": "Hz" },
                            { "node": "number", "value": 15.0, "unit": "Hz" }
                        ]}},
                        { "name": "order","value": { "node": "number", "value": 4.0 } }
                      ],
                      "coeffs": { "sos": [[1.67e-6, 3.34e-6, 1.67e-6, 1.0, -1.819, 0.932], ...] }
                  }}],
                  "coeffs": { "fir_taps": [0.0, -0.00169, ...], "group_delay": 32 }
              }}]
          }},
          { "name": "tau", "value": { "node": "number", "value": 250.0, "unit": "ms" } }
        ],
        "coeffs": { "alpha": 0.015503562994591547 }
      },
      "upstream": ["input/raw"]
    }
  },

  // Threshold: rolling 70th-percentile over 2-minute window
  // target_pct is a control_ref — practitioner-tunable live
  "thresholds": {
    "smr_t": {
      "canonical_name": "threshold/smr_t",
      "signal": "derive/smr_envelope",
      "threshold_call": {
        "node": "call", "callee": "percentile",
        "args": [
          { "name": "target_pct", "value": {
              "node": "control_ref",
              "target": "control/smr_target_pct",
              "default": 70.0
          }},
          { "name": "window", "value": { "node": "number", "value": 2.0, "unit": "min" } }
        ],
        "coeffs": { "window_samples": 30720 }
      },
      "live_tunable": true
    }
  },

  // Reward: sigmoid continuous + dwell event (SMR up, theta/hbeta down)
  "reward": {
    "continuous": { "node": "call", "callee": "sigmoid", "args": [
      { "name": null, "value": {
          "node": "binop", "op": "/",
          "left":  { "node": "stream_ref",    "target": "derive/smr_envelope" },
          "right": { "node": "threshold_ref", "target": "threshold/smr_t" }
      }},
      { "name": "midpoint",  "value": { "node": "number", "value": 1.0 } },
      { "name": "steepness", "value": { "node": "number", "value": 3.0 } }
    ]},
    "event": { "node": "call", "callee": "dwell",
      "args": [{ "name": "condition", "value": { "node": "call", "callee": "all_of", ... } },
               { "name": "duration",  "value": { "node": "number", "value": 250.0, "unit": "ms" } }],
      "coeffs": { "dwell_samples": 64 }
    }
  },

  // Output: declaration order is preserved; the runtime emits events in this order
  "output": {
    "audio_chime": { "node": "reward_field", "field_path": "event" },
    "audio_gain":  { "node": "conditional", "cond": ..., "then": ..., "else": ... },
    "game_speed":  { "node": "conditional", "cond": ..., "then": ..., "else": ... }
  },

  // Topological order drives derive evaluation sequence
  "topological_order": [
    "control/smr_target_pct", "control/theta_target_pct",
    "input/raw",
    "derive/smr_envelope", "derive/theta_envelope", "derive/high_beta_envelope",
    "threshold/smr_t", "threshold/theta_t", "threshold/hbeta_t"
  ]
}
```

---

## 7. Validation pointers

- **Structural validation** — `src/refrain/schema/ir-json-v0.1.schema.json`
  (JSON Schema Draft 2020-12). Validates node shapes, required fields, and
  the closed `Coeffs` field set.

- **Behavioral validation** — `docs/CONFORMANCE.md` describes the golden-vector
  conformance suite: the set of `(IR-JSON, seeded input, reference outputs)`
  bundles that any runtime must reproduce.

See also `docs/REPRODUCIBILITY.md` for the CRED-nf reproducibility argument
built on top of this wire contract.
