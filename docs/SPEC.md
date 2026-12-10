# Refrain Language Reference

**Version:** v0.0 (strawman, revision 1)
**Status:** working draft, expected to change
**Companion docs:** [`CONCEPT.md`](./CONCEPT.md), [`TOUR.md`](./TOUR.md), [`PRIMITIVES.md`](./PRIMITIVES.md)

This document defines the Refrain language at a level intended to be precise enough for an implementer and complete enough for a peer reviewer. It is paired with the standard library reference (`PRIMITIVES.md`) and a tutorial (`TOUR.md`). Neither this document nor the language is final; both are first drafts.

**Revision history.** v0.0r1 reflects three design decisions resolved after the initial strawman: (1) every `derive` is fundamentally an expression, with `from + pipeline` as sugar for the linear case; (2) the `reward` block has a single shape with two optional expression-valued fields, `continuous` and `event`; (3) protocol composition has default semantics (child replaces parent for named blocks) plus explicit `amend`, `remove`, and `final` modifiers.

---

## 1. Introduction

Refrain is a declarative description language for biosignal training paradigms. A Refrain file describes, in full, what a training protocol does: required hardware, signal-source binding, signal-processing pipeline, threshold logic, inhibit gates, reward expression, output bindings, practitioner-tunable controls, and session structure. EEG neurofeedback is the most developed worked example; HRV coherence training uses the same structure.

A Refrain runtime parses a protocol file, type-checks it, validates the connected amplifier against its requirements, computes worst-case latency and resource budgets statically, and executes the protocol in real time. The language is hardware-agnostic by design; the runtime adapts.

### 1.1 Design principles

1. **The artifact is text.** Diffable, reviewable, citable, mergeable.
2. **Declarative pipeline + escape hatch.** Protocols compose curated primitives; novel research math is supported via typed custom primitives.
3. **Hardware-agnostic protocol, hardware-specific runtime.** Same file, different amps.
4. **Static guarantees.** Type-checking, resource budgets, hardware-capability validation happen at protocol load, not at runtime.
5. **CRED-nf alignment by construction.** Every CRED-nf item maps to a structural field.
6. **Composition by libraries, not language extension.** Protocol packs are versioned, importable, extensible.
7. **Expressions are universal.** Derives, reward fields, and output bindings are all expressions of the same kind, with stream arithmetic, primitive calls, and references composing freely.

---

## 2. Lexical syntax

### 2.1 Encoding

UTF-8.

### 2.2 Comments

```refrain
// line comment to end of line
/* block comment, may nest */
```

### 2.3 Identifiers

`[A-Za-z_][A-Za-z0-9_-]*`

Hyphens are permitted to support electrode-position tokens like `T3-T4` as identifiers. The grammar disambiguates from binary subtraction by context (binary `-` requires whitespace; identifier hyphens do not).

### 2.4 Strings

Double-quoted UTF-8 strings. Escape sequences: `\n`, `\t`, `\\`, `\"`, `\uXXXX`.

### 2.5 Numeric literals with units

```
0.01 Hz       250 ms       8 uV       2 min       95 %
```

The unit is part of the value's type. Operations between incompatible units are type errors. A unit is a whole word: it ends where the next character could not continue an identifier, so `50 s` is fifty seconds while `50` followed by a field named `scale` is the number fifty and a field named `scale`, on the same line or the next. A spelling that is not a unit, such as `5 seconds`, is a parse error. Recognized units in v0.0:

| Unit | Meaning | Notes |
|---|---|---|
| `Hz` | frequency | |
| `ms`, `s`, `min` | time | freely interconvertible |
| `uV` | microvolts | |
| `uV2` | microvolts squared | for power |
| `C` | degrees Celsius | the only temperature spelling — see below |
| `%` | dimensionless ratio (0–100) | |

Unit-less numbers are dimensionless scalars. Where one appears in a slot that is compared against a dimensioned signal — `sigmoid("<uV stream>", midpoint: 5.0)` — it is accepted and read as the signal's own unit, with a warning at resolve time naming what it was read as. A literal carrying the *wrong* unit is an error.

There is one surface unit per base dimension and no conversion between units of the same dimension, except time, where `ms`/`s`/`min` differ by a scale factor. Fahrenheit is therefore absent: Celsius and Fahrenheit differ by an offset as well as a scale, which an exponent vector cannot express. A host that displays Fahrenheit converts for display.

### 2.6 Boolean literals

`true`, `false`.

### 2.7 Whitespace

Spaces, tabs, and newlines are insignificant outside literals. Indentation has no semantic meaning.

---

## 3. Grammar (EBNF, draft)

```ebnf
file              = { import_decl } , protocol_decl ;

import_decl       = "import" , string_lit , [ "as" , identifier ] , ";" ;

protocol_decl     = "protocol" , string_lit ,
                    [ "extends" , protocol_ref ] ,
                    block ;

protocol_ref      = string_lit ;       (* "library/othmer/ilf_base@1.2" *)

block             = "{" , { statement } , "}" ;

statement         = section_block
                  | named_decl
                  | amend_decl
                  | remove_decl
                  | assignment ;

section_block     = section_keyword , block ;
section_keyword   = "meta" | "requires" | "reward"
                  | "output" | "controls" | "session" ;

named_decl        = decl_keyword , string_lit , block ;
decl_keyword      = "input" | "derive" | "threshold"
                  | "inhibit" | "custom" ;

amend_decl        = "amend" , ( section_keyword , block
                              | decl_keyword , string_lit , block ) ;

remove_decl       = "remove" , decl_keyword , string_lit , [ ";" ] ;

assignment        = identifier , "=" , expression , [ ";" ] ;

expression        = literal
                  | identifier
                  | reference
                  | call
                  | array
                  | block_expr
                  | binary_op
                  | conditional
                  | member_access ;

reference         = string_lit ;       (* names a sibling block *)

literal           = number , [ unit ]
                  | string_lit
                  | "true" | "false" ;

call              = identifier , "(" , [ arg_list ] , ")" ;
arg_list          = arg , { "," , arg } ;
arg               = expression | named_arg ;
named_arg         = identifier , ":" , expression ;

array             = "[" , [ expression , { "," , expression } ] , "]" ;

block_expr        = block ;            (* anonymous record *)

binary_op         = expression , op , expression ;
op                = "+" | "-" | "*" | "/"
                  | "==" | "!=" | "<" | ">" | "<=" | ">=" ;

conditional       = expression , "?" , expression , ":" , expression ;

member_access     = expression , "." , identifier ;
```

---

## 4. Protocol structure

A protocol is a top-level `protocol "name" { ... }` block, optionally with an `extends` clause. Inside it, sections appear in any order:

```refrain
protocol "othmer_ilf_t3t4_v1" {
  meta { ... }
  requires { ... }
  input "ilf" { ... }
  derive "band" { ... }
  derive "reward_signal" { ... }
  inhibit "emg" { ... }
  reward { ... }
  output { ... }
  controls { ... }
  session { ... }
}
```

### 4.1 `meta`

Metadata. Required fields: `version`, `evidence`, `description`. Optional fields cover author, citation, lineage, control protocol reference, indication, target population, safety monitoring, outcome measures, and the **sham strategies whitelist** for research-mode operation (§7.9).

```refrain
meta {
  version           = "1.0.0"
  evidence          = "established"   // how established the APPROACH is: "established" | "probable" | "exploratory"
  description       = "Othmer ILF training, T3-T4 bipolar"
  author            = "Peak Mind"
  citation          = "Othmer & Othmer 2009"
  population        = "adults_18_plus"
  indication        = "regulatory_dysfunction"
  control_ref       = "library/othmer/ilf_sham@1.0"
  outcome_measures  = ["BAI", "BDI-II", "subjective_arousal"]
  sham_strategies   = ["time_shifted_self", "phase_scrambled"]
}
```

The `meta` block carries all CRED-nf-aligned metadata. See §8.

#### `meta.sham_strategies`

A whitelist of chunk-transformer type names that are *methodologically valid* sham conditions for this protocol. Runtimes that support research mode (§7.9) MUST reject host attempts to use a sham type not in this list. An empty list or absent field means **no sham is permitted for this protocol** — strict by default, since sham appropriateness depends on what the protocol is training.

Permitted values are runtime-defined; the reference implementation accepts `"time_shifted_self"`, `"phase_scrambled"`, and `"yoked_replay"` (§7.9.2). Protocol authors choose which subset is methodologically appropriate for the training they describe; e.g., `phase_scrambled` is inappropriate for protocols that train phase-coherence features.

### 4.2 `requires`

Hardware requirements. The runtime validates these against the connected amplifier; failure is fail-fast at protocol load.

```refrain
requires {
  coupling     = "dc"           // "dc" | "ac"
  sample_rate  = ">= 256 Hz"    // comparison expression
  channels     = ["T3", "T4"]   // electrode positions required
  impedance    = "required"     // "required" | "preferred" | "not_required"
  markers      = "not_required"
}
```

The `channels` array may include bare placement-control names alongside string literals. Each placement name is expanded at resolve time to its bound channel(s): one channel for `active` placements, both legs for `bipolar` placements. The expanded channels are then validated against the connected device (see §4.9 `placement`).

```refrain
controls { site = placement { kind = "active"; default = "Cz"; allowed = ["Cz","C3","C4"] } }
requires { channels = [site] }   // expands to the bound channel at resolve time
```

### 4.3 `input`

Named input streams derived from the hardware's raw channels.

`montage` names one kind of **signal-source binding** — how a named input is
derived from those channels. `referential(...)`, `bipolar(...)`, and
`laplacian(...)` are EEG montages in the conventional sense. `passthrough()` is
the identity binding for a single-channel non-EEG source: an HRV tachogram, a
skin-conductance level, a temperature trace. The keyword is EEG-flavored for
historical reasons; the concept is not. Nothing about a `passthrough` input
requires an EEG amplifier.

```refrain
input "ilf" {
  montage = bipolar(plus: "T3", minus: "T4")
}

input "raw" {
  montage = referential(active: "Cz", reference: "linked_ears")
}
```

An input has a stream type derived from its montage:
- `bipolar(...)` → `stream<scalar uV>`
- `referential(active: "X", ...)` → `stream<scalar uV>`
- `referential(channels: [...], ...)` → `stream<vector uV>`
- `source_project(...)` → `stream<vector uV>`

Montage channel-name slots accept **placement-control names** (bare identifier, resolved to a concrete channel at resolve time) in addition to string literals. The bound concrete channel is substituted before IR-JSON emission, so the resolved IR is identical in shape to a hardcoded-site protocol.

```refrain
controls { site = placement { kind = "active"; default = "Cz"; allowed = ["Cz","C3","C4"] } }
input "raw" { montage = referential(active: site, reference: "linked_ears") }
```

For `bipolar` placements a paired montage form is also available:

```refrain
controls { site = placement { kind = "bipolar"; default = ("T3","T4"); allowed = [("T3","T4"),("C3","C4")] } }
input "raw" { montage = bipolar(pair: site) }  // expands to bipolar(plus: ..., minus: ...) at resolve time
```

### 4.4 `derive` — pipeline stages

A `derive` block declares a named pipeline stage. Two equivalent forms:

**Form 1: pipeline (sugar for the common case)**

```refrain
derive "smr_envelope" {
  from = "raw"
  pipeline = [
    bandpass(band: (12 Hz, 15 Hz), order: 4),
    hilbert(),
    magnitude(),
    smooth(tau: 250 ms),
  ]
}
```

The `from` field names the input stream. The `pipeline` field is a list of primitive calls applied left-to-right. Each primitive's first input is the previous stage's output (implicit threading).

**Form 2: formula (general case)**

```refrain
derive "asymmetry" {
  formula = ("left_alpha" - "right_alpha") / ("left_alpha" + "right_alpha")
}

derive "theta_minus_alpha" {
  formula = "theta_envelope" - "alpha_envelope"
}

derive "smr_envelope" {
  formula = smooth(
    magnitude(hilbert(bandpass("raw", band: (12 Hz, 15 Hz)))),
    tau: 250 ms
  )
}
```

The `formula` field is any expression of the appropriate type. Cross-stream arithmetic, multi-input primitive calls, and arbitrary nesting are all handled here.

**Both forms compile to the same IR** — an expression tree of typed primitive calls. The pipeline form desugars to nested calls. The two forms are mutually exclusive within a single `derive` (use one or the other).

#### Stream arithmetic

When stream operands appear in arithmetic or comparison expressions, the operation is **element-wise per sample**:

- `stream<T>` op `stream<T>` → `stream<T>` (units propagate)
- `stream<T>` op `T_literal` → `stream<T>` (broadcast)
- `stream<T1>` op `stream<T2>` → error if T1, T2 are unit-incompatible

Division of compatible-unit streams produces a dimensionless stream:

```refrain
"smr_envelope" / "smr_t"
// stream<scalar uV> / stream<scalar uV> -> stream<scalar dimensionless>
```

See PRIMITIVES.md "Stream arithmetic" for the full operator table.

#### Rate alignment

When two streams in a formula run at different rates, the compiler emits an error by default. To explicitly align rates, use `align_to`:

```refrain
derive "comparison" {
  formula = align_to("raw_envelope", target: "auto_ranged_signal")
            > "auto_ranged_signal"
}
```

This forces the protocol author to make rate decisions visible. Implicit interpolation is too easy to misuse silently. See PRIMITIVES.md "Rate alignment" for `align_to` semantics.

### 4.5 `threshold`

A dynamic or static threshold tracked over a stream. Threshold values become first-class references usable in conditions and reward expressions.

```refrain
threshold "smr_t" {
  signal       = "smr_envelope"
  type         = percentile(target_pct: 70, window: 2 min)
  live_tunable = true
}

threshold "high_beta_max" {
  signal = "high_beta_envelope"
  type   = absolute(8 uV)
}
```

Threshold types:
- `absolute(value)` — fixed
- `percentile(target_pct, window)` — adaptive percentile
- `dynamic(...)` — extensible point for future strategies

### 4.6 `inhibit`

Artifact and EMG gates. An inhibit produces a boolean stream; when true, the inhibit's `action` modifies reward delivery.

```refrain
inhibit "emg" {
  metric    = bandpower(input: "ilf", band: (50 Hz, 100 Hz), window: 100 ms)
  threshold = percentile(target_pct: 95, window: 2 min)
  action    = mute(release: 200 ms)
}
```

Actions:
- `mute(release: <duration>)` — gate reward to zero, with hangover
- `freeze(release: <duration>)` — gates output exactly as `mute` does (zero, with hangover); the engines do not hold the last value
- `hold(release: <duration>)` — suspend feedback where it was, with hangover: value outputs repeat their last ungated value and event outputs do not fire (see below). New in IR-JSON 0.9
- `flag()` — emit only; do not modify output. On its own this is a logging-only inhibit; with `kind = "artifact"` it pauses a hold without gating audio (see below)

#### `hold` — suspend feedback where it was

`mute` and `freeze` answer an artifact with silence. The standard neurofeedback artifact inhibit does something else: it stops the feedback moving, so a blink does not drag a tone down for half a second, and lets it go on from where it was. That is `hold`:

```refrain
inhibit "blink" {
  metric    = rectify("eog_envelope")
  threshold = absolute(blink_limit_uv)
  action    = hold(release: 200 ms)
  kind      = "artifact"
}
```

- **The gate is `mute`'s.** Asserted while the inhibit is active and for `release` after it clears.
- **While a hold gate is up**, every value output (`audio_gain`, any channel bound to a number) emits the value it emitted at the **most recent sample at which neither a `mute`/`freeze` gate nor a `hold` gate was up**. If there is no such sample yet, it emits 0. Event outputs do not fire while held: there is no event to repeat.
- **Zero wins.** A sample a `mute` or `freeze` gate is up on, a sample of an `output_muted` phase, and a channel outside the active block's `outputs` all read 0, hold or no hold.
- **Consequences of the rule, stated so no one has to derive them.** A mute during a hold silences. A hold that outlasts a mute resumes the value from before both began, never the mute's zero, because samples under a mute never update the held value. A silenced sample is different: an `output_muted` phase, or a channel outside the active block's `outputs`, has no gate up, so its samples do update the held value, to the 0 they emitted. A hold that trips inside a rest and runs past its end holds 0 until it releases, which is what the trainee was last hearing; likewise a channel that a block change switches on while a hold is up holds 0 until the hold releases, whatever it emitted before it was switched off.
- **The held value is per output channel and carried across chunks**, so it does not depend on how the host chunks input.
- **`release` is required** and must be a duration with a time unit; `hold` takes no other argument. (`mute` and `freeze` are more lenient for historical reasons; `hold` is new and does not inherit that.)
- **Block scoping** (`block.inhibits`) applies to `hold` exactly as to `mute`.
- **Taps.** `muted` keeps its meaning — a `mute` or `freeze` gate is up, every output reads 0 — and is false under a hold alone. The `held` tap (boolean, always present) is true while any hold gate is up. `inhibit/<name>` is unchanged.
- **Scoring does not change.** Wherever a muted sample counts as a failure today — a hold (`hold_for`/`dwell`/`dwell_rearm`) bound in `output { }`, the autopilot advisor's clean-sample count — a held sample counts the same way. `kind` reads exactly as it does on `mute`: `kind = "artifact"` makes held samples unobservable, so a hold's clock is held through them.
- **Wire version.** A protocol with any `hold` inhibit emits IR-JSON 0.9; every other protocol keeps the version it had. An engine that does not know `hold` refuses the document at load instead of running it with the action silently dropped or misread.

`freeze` is unchanged by all of this: it still gates exactly as `mute` does.

#### `kind` — what kind of inhibit this is

```refrain
inhibit "emg" {
  metric    = rectify("emg_envelope")
  threshold = absolute(emg_limit_uv)
  action    = mute(release: 350 ms)
  kind      = "artifact"
}
```

`kind` is optional and takes one of two values:

- `"artifact"` — the signal is unreadable right now. Muted time is unobservable, so a hold's clock is held through it, neither advancing nor resetting, exactly as a forgiven dip is held (§7.4). There is no length limit; the clock resumes when the gate clears.
- `"trained"` — the trainee is doing the thing this protocol trains away from. Failing it is the point, so it resets the clock. This is the behaviour an inhibit has had all along.

The distinction is clinical, not bookkeeping. A clench tells you nothing about the trainee's SMR, so scoring it is measurement error; rising delta under an alpha-theta protocol means the trainee is falling asleep, which is a real state worth scoring against them.

**Absence is not `"trained"`.** An inhibit with no `kind` behaves exactly as it does today — it resets a hold bound in `output { }`, and contributes nothing on the `reward { event = ... }` path — but it is recorded as *unlabelled* rather than asserted to be a trained condition, because most unlabelled inhibits are artifact gates nobody has labelled yet. A compiler **may** advise on an unlabelled inhibit; it **must not** refuse one. `print_cred_nf` (`refrain.ir_print`) names each inhibit's label as `artifact`, `trained` or `unlabelled`, which is where the count of still-unlabelled inhibits across a catalog is read from.

#### `action` and `kind` are independent

`action` decides what happens to the **audio**. `kind` decides how the sample is **scored**. They are two separate questions, and every combination means something:

| | `kind` absent | `kind = "artifact"` | `kind = "trained"` |
|---|---|---|---|
| `mute` / `freeze` | gate the output; the sample resets a hold bound in `output { }` | gate the output; the sample is unobservable, so a hold's clock is held | gate the output; the sample resets the clock, and says so |
| `hold` | hold the output at its last ungated value; the sample resets a hold bound in `output { }` | hold the output; the sample is unobservable, so a hold's clock is held | hold the output; the sample resets the clock, and says so |
| `flag()` | nothing at all — telemetry | **do not gate the output; the sample is unobservable, so a hold's clock is held** | *resolve-time error* |

The bold cell is the one a protocol reaches for when contamination makes a reading unreliable without making it unsafe to listen to. Alpha intruding on an SMR band is *brain* signal: it means "do not credit this sample", not "cut the tone". Muscle is the other case — an ungated tone tracking raw amplitude turns a jaw clench into a loud reward — so EMG stays a `mute` with `kind = "artifact"`: pause the clock **and** cut the audio.

Before v0.26 `kind` on a flag was a resolve-time error, on the reasoning that a flag gates nothing so the label could only be a silent no-op. That was true while the artifact mask was built solely from inhibits that gate output; it is no longer, and the two axes being tangled was the defect. `kind = "trained"` on a flag is still refused, and for the original reason: a trained label asserts the sample resets a hold, which is what an unlabelled inhibit already does, so on a flag — which changes neither the gate nor the scoring — it would be exactly the silent no-op the check was written to catch.

An artifact flag takes no `release`, and `flag()` still accepts no arguments. A release hangover exists to stop an audio gate chattering across its threshold; a flag has no audio gate, and a mask that dithers around the threshold costs a hold nothing, because freezing only pauses.

#### `exempt` — which channels an artifact label does not pause

The observability mask was, until IR-JSON 0.8, **one** array handed to every output channel and to the reward stage. That made a label a protocol-wide statement, and two consumers of the same contaminated sample can want opposite things:

- the **reward criterion** must not bank it — that is what the label is for;
- a **detector** bound in `output { }` should still fire on it, because a burst rising through an alpha intrusion is still a burst rising.

`exempt` names the output channels a given artifact label does **not** pause:

```
inhibit "alpha" {
  metric    = linear("alpha_envelope", midpoint: 0 uV, slope: 1)
  threshold = percentile(target_pct: 90, window: 2 min)
  action    = flag()
  kind      = "artifact"
  exempt    = ["audio_chime"]
}
```

Rules:

- **Absent means "pause everything"**, which is what every protocol written before 0.8 gets, and is the conservative reading: an artifact is an artifact whoever is listening. The list is therefore a **denylist**. An allowlist would silently stop pausing for any channel added later, which is the direction nobody notices.
- **`exempt` requires `kind = "artifact"`.** Nothing else pauses a hold clock, so elsewhere the field could only be a silent no-op. `[]` is refused too, because it is a second spelling of the default.
- **Every entry must name a channel the `output` block binds**, and that channel's binding must itself contain a `hold_for` / `dwell` / `dwell_rearm`. A channel bound to `reward.event` or `reward.continuous` carries no hold of its own — the reward stage ran before the output loop and takes the shared mask — so exempting it would do nothing, and is refused with that reason.
- **The reward stage is never exempt.** It is the consumer the label exists to protect; `exempt` addresses output channels only.
- **`exempt` frees the clock, never the audio.** Under a `mute` or `freeze` the channel is still gated while the gate is up; its streak simply advances behind a closed gate. Legal, and narrower than it looks.

A compiler **must** refuse each of the cases above rather than ignore the field: an `exempt` that is quietly dropped re-freezes exactly the detector the author declared should fire, which is the failure the field exists to fix. For the same reason an editor or round-trip tool that cannot represent `exempt` **must** report the protocol as out of its subset rather than re-render it without the field.

An unrecognised `kind` value is a resolve-time error — `_resolve_inhibit` has no unknown-field check, so an unvalidated spelling would be dropped in silence.

On the wire (IR-JSON), `kind` is emitted only when it was declared, and only `"artifact"` raises the document's version to 0.6: a `"trained"` label and an absent one run identically on an engine that has never heard of the field, so refusing those documents at load would be a refusal for documentation. An `"artifact"` label on a **flag** raises it to 0.7 instead, and is the only thing that does. That bump is not about a missing field — 0.6 can represent the pair perfectly — it is about a 0.6 engine reading the whole document and still running a different protocol, because it refuses the pair at resolve time and builds its artifact mask only from gating inhibits. It would leave a hold running through the samples the author declared unreadable. v0.7 is identical to v0.6 but for the version string, so that such an engine refuses the document rather than mis-scoring it.

### 4.7 `reward`

The reward block has a single shape with two optional expression-valued fields. At least one must be declared.

```refrain
reward {
  continuous = <expression producing stream<scalar>>      // optional
  event      = <expression producing event_stream>         // optional
  combine    = "all"                                       // optional; "all" | "any" (Mode 2a only)
}
```

The `combine` field is used with Mode 2a per-site replication (§4.9.1). It selects how the per-site reward conditions are joined — `"all"` (every site must fire) or `"any"` (any site firing is sufficient). Default is `"all"`. This field has no effect unless a `kind="set"` placement is bound into the protocol.

The reward block exposes:

- **`reward.continuous`** — `stream<scalar>`, the graded value. Output bindings clamp to [0, 1] for analog channels.
- **`reward.event`** — has two consumption modes:
  - direct binding to event-channel outputs (`audio_chime = reward.event`) — emits on rising edges of the underlying condition
  - `.holds` member access (`reward.event.holds`) — `stream<boolean>` indicating whether the dwell condition is currently satisfied

#### Named reward checks

A direct element of the reward dwell's `all_of([...])` / `any_of([...])` list
(or the single condition of a one-condition dwell, wrapped in a one-element
`all_of`) may carry a name, for the autopilot advisor (§7.10) to address it
by:

```refrain
reward {
  event = dwell(
    condition: all_of([
      above("theta_envelope", "theta_t")           as "theta",
      above("theta_alpha_ratio", crossover_target) as "crossover",
    ]),
    duration: 1000 ms
  )
}
```

- `as` is legal only on an element of a reward dwell condition list; anywhere
  else is a `ResolveError` (§6.7 V15).
- Names must be unique across the whole protocol: a name used in the
  top-level `reward { }` or in one named, block-selectable `reward "<name>" { }`
  bundle (staged protocols) cannot be used again in any other, because
  `fixes`, `limiter` and `tighten_first` address a check by name alone. An
  empty name (`as ""`) is rejected (§6.7 V15).
- Naming a check changes no expression node and no tap key —
  `reward/condition[i]` is unaffected; names are recorded separately as
  `reward.check_names`, a list aligned with the condition indices (`None` for
  an unnamed element). A protocol with no named checks omits the field
  entirely.
- Unnamed checks are addressed in advice as `check 0`, `check 1`, … (0-based,
  matching `reward/condition[i]`).
- Named checks cannot yet be combined with band fan-out (`bands { }`, §4.9.3)
  or per-site fan-out (a `placement { kind = "set" }` montage, §4.9.1) —
  replication would have to duplicate or rename the checks. The compiler
  refuses this at resolve time.
- See `docs/AUTOPILOT-AUTHORING.md` for when and how to use names.

#### Continuous-only (e.g., Othmer ILF)

```refrain
reward {
  continuous = sigmoid("reward_signal", midpoint: 0.5, steepness: 4)
}
```

#### Operant pattern (e.g., SMR/theta-beta)

The operant pattern is expressed via `dwell` as the event-producing expression:

```refrain
reward {
  event = dwell(
    condition: all_of([
      above("smr_envelope",       "smr_t"),
      below("theta_envelope",     "theta_t"),
      below("high_beta_envelope", "hbeta_t"),
    ]),
    duration: 250 ms
  )
  continuous = sigmoid("smr_envelope" / "smr_t",
                       midpoint: 1.0, steepness: 3)
}
```

Output-side gating is explicit and varies per protocol intent:

```refrain
output {
  audio_chime = reward.event                                   // chime on rising edge
  audio_gain  = reward.event.holds ? reward.continuous : 0     // gated continuous
}
```

#### Both (e.g., alpha-theta)

```refrain
reward {
  continuous = sigmoid("theta_envelope", midpoint: 8 uV, steepness: 0.5)
  event = dwell(
    condition: above("theta_envelope", "alpha_envelope"),
    duration: 1000 ms
  )
}
```

### 4.8 `output`

Bindings to person-facing modulation channels. Each binding is an expression that evaluates per step at the binding's declared rate.

```refrain
output {
  audio_gain      = 0.2 + 0.8 * reward.continuous
  video_clarity   = reward.continuous
  ambient_density = 0.4 + 0.6 * reward.continuous
  audio_chime     = reward.event   // discrete event channel
}
```

Standard output channels: `audio_gain`, `audio_chime`, `video_clarity`, `video_brightness`, `ambient_density`, `score_increment`. Custom channels can be declared in extensions (out of scope for v0.0).

### 4.9 `controls`

Practitioner-tunable parameters. Each control declares its type, range, default, and whether it can be mutated mid-session.

```refrain
controls {
  orf = frequency {
    range        = (0.0001 Hz, 0.5 Hz)
    default      = 0.01 Hz
    log          = true
    label        = "Optimal Reinforcement Frequency"
    live_tunable = true
  }
}
```

Control types: `frequency`, `duration`, `voltage`, `temperature`, `percent`, `number`, `enum`, `boolean` (a run-time on/off switch, §4.9.6), and `placement` (see below). Each value declared in `controls` is referenceable by name (e.g., `orf` in §4.4). `number` is a **unitless scalar** (dimensionless, value used as-is) — the right kind for relative weights and gains; prefer it over `percent` when the value is not actually a percentage (a host renders `percent` with a "%" unit, `number` with none).

#### `placement` control type

A categorical/dimensionless control for electrode site binding. Unlike numeric controls, a placement control is **resolved at deploy time** (not live-tunable mid-session); the resolved concrete channel is substituted into montage slots and `requires.channels` before IR-JSON emission. The wire format carries no placement control — the emitted IR is identical in shape to a hardcoded-site protocol.

Four `kind` values are supported:

| `kind` | Default shape | `allowed` element | Use case |
|--------|--------------|-------------------|----------|
| `"active"` | channel string | channel string | single-electrode site (Mode 1 & 3) |
| `"bipolar"` | 2-tuple `("plus","minus")` | 2-tuple | subtracted bipolar pair (Mode 1 & 3) |
| `"pair"` | 2-tuple `("a","b")` | 2-tuple | coherence pair — legs accessed via `.a`/`.b` (Mode 2) |
| `"set"` | list of channel strings | channel string | multi-site set for per-site replication (Mode 2a) |

**`kind="active"` and `kind="bipolar"` (Modes 1 & 3):**

```refrain
controls {
  site = placement {
    kind         = "active"            // "active" | "bipolar"
    default      = "Cz"               // active: a channel name; bipolar: a pair ("T3","T4")
    allowed      = ["Cz","C3","C4"]   // explicit allowlist; or "any" to permit all device channels
    label        = "Training site"    // optional, for the deploy UI
    live_tunable = false              // always false for placement (frozen per session)
    final        = false              // true → locked site; cannot be overridden (§11.4)
  }
}
```

**`kind="pair"` — coherence pairs (Mode 2):**

A coupled two-site pair whose two legs feed two separate inputs, for training the relationship between sites (e.g., inter-hemispheric coherence). The legs are accessed via `.a` and `.b` member access in montage channel slots.

```refrain
controls {
  coh = placement {
    kind    = "pair"
    default = ("F3","F4")
    allowed = [("F3","F4"), ("C3","C4")]
    label   = "Coherence pair"
  }
}
input "a" { montage = referential(active: coh.a, reference: "linked_ears") }
input "b" { montage = referential(active: coh.b, reference: "linked_ears") }
requires { channels = [coh] }   // expands to both legs at resolve time
```

`coh.a` resolves to the first element of the bound pair; `coh.b` to the second. The distinction is symmetric — there is no plus/minus polarity for coherence pairs. Binding:

```python
ir = resolve(parse(src), amp, bindings={"coh": ("C3","C4")})
```

`requires.channels = [coh]` expands to both legs. Each leg is validated against the device and against `allowed`. The `final` lock applies.

**`kind="set"` — multi-site set (Mode 2a):**

A set of N sites (N chosen at deploy time), used to replicate a single-site protocol across all bound sites via implicit fan-out (see §4.9.1 below).

```refrain
controls {
  sites = placement {
    kind    = "set"
    default = ["Cz"]
    allowed = ["C3","Cz","C4","Pz"]   // or "any"
    min     = 1                        // minimum set size (default 1)
    max     = 4                        // maximum set size (default: unbounded)
    label   = "Training sites"
  }
}
```

Binding:

```python
ir = resolve(parse(src), amp, bindings={"sites": ["C3","Cz","C4"]})
```

Validation: each member ∈ `allowed` ∩ device-capable; `min ≤ count ≤ max`.

**Common fields (all kinds):**
- `kind` (required): `"active"`, `"bipolar"`, `"pair"`, or `"set"`.
- `default` (required): the default site(s). Shape depends on `kind`. Must satisfy `allowed` and `min`/`max` constraints.
- `allowed`: explicit allowlist or `"any"`. For `active`/`set`, elements are channel strings; for `bipolar`/`pair`, elements are 2-tuples. For `active`/`set` it may also be a bare group name (see §4.9.2 `groups`); `bipolar`/`pair` allowlists must be written inline.
- `label`: optional display name for the deploy UI.
- `live_tunable`: must be `false` (or absent); placement is frozen per session.
- `final`: when `true`, the site is locked — `bindings` overrides are rejected, and child protocols cannot redeclare this control (§11.4).
- `min`, `max`: integer size bounds, `"set"` only.

Validation at resolve time (fail-fast, all kinds):
- Bound value must be in `allowed` (unless `"any"`).
- Bound channel(s) must be present on the connected device (`amp.has_channel`).
- For `"set"`: `min ≤ len(bound) ≤ max`.
- A `bindings` entry for a `final` placement control is a `ResolveError`.

**All placement kinds are omitted from the IR-JSON wire `controls` section**; IR-JSON schema version remains `0.1`.

#### 4.9.1 Mode 2a — per-site replication (implicit fan-out)

When a `kind="set"` placement is bound into an input montage channel slot, the resolver performs an **AST-level fan-out pre-pass** that rewrites the protocol to N per-site copies before resolution proceeds:

```refrain
controls { sites = placement { kind = "set"; default = ["Cz"]; allowed = ["C3","Cz","C4"]; min = 1; max = 3 } }
input "raw" { montage = referential(active: sites, reference: "linked_ears") }
derive "smr" { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
threshold "smr_t" { signal = "smr"; type = absolute(8 uV) }
reward {
  combine = "all"   // "all" (default) | "any"
  event = dwell(condition: above("smr","smr_t"), duration: 250 ms)
}
output { audio_chime = reward.event }
```

When bound to `["C3","Cz","C4"]`, this resolves to a flat IR with:
- Three inputs: `raw@C3`, `raw@Cz`, `raw@C4`, each with its own concrete montage.
- Three derives: `smr@C3`, `smr@Cz`, `smr@C4`.
- Three thresholds: `smr_t@C3`, `smr_t@Cz`, `smr_t@C4`.
- One combined reward: `dwell(condition: all_of([above("smr@C3","smr_t@C3"), above("smr@Cz","smr_t@Cz"), above("smr@C4","smr_t@C4")]), ...)`.

The fan-out computes the **per-site subgraph** as the transitive closure of derives, thresholds, and inhibits downstream of the set-bound input; only those entities are replicated. Entities that do not depend on the set-bound input (e.g., a fixed-channel inhibit) remain single.

**`reward.combine`** selects how per-site conditions are joined:
- `"all"` (default): `all_of([...])` — reward fires only when every site meets its condition.
- `"any"`: `any_of([...])` — reward fires when any site meets its condition.

**Scoping constraints (resolve-time errors):**
- A `reward.continuous` expression that depends on a per-site replicated stream raises `ResolveError`. Continuous reward over a replicated set requires vector aggregation (Mode 2b, deferred). A continuous reward that depends only on non-replicated streams is permitted.
- A derive that mixes a per-site stream with a non-replicated one (ambiguous replication boundary) raises `ResolveError`. The per-site subgraph boundary must be unambiguous.

**Canonical naming:** per-site entities are named `<name>@<site>` (e.g., `derive/smr@C3`). These names flow through to `last_taps()` and event keys, enabling per-site state observation in practitioner dashboards.

**Wire format:** the fan-out-unrolled IR uses only existing IR-JSON node types. The `sites` control is omitted from the wire (resolve-time-only); the emitted IR is shaped identically to a hand-written multi-site protocol. IR-JSON schema version remains `0.1`.

#### 4.9.2 `groups`

A `groups` block is a **top-level block** (a sibling of `controls`) that declares **named channel-name lists** which can be referenced from placement controls. Groups are resolve-time aliases — they expand to the same channel tuples as an inline list and never appear in the IR-JSON wire format.

#### Syntax

```refrain
groups {
  sensorimotor = ["C3","Cz","C4","CP3","CP4"]
  frontal      = ["F3","Fz","F4"]
}
```

Each entry is `<ident> = [ <string-lit>, ... ]`: a non-empty, duplicate-free list of channel-name string literals.

#### Reference sites

A group name may appear as a **bare identifier** in two positions:

1. **`allowed`** of an `active` or `set` placement control (`bipolar`/`pair` allowlists are 2-tuple lists and must be written inline):

   ```refrain
   controls {
     site = placement { kind = "active"; default = "Cz"; allowed = sensorimotor }
   }
   ```

2. **`default`** of a `set` placement control:

   ```refrain
   controls {
     sites = placement { kind = "set"; allowed = sensorimotor; default = sensorimotor; min = 1; max = 3 }
   }
   ```

A bare identifier in either position that does not name a declared group raises `ResolveError` (`"unknown group 'x'"`).

#### Validation

- **Empty group** — a `groups` entry with `[]` raises `ResolveError`.
- **Duplicate channel within a group** — listing the same channel string more than once raises `ResolveError`.
- **Name collision** — a group name equal to a control name raises `ResolveError` (both share the bare-identifier namespace in `allowed`/`default` value position).
- **Post-expansion checks** — the existing `allowed` and `min`/`max` validations run on the expanded value, so `default = <group>` whose size exceeds `max` is still rejected.

#### Composition

The `groups` block merges across `extends` using the same field-level merge as `controls`: child groups override parent same-named groups; unmentioned parent groups are inherited; the child may add new groups.

#### Wire invariant

Groups expand at resolve time. The IR-JSON wire format carries no `groups` key; `IR_JSON_VERSION` remains `0.1`. See also §4.9 `controls` for the placement control types that accept group references.

#### 4.9.3 `bands` — band-axis fan-out

A `bands` block is a **top-level block** (a sibling of `controls`/`groups`) that declares **named frequency bands** and drives a **second fan-out axis**: a band-parameterized subgraph is replicated once per band, analogous to per-site replication (§4.9.1).

```refrain
bands {
  theta = (4 Hz, 8 Hz)
  alpha = (8 Hz, 12 Hz)
  smr   = (12 Hz, 15 Hz)
}
derive "env" { from = "raw"; pipeline = [ bandpass(band: bands, order: 4), hilbert(), magnitude() ] }
```

Each entry is `<ident> = (low Hz, high Hz)`: a frequency 2-tuple with `low < high`. The bare NameRef `bands` in a `bandpass(band: bands)` slot marks the **band-axis seed**. The resolver replicates that derive and its forward closure (derive/threshold/inhibit) once per band, substituting the band's concrete tuple into `bandpass(band:)` and naming copies `<name>@<band>`. Upstream entities the seed merely *consumes* (e.g. the shared input) are not replicated.

**Composition with per-site fan-out (the cross product).** Band fan-out runs *before* the per-site pass. When a protocol declares both a `bands` block and a `kind="set"` placement bound into the shared input, the band copies are then per-site replicated, yielding the **band × channel cross product** `<name>@<band>@<site>` (e.g. 10 bands × {C3, C4} = 20 envelopes). Inhibits participate in both axes.

**Validation:** a band value must be a frequency 2-tuple with `low < high`; a band name colliding with a control name raises `ResolveError`.

**Wire invariant:** front-end only — the fanned IR uses existing node types; the `bands` block is resolve-time-only and omitted from the wire. `IR_JSON_VERSION` unchanged.

#### 4.9.4 `seed` — control baseline seeding

A control field, not a top-level block — unrelated to the band-axis "seed" reference in §4.9.3 above (same word, different feature). `seed` lets a control derive its initial value from the person's own signal instead of a fixed `default`, the "set the threshold from the first two minutes of baseline" pattern:

```refrain
controls {
  smr_target_pct = percent {
    default      = 70
    live_tunable = true
    seed = percentile {
      from        = "smr_envelope"   // a declared derive, by bare name
      window      = 120 s            // trailing window measured during warmup
      target_pct  = 70                // number literal, or a `percent` control_ref
    }
  }
}
```

A `scale` multiplies the statistic before it is written, so a limit can be set
at a multiple of the person's own baseline rather than at a percentile of it:

```refrain
controls {
  emg_limit_uv = voltage {
    default = 12 uV
    label   = "Muscle limit (seeded at warm-up)"
    seed = percentile {
      from       = "emg_envelope"   // an AMPLITUDE in uV — see the warning below
      window     = 60 s
      scale      = 3.0               // ...times three
      target_pct = 50                // the median
    }
  }
}
```

**The signal `from` names must already be in the control's units.** `scale`
multiplies whatever the statistic measured, and a median commutes with a square
root, so seeding a microvolt limit from a band *power* (µV²) makes `scale = 3.0`
mean three times the median power — the same gate as **1.73 times the median
amplitude**, not three times it. Put a `sqrt()` stage between a `bandpower`
derive and the seed, as `bench/protocols/seed_scale_emg.refrain` and
`bench/protocols/micro_15_artifact_gate.refrain` both do, so the multiplier
means what it reads as. Nothing in the compiler catches this for you: the
dimension mismatch between a `voltage` control and a µV² metric is not
currently an error.

**Statistic is the block kind.** `seed = <statistic> { ... }` — the block's typed name names the statistic. v1 supports only `percentile`; an unrecognized statistic is a `ResolveError`. The fields inside the block belong to that statistic (`percentile` takes `from`/`window`/`target_pct`, plus the optional `scale`); a future statistic would define its own field set under its own block kind.

**Fields (`percentile`):**
- `from` (required): a quoted derive name — the signal the percentile is measured over. Must name a derive declared elsewhere in the protocol.
- `window` (required): a duration literal (`ms`/`s`/`min`) — the trailing window, in real time, the statistic is measured over. Rate-independent; baked to samples at emit time (below).
- `target_pct` (required): the percentile to measure — either a number literal or a `control_ref` to a sibling `percent` control (so the practitioner can tune *which* percentile seeds the value, not just the value itself).
- `scale` (optional, default `1.0`): a dimensionless multiplier applied to the statistic's result before the control is written. A fixed number literal with no unit — not control-bindable, since a value written once at the warmup→run edge could only be retuned before it had any effect or after it was too late to have one. `scale` at or below zero is a `ResolveError` (below).

**Reading `scale`: three times the warm-up median.** `target_pct = 50; scale = 3.0` reads as "three times this person's warm-up median", and that combination — not a high percentile — is what a per-person limit wants. A percentile *is* its own trip rate: a gate seeded at the 95th percentile of warm-up is tripping on 5 % of warm-up by construction, and if the warm-up contains any of the thing being guarded against (a clench, a jaw set), the percentile rises with it and the limit never fires at all. The median ignores a few clenches, and the multiplier puts the limit clearly above normal activity instead of inside its upper tail. `bench/protocols/seed_scale_emg.refrain` is the worked form: a muscle limit set from the trainee's own warm-up rather than a fixed voltage that is a hair trigger on one person and silent on the next.

**Resolve-time guarantees:**
- **Real derive.** `from` is validated against the resolved derive set; a name that doesn't resolve is a `ResolveError`, not a silent no-op.
- **Known fields only.** A field the statistic does not define is a `ResolveError` that names it and lists the fields allowed. It is not skipped: a misspelled `scale` that resolved anyway would leave the multiplier at its default of `1.0`, and a limit meant to sit at three times the warm-up median would sit on the median.
- **`target_pct` typing.** A number literal is accepted if it is bare or written with `%`; a literal in any other unit (`50 s`) is a `ResolveError`. A `control_ref` is accepted only if it targets a control declared `percent` — binding it to any other control kind is a `ResolveError`.
- **`scale` is a positive, dimensionless literal.** A non-number (including a control reference), a number carrying a unit, and any value at or below zero are each a `ResolveError`. Zero is not clamped to something harmless: `scale = 0` seeds a muscle limit at 0 µV, which makes its inhibit mute the whole session, and a negative multiplier lands on the control's range floor and reads as a working protocol while gating nothing the author asked for.
- **Warmup fits.** If the protocol's first session phase is a timed, output-muted warmup (not `mode = "open"`), `window` must fit inside that phase's duration. A seed whose window can never fill is refused at compile time, not discovered fail-closed at runtime. This is normative and it is strict: a seeded control is only usable in a protocol that opens with a timed, output-muted phase long enough to hold its whole measurement window.
- **Dead-seed elimination.** If the seeded control is never referenced anywhere in the resolved pipeline (derives, thresholds, inhibits, reward, output), the seed is dropped rather than attached — an unused control's seed rule would just be dead weight on the wire. A reference inside either branch of a switch conditional (§4.9.6) *is* a reference, in both switch positions, so such a seed is always attached; when every reference sits under a switch, the seed carries a `live_when` instead (below).

**Runtime semantics (informative; full behavior in `docs/EMBEDDING.md`'s `seed_report()` section):** during warmup the engine measures `from`'s samples into a trailing buffer sized to `window`; at the warmup→run edge it computes the `target_pct` percentile of that buffer, multiplies it by `scale`, and writes the control exactly once, then holds. A practitioner who calls `set_control` on the seeded control before it fires disarms the seed for the rest of the session instead of racing it. A staged protocol may ask for a seeded control to be re-measured again at a block boundary, instead of holding the warm-up value for the whole session — see `reseed` in §4.13, and read its "off unless declared" paragraph before turning it on.

**Run-time semantics of a re-seed (normative).** A block that declares `reseed` (§4.13) re-measures the named controls when it goes active. Everything below applies only to a control some block names; a seeded control no block re-seeds behaves exactly as it did before this field existed, including what its `seed_report()` says.

- **The buffer keeps filling after the warm-up seed fires.** For a re-seeding control only, the engine goes on measuring `from`'s samples into the same trailing buffer, sized to the same `window`, using the same statistic. Nothing new is computed: a re-seed is the warm-up measurement taken again, later.
- **Ingestion is frozen while output is muted.** A mid-session output-muted rest contributes no samples however long it runs, which is the rule the compile-time window check in §4.13 is built on. The warm-up is not frozen — refrain's freeze is `output_muted` and not the first phase — but its samples are spent on the warm-up seed.
- **Ingestion is frozen on samples an artifact gate says the engine could not read.** A sample masked by an inhibit declared `kind = "artifact"` (§4.6) is dropped from the window and does not count towards it: an EMG-contaminated sample would push a threshold up at exactly the moment it must not. A sample muted by an inhibit with no `kind` is one the engine read and scored against the trainee, so it stays in the baseline. The asymmetry is the same one the hold paths make (§7.4).
- **The window means "since this control was last measured".** A freshness counter restarts whenever the engine **measures** the control — the warm-up seed and every re-seed that fires — and the re-seed fires only once that counter reaches the window. A write that is not a measurement does not restart it: a host `set_control` or an `apply_advice` with `by = "autopilot"` moves the value without resetting the count, which is why this bullet says *measures* and not *writes*. Buffer length alone would not do: the buffer is a trailing ring that never shrinks, so after the warm-up seed it already holds a full window of samples the warm-up seed spent. A warm-up seed that fails closed writes nothing, so its samples do stay countable — in a session whose output that same failure has muted for the rest of its life.
- **A window that has not filled keeps the value the control is running, and records the miss.** Deliberately asymmetric with warm-up seeding, which fails closed: at a re-seed there is a known-good value — the one the whole session has been trained against — so ending the session is not proportionate. The attempt appears in the control's seeding history with `status: "insufficient_samples"` and no new value, and the samples already in the buffer are not discarded, so a later entry into the same block can fire.
- **A block entered twice re-seeds twice**, once per entry, and never more than once per entry. The fire is marked per phase occurrence rather than by elapsed phase time, because a host may freeze the phase clock (§7.1) at the start of a re-seeding phase and elapsed time then stands still.
- **A practitioner's write wins, permanently, and it has two doors.** A `set_control` on a re-seeding control disarms its seeding for the rest of the session, before or after the warm-up seed has fired, and the control's status becomes `disarmed_by_host`. So does **advice the practitioner accepts** — `apply_advice(id, by = "practitioner")` (§7.10) — because the practitioner did not type that number but did take responsibility for it, and a protocol with an advisor is exactly the kind that re-seeds. If the practitioner moved a threshold by hand during block one, by either door, block three does not take it back. For a control no block re-seeds, `set_control`'s disarm is pre-fire only and accepted advice disarms nothing, exactly as both have always been.
- **The autopilot applying its own advice does not disarm it.** `apply_advice(id, by = "autopilot")` writes the value and leaves the re-seeding armed, so the next boundary re-measures and the advisor resumes from the new baseline. The asymmetry is deliberate: nobody took responsibility for an automatic apply, and between two automatic mechanisms a fresh measurement of the person is more authoritative than an inference drawn from reward rate. An advisor whose suggestion is overwritten by a re-seed has lost nothing it knew.
- **The downstream holds restart only when a value is actually written.** Which holds those are is resolved at compile time and carried on the wire (§4.13); a boundary that kept the old value changed nothing a streak was measured against, so it restarts nothing.
- **A re-seeded value is scaled and clamped by the same rules as a warm-up seed** (`scale`, and the clamp that comes with a `scale` other than 1.0), and is live for the chunk the boundary falls in — not one chunk later.
- **A warm-up seed that failed closed is terminal.** If the warm-up measurement did not complete, that control is finished for the session: `status` stays `insufficient_samples` and is never overwritten, no boundary re-measures the control, and the engine stops measuring into its buffer — nothing will ever read it. This is normative, and it is what keeps `status` the single thing a host can read to explain the silence. Without it the buffer would refill from the first clean block, the next boundary would write a real value and flip `status` to `seeded`, and the report would say everything was fine while every output channel stayed muted for the rest of the session. The skipped boundary is **not** recorded in the control's history: `history` records seeding events, and a control in this state has none left. Note the failure does not need a truncated or skipped warm-up to happen — the window counts *finite* samples, so a full-length warm-up with an electrode off for part of it fails exactly the same way.
- **A resumed session starts its re-seed buffers empty.** `export_state()` / `seed_state` (`docs/EMBEDDING.md`'s cross-session state section) carries the adaptive trackers behind `percentile` and `auto_range`; it does not carry a re-seed buffer. The first re-seed of a resumed session therefore measures that session's own signal, and comes up short if the block boundary arrives before the window has filled.

`bench/protocols/reseed_staged.refrain` is the worked form, and the golden vector: a threshold seeded at 2 µV from the warm-up, re-measured at 5 µV when the second block goes active, with the reward streak restarting at the boundary so the trainee's next chime is earned against the new number. `tests/test_eval_reseed.py` pins each rule above on both engines.

**A seed that does not complete mutes the output for the rest of the session.** This is normative. If the buffer has not been filled with `window` finite samples by the run edge — a warm-up cut short, an early advance, a skipped warm-up — the seed fails closed: the control keeps its declared `default` **and** every output channel is muted for the remainder of the session. A trainee whose warm-up got cut short hears nothing at all for the whole run; there is no degrade-to-default path. For a control some block re-seeds, that failure is terminal in the sense above: no later boundary re-measures it, so the status keeps explaining the silence instead of being overwritten by a measurement nobody can hear the effect of. Pinned on both engines by `tests/test_eval_seed_scale.py::test_a_warm_up_seed_that_cannot_fill_its_window_still_fails_closed`. The rule is defensible for a reward threshold and considerably more consequential for a seeded *inhibit* level, which a practitioner might reasonably expect to fall back to a fixed limit; whether fail-closed stays the right policy there is a protocol-library question, not an engine one.

**A failed seed mutes only while its control is read (normative, IR-JSON 0.10).** A control is *read* unless every reference to it in the resolved protocol sits in the untaken branch of a switch conditional (§4.9.6). The resolver bakes that once, as an optional `live_when` on the seed: a boolean expression over the switches (`guard`, or "not `guard`", and their conjunctions and disjunctions for nested and repeated references), omitted when the control has any reference outside a switch conditional — which is every protocol without one. The engines mute while *any* latch has failed closed **and** its `live_when` holds now (absent = always). So a guard that is switched off does not silence the session when its seed cannot complete; switching it on mid-session after such a failure mutes from that chunk on, and switching it off again releases the mute. Everything else about the seed is unchanged by the switch position: it ingests during warm-up, fires, writes its control and reports in `seed_report()` whether or not the switch is on, so a guard switched on after a normal warm-up starts from its measured base level, and `status` stays `insufficient_samples` after a failure whatever the switch does.

**The range clamp attaches to `scale`, not to seeding.** A seeded value is clamped to the control's declared `range` **only when `scale != 1.0`**: the multiplier is the thing that can push a value far outside what the protocol declared as sane, so it brings the bound with it. A seed with no multiplier is written through unclamped, which is what it has always done — adding a clamp there would move the seeded value, and therefore the reward behaviour, of a protocol that declared nothing new. Both halves are pinned in `tests/test_eval_seed_scale.py`. A `range` bound the protocol omitted, or bound to another control, is not a bound the clamp can use, and that side does not clamp.

**Wire format.** A seeded control's IR-JSON carries a `seed` object (`statistic`/`from`/`window_samples`/`target_pct`, plus `scale` when it differs from `1.0`) under `controls.<name>`; `window_samples` is `window` baked to samples **at the emitted `sample_rate_hz`**, not the resolver's chosen rate — the same rebaking discipline as every other rate-dependent coefficient. A protocol using `seed` is tagged `refrain_ir_version: "0.3"`, rising to `"0.6"` when any seed rule carries a `scale` other than `1.0` — an engine that dropped the key would seed the control at the bare statistic, so a limit meant to sit at three times the warm-up median would sit at the median itself and gate most of the session. See `docs/IR-JSON.md`.

**§9.3 is now enforced.** A runtime that doesn't understand IR-JSON `"0.3"` refuses a seeded protocol at load (§9.3) rather than silently ignoring the `seed` field and running an unbaselined default — the version gate described in §9.3 is implemented, not aspirational, as of this feature.

#### 4.9.5 `autopilot` — per-control policy

A control field, following the `seed` precedent: `autopilot = <strategy> { ... }`, where the strategy is the block kind. Requires a protocol-wide `autopilot { }` block to exist (§4.12) and at least one named reward check (§4.7) for `fixes` to name:

```refrain
controls {
  crossover_target = number {
    default = 0.60; range = (0.5, 1.0); live_tunable = true
    autopilot = fixed_step {
      fixes     = "crossover"
      step      = 0.05
      higher_is = "harder"
      limits    = (0.5, 1.0)
      apply     = "auto"
      say       = "Crossover target"
      round_to  = 0.01
    }
  }

  theta_threshold_uv = voltage {
    default = 8.0 uV; range = (2.0 uV, 30.0 uV); live_tunable = true
    autopilot = proportional_step {
      fixes     = "theta"
      step      = 10%
      higher_is = "harder"
      apply     = "suggest"
      round_to  = 0.1 uV
      only_when = threshold_style == "baseline"
    }
  }
}
```

**Strategies** (the block kind names which one; eligible control kinds are `number`, `percent`, `voltage`, and `frequency` — not `duration`, and not `mode`/`boolean`/`enum`/`placement`):

| Strategy | Proposed value | Fields specific to it |
|---|---|---|
| `fixed_step` | `current ± step` | `step`: in the knob's own units (a bare number for `number`/`percent`; `uV`/`Hz` for `voltage`/`frequency`). |
| `proportional_step` | `current × (1 ± step)` | `step`: a percent, `0% < step < 100%`. |
| `rebaseline` | The `percentile` of the last `window` of clean samples of derive `from` | `from` (a declared derive, by bare name), `window` (duration, must fit inside the protocol-wide `watch`), `percentile` (number, 1–99). Always suggest-only — `apply = "auto"` is a `ResolveError`. |

**Fields common to all three strategies:**

| Field | Required | Meaning |
|---|---|---|
| `fixes` | yes | The named reward check this knob addresses. |
| `higher_is` | yes | `"harder"` or `"easier"` — what raising the knob's value does to the named check. Must agree with the direction the resolver traces from the check's own expression (§7.10.5), when that trace is unambiguous. |
| `apply` | yes | `"auto"` or `"suggest"`. `"auto"` is refused on a knob that feeds any inhibit, in any mode branch, and on a `rebaseline` policy. |
| `limits` | no | Autopilot's own bounds, which may be narrower than the control's `range`. Defaults to `range`; required if the control declares no `range`. |
| `round_to` | no | Snap every proposed value to this precision, in the knob's units. |
| `say` | no | Display name used in advice; defaults to the control's `label`, then its bare name. |
| `watch`, `between_moves` | no | Per-knob overrides of the protocol-wide values in §4.12. |
| `only_when` | no | Restricts the policy to one mode branch: a comparison of a `mode` control to one of its own string choices (e.g. `threshold_style == "baseline"`). Mode controls are bound at resolve time (the same folding other mode-dependent expressions use), so `only_when` is evaluated once at compile time — the policy is kept for the binding being compiled and silently dropped, not emitted, when the comparison doesn't hold. It never reaches the IR. |
| `citation` | no | Per-knob source, when this knob's numbers come from a different source than the block-level `citation`. |

The proposed value is always clamped to `limits` and snapped to `round_to`. If the result equals the current value, the knob is reported "at limit" instead of a no-op move.

See §6.7 for the compiler's full cross-reference validation (V1–V17) and `docs/AUTOPILOT-AUTHORING.md` for a worked, step-by-step guide.

#### 4.9.6 `boolean` — run-time switches and control expressions

A `boolean` control is an on/off **switch** a host flips at run time. Where a `mode` is a compile-time choice (each position is a different compiled document, §4.9 / `_fold_mode_conditionals`), a switch's two positions come from **one** compiled document:

```refrain
controls {
  drowsy_guard = boolean {
    default      = false          // required: `true` or `false`
    label        = "Drowsiness guard"
    live_tunable = true
  }
  drowsy_guard_uv = voltage { default = 20 uV; range = (5 uV, 60 uV); live_tunable = true }
}

threshold "drowsy" {
  signal = "theta_envelope"
  type   = absolute(value: drowsy_guard ? drowsy_guard_uv : 1000000000 uV)
}
```

**Fields.** `default` (required, a bool literal), `label`, `live_tunable`, `final`. Every other field — `range`, `log`, `seed`, `autopilot`, `tune_strategy` — is a `ResolveError` naming it: a switch is on or off.

**The one use of a switch** is as the condition of a *switch conditional*, `sw ? a : b`, where both branches are **control expressions** of the same dimensions. A control expression is built only from number literals, references to numeric controls (`frequency`, `duration`, `voltage`, `temperature`, `percent`, `number`), `+ - * /`, and nested switch conditionals. Any other use of a switch is a `ResolveError` that says what a switch can do: as an arithmetic operand (`guard * 2` — a switch is not the number 0 or 1), as a bare argument, in a comparison (`guard == true`), choosing between streams, thresholds or reward fields, or choosing between constructor calls (`sw ? absolute(...) : percentile(...)` — choosing a *kind* of threshold needs a `mode`). A switch conditional cannot be a control's `default`.

**Where it may appear.** A control expression is accepted wherever a single control reference is accepted as an argument value — `absolute(value:)` in a threshold block and in an inhibit's `threshold`, `percentile(target_pct:)`, `sigmoid(midpoint:)`, a dwell's `duration:`, a reward component's `weight`, and so on — and, inside a stream expression (a derive `formula`, an output binding), as an operand: `"emg_smooth" / (artifact_guard ? margin : 1)`. Mode folding runs first and nests both ways; the main real-world shape is a mode choosing between constructors whose arguments hold switches:

```refrain
type = emg_guard_style == "baseline"
         ? absolute(value: artifact_guard ? emg_guard_uv : 1000000000 uV)
         : percentile(target_pct: artifact_guard ? artifact_strictness : 100, window: 2 min)
```

**How it runs: computed controls.** The compiler lowers every control expression that holds a switch (and, in a fixed argument slot, one that is plain arithmetic on controls — §4.9.7) into a reference to a compiler-synthesised **computed control** — `control/@0`, `control/@1`, ... (`@` cannot appear in an identifier, so the names never collide). The slot holds an ordinary `control_ref` whose `default` is the expression's value at the declared defaults; the expression travels beside the document (`computed_controls`, IR-JSON 0.10). When a declared control a computed control reads changes — a host `set_control`, a seed firing, a block re-seed, an applied advice — the engine re-evaluates the computed control and routes its new value through the same bindings a `control_ref` has, in the same chunk. A value that did not move is not routed, so retuning a guard's level while its switch is off touches nothing. A slot is therefore exactly as live for a switch as it is for a plain control: live for every slot `set_control` reaches (absolute limits, percentile targets, sigmoid midpoints, smooth `tau`, hold durations, reward weights, expression operands), and fixed at compile time for the slots baked into coefficients (a filter's band edges), which no `set_control` reaches either.

Durations inside a control expression are held in milliseconds, the unit a `duration` control's value is held in, so `guard ? 2 s : 250 ms` is 2000 or 250 wherever it lands. In a stream-expression operand this differs from a bare duration *literal* there, which the engines read at face value (`2 s` as 2) — the same difference a `duration` control already has in that position.

**Setting a switch.** At compile time, `settings = {"drowsy_guard": true}` (or `false`, or the numbers `1`/`0`) makes that position the default, exactly as a numeric setting does for a numeric control; anything else is refused as `wrong_type`, a switch in `bindings` is refused with a message pointing at `settings`, and a setting for a switch nothing reads is refused as `unused`. A switch read only as a condition, and the controls in its branches, are read. At run time, `set_control("drowsy_guard", 1.0)` turns it on and `0.0` off; any other value is an error, and a computed control's name is not a control a host can set.

**Off is not dead code.** With a `mode` in the off position the guard's controls were unreferenced, so their seed was dropped (dead-seed elimination, §4.9.4). With a switch they are referenced in both positions: the seed is always in the document, measures during warm-up, and fires — and a failed one mutes only while the switch is on (§4.9.4, `live_when`).

#### 4.9.7 Arithmetic on controls in argument slots

A **control expression** with no switch in it — number literals, numeric
controls and `+ - * /` — is accepted wherever a single control reference is
accepted as a primitive's argument, so one control can drive several related
parameters:

```refrain
controls {
  alpha_peak = frequency { default = 10 Hz; range = (7 Hz, 13 Hz) }
  limit_uv   = voltage   { default = 4 uV;  range = (1 uV, 20 uV); live_tunable = true }
  settle     = duration  { default = 250 ms; range = (100 ms, 2 s); live_tunable = true }
}

bandpass(center: alpha_peak / 2, bandwidth: ratio(1.25), order: 4)   // theta from the alpha peak
bandpass(band: (alpha_peak - 2 Hz, alpha_peak + 2 Hz), order: 4)
absolute(value: limit_uv * 2)
dwell(condition: above("alpha", "alpha_t"), duration: settle + 100 ms)
```

Arithmetic over literals alone still folds to one literal at resolve time
(`steepness: 0 - 3`); this section is about expressions that read a control.

**How it runs.** Exactly as a switch conditional does (§4.9.6): the compiler
lowers the expression to a **computed control** (`control/@N`, IR-JSON 0.10),
the slot holds an ordinary `control_ref` whose `default` is the expression's
value at the declared defaults, and the engines re-evaluate it whenever a
control it reads changes. Only an expression filling a **fixed argument slot**
is lowered — an argument the primitive's constructor reads once (a band centre
or edge, `absolute(value:)`, `percentile(target_pct:)`, `sigmoid(midpoint:)`,
`smooth(tau:)`, a hold's `duration:`, `ratio(R)`) and a reward component's
`weight`. The same arithmetic as an operand of a stream expression
(`"emg" / (margin * 2)`, `above("alpha", limit_uv * 2)`) is stream arithmetic,
as it always was, and its document is unchanged.

**How live it is.** As live as the slot is for a plain control reference, no
more and no less:

| Slot | When the control changes at run time |
|---|---|
| A filter's band — `bandpass(center:)`, `bandpass(band:)`, the `band` of `bandpower`, `coherence`, `band_envelope` | **Nothing moves.** The coefficients are designed when the protocol is compiled, from the control's `default` or the compile-time `settings` value that replaces it. Recompile to change it. Every band derived from one control therefore moves together or not at all. (Live coefficient recompute, §7.7, is not implemented by either engine yet; see `docs/EMBEDDING.md`.) |
| `absolute(value:)`, `percentile(target_pct:)`, `sigmoid(midpoint:)`, `smooth(tau:)`, the `duration:` of `hold_for` and `dwell_rearm`, a reward `weight` | Follows the control in the same chunk, through the arithmetic. |
| The `duration:` of a `dwell` | Read once, when the evaluator is built — for a plain control too. |

**Units.** Dimensions follow the arithmetic (§2.5): Hz divided by a number is
Hz, uV times a number is uV, `settle + 100 ms` is a duration, and `+`/`-`
need matching dimensions. Two further checks apply to an argument:

- A **band centre or edge must be a frequency** (or a bare number, read as
  Hz). `center: limit_uv / 2`, `center: alpha_peak * alpha_peak` and
  `band: (250 ms, alpha_peak)` are `ResolveError`s naming the slot and the
  line; so, now, are a literal or plain control of the wrong unit
  (`center: 5 uV`), which used to run as that many Hz. A stream, a call or a
  run-time condition in a band slot is refused as well.
- An expression may not **turn a duration into a frequency or the reverse, or
  multiply the two** (`1 / settle`, `1 / alpha_peak` as a duration,
  `alpha_peak * settle`). The dimensions would check, but a duration is
  counted in milliseconds and a frequency in Hz, so the value would be a
  thousand times off; it is a `ResolveError` rather than a silent rescale.

A band that reaches the Nyquist frequency at the declared defaults is refused
at resolve time, whether the edge is a literal, a control or arithmetic.

**On the wire** the document is tagged `"0.10"` only when it holds such an
expression; every protocol that compiled before compiles to the same bytes.

### 4.10 `session`

Session structure. Phases, durations, breaks, schedule.

```refrain
session {
  phases = [
    phase { name = "warmup";   duration = 60 s; output_muted = true },
    phase { name = "training"; duration = 25 min },
    phase { name = "cooldown"; duration = 60 s; output_muted = true },
  ]
}
```

#### 4.10.1 Session length as compile-time controls

A protocol can make its session length a setting. A phase's `duration` may name a
`duration` control instead of a literal, and a `repeat { }` entry in `phases`
repeats a phase a set number of times:

```refrain
controls {
  block_len   = duration { default = 5 min; range = (2 min, 10 min); label = "Block length" }
  block_count = number   { default = 4;     range = (1, 8);           label = "Blocks" }
}
session {
  phases = [
    phase { name = "warmup"; duration = 120 s; output_muted = true },
    repeat {
      count = block_count
      phase = phase { name = "block"; duration = block_len; mode = timed_with_floor }
      rest  = phase { name = "rest";  duration = 2 min;     output_muted = true }
    },
    phase { name = "cooldown"; duration = 30 s; output_muted = true },
  ]
}
```

- **`repeat { count; phase; rest? }`.** `count` is a whole number of at least 1, or
  names a `number` control whose value is one. `phase` is the phase to repeat; `rest`,
  optional, follows every repetition except the last. Both are ordinary
  `phase { }` blocks. A `repeat` cannot nest, and takes no other fields.
- **Expansion.** The resolver replaces `repeat` with literal phases numbered from 1:
  the example above becomes `warmup, block1, rest1, block2, rest2, block3, rest3,
  block4, cooldown`. Expansion happens before any check that reads the phase list
  (seed windows against the warmup, `reseed`, block staging), so those checks see
  exactly what will run. A generated name that collides with another phase's name is
  an error.
- **Controls in session slots are compile-time only.** `phase.duration` may name a
  `duration` control and `repeat.count` a `number` control, and neither may be
  `live_tunable`: the phase list is settled when the protocol is compiled and a
  running session cannot change it. No other session field takes a control.
- **Setting them.** Like any other control, their values can be given at compile time
  through `settings` (EMBEDDING.md, "Compile-time settings"); a duration setting is in
  seconds. A count that is not a whole number is refused as a setting error.
- **Output.** IR-JSON's `session.phases` is unchanged: a flat list of literal
  phases with `duration_ms`. The controls themselves are emitted like any other
  control, carrying the value the session was built from.

### 4.11 `custom`

Escape-hatch declaration of an external Python primitive.

```refrain
custom "my_phase_metric" {
  module    = "myplugin.phase:compute"
  signature = (stream<vector<19> uV>) -> stream<scalar dimensionless>
  budget    = { state_kb: 4, worst_case_us: 50 }
}
```

The runtime imports the named module's function, validates that its declared signature is honored on first call, and accounts the declared budget against the protocol's resource ceiling.

### 4.12 `autopilot`

Protocol-wide settings for the autopilot advisor (§7.10): when advice runs, what target it judges reward against, and messages for guards and unaddressed limiters. New top-level section keyword, alongside `meta`, `reward`, `controls`, and so on.

```refrain
autopilot {
  // provenance — required whenever the block exists
  evidence  = "exploratory"
  citation  = "Peak Mind practice team (2026). Adapted from Peniston & Kulkosky 1989 practice."
  rationale = "Crossover is rare by nature; a 50-75% target would drive the ratio target to its floor."
  reviewed  = "J. Croall, 2026-09-24"          // optional

  // when and how advice runs — all optional, defaults below
  reward_target     = (10%, 35%)
  phases            = ["deep1", "deep2"]
  watch             = 2 min
  between_moves     = 3 min
  equipment_settle  = 60 s
  tighten_first     = ["crossover", "theta"]
  balance_margin    = 10%                     // off unless declared

  // guards: hold and explain when an inhibit is active too often
  delta = guard { max = 15%; say = "Slow activity rising; may be drifting toward sleep. Check alertness." }
  emg   = guard { max = 15%; say = "Muscle artifact; check jaw/neck tension or the electrode." }

  // a reward check with no knob, or whose knob must not be touched
  high_beta = limiter { say = "Likely tension; coach relaxation rather than loosening." }
}
```

**Settings:**

| Field | Type | Meaning |
|---|---|---|
| `evidence` | string, **required** | `established` \| `probable` \| `exploratory` — the same tiers as `meta.evidence` in the reference protocol library (how established the approach behind the numbers is in prior art; provenance, not an outcome claim). A closed set the compiler checks, unlike `meta.evidence`. |
| `citation` | string or array of strings, **required** | Source(s) for the numbers. |
| `rationale` | string, **required** | One or two sentences on why these numbers. |
| `reviewed` | string, optional | Who reviewed it and when. |
| `reward_target` | pair of percents | Target share of clean training time during which the reward condition is met (§7.10.2). `low < high`, both strictly between 0% and 100%. |
| `phases` | array of phase names | Phases in which advice may run. Each name must be a declared session phase whose output is not muted. |
| `watch` | duration | Clean time required before any judgement. |
| `between_moves` | duration | Minimum time between two applied changes (to any knob). |
| `equipment_settle` | duration | Hold after the host reports an equipment change. |
| `tighten_first` | array of check names | Order in which named checks are tightened when reward is above target (§7.10.4). |
| `balance_margin` | percent | Turns on rebalancing (§7.10.3 step 7): while reward is inside `reward_target`, a trained check passing more than this many points above its **design rate** (§7.10.4) is tightened one step, because a band on the rewarded side nearly all the time is hardly being trained. Strictly between 0% and 100%; make it larger than one step's effect on the check, or the advisor will rebalance a band, then find it short. Absent = off. |

**Entries** (distinguished from settings by their block kind; an entry whose name collides with a setting name is a `ResolveError`):

| Entry | Meaning |
|---|---|
| `<inhibit> = guard { max; say }` | Ceiling (percent) on that inhibit's active share of training time, and the message shown when exceeded. The name must be a declared inhibit. |
| `<check> = limiter { say }` | Message used when this check is the limiter and no eligible policy fixes it. The name must be a named reward check. |

**Built-in defaults**, used for any setting the block omits — including protocols with no `autopilot { }` block at all — versioned as `ADVISOR_VERSION = "2"` (`advisor_version` in every advice result and audit event, §7.10):

| Setting | Default | Source |
|---|---|---|
| `reward_target` | (50%, 75%) | Coherence Recorder's `nf-coach` sweet-spot band |
| `phases` | Every session phase whose output is not muted; the whole run if the protocol has no `session` block | — |
| `watch` | 2 min | Coherence Recorder `guidance.py`'s window |
| `between_moves` | 3 min | Coherence Recorder `guidance.py`'s suggestion cadence |
| `equipment_settle` | 60 s | Coherence Recorder `guidance.py`'s equipment freeze |
| guard `max` (every inhibit, when no `guard` entry names it) | 15% | Coherence Recorder `guidance.py`'s guard ceiling |
| guard `say` (an entry — or the default — with none) | "`<inhibit>` guard active `<n>`% of training time." | — |
| `tighten_first` | none: tighten whichever check currently passes most often | — |
| `balance_margin` | none: rebalancing is off. It has no built-in default because no source backs one; it was introduced from one trainee's session (2026-12-04) | — |

Defaults are not part of the protocol and are not in `content_hash`.

**Composition:** `autopilot` is a singleton section, merged like `reward` — a child's block replaces the parent's; `amend autopilot { ... }` overrides individual settings and entries. `remove` does not apply to sections. A control's `autopilot` field merges with the rest of the control at field level, exactly as `seed` does. `final` protects named declarations and controls (§11.4); it does not apply to whole sections, so `final autopilot { ... }` is not supported.

See §4.9.5 for per-control policies, §6.7 for the compiler's cross-reference validation, §7.10 for the decision procedure, and `docs/AUTOPILOT-AUTHORING.md` for a worked, step-by-step guide.

### 4.13 `block`

A named activation set, referenced by `phase.block` (§4.10). A staged session declares one block per training stage and each phase names the block that is live while it runs. `examples/staged_beta_alpha.refrain` is the worked form: beta-up, then alpha-up, with one baseline up front.

```refrain
block "beta_up"  { threshold = "beta_t";  reward = "beta_reward";  output = ["audio_gain", "audio_chime"] }
block "alpha_up" { threshold = "alpha_t"; reward = "alpha_reward"; output = ["audio_gain", "audio_chime"]
                   reseed    = ["alpha_uv"] }
```

**Fields** (all optional; an unknown field is a `ResolveError`, not a silent drop):
- `threshold`: a name or list of names — declarative, for validation and telemetry.
- `reward`: the named reward bundle (§4.7) live during this block. Absent means the top-level `reward { }`.
- `output`: the output channels that may emit during this block. Empty means all of them.
- `inhibit`: the inhibits that gate during this block. Empty means all of them.
- `reseed`: the seeded controls that re-measure themselves at this block's boundary. Empty — the default, and what every protocol written before this field says — means nothing re-seeds, and the session behaves exactly as it does today.

Every name is checked against the protocol: an unknown threshold, output channel, inhibit or reward bundle is a `ResolveError`, as is a phase naming a block that does not exist.

#### `reseed` — re-measuring a seeded control at a block boundary

A seed rule (§4.9.4) measures a control once, from the warm-up, and holds it for the session. `reseed` says that a particular block re-measures the named controls when it goes active, from a trailing window of the signal that just ran, rather than training the rest of the session against a number taken from the warm-up:

```refrain
block "alpha_up" { threshold = "alpha_t"; reward = "alpha_reward"; reseed = ["alpha_uv"] }
```

**It is off unless declared, and leaving it off is often right.** Re-seeding assumes the window before the boundary is a fair baseline for what the next block trains. When consecutive blocks train materially different states — beta-up then alpha-up, as in the staged example — the trailing window is a measurement of the *previous* state, and a threshold set from it can be systematically wrong in a direction nobody notices: an alpha threshold seeded from the tail of beta training sits wherever beta training left alpha, which is not where an alpha baseline would put it. A fixed, warm-up-seeded threshold is the conservative choice, and a block whose signal is the same one the previous block trained is the case where re-seeding earns its keep.

**Resolve-time guarantees:**
- **The control exists and has a seed.** A name that is not a declared control, and a control with no `seed` rule, are each a `ResolveError` — there is no statistic to re-measure.
- **The seed survived.** If the seeded control is referenced by nothing in the resolved pipeline, its seed is folded out as dead (§4.9.4), and a `reseed` naming it is a `ResolveError` rather than a declaration that compiles and re-measures a value no stream reads.
- **No duplicates.** A control listed twice in one `reseed` is a `ResolveError`: a control re-measures itself once per boundary, and the second entry could only fire against an emptied buffer.
- **The window can fill.** The seed's `window` is compared against the signal available before the boundary — the summed duration of the phases that precede it and are not output-muted. Two separate rules put a muted phase's wall clock outside the budget. A mid-session output-muted rest is frozen out of re-seed ingestion, so its minutes add no samples however long it runs. The warm-up is not frozen — refrain's existing freeze is `output_muted` **and** not the first phase, so phase 0 does feed a rolling percentile — but its samples are spent on the warm-up seed: a re-seed measures the signal since the previous seeding, and the warm-up seed fires at the end of the warm-up, so warm-up time cannot pay for the first re-seed either. A window longer than the resulting budget is a `ResolveError`. Two things bound the check, both deliberately: it refuses only when **every** phase that activates the block is short of the window, because a block whose first entry cannot fill but whose later entries can is a declaration that does something; and a live phase with `mode = "open"` makes the amount unknown rather than zero — the practitioner ends such a phase when they end it — so the check stands down, the same guard the warm-up window check makes. What those two allow through is not a session-ending fault: a re-seed whose window has not filled keeps the value the control is already running and records the miss.

**The holds a re-seed resets.** A streak banked against the old threshold says nothing about the new one, so a re-seed restarts the hold clock (`dwell`, `dwell_rearm`, `hold_for`) of every hold whose condition reads the re-seeded control — directly, or through a threshold the re-seed moves. A hold that reads neither keeps its streak: every reward bundle is stepped on every chunk to keep its dwell timers warm, so resetting all of them at a boundary would change what the existing staged protocols do with no new declaration present. The set is resolved at compile time and carried on the wire as `reseed_holds` (`docs/IR-JSON.md` §3.7), so both engines reset the same holds instead of each walking the dependency graph.

**How far the walk reaches**, stated as reach rather than as a list of shapes, because a list goes stale as the language grows:

- It starts at the re-seeded control and adds every threshold whose own level expression names something already in the set. That is **transitive**: a threshold's level may itself be a threshold, so a chain of any length is followed to its end, and a hold reading the far link is reset. Over-resetting costs one streak; failing to reset a hold whose threshold moved is the defect this feature exists to remove, so the walk errs towards resetting.
- It follows **expressions only**. A control that reaches a hold through a `derive` — as a `bandpass` centre frequency or a `smooth` time constant, say — is not in the set, and that hold is not reset.
- A **site is a whole expression**, named once: `reward/event`, `reward_bundle/<name>` or `output/<channel>`. Two holds in one of those — in a single reward event, or in a single output channel's expression — are reset together, even if only one of them reads the re-seeded control.
- The sites are the reward events and the output bindings, so a hold written into a reward's `continuous` rather than its `event` is not a site and is never reset.

No protocol under `examples/` or `bench/protocols/` is affected, and the margin is thinner than it looks. No site holds more than one hold, no threshold takes its level from another threshold, and no reward's `continuous` holds. Derives *do* read controls — band edges in `examples/alpha_theta_autopilot.refrain`, the ORF in the Othmer ILF protocols — but none of those controls carries a `seed`, so none can be re-seeded. The shape this walk misses already exists outside those two trees: `tests/fixtures/external/skin_temp_warming.refrain` declares a `rise` derive reading the seeded control `baseline_c`, and `rise` feeds a `dwell`. Nothing is wrong there today, because that protocol declares no `reseed` — but adding one would leave that hold's streak stale with no diagnostic to say so.

**Run-time behaviour.** What the engine does at the boundary — the trailing window it reads, the two freezes that keep rest time and unreadable samples out of it, what happens when the window has not filled, what a practitioner's own `set_control` does, and when the downstream holds restart — is specified with the rest of seeding in **§4.9.4**, under "Run-time semantics of a re-seed". This section specifies the declaration and the checks the compiler makes on it.

**Wire format.** A block with a non-empty `reseed` emits `reseed` and `reseed_holds` on its block object and tags the document `refrain_ir_version: "0.6"`; an engine that dropped the keys would run the whole session on the warm-up value. A block with no `reseed` emits neither key and leaves the document's version where it was. See `docs/IR-JSON.md` §3.7.

---

## 5. Type system

### 5.1 Primitive value types

- `scalar T` — single value with unit `T`
- `vector<N> T` — fixed-size vector of values with unit `T`
- `boolean` — true/false
- `string`

### 5.2 Stream types

`stream<S>` — a time-series of values of type `S`. All `derive`, `input`, and `threshold` outputs are streams.

Operations:
- `stream<scalar>` + `scalar` → `stream<scalar>` (broadcast)
- `stream<vector<N>>` + `stream<vector<N>>` → `stream<vector<N>>`
- `stream<vector<N>> -> stream<scalar>` via reduction primitives (e.g., `pct_in_range`)

### 5.3 Units

Units are first-class in the type system. The compiler enforces:
- `Hz + ms` is an error.
- `differentiate(uV)` produces `uV/s` (first derivative units).
- `square(uV)` produces `uV²`.
- `sqrt(uV²)` produces `uV`; `sqrt(uV)` is an error, since every exponent must halve to an integer.
- Comparisons require unit-compatible operands.

Every montage returns microvolts, which is right for an electrode and wrong for the other channels a biosignal amplifier carries. An `input` may say what its channels actually hold:

```refrain
input "skin" { montage = bipolar(plus: "TH", minus: "T1"); unit = "C" }
```

The declared unit replaces the montage's own, and derives propagate it, so the whole chain downstream types in that unit. Omitting the field leaves the input in microvolts. The value is a surface unit name from §2.5.

### 5.4 References

A string literal in expression context that names a previously declared block (a `derive`, `input`, `threshold`, or `controls` entry) is a reference. Forward references are an error in v0.0; future versions may relax.

### 5.5 Type inference

Most types are inferred from primitive signatures. Explicit annotation is required only for `custom` primitives.

### 5.6 Event streams

`event_stream` is a structured stream type produced by `dwell(...)` and similar event-emitting primitives. It supports two consumption modes:

- direct binding to event-channel outputs (`audio_chime = reward.event`) — emits on rising edges of the underlying condition
- `.holds` member access — yields `stream<boolean>` indicating whether the dwell condition currently holds

A single `event_stream` value can drive both consumption modes within the same protocol. The runtime maintains the underlying state once and exposes both views.

#### Dip tolerance

`dwell`, `dwell_rearm` and `hold_for` each accept an optional `tolerance`
duration. It MUST be a literal with a time unit; it MUST NOT bind a control.
It MUST NOT be negative, and it MUST be shorter than the hold's `duration`
unless `duration` binds a control, in which case the comparison is not
knowable at compile time and is not made. Where `duration` binds a control,
the control's declared range SHOULD stay above the tolerance: a `duration`
retuned to at or below `tolerance` yields a hold that, once satisfied, never
drops — every dip long enough to end it is first long enough to be forgiven —
and therefore gated output that never stops. Implementations are not required
to refuse that configuration. Absence is equivalent to `0 ms` and
MUST produce sample-identical output to a hold with no `tolerance` at all.

`tolerance` converts to a whole number of samples as
`round(tolerance_ms / 1000 × rate)`, which MAY be zero. Unlike a hold's
`duration`, it is not raised to a minimum of one sample.

A run of consecutive samples on which the condition is false, and whose length
so far does not exceed the tolerance in samples, MUST leave the hold's streak
unchanged — neither advanced nor reset. On the first sample of such a run
whose length exceeds the tolerance, the streak MUST reset to zero. The streak
counts only samples on which the condition was genuinely true, so an
implementation MUST NOT credit a forgiven sample toward `duration`. Where the
hold was already satisfied when the run began, `.holds` MUST remain true for
every forgiven sample of it.

For `dwell_rearm`, the re-arm counter MUST NOT advance on a forgiven sample.
On the first sample of a false run that exceeds the tolerance, the re-arm
counter MUST be credited with the whole run so far, counted from its first
sample; each later false sample of the same run credits one.

The rule requires no lookahead, and conforming implementations MUST produce
identical output sample for sample.

---

## 6. Static validation

The compiler performs the following checks at protocol load. All produce diagnostics with file/line/span references.

### 6.1 Acyclicity

The dataflow graph (inputs, derives, thresholds, inhibits, reward, outputs) must be a DAG. Cycles are a hard error.

### 6.2 Type compatibility

Pipeline stages must compose: each primitive's output type must match the next primitive's input type. Expressions must type-check, including unit consistency.

### 6.3 Hardware capability

The connected runtime exposes a `capabilities()` report describing the amplifier (coupling, sample rate, channels, impedance support, etc.). The protocol's `requires` block must be satisfiable. Mismatch produces a precise diagnostic.

### 6.4 Resource budget

The compiler computes:
- **Worst-case latency** along the longest path in the DAG, summing primitive `worst_case_us` budgets.
- **Total state RAM** across all primitive instances.

If either exceeds the runtime's declared budget, the protocol is refused.

### 6.5 CRED-nf completeness (warning)

The compiler can optionally check that every CRED-nf-required field has been populated in `meta`. By default, missing fields produce warnings; strict mode promotes them to errors. See §8.

### 6.6 Rate alignment

Cross-stream operations in `formula` derives, reward expressions, and output bindings must have matching stream rates. Mismatch produces an error with a suggested `align_to(...)` call. The compiler does not insert implicit alignment.

### 6.7 Autopilot validation

Checks specific to named reward checks (§4.7), the `autopilot` block (§4.12), and per-control policies (§4.9.5), run on the final, merged protocol (after `extends`, `amend`, mode folding). Every rule is a `ResolveError` naming the offending control or entry and the problem, in plain words; a protocol that fails any rule does not compile — there is no "compiles but autopilot is disabled" fallback.

| # | Rejected | Why |
|---|---|---|
| V1 | `fixes` names a check that does not exist | A typo would silently disable the policy. |
| V2 | The knob does not feed the check it `fixes` (traced through thresholds, derives, and control refs, after mode folding) | A policy may not claim a knob fixes what it cannot affect; also forces `only_when` onto mode-dependent knobs. |
| V3 | Declared `higher_is` contradicts the traced direction, when the trace is unambiguous (§7.10.5) | Catches a reversed direction. |
| V4 | `apply = "auto"` on a knob that feeds any inhibit, in any mode branch (checked before folding) | Guards are never loosened automatically. |
| V5 | A policy on a knob that feeds no reward check (volume-like knobs, band edges) | Enforced by V2: such a knob cannot feed the check it claims to `fixes`. |
| V6 | `rebaseline` with `apply = "auto"` | Large jumps are always the practitioner's call. |
| V7 | Two surviving policies `fixes` the same check | One knob per check; mode-exclusive pairs are resolved by `only_when` before this check runs. |
| V8 | Knob is not `live_tunable`, or its kind is `mode`, `boolean`, `enum`, or `placement` | Cannot be changed mid-session. |
| V9 | `limits` outside `range`; no `limits` and no `range`; `low ≥ high` | Scale errors. |
| V10 | `step ≤ 0`; a `fixed_step` step in the wrong units; a `proportional_step` step that isn't a percent, or is `≥ 100%` | Scale errors. |
| V11 | `rebaseline.from` is not a declared derive; its unit is incompatible with the knob's; `percentile` outside 1–99 | |
| V12 | `guard` entry names no inhibit; `limiter` entry or `tighten_first` names no check; `phases` names an unknown or output-muted phase | Typos cannot silently disable a safety check. |
| V13 | Knob policies present with no `autopilot` block; `autopilot` block missing `evidence`, `citation`, or `rationale`; `evidence` outside the closed set | No unsourced policy. |
| V14 | `reward_target` malformed or outside (0%, 100%); durations ≤ 0 | |
| V15 | `as "<name>"` outside a reward dwell condition list; an empty name; the same name used twice anywhere in the protocol (within one bundle or across bundles) | `fixes`, `limiter` and `tighten_first` refer to a check by name alone. |
| V16 | `autopilot` targets or knob policies on a protocol with no reward condition, or one using a weighted composite reward | There is no per-sample condition for autopilot to judge. |
| V17 | `only_when` that is not `<mode control> == "<choice>"` / `!=`, or names a choice the mode does not declare | |
| V18 | `apply = "auto"` on a knob the tracer cannot follow to the check it `fixes` (the check does not compare its signal directly against this control — e.g. `above(S, k * 1.0)`, or two knobs in one threshold) | V3 can only verify `higher_is` when the trace is unambiguous. An unverified direction may be wrong, and an automatic move in the wrong direction would walk the knob to its limit before anyone looks. Such a knob may only suggest (`apply = "suggest"`). |
| V19 | The same setting, `guard` or `limiter` entry declared twice inside one `autopilot { }` block | One of them would silently win. |

---

## 7. Runtime semantics

### 7.1 Session lifecycle

```
load → validate → instantiate → calibrate → warmup → run → stop
```

- **load** — file is parsed.
- **validate** — §6 checks run.
- **instantiate** — primitive instances are created with initial state.
- **calibrate** — optional one-time impedance check, baseline measurement.
- **warmup** — protocol runs internally; output is muted; filter state fills, percentile windows populate. Duration declared in `session.phases[0]` if `output_muted = true`.
- **run** — output is unmuted; reward and inhibits are live.
- **stop** — session ends; controls are detached; state may be persisted for later resume.

### 7.2 Per-step execution

Per recorder buffer chunk (typical: 64 samples at 256 Hz = 250 ms):

1. Walk IR in topological order.
2. For each primitive, call `step(input_chunk, state) → (output_chunk, new_state)`.
3. Propagate outputs to dependents.
4. Evaluate every inhibit and step its action's gate, producing the combined
   mute gate for the chunk. This is ordered **before** the reward stage in both
   engines, because the reward event's hold is stepped with the observability
   mask derived from it (§7.4). Each inhibit's gate carries its own `release`
   hangover and so is stepped exactly once per chunk, whatever reads it.
5. Evaluate reward expression(s).
6. Evaluate output bindings; emit to recorder bus.

### 7.3 Live control mutations

Controls declared `live_tunable = true` accept runtime mutations via `runtime.set_control(name, value)`. Filter coefficients recompute lazily on next step. State is preserved across coefficient changes (warm-restart, see §7.7). A `boolean` switch (§4.9.6) takes `1.0` (on) or `0.0` (off) and nothing else; every computed control reading a changed control is re-evaluated and routed in the same call.

### 7.4 Inhibit semantics

Each inhibit produces a boolean stream. Inhibits affect the values that reach the person via output bindings:

```
effective_output = output_expression * AND(NOT inhibit_i for each muting inhibit i)
```

Inhibits with `action = freeze` gate output exactly as `mute` does (zeroed, with the same hangover); with `action = hold` they hold every value output at the value it last emitted with no mute/freeze/hold gate up and stop event outputs firing (§4.6 has the precedence rules); with `action = flag` they only emit telemetry.

Inhibits do not modify `reward.continuous` or `reward.event` directly — they modify what the output bindings deliver. This means downstream protocol logic (e.g., a derive that consumes `reward.continuous`) sees the unmodified value, which matters for protocols that compute derived feedback signals from reward. The one exception is an inhibit labelled `kind = "artifact"`: it pauses the reward event's hold clock while its gate is shut, which changes *when* `reward.event` fires rather than suppressing a value. See "What a hold forgives, and what it does not" below.

While a `mute` or `freeze` inhibit is active (including its `release` hangover), both engines zero every continuous `output/<channel>` and make every event channel false; the `muted` tap reads true. While a `hold` inhibit is active and no `mute`/`freeze` gate is, both engines hold every continuous channel at its held value and make every event channel false; the `held` tap reads true and `muted` false. The `output/<channel>` taps show those gated values. A `feedback { ... }` layer's `suppress_on_mute` flag is different: it is a declaration for the downstream player, carried in the IR and acted on by neither engine. The engines silence a muted output whatever that flag says. `tests/test_eval_mute_gating.py` pins both facts on both backends.

#### What a hold forgives, and what it does not

Silencing the output is separate from what a hold's clock does with the silenced samples. A hold (`dwell`, `dwell_rearm`, `hold_for`) takes two per-sample inputs: a condition, and an observability mask. The condition carries every reason a sample did not qualify — a signal dip, a mute, a muted phase, an inactive-block channel — and a false condition resets the streak unless the run of false samples is no longer than the hold's `tolerance` (§5.6). The observability mask carries one thing only: whether an inhibit labelled `kind = "artifact"` was gating — and, from IR-JSON 0.8, whether that label applies to *this* consumer, since an inhibit may `exempt` named output channels from it (§4.6). The reward stage is never exempt. The mask is checked **first**, before the condition is examined, so a sample the engine could not read is scored as neither a success nor a failure: the streak and the dip counter both freeze. This ordering is the whole of the feature — an artifact mute appears in the mute gate too, so such a sample arrives with its condition already false, and a mask merely AND-ed into the condition would let an artifact mute longer than `tolerance` reset the streak through the dip path.

| Why the condition is false | Forgiven by `tolerance`? | Clock |
|---|---|---|
| The envelope dipped — real signal | yes, if no longer than `tolerance` | held through the dip |
| An inhibit labelled `"artifact"` is muting | no, handled by the observability mask | held for as long as the mute lasts |
| An inhibit labelled `"trained"`, or unlabelled, is muting | no | today's behaviour, which differs by hold path |
| A phase mutes output — a mid-session rest | no | reset, as today |
| The channel is outside the active block's outputs | no | reset, as today |
| The transport clock is frozen, or a data gap | no | every `hold_for` restarts, wherever it is written, and so does a `dwell`/`dwell_rearm` bound in `output { }`; a `reward { event = dwell(...) }`'s own dwell does not — see "What a freeze reaches" below |

A labelled artifact gate is therefore a **reward change** wherever it applies: it turns a reward that was lost inside a blind window into a delivered one. That is the intended effect, and it means labelling an existing protocol moves its reward rate and must be recorded as a design decision in the protocol's header and in the PR, with its before-and-after. An unlabelled inhibit changes nothing, which is what lets every existing protocol land untouched.

The observability mask reaches both hold paths. What differs between them — and what the third row means by "differs by hold path" — is the *condition*, not the mask:

- A hold bound inside `output { }` has the mute gate AND-ed into its condition, so a muted sample arrives already reading false. Where the mute is labelled `"artifact"` the mask overrides that and the clock holds; where it is labelled `"trained"` or not labelled at all, the false condition stands and the streak resets.
- A hold in `reward { event = ... }` is stepped on the raw condition: no mute, no muted phase and no inactive block has ever been folded in there, and none is now. Only the observability mask applies. Where the mute is labelled `"artifact"` the reward clock pauses for as long as the gate is shut; where it is labelled `"trained"` or not labelled, nothing applies at all and the clock runs through the mute exactly as it does today, with the resulting event discarded at the output stage. So no existing protocol's reward timing moves until one of its inhibits is labelled.

**What a freeze reaches.** A frozen transport clock and a host call to `Evaluator.reset_held_outputs()` are not condition-level at all: they say the samples that would have come next did not come, so no streak standing at that moment still means what it says. They reach a set of their own, and both engines agree on it sample for sample:

| Where the hold is written | A freeze or `reset_held_outputs()` |
|---|---|
| `hold_for(...)`, wherever it sits — an `output { }` binding, a reward event's condition, `reward { continuous = ... }`, a weighted composite's component `signal`, a derive formula, an inhibit metric | restarts it |
| `dwell(...)` or `dwell_rearm(...)` bound directly in `output { }` | restarts it |
| the `dwell` of a `reward { event = dwell(...) }`, top-level or per-bundle | leaves it running |

The last row is the dominant shape — most live protocols drive feedback from `reward { event = dwell(...) }` — so it is stated rather than deduced: measured at 256 Hz, a reward dwell's first rising edge lands on the same sample with and without a freeze, on both engines. It is today's behaviour in both, not a reasoned exception; the 0.25.0 release notes record it as an open question. The halves above it are pinned on both backends by `tests/test_eval_artifact_mask_reward.py::test_a_transport_pause_restarts_a_hold_nested_in_a_reward_condition` (a hold nested in a reward condition) and `tests/test_eval_inhibit_kind.py::test_a_frozen_transport_clock_still_resets_the_clock` (an `output`-bound hold).

The observability mask covers the **whole reward stage**, not the event's own dwell alone. Four surfaces are inside it: the event condition; a hold nested within that condition — `dwell(condition: hold_for(...), ...)`, or a `hold_for` among the elements of an `all_of`; `reward { continuous = ... }`, top-level and per-bundle alike; and a weighted composite's component signal, `reward "<name>" { signal = ... }`, which is evaluated inside the same mask window as the other three and can legally carry a hold. All four follow the reward-event rule above rather than the `output`-bound one. All four receive the observability mask, because "a streak of N samples always means N samples genuinely above threshold and observable" is unconditional and does not stop applying because of where the hold is written; under an artifact-labelled mute the clock freezes wherever it stands. None of the four receives the eligibility mask. That is deliberate: eligibility folds a mute into the condition as a *failure* and zeroes the streak, the reward stage has never applied it, and applying it would change what a reward expression means for every protocol with nothing declared. Unobservable freezes; it does not fail.

Outside the reward stage and outside `output { }` — in a derive, or in an inhibit's metric — a hold receives neither mask and is stepped on its condition alone.

The mask is not scoped per channel or per reward bundle. An artifact is an artifact whichever block is live, so every reward bundle is stepped with the same mask, not only the active one. It *is* scoped by the active block's `inhibit` set, in the same way the mute gate is: an inhibit the active block has excluded gates no output, and therefore makes nothing unobservable either.

Because the reward event is the path 44 of the 45 protocols in the refrain-protocols live corpus drive feedback from, this is where a labelled gate changes what a session delivers. An edge that fires inside a blind window is discarded by the output gate, and `dwell` does not re-arm, so the burst that produced it pays out nothing at all; with the mask, the clock does not reach that edge and the reward is earned once the gate clears. `bench/protocols/micro_15_artifact_gate.refrain` is the golden vector for both paths, `tests/test_eval_inhibit_kind.py` pins one row of the table per case for the `output`-bound path, and `tests/test_eval_artifact_mask_reward.py` does the same for the reward-event path — both on both backends.

### 7.5 Reward semantics

The reward block evaluates per step:

1. If `continuous` is declared, evaluate the expression to a scalar. This becomes `reward.continuous`.
2. If `event` is declared, evaluate the expression to an event_stream. This becomes `reward.event`. The runtime maintains the underlying dwell state once; both rising-edge consumption (`reward.event` directly) and `.holds` consumption are derived from it.
3. Output bindings consume `reward.continuous`, `reward.event`, and/or `reward.event.holds` as their expressions specify.
4. Inhibit gating applies at the output stage (§7.4), not to reward values.

### 7.6 Output binding evaluation

Each output binding is an expression evaluated per step at the binding's declared rate. Output values for analog channels (`audio_gain`, `video_clarity`, etc.) are clamped to [0, 1]. Event channels (`audio_chime`, `score_increment`) emit on rising edges of boolean / event-stream values.

### 7.7 ORF (and other live-tunable filter parameter) changes

Three options for handling live filter-coefficient changes:
1. **Hard reset** — reinitialize state. Causes multi-second transient. Not recommended.
2. **Warm-restart** (default) — reuse previous state with new coefficients. Numerically fine; brief drift possible.
3. **Crossfade** — run dual filter banks for a configurable interval. Smoothest; more memory.

Default is warm-restart; protocols may opt in to crossfade via `controls.<name>.tune_strategy = "crossfade"`.

### 7.8 Tap API (host introspection)

A Refrain runtime SHOULD expose per-chunk last-sample values of the internal stream computations through a host-facing introspection method. The canonical signature in the reference implementation is `Evaluator.last_taps() -> dict[str, float | bool]`; other runtimes MAY name the method differently as long as they expose the same keyset and value contract.

The keyset is derived from the resolved IR's named entities, with a uniform `<kind>/<name>` convention. A tap is present in the dict iff the corresponding entity exists in the resolved protocol:

| Tap key | Type | Meaning |
|---|---|---|
| `input/<name>` | float | last sample of the post-montage input stream |
| `derive/<name>` | float | last sample of the derive's output |
| `threshold/<name>` | float | current adaptive threshold value (last sample) |
| `inhibit/<name>` | boolean | whether this inhibit is currently active |
| `muted` | boolean | a `mute`/`freeze` gate is up: every output reads 0 |
| `held` | boolean | a `hold` gate is up: value outputs repeat their held value, events do not fire (§4.6). Always present. Not `current_phase()["held"]`, which reports a host phase hold (§7.1) |
| `reward/continuous` | float | the `reward.continuous` value *before* output-stage gating |
| `reward/event` | boolean | whether the dwell event fired *any* sample in this chunk |
| `reward/event.holds` | boolean | whether the dwell condition is currently held |
| `reward/condition[i]` | boolean | i-th sub-condition of the dwell. Single-condition dwells uniformly emit `reward/condition[0]`. |
| `reward/composite` | float | the weighted-composite success in [0,1] (v0.2; present only when the protocol declares named reward/suppress components — §4.7) |
| `reward/component[<name>]` | float | a named component's [0,1] success signal (v0.2; one per component) |
| `output/<channel>` | float \| boolean | post-gating, post-clamp value of the person-facing channel |

Taps are populated identically during the `warmup` and `run` lifecycle states (§7.1). Hosts that render a practitioner observation window need warmup-state taps so the warmup progress is visualisable.

Implementation guidance (non-normative): tap collection should be a pure read of values the evaluator has already computed for reward/output evaluation. The reference implementation captures taps before the warmup output-suppression branch so the values are available even when person-facing events are suppressed.

See `docs/EMBEDDING.md` for the host-side API surface and a code example.

### 7.9 Research mode (sham conditions and allocation concealment)

Refrain runtimes SHOULD support a research-mode operating mode that enables CRED-nf-grade controlled studies: blinded allocation between real and sham conditions, with the allocation decision sealed cryptographically so neither practitioner nor researcher can decode it until the study is unblinded. The reference implementation is described here; runtimes that match this contract can claim conformance regardless of internal architecture.

The full threat model, cryptographic protocol, and constant-time guarantees are in `docs/RESEARCH-MODE.md`. This section establishes the language-level contract.

#### 7.9.1 The chunk-transformer abstraction

A *chunk transformer* is a stateful object that sits between the host's raw EEG chunks and the evaluator's reward/output pipeline. Its surface contract:

```python
class ChunkTransformer:
    def step(self, raw_chunk: np.ndarray) -> np.ndarray: ...
    def reset(self) -> None: ...
```

When configured, the evaluator calls `transformer.step(chunk)` on each incoming chunk and processes the returned chunk as if it were the raw input. **Every downstream observable — reward events, output bindings, tap values per §7.8 — reflects the transformed signal, not the original.** This is required for blinding: a practitioner's observation window plotting envelopes from the "real" signal during a sham session would instantly unblind.

The identity transformer (which returns chunks unchanged) is the default. Hosts opt into a custom transformer via the runtime's `Evaluator.live(..., chunk_transformer=...)` API or equivalent.

#### 7.9.2 Standard sham types

The reference implementation ships three first-class sham transformers, each preserving and destroying different signal properties:

| Sham type | Preserves | Destroys | Use case |
|---|---|---|---|
| `time_shifted_self` | spectral statistics, artifact structure, channel relationships | temporal correlation with the person's current state | training paradigms where the *type* of signal matters but the *timing* is what carries the conditioning |
| `phase_scrambled` | power spectrum within the scrambling window | phase coherence, transient structure | training paradigms that depend on amplitude-based features (most envelope-based NF) |
| `yoked_replay` | inter-channel and temporal structure of a real recording | any link to the current person's state | designs that need a "control person's signal" as the sham, common in multi-arm studies |

Runtimes MAY ship additional sham types; the protocol whitelist (`meta.sham_strategies`, §4.1) is the safety mechanism that prevents methodologically inappropriate shams from being applied to a given protocol.

#### 7.9.3 Sealed allocation

For studies that require true blinding, runtimes SHOULD support a *sealed allocation* mode in which Refrain itself owns the randomization and conceals the result. The mechanism:

1. The host provides a list of permitted sham candidates and an X25519 public key.
2. Refrain rolls a cryptographically-random allocation (real vs sham; if sham, which type).
3. Refrain selects the corresponding transformer for the session.
4. Refrain seals the allocation decision with libsodium `crypto_box_seal` against the public key, producing an opaque token.
5. The host stores the token. Neither host nor practitioner can decrypt it.
6. Post-hoc, the holder of the matching X25519 private key (typically an independent statistician) decrypts every session's token and reconstructs the allocation matrix.

The sealed plaintext is a JSON object whose schema is fixed at the language level (so cross-runtime tokens are interoperable):

```json
{
  "version": 1,
  "condition": "real" | "sham",
  "sham_type": "time_shifted_self" | "phase_scrambled" | "yoked_replay" | null,
  "sham_params": { ... },
  "candidate_index": 0,
  "seed": "0x...",
  "timestamp": "2026-05-12T...Z",
  "refrain_version": "0.0.5",
  "protocol_id": "smr_cz_brainbit_v1",
  "protocol_hash": "sha256:..."
}
```

`protocol_hash` is the SHA-256 of the canonical-unparsed *resolved* IR — not the source file. Resolved-IR hashing means the hash captures composition (`extends`, `amend`, `remove`) and is invariant to whitespace, comment, and source-file-arrangement changes. Two sessions with the same `protocol_hash` are guaranteed to have run the same computation.

#### 7.9.4 Constraints

Runtimes claiming research-mode conformance MUST guarantee:

- **No within-session side channels.** A practitioner observing the person's session in real time MUST NOT be able to distinguish real from sham via timing patterns, event distributions, latency profiles, or any other observable. Constant-time-within-session is mandatory.
- **Observable internals reflect the processed signal.** The §7.8 tap API MUST expose values from the transformed (sham) signal during sham mode, not from the underlying raw input. Otherwise tap-based observation windows unblind the practitioner.
- **Whitelist enforcement.** Runtimes MUST reject sham candidates whose type name is not in `meta.sham_strategies`.

Constant-time *across* sessions (i.e., resistance to timing attacks aggregated over many runs) is OPTIONAL and host-configurable. See `docs/RESEARCH-MODE.md` for the threat model and the opt-in `strict_constant_time` mode.

See `docs/RESEARCH-MODE.md` for the full cryptographic protocol, per-sham-type constant-time guarantees, sealed-token format spec, and test fixtures. See `docs/EMBEDDING.md` for host-side integration.

### 7.10 Autopilot advisor

Refrain runs a fixed, deterministic decision procedure — the *advisor* — after
every chunk, turning aggregated per-sample facts into one structured piece of
advice: hold steady, keep collecting evidence, offer a direction hint, or
propose a concrete adjustment. It runs identically whether or not the
protocol declares an `autopilot { }` block (§4.12) or any per-control policy
(§4.9.5); a protocol with neither still gets observations and, where
unambiguous, hints, judged against the built-in defaults. The reference
implementation is `src/refrain/advisor.py`, ported line-for-line (same
function names, same order of operations, same message strings) by
`refrain-core/src/advisor.rs`; both are exercised by the same scripted-fact
tests and a parity check that runs identical inputs through both.

The advisor is a passive observer of the same host actions that already
exist — `step_chunk`, `set_control`, seed firing — nothing in the host
integration changes to enable it. See `docs/EMBEDDING.md` "Autopilot advice"
for the host-facing calls.

#### 7.10.1 Where it runs

The Evaluator owns one advisor instance per session and feeds it aggregated
facts at the end of every `step_chunk`, the same way it runs the baseline-seed
latch. A knob change made through `set_control` cannot bypass it — the
advisor sees every control mutation, whichever path made it (§7.10.6).

Time is counted in **session sample time** (samples processed ÷ sample rate),
never wall-clock time, and no randomness is used anywhere in the procedure.
Window edges fall on chunk boundaries, so identical chunk sequences fed to
both engines produce the same advice values (§7.10.7's rounding rules make
this exact, once compared as parsed numbers rather than raw JSON bytes —
Python and Rust format floats differently).

#### 7.10.2 Evidence window

- The window is the most recent `watch` of **clean** samples. A sample is
  *in training* when its phase is in the advisor's `phases` set, output is
  not phase-muted, and the session is not held or clock-frozen; it is
  **clean** when it is in training and no inhibit is active.
- Clean samples older than `2 × watch` of session time drop out of the
  window entirely, so evidence cannot be assembled from scraps scattered
  across a long, guard-interrupted stretch.
- Guard activity (for the guard check in §7.10.3) is measured over
  **in-training** samples in the same span — it does not require clean time,
  since an active guard is exactly what makes a sample unclean.
- **Reward rate** = clean samples with the reward condition met ÷ clean
  samples. This is the *instantaneous* condition, not the dwell-held state.
- **Check pass rate** = clean samples with that check true ÷ clean samples,
  one per named or unnamed check in the active reward bundle.
- **Chimes per minute** = reward events in the window ÷ window minutes.
  Reported for information only; it never drives a decision.

**The window restarts** when any control that feeds a reward check or an
inhibit changes — by manual `set_control`, by `apply_advice`, or by a
baseline seed firing — when the host calls `mark_equipment_change()`, or when
a new phase in `phases` begins. A manual `set_control` on such a control also
starts the `between_moves` cooldown (§7.10.3 step 12, §7.10.6), exactly as an
applied advice does — the advisor treats "the practitioner just moved this knob
by hand" the same as "autopilot just moved it" for cooldown purposes.

#### 7.10.3 Decision steps

Evaluated after every chunk; the first step that applies decides the result.

| # | Condition | Result `state` / `reason` |
|---|---|---|
| 1 | Current sample not in training | `hold` / `not_training_phase` |
| 2 | Within `equipment_settle` of the last equipment change | `hold` / `equipment_settling` (with remaining time) |
| 3 | Some inhibit's active share of in-training samples in the window exceeds its guard `max` (the worst one is reported). Only inhibits that can mute output count: when the active block declares a non-empty inhibit set, only those; otherwise every inhibit | `hold` / `guard`, with that guard's message (below) |
| 4 | Clean time in the window is less than `watch` | `collecting` / `collecting`, with progress |
| 5 | The protocol has no reward condition to judge (a continuous-only reward, or a weighted-composite reward) | `hold` / `observing` |
| 6 | The last change made through `apply_advice` went toward *harder* and reward rate is now below `low`, or toward *easier* and reward rate is now above `high`; evaluated once, on the first full window after that change | `adjust` / `reversal` — propose the pre-change value; bypasses `between_moves`. Once fired it stands until applied or dismissed, or until a later full window's reward rate is back inside the target band, which drops it and lets the normal decision take over. **After a rebalance** (step 7) that took reward below `low`, the advisor first runs the too-strict pick (§7.10.4): if it names a different check whose knob can move easier, is not hand-set against easing and was not dismissed in that direction within `between_moves`, it proposes that instead, as `adjust` / `too_strict`, also bypassing `between_moves`; dismissing it offers the plain reversal. Applying a reversal of a rebalance latches that knob (below) |
| 7 | `balance_margin` is declared, `low ≤ reward rate ≤ high`, the active reward is `all_of`, and at least two checks have a design rate (§7.10.4) and a surviving policy on the very knob that sets their line. Among those, a check whose pass rate is more than `balance_margin` above its design rate (strictly, unrounded), whose knob can move harder, is not latched and is not hand-set against tightening (§7.10.6): the one furthest above, ties by declaration order. If its knob is in cooldown (step 12's rule) this step does not apply | `adjust` / `rebalance`, tightening that knob one step |
| 8 | `low ≤ reward rate ≤ high` | `hold` / `on_track` |
| 9 | Select the limiting check (§7.10.4) | — |
| 10 | No surviving policy fixes that check | `hold` / `no_knob` (with the `limiter` entry's message, if any), or `hint` (§7.10.5) when the protocol declares no knob policies at all and the trace is unambiguous |
| 11 | The knob is at its limit in the needed direction | `hold` / `at_limit` |
| 12 | Less than `between_moves` since the last applied (or manual) change, or the same knob and direction was dismissed within `between_moves` | `hold` / `cooldown` (with `eligible_at_s`) |
| 13 | Otherwise | `adjust` / `too_strict` or `too_easy`, with the proposed value. When the move would undo a practitioner's hand-set change (§7.10.6) the result's `auto_allowed` is `false` and the message ends "`<label>` was set by hand, so this is a suggestion only." |

A protocol with no knob policies still runs every step; steps 6 and 7 never
fire (there is no applied change to reverse and no policy to rebalance), and
step 10 yields `hint` or `no_knob`. `observing` (step 5) is a reason, not a special case elsewhere in
the procedure — a continuous-only protocol reports collecting/guard/phase
holds exactly like any other, it simply never reaches a reward-rate judgement.

**Guard message.** A guard with no `say` reports "`<inhibit>` guard active
`<n>`% of training time."; a guard with `say = "<text>"` reports "`<text>`
(`<inhibit>` guard active `<n>`% of training time)."

**Rebalance message.** "`<head>` `<check>` is met `<n>`% of clean time, above
its design rate of `<d>`%, so it is hardly being trained. Raise|Lower
`<label>` `<current>` -> `<proposed>`." — `<head>` being the usual "Reward
met … (target …)." sentence.

#### 7.10.4 Which check

**Design rate.** A check has one when its line is fixed and was set from the
trainee's own warm-up: `above`/`below(S, k)`, or `(S, "t")` with
`t = absolute(value: k)`, where the knob `k` is seeded by `percentile` (§4.9.4)
with no `scale`, measured from the very stream `S` the check compares. The
seed's percentile *p* is then the share of time the line was designed to
pass: *p*% for `below`, (100 − *p*)% for `above`. The value is captured when
the seed writes the control (a `target_pct` that names a `percent` control is
read at that moment, so changing that control later does not move a line
that was already drawn); a re-seed captures it again, and a seed that never
fires leaves the check with none. A rolling `percentile` threshold has none
(its pass rate follows the knob by construction), nor does a limit seeded
from a different stream or scaled — a guard set at a multiple of the
warm-up median — nor any check of an `any_of` reward. The trace is a pure
function of the IR (`design_sources` in `advisor_trace.py` and `advisor.rs`),
so it needs no wire field. Each advice result's `limiter` carries the check's
`design_rate` (or `null`).

- **Too strict** (reward rate below `low`): find the check with the
  **lowest** pass rate, ties by declaration order. If it has no design rate,
  it is the limiter (a real limiter with no knob, or a guard echo, is never
  passed over). Otherwise the limiter is the check **furthest below its own
  design rate** (largest design − pass rate) among those with one, ties by
  declaration order. If that check's knob is hand-set against easing
  (§7.10.6), another check with a design rate is preferred only if it is
  strictly below that rate, has a surviving policy that can move easier and
  is not hand-set itself (the furthest below wins); otherwise the hand-set
  one stays the limiter and the advice is a suggestion only. Autopilot never
  loosens a check at or above its design rate to compensate — if the
  limiting check has no knob, it holds and says why.
- **Too easy** (reward rate above `high`): the first check named in
  `tighten_first` that has a surviving policy not already at its harder
  limit and not hand-set against tightening; if `tighten_first` is absent or
  every named check in it is exhausted, the check with the **highest** pass
  rate.

#### 7.10.5 Direction hints (no policy)

When a protocol declares **no knob policies at all**, the advisor still tells
a practitioner which way to move a setting, when it can determine that
unambiguously from the protocol's own expressions — without ever proposing a
value or allowing automatic application. (An uncovered limiter in a protocol
that *does* declare some knob policies gets `no_knob` instead, not a hint —
an author who wrote policies and left one check uncovered made a choice.)

The resolver traces, for each reward check, the single knob that determines
its threshold and the direction raising that knob moves the check:

| Check shape | Knob position | Higher knob value makes the check… |
|---|---|---|
| `above(S, k)`, `k` a control ref | — | harder |
| `below(S, k)`, `k` a control ref | — | easier |
| `above(S, "t")`, `t = absolute(value: k)` | | harder |
| `below(S, "t")`, `t = absolute(value: k)` | | easier |
| `above(S, "t")`, `t = percentile(target_pct: k, …)` | | harder |
| `below(S, "t")`, `t = percentile(target_pct: k, …)` | | easier |
| anything else (knob inside a derive formula, arithmetic on the threshold, more than one knob) | | ambiguous — no hint |

A hint is emitted only when exactly one live-tunable knob of an eligible kind
(§4.9.5) determines the limiting check's threshold, the trace is unambiguous,
and the knob feeds no inhibit. The hint names the knob, its label, and the
direction ("lower is easier") — never a proposed value. The same trace backs
compile-time rule V3 (§6.7): a declared `higher_is` that contradicts this
trace is refused. When the trace is ambiguous, `higher_is` cannot be checked,
so rule V18 limits that knob to `apply = "suggest"`.

The tracer is a small, table-driven function implemented identically in both
engines (`src/refrain/advisor_trace.py`, the `trace` section of
`advisor.rs`) and run at load time over the resolved IR alone. It needs no
new wire field, so hints are available for every existing protocol without
changing its compiled IR-JSON or `content_hash`.

#### 7.10.6 Recommendation lifecycle

Each `adjust` or `hint` result carries an id — `adv-NNNN`, a per-session
counter, deterministic and identical across engines. The id is kept
unchanged while the knob, direction, and proposed value don't change, so
advice does not flicker chunk to chunk.

| Event `kind` | Emitted by | When |
|---|---|---|
| `suggested` | advisor | A new id is first emitted. |
| `superseded` | advisor | A standing id is replaced by a different result at decision steps 4–13, or by a manual control change. |
| `blocked` | advisor | A standing id is replaced by a hold at steps 1–3 (carries the hold reason). |
| `applied` | `apply_advice` | With `by: "practitioner"` or `by: "autopilot"`, and the from/to values. |
| `dismissed` | `dismiss_advice` | |
| `changed_manually` | `set_control` | Knob, from, to — only for a control that feeds a reward check or an inhibit. Writing the value a control already has is a no-op: no event, no window restart, no cooldown. |
| `equipment_change` | `mark_equipment_change` | |

Routine `collecting` and `on_track` results are not events; only transitions
between results are logged.

**A practitioner's hand-set change is not undone automatically.** A manual
`set_control` that moves a knob with a surviving policy records the direction
that would take it back. Until the record clears, any advice moving that knob
in that direction still appears, but with `auto_allowed: false`, so
`apply_advice(id, by = "autopilot")` refuses it and the practitioner decides;
moves further in the practitioner's own direction are unaffected. The record
clears when a new training phase starts, when a seed writes the control, when
the practitioner applies advice on it, or when a later manual change
re-records it. (Advisor v1 eased a hand-set line three minutes after a
practitioner tightened it on purpose.)

**Rebalance latch.** A knob is not rebalanced (§7.10.3 step 7) again for the
rest of the phase once advice that eases it is applied, once a reversal of
its rebalance is applied, or once its rebalance is dismissed. The latch
clears when a new training phase starts or when a seed or manual change
writes that knob. Without it a band could be tightened, reversed and
tightened again every few minutes on a live trainee.

#### 7.10.7 Determinism, and advice is not a tap

Every advice result and every audit event carries `advisor_version`
(currently `"2"`), so a session record shows exactly which built-in defaults
and decision rules produced it, independent of the protocol's own version.
Version `"2"` added design rates, the `rebalance` step, the follow-up after a
rebalance, hand-set protection and the `limiter.design_rate` key; a protocol
with no seeded fixed line, no `balance_margin` and no manual change to a
policy knob gets the same advice as `"1"`, apart from the version string and
a `null` `limiter.design_rate`.

Numbers are rounded to 6 decimal places before serialization
(`r6(x) = floor(x·1e6 + 0.5)/1e6`, mirrored for negatives) and percentages are
shown as `floor(x·100 + 0.5)` — the identical formula in both engines.
Neither engine uses the host language's built-in `round()`, because Python
rounds half-to-even and Rust's `round()` does not; using either directly
would desynchronize the two engines on exact half-way values. Every key of
the advice result described in `docs/EMBEDDING.md` is always present, with
`null` where a field does not apply to the current state — hosts never need
to check for a missing key.

**Advice is not a tap.** `advice()`, `autopilot_policy()`, and
`drain_advice_events()` are dedicated `Evaluator` accessors, not part of the
§7.8 tap API — the tap key-set is pinned by an exact-equality parity test,
and autopilot introduces no new tap keys, the same decision `seed_report()`
made for baseline seeding.

---

## 8. CRED-nf mapping

Every CRED-nf checklist item about what the protocol *computes* maps to a Refrain field; the two items about who a study enrolled are host-side (see the table). A complete protocol generates a CRED-nf-compliant supplement table via `refrain export cred-nf`.

| CRED-nf item | Refrain location |
|---|---|
| Pre/post outcome measures | `meta.outcome_measures` |
| Indication / population | host-side only — the reference library ships no indication or population tags (see `refrain-protocols`) |
| Control / sham condition | `meta.control_ref`, `meta.sham_strategies` (§4.1), plus the sealed-allocation token (§7.9) for studies that ran randomised sham |
| Citation / prior literature | `meta.citation` |
| Adverse event monitoring | `meta.safety_monitoring` |
| Exact electrode locations | `requires.channels`, `input.*.montage` |
| Reference electrode | `input.*.montage` (referential) |
| Sampling rate | `requires.sample_rate` |
| Filter design (band, order) | `derive.*.pipeline` (bandpass entries) or `derive.*.formula` |
| Online artifact rejection | `inhibit.*.metric`, `inhibit.*.action` |
| Threshold algorithm | `threshold.*.type` |
| Number of sessions | `session.schedule` |
| Session duration | `session.phases[*].duration` |
| Reward modality | `output.*` bindings |
| Reward contingency timing | declared latency + `output.*` smoothing |
| Feedback signal computation | `derive.*` chain |
| Software / hardware used | `meta.runtime`, `meta.amplifier_model` (auto-filled by runtime) |

The compiler's CRED-nf coverage report flags any unfilled fields.

---

## 9. Versioning

Protocols and the language schema are versioned independently.

### 9.1 Protocol version

Declared in `meta.version` per protocol file. Semantic-versioned. Useful for protocol-pack consumers.

### 9.2 Schema version

Declared via the file header convention (or a `schema_version` field in `meta` if not at file top). Format: `v<major>.<minor>`.

- **Minor bumps** are backward-compatible: new constructs added; old constructs still parse and execute.
- **Major bumps** may break compatibility. Runtimes must not silently load major-mismatched files.

### 9.3 Runtime compatibility

A runtime declares the schema versions it supports. A protocol whose schema is newer than the runtime supports is refused at load with a clear diagnostic.

Implemented in `refrain-core`: a runtime built against IR-JSON `"0.3"` refuses a protocol tagged with any newer schema at load, rather than deserializing it with unrecognized fields silently ignored. Control baseline seeding (§4.9.4) is the feature that first depends on this gate — an older runtime that ignored an unrecognized `seed` field would run the protocol unbaselined, which is worse than refusing to load it.

---

## 10. Open design questions

The strawman is incomplete in several places. These are flagged for discussion, not decision:

1. **Vector stream syntax.** §5.2 sketches the type, but the v0.0 surface syntax for vector reductions (e.g., `pct_in_range`) is underspecified. LZT-class protocols depend on getting this right.

2. **Source-space NF.** The `source_project` montage is named in §4.3 but its semantics — particularly how the inverse operator is sourced — is hand-waved.

3. **Custom output channels.** v0.0 limits `output` to a fixed channel list. Allowing extensions (e.g., a research lab's haptic feedback channel) is plausible but not specified.

4. **Time-locked paradigms.** ERP-NF and stimulus-locked NF do not fit the streaming-pipeline model. v0.0 declares them out of scope; whether a future v0.x adds an `epoch_locked` derivation is undecided.

5. **The norms-provider interface.** Live z-score training requires external normative data. The interface (`norms.power_db.lookup(age, channel, band)` or similar) is sketched but not specified.

6. **Session-level scheduling.** `session.phases` is declared; `session.schedule` (multi-session arc, e.g., "30 sessions over 8 weeks, every 2 days") is not.

7. **Reserved-word collisions.** Identifiers like `bipolar`, `bandpass` may collide with `custom` declarations. The naming convention for primitives may need a namespace separator.

8. **Diamond inheritance order.** §11 specifies "last-amend-wins" for amendments along a single inheritance chain. Multi-inheritance is excluded for v0.0.

9. **Event-stream cost trade-offs.** `event.holds` and the rising-edge event are derivable from the same underlying state, but the runtime cost of supporting both consumption modes for every event_stream by default may motivate an opt-in declaration.

10. **`align_to` interpolation modes.** v0.0 defaults to sample-and-hold for explicit alignment; whether `mode: "interpolate"`, `mode: "average"`, or other reduction strategies belong in the standard library is open.

---

## 11. Composition and inheritance

A protocol may extend another protocol via the `extends` clause:

```refrain
protocol "child" extends "library/parent@1.2" { ... }
```

The protocol reference must include a major version (`@1`, `@1.2`, etc.). The parent is loaded recursively at compile time; the merged protocol is what executes.

### 11.1 Default merge semantics

Different blocks have different default behaviors when both parent and child declare them:

| Parent / child collision | Default behavior |
|---|---|
| `meta.<field>` | Child field overrides parent field; unmentioned fields inherit |
| `requires.<field>` | Child field overrides parent field; unmentioned fields inherit |
| Named `input "X"`, `derive "X"`, `threshold "X"`, `inhibit "X"`, `custom "X"` | Child re-declaration **replaces** parent's same-named block in full |
| `reward` (singleton) | Child's reward block replaces parent's |
| `output` (singleton) | Child's output block replaces parent's |
| `controls.<name>` | Child control overrides parent same-named control; unmentioned controls inherit |
| `session` | Child replaces parent |

A new named block in the child (one whose name doesn't appear in the parent) extends the set.

The principle: *the most common operation in practice is "I want this protocol but with a different placement / different threshold / different ORF default."* Named-block default is replace (unambiguous intent when re-declared); for partial override, use `amend`; for deletion, use `remove`.

### 11.2 `amend` — partial override

To override specific fields of a parent's block while keeping the rest:

```refrain
amend inhibit "emg" {
  threshold = absolute(15 uV2)   // override just this field
  // metric, action inherited from parent's emg inhibit
}

amend reward {
  continuous = sigmoid("smr" / "smr_t", midpoint: 1.0, steepness: 5)
  // event inherited from parent
}

amend meta {
  description = "Stricter emg threshold variant"
}
```

`amend` requires the named target to exist in the parent. Amending a non-existent target is an error: "amend target not found in parent."

### 11.3 `remove` — explicit deletion

To remove a parent's named block:

```refrain
remove inhibit "emg"
remove inhibit "high_beta"
remove derive "high_beta_envelope"
```

`remove` requires the named target to exist; removing a non-existent target is an error. Removing a `final` declaration is also an error (see §11.4).

### 11.4 `final` — un-overridable parent declarations

Parent protocols may mark declarations as `final`, preventing child override or removal. `final` applies to **named declarations** (`input`, `derive`, `threshold`, `inhibit`, `custom`) and to **controls** (including `placement` controls).

**Named declarations:**

```refrain
// In library/safety_base@1.0
inhibit "safety_emg" {
  metric    = bandpower(input: "raw", band: (50 Hz, 100 Hz), window: 100 ms)
  threshold = percentile(target_pct: 99, window: 2 min)
  action    = mute(release: 200 ms)
  final     = true   // children cannot remove or amend
}
```

Children attempting to redeclare, amend, or remove a `final` parent declaration produce a compile error. Useful for safety-critical artifact rejection that should survive composition.

**Controls (including `placement`):**

```refrain
controls {
  site = placement { kind = "active"; default = "F3"; allowed = ["F3"]; final = true }
  //                                                                     ^^^^^^^^^^
  // children cannot redeclare this control; bindings overrides are rejected at resolve time
}
```

A `final` control is:
- Protected from child redeclaration in composition (a compile error if a child redeclares it).
- Protected from `bindings` override at resolve time: `resolve(..., bindings={"site": "Cz"})` raises `ResolveError` when `site` is `final`.

### 11.5 Schema version compatibility

`extends "library/foo@1.2"` requires the parent's schema version (declared in its `meta`) to be `1.x` for some `x ≤ 2` if the child's schema version is `1.x`. Major-version mismatch is an error. Newer-child-on-older-parent within the same major is permitted. Older-child-on-newer-parent within the same major produces a warning ("you may not be using new features available in the parent").

### 11.6 Chained inheritance

Chained inheritance (`A → B → C`) is supported. Multiple inheritance is *not* supported in v0.0; a protocol may extend at most one parent.

When B amends a field of A, and C also amends the same field, C wins (last-amend-wins along the inheritance chain). Children always see their immediate parent's view, with their own overrides applied on top.

---

*This is v0.0r1 strawman. Comments, disagreements, counter-proposals welcome.*
