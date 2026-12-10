# Refrain Standard Library v0.0

**Status:** strawman draft (v0.0r1)
**Companion docs:** [`SPEC.md`](./SPEC.md), [`TOUR.md`](./TOUR.md)

This document lists the primitives in the Refrain v0.0 standard library, plus the cross-cutting facilities (stream arithmetic, rate alignment, event streams) that protocols use throughout. The library is intentionally small — it covers what's needed to faithfully express SMR/theta-beta, Othmer ILF, alpha-theta, and basic z-score training. Coverage of more advanced EEG neurofeedback protocols (source-space NF, network coherence training, phase-based protocols) requires additional primitives slated for v0.1+.

Each primitive entry follows a consistent shape:

- **Signature** — input and output stream types
- **Parameters** — required and optional, with defaults
- **Behavior** — semantics in plain language
- **Example** — minimal usage
- **Notes** — caveats, citations, related primitives

---

## Stream arithmetic

Within `formula` derives, reward expressions, and output bindings, streams can be combined using arithmetic and comparison operators. Operations are **element-wise per sample** with strict unit checking.

### Arithmetic operators

```
stream<T> + stream<T>   ->  stream<T>
stream<T> - stream<T>   ->  stream<T>
stream<T> * stream<T>   ->  stream<T·T>      // unit composition
stream<T> / stream<T>   ->  stream<dimensionless>  if T's match
                            stream<T1/T2>          otherwise
```

Mixing scalar literals with streams broadcasts:

```
stream<T> + T_literal   ->  stream<T>
T_literal * stream<T>   ->  stream<T>
```

### Comparison operators

```
stream<T> > stream<T>   ->  stream<boolean>
stream<T> > T_literal   ->  stream<boolean>
```

Same for `<`, `>=`, `<=`, `==`, `!=`.

### Conditional expressions

The ternary operator `cond ? a : b` produces a stream from a boolean stream and two value streams:

```
stream<boolean> ? stream<T> : stream<T>   ->  stream<T>
stream<boolean> ? stream<T> : T_literal   ->  stream<T>
```

Used heavily in output gating:

```refrain
audio_gain = reward.event.holds ? reward.continuous : 0
```

A **switch conditional** is the other form: its condition is a `boolean`
control (a run-time on/off switch) and both branches are control expressions —
numbers, numeric controls, `+ - * /`, nested switches. It is a scalar, accepted
wherever a control reference is, and as an operand inside a stream expression
(SPEC §4.9.6):

```refrain
type    = absolute(value: drowsy_guard ? drowsy_guard_uv : 1000000000 uV)
formula = "emg_smooth" / (artifact_guard ? margin : 1)
```

### Unit safety

The compiler rejects unit-incompatible operations:

```refrain
"smr_envelope" + "orf"   // ERROR: stream<scalar uV> + Hz
```

Operations that reduce dimensionality (e.g., `uV / uV → dimensionless`) are tracked through the type system. Operations that compose units (e.g., `Hz * s → dimensionless`) are also tracked.

---

## Rate alignment

### `align_to` *(planned; not in the v0.22.0 registry)*

```
align_to(source: stream_ref, target: stream_ref)  -> stream<T>
align_to(source: stream_ref, rate: Hz)             -> stream<T>
align_to(source: stream_ref, target: stream_ref,
         mode: "hold" | "interpolate" | "average") -> stream<T>
```

Aligns a stream's rate to either another stream's rate or a fixed rate.

- **`mode: "hold"`** (default) — sample-and-hold (forward-fill). Last value persists between samples.
- **`mode: "interpolate"`** — linear interpolation between samples.
- **`mode: "average"`** — when downsampling, average over the window (more accurate for noisy signals).

```refrain
formula = align_to("raw_envelope", target: "auto_ranged_signal") > "auto_ranged_signal"
```

The compiler emits an error when streams of different rates appear in arithmetic without alignment, suggesting the appropriate `align_to` call.

> **Not implemented in v0.22.0.** `align_to` is absent from the primitive
> registry and fails with "unknown primitive". The evaluator still takes a
> single `sample_rate_hz`, so there are no mixed-rate streams to align yet
> (see `docs/DESIGN-NOTES.md`). The signature above is the intended shape,
> not a description of what runs.

---

## Acquisition

Acquisition primitives transform raw amplifier channels into named input streams.

### `bipolar`

```
bipolar(plus: channel_name, minus: channel_name) -> stream<scalar uV>
```

Differential signal between two electrodes. Output equals `samples[plus] - samples[minus]` per sample.

```refrain
input "ilf" {
  montage = bipolar(plus: "T3", minus: "T4")
}
```

### `referential`

```
// scalar form
referential(active: channel_name,
            reference: channel_name | "linked_ears" | "common_average")
            -> stream<scalar uV>

// vector form
referential(channels: [channel_name, ...],
            reference: ...) -> stream<vector<N> uV>
```

Single-active-electrode signal referenced to another electrode, the average of two earlobe electrodes (`linked_ears`), or the running mean of all available channels (`common_average`).

```refrain
input "raw_19ch" {
  montage = referential(channels: standard_19, reference: "linked_ears")
}
```

### `passthrough`

```
passthrough() -> stream<scalar uV>
passthrough(input: stream<scalar T>) -> stream<scalar T>
```

Identity montage: carries a **single** raw channel through unchanged, with no
software re-referencing. The first-class form of the
`referential(reference: "device")` workaround — use it for non-EEG single-channel
inputs (e.g. an HRV tachogram). Requires a one-channel source; for a
multi-channel source, name the channel with `referential`/`bipolar` instead.

```refrain
input "tachogram" {        // 4 Hz cardiac tachogram, single channel
  montage = passthrough()
}
```

The `input:` form is an identity over a stream rather than over a raw channel.
It exists because an `inhibit`'s `metric` has to be a primitive call, so naming
one derive as the metric means wrapping it in something; `passthrough` is the
wrapper that leaves the value alone. (`rectify` is the other call used this
way, and it takes the absolute value — which is wrong whenever the sign of the
metric matters.)

```refrain
inhibit "contact_loss" {
  metric    = passthrough(input: "skin_rate")
  threshold = absolute(value: 0.5 uV)
  action    = mute(release: 500 ms)
}
```

> `backend="rust"` does not accept the `input:` form — see
> `docs/MIGRATING-TO-RUST-BACKEND.md` §2.

### `select_channel` *(planned; not in the v0.22.0 registry)*

```
select_channel(channel_name) : stream<vector uV> -> stream<scalar uV>
```

Extracts a single channel from a multi-channel stream. Used inside `formula` or `pipeline` when you have a 19-channel input but want a single-channel derivation.

> **Not implemented in v0.22.0** — absent from the primitive registry.

### `source_project` *(stub for v0.1)*

```
source_project(operator: norms.inverse_operator,
               roi: roi_name | "all") -> stream<scalar | vector uV>
```

Projects sensor-space signal to source space using a precomputed inverse operator. The operator is a runtime-supplied asset; sensor-space recorder doesn't ship one.

> **v0.0:** stub only; `source_project` is named here for completeness and is subject to design.

---

## Spectral operators

### `bandpass`

```
bandpass(band: (low_Hz, high_Hz), order: int = 4)        -> stream<scalar uV>
bandpass(center: Hz, bandwidth: ratio | (low_Hz, high_Hz),
         order: int = 4)                                  -> stream<scalar uV>
```

Bandpass filter via Butterworth biquad cascade. Two parametrizations supported:

- **Edge-frequency form:** `band: (low, high)` — the standard.
- **Center-bandwidth form:** `center: f, bandwidth: ratio(R)` — convenient for ORF-based protocols where center is a control. The helper `ratio(R)` is a constructor that means edges at `(center / sqrt(R), center * sqrt(R))`.

```refrain
bandpass(band: (12 Hz, 15 Hz), order: 4)
bandpass(center: orf, bandwidth: ratio(2.5))
```

**A centre or an edge can be arithmetic on a control** (SPEC §4.9.7), so one
control can place several related bands and an operator has one number to set
rather than three to keep in step:

```refrain
controls { alpha_peak = frequency { default = 10 Hz; range = (7 Hz, 13 Hz) } }

bandpass(center: alpha_peak,     bandwidth: ratio(1.25), order: 4)   // alpha, at the peak
bandpass(center: alpha_peak / 2, bandwidth: ratio(1.25), order: 4)   // theta, at half of it
bandpass(center: alpha_peak / 4, bandwidth: ratio(1.25), order: 4)   // delta, at a quarter
bandpass(band: (alpha_peak - 2 Hz, alpha_peak + 2 Hz), order: 4)     // edges around it
bandpass(band: (alpha_peak * 0.8, alpha_peak * 1.2), order: 4)       // edges in proportion
```

The expression may use number literals, numeric controls and `+ - * /`.

**The unit is checked.** A centre or edge must come out as a frequency: Hz
multiplied or divided by a plain number is Hz, and Hz plus or minus Hz is Hz.
Anything else is refused at resolve time with the line it is on —
`center: gain_uv / 2` (a voltage), `center: alpha_peak * alpha_peak`, an edge
in `ms`. A bare number is read as Hz, as before. This applies to a literal and
a plain control too: `center: 5 uV` and `center: <a voltage control>` used to
run as that many Hz and are now errors. The same check covers the `band` of
`bandpower`, `coherence` and `band_envelope`.

**A band is fixed when the protocol is compiled.** The filter is designed once,
from the control's `default` or the compile-time `settings` value that replaces
it (`settings = {"alpha_peak": 9.5}` moves all five bands above together). A
run-time `set_control` on that control does **not** retune the filter, on
either engine — for a plain `center: alpha_peak` and for `alpha_peak / 2`
alike, so bands derived from one control cannot drift apart mid-session. To
change a person's peak, compile again with the new setting. (Live recompute of
filter coefficients is deferred; see `docs/EMBEDDING.md`. When it arrives, a
derived band will follow its control through the same binding a plain one
uses.) Because the value
is known at compile time, a band that reaches the Nyquist frequency at the
declared defaults is refused at resolve time whether it is written as a
literal, a control or arithmetic.

### `ratio`

```
ratio(R: number) -> bandwidth_ctor
```

Bandwidth constructor for `bandpass`'s center-bandwidth form. `ratio(R)` means
edges at `(center / sqrt(R), center * sqrt(R))` — a constant-Q band, so the
width tracks the center as a practitioner retunes it. Only meaningful as
`bandpass(bandwidth:)`; it is not a stream primitive.

### `hilbert`

```
hilbert() -> stream<complex uV>
```

Analytic signal via Hilbert transform. Default `kind="fir"` is a windowed FIR with bounded group delay declared in the primitive's budget. Output is complex; pair with `magnitude()` for envelope.

```refrain
pipeline = [
  bandpass(band: (8 Hz, 13 Hz)),
  hilbert(),
  magnitude(),  // -> envelope in uV
]
```

**Low sample rates (e.g. a 4 Hz HRV tachogram).** The FIR Hilbert's group delay is fixed in *samples* (`taps=65` → 32 samples = **8 s at 4 Hz**), which is far too slow for biofeedback. `hilbert(kind="iir_allpass")` provides a low-group-delay analytic signal for EEG-rate bands, but near DC (the 0.04–0.15 Hz band sits at 2–7.5 % of a 4 Hz Nyquist) even an IIR Hilbert is latency-bound. **For low-Fs envelopes, prefer `rectify() + smooth(tau)`** — it adds essentially no latency beyond the `smooth` the protocol already budgets and tracks the rhythm's amplitude faithfully (validated correlation ≈0.96 against a known envelope on a 0.1 Hz rhythm at `tau=4 s`):

```refrain
pipeline = [
  bandpass(band: (0.04 Hz, 0.15 Hz), order: 4),
  rectify(),
  smooth(tau: 4 s),   // -> low-latency LF envelope at 4 Hz
]
```

### `band_envelope`

```
band_envelope(band: (low_Hz, high_Hz), latency: duration,
              taps: int = auto,
              kind: "tapered" | "weighted" = "tapered") -> stream<scalar uV>
```

A band's amplitude envelope in **one stage, with the feedback delay as a
declared parameter**. Replaces the four-stage idiom:

```refrain
// four stages; the delay is whatever they sum to
pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude(), smooth(tau: 250 ms) ]

// one stage; the delay is the number you wrote
pipeline = [ band_envelope(band: (12 Hz, 15 Hz), latency: 250 ms) ]
```

Least-squares complex FIR, per Smetanin, Belinskaya, Lebedev & Ossadtchi
(2020), "Digital filters for low-latency quantification of brain rhythms in
real time", *J Neural Eng* 17(4) 046022,
[doi:10.1088/1741-2552/ab890f](https://doi.org/10.1088/1741-2552/ab890f). The
desired response is `e^{-jωD}` inside the band and 0 outside, positive
frequencies only so the output is analytic; the magnitude of that is the
envelope. `D` is the declared `latency`.

The point is not that the filter family is cleverer — at positive delay it is
equivalent to a windowed-DFT Hilbert, as the paper says. The point is that
**four delays become one, and an author can name it.** In the four-stage chain
each stage contributes its own lag additively, no single stage is at fault, and
there is no way to express "this latency, best available accuracy."

The envelope is calibrated to the same amplitude as `hilbert() + magnitude()`,
so `absolute(6 uV)` means the same thing before and after a conversion.

**Measured** on 11 corpus EEG recordings at Cz, 12–15 Hz, against a zero-phase
reference envelope: a median of **206 ms saved at equal accuracy** (range
102–266 ms) versus the four-stage chain. On 8–12 Hz at P4, a median of 265 ms
(n=12). At a band width and delay matched to the paper's (4 Hz, 100 ms) this
implementation measures r = 0.84 against its reported 0.85 ± 0.1.

**Latency is not a free parameter below a point.** A short declared delay
truncates the ideal two-sided response, and that truncation *is* the accuracy
cost. The same filter at 100 ms measures r = 0.84 on a 4 Hz band but r = 0.37
on SMR's 3 Hz band: the method transfers, the band width does not. Narrow bands
with a loud neighbour are the weak case — eyes-closed alpha sitting just below
12–15 Hz leaks in. `kind: "weighted"`, below, is the design for that case.

**`kind` — two designs, two trades.** Both are one complex FIR at a declared
delay; they differ in which taps they keep and how they shape the stopband.

| | `"tapered"` (default) | `"weighted"` |
|---|---|---|
| Design | Ideal response under a Hann taper reaching `D` taps either side of tap `D` | Weighted least squares (the paper's wcFIR, eq. 10–11) over a model spectrum; keeps the taps after `D` |
| Transition, 12–16 Hz, gain at 11 Hz | −13 dB at 320 ms, −7 dB at 200 ms | −21 dB from 200 ms, −18 dB at 160 ms |
| Far stopband (35 and 60 Hz) | −65 dB or lower | −31 to −61 dB depending on latency; −36 and −42 dB at 180 ms on 12–16 Hz |
| In-band group delay | exactly `D` | not constant: ripples mid-band from about 40 ms under `D` to slightly over it, and rises to roughly 100–150 ms over `D` toward the band edges. The envelope's realised lag is `D` plus 0–16 ms on a 4 Hz band, up to 24 ms on a 3 Hz one |
| Step in amplitude | no overshoot | overshoots by 5–8% of the step, most at the shortest latencies |
| Accuracy vs latency | rises throughout | plateaus near r = 0.97–0.98 |
| Use when | latency is about two bandwidth-periods (`2/B`) or more | latency is shorter than that |

```refrain
// 4 Hz band: one bandwidth-period is 250 ms. 200 ms is under two of them.
pipeline = [ band_envelope(band: (12 Hz, 16 Hz), latency: 200 ms, kind: "weighted") ]
```

**Measured** on 12 resting recordings (OpenNeuro ds003478, eyes open and
closed, Cz against linked mastoids, 250 Hz, four minutes each, held out from
anything the design was tuned on), against a zero-phase reference of the same
band — r as median / worst recording:

| Declared | `"tapered"` 12–16 Hz | `"weighted"` 12–16 Hz | `"tapered"` 12–15 Hz | `"weighted"` 12–15 Hz |
|---|---|---|---|---|
| 160 ms | 0.598 / 0.480 | 0.942 / 0.912 | 0.492 / 0.354 | refused |
| 200 ms | 0.719 / 0.635 | 0.964 / 0.952 | 0.598 / 0.481 | 0.933 / 0.906 |
| 240 ms | 0.813 / 0.765 | 0.970 / 0.966 | 0.705 / 0.619 | 0.958 / 0.943 |
| 320 ms | 0.914 / 0.897 | 0.971 / 0.963 | 0.855 / 0.816 | 0.973 / 0.967 |
| 400 ms | 0.955 / 0.944 | 0.977 / 0.970 | 0.922 / 0.906 | 0.974 / 0.967 |

Recording by recording, the weighted design reaches each one's own tapered
accuracy at 320 ms by **180 ms at the latest** on both bands (median 140 ms at
12–16 Hz). The same holds scored against a brick-wall reference instead of a
Butterworth one, on eyes-open and eyes-closed stretches separately, and at C3,
C4 and an unreferenced Cz. It does **not** hold at generous latencies: at
22–30 Hz the tapered design is ahead from 260 ms, at 13–19 Hz from 360 ms, at
15–20 Hz from 420 ms, at 12–16 Hz from about 520 ms. That crossover is why
this is a choice and not a new default.

Three things about those numbers:

- **The weights are a model, not the subject's spectrum:** power as `1/f²`
  above 1 Hz on a white floor that meets it at 20 Hz. Weights taken from each
  subject's own training minute, from the other eleven subjects, and from the
  model give medians within 0.01 of each other at every latency from 160 ms
  (0.02 on the worst recording). The gain
  is in being weighted and one-sided, not in whose spectrum it is — and a
  model bakes at resolve time, where a measured spectrum cannot.
- **Most of the gain is the taps after `D`, not the weighting.** At 320 ms
  the tapered design reads 0.914, the same kernel with its tail kept 0.965,
  and the weighted one 0.971. Weighting matters most below one
  bandwidth-period: at 160 ms it is 0.89 unweighted against 0.94.
- **The white floor is what makes it safe.** Without it the design buys
  low-frequency rejection with high-frequency rejection: 20 µV of added 60 Hz
  took the 160 ms envelope from 0.943 to 0.872 (worst recording 0.792). With
  it, 0.925 (0.890). The tapered design does not notice mains at all, and
  where the input is dominated by mains or muscle rather than by EEG it is
  still the safer filter.

**`"weighted"` refuses a latency under half a bandwidth-period** (`0.5/B`:
125 ms on a 4 Hz band, 167 ms on a 3 Hz one). Below it the output lags by more
than the latency declared — 25–50 ms over, measured — and a declared latency
the output does not have is the failure this primitive exists to prevent.
Between 0.5 and 0.8 periods expect it 12–16 ms over; from 0.8 up, within 4–8.
`taps` defaults to the delay plus three bandwidth-periods (239 at 200 ms,
12–16 Hz, 250 Hz) and is refused under the delay plus one. That is more state
than the tapered design carries: a narrow band on a fast amp exceeds the 8 KB
this primitive's budget was measured at (a 2 Hz band at 250 Hz is about
11 KB), so check the cost report.

**What has not been measured.** These are twelve recordings from one
laboratory and one amplifier, clean by construction (crest factor 2.7–3.8),
so the worst case here is a mild one: nothing in it resembles a low-amplitude
subject on a dry-electrode amp. And correlation against a reference measures
fidelity, not whether a trainee learns faster on the shorter delay.

**Sizing (`"tapered"`).** The filter span must be at least ~2× the declared delay. Below
that the taper is truncated and accuracy collapses with no other symptom
(measured at 256 Hz with a 360 ms delay: r = 0.873 at 2×, 0.743 at 1.75×,
0.437 at 1.4×). `taps` is therefore derived from `latency` by default and a
span under 2× the delay is **refused at build time**, not run. Pass `taps`
explicitly only to widen it. Above 2× accuracy is flat, so the declared
latency is the only thing that sets it.

**Cold start.** The filter needs its full span of history before its output
means anything — about 0.8 s for a 250 ms latency at 250 Hz, and its FIR delay
line starts zero-filled, so the first samples are an artifact rather than a
measurement. #93's warm start fixed the IIR stages (`bandpass`, `bandpower`,
`smooth` now seed their state from their first sample); the FIR delay lines
here and in `hilbert` still fill from zero, which is why this primitive wants
a warmup phase even though those no longer do. A protocol with a warmup phase absorbs this for free
(`phase "warmup" { ... }`), and the EEG protocols all have one. A protocol
**without** a warmup phase will show a rising envelope for the first second
of the session, so give the primitive one.

**Low sample rates.** This is an EEG-rate primitive. For a 4 Hz HRV tachogram
use `rectify() + smooth(tau)` — see `hilbert` above and DESIGN-NOTES §7a. A
declared latency shorter than 3 samples at the target rate is refused.

**Both backends.** Evaluated by the Python evaluator and the portable Rust
core, which are held to sample-for-sample parity by the drift gate
(`refrain-core/tools/check_equivalence.py`). Filter design stays in Python: the
core receives the finished complex taps as `fir_taps_re` / `fir_taps_im` and
runs the convolution — which is also why `kind` is not a wire change: it
selects the taps Python bakes, and a core that has never heard of the argument
runs the identical filter. Those coefficient fields are new in IR-JSON v0.5, so a
protocol using this primitive emits a v0.5 document and needs a runtime that
accepts v0.5 — an older core refuses it at load with an explicit version
error rather than running it with the stage silently dropped.

### `bandpower`

```
bandpower(input: stream_ref, band: (low_Hz, high_Hz),
          window: duration) -> stream<scalar uV2>
```

Total power in a frequency band, computed over a sliding window via Welch's method (or equivalent). The window length determines spectral resolution and reactivity.

```refrain
inhibit "emg" {
  metric = bandpower(input: "raw", band: (50 Hz, 100 Hz), window: 100 ms)
  ...
}
```

### `coherence`

```
coherence(input_a: stream_ref, input_b: stream_ref,
          band: (low_Hz, high_Hz),
          window: duration = 1 s) -> stream<scalar in [0, 1]>
```

Magnitude-squared coherence (MSC) between two time-domain streams, averaged over a frequency band. Streaming Welch's method on a sliding window. The output is dimensionless in `[0, 1]`: `1.0` means perfect phase-consistency between the streams in the band; `0.0` means no phase relationship.

```refrain
derive "alpha_coh" {
  formula = coherence(
    input_a: "raw_c3",
    input_b: "raw_c4",
    band:    (8 Hz, 12 Hz),
    window:  2 s
  )
}
```

The signature uses `input_a` / `input_b` rather than `channel_a` / `channel_b` because the operands are streams (potentially already montaged, filtered, or otherwise derived), not raw electrode channels.

**Window choice matters.** Coherence requires multi-segment Welch averaging to produce meaningful values — a single-segment MSC reduces to `1.0` trivially regardless of input. Segments overlap 50%, and their length comes from `band` (see below), so the shortest usable `window` does too: two segments' worth. For the 4 Hz-wide alpha band that is 750 ms segments and so a 1.5 s minimum window, of which a 2 s window holds four. A `window` too short for two band-resolving segments is **refused at resolve time**, naming the window it would need and the band width that would fit the window you asked for.

**Frequency resolution** is `sample_rate / nperseg`, not `1 / window`, and `nperseg` is derived from `band`: long enough that at least **three** bin centres land inside it, so "the average over the band" is an average rather than one bin wearing a band's name. Three bins in a 4 Hz band needs 1.33 Hz resolution, i.e. 750 ms segments.

The floor is the historical 250 ms (~4 Hz resolution), so a band wider than about 12 Hz is unaffected and keeps the numbers it always had. Narrower bands get longer segments, and that trade is real in both directions: finer bins, but fewer of them to average over. For the alpha band in a 2 s window the segment count goes from fifteen to four, which raises the independent-noise floor from about 1/15 to about 1/4 — coherence estimates are correspondingly noisier. Lengthen `window` to buy the segments back.

Before #92 `nperseg` was `max(8, sample_rate // 4)` regardless of the band. At 250 Hz the 8–12 Hz band held one bin (8.06 Hz) and at 256 Hz it held two, both of them the band edges with nothing between; a band narrower than the 4 Hz spacing and falling between bin centres returned exactly `0.0`, indistinguishable from "no coupling".

**Warm-up** behavior: returns `0.0` until the buffer accumulates ≥ 2 segments of data — 1.5 × the segment length, so about 1.1 s for the alpha band at 250 Hz (it was ~370 ms when segments were a fixed 250 ms). Downstream `above` / `dwell` / threshold comparisons handle this correctly (a zero coherence reading is not above any positive threshold).

**Pre-filter or not?** Coherence operates on time-domain signals. You can pass raw referential channels directly (recommended for most NF use cases), or pre-bandpass the streams if you want to isolate a specific frequency before computing coherence. The `band` parameter inside `coherence` is the *analysis* band (which frequencies to average MSC over), not a pre-filter.

`coherence` is the right primitive for *coherence training* — rewarding the person for increased inter-hemispheric synchrony in a target band. For amplitude-symmetry training (rewarding equal power between channels), use bandpower on each channel and a difference/ratio in the formula derive instead.

> **Out of scope for v0.1:** Phase-locking value (PLV) — a strict phase-alignment measure decoupled from amplitude. Multi-channel coherence reductions (network coherence, weighted average across multiple pairs). Cross-frequency coupling (phase-amplitude coupling, PAC). These may land in v0.2+ as motivated by demand.

---

## Time-series math

### `differentiate`

```
differentiate() -> stream<scalar T/s>
```

First-order time derivative via centered finite differences. Output units are input units per second (e.g., `uV/s`).

```refrain
pipeline = [
  bandpass(center: orf, bandwidth: ratio(2.5)),
  differentiate(),  // uV -> uV/s
]
```

### `smooth`

```
smooth(tau: duration) -> stream<scalar T>
```

Exponential moving average (one-pole IIR low-pass) with time constant `tau`. Preserves units.

```refrain
smooth(tau: 250 ms)   // typical for envelope smoothing
smooth(tau: 1500 ms)  // typical for ILF reward signal
```

### `magnitude`

```
magnitude() -> stream<scalar T>
```

Absolute value of a complex stream (envelope of an analytic signal). For real-valued streams, equivalent to `rectify`.

### `rectify`

```
rectify() -> stream<scalar T>
```

Absolute value of a real-valued stream. Use after differentiation to reward magnitude of change regardless of direction.

```refrain
pipeline = [
  bandpass(center: orf, bandwidth: ratio(2.5)),
  differentiate(),
  rectify(),
]
```

### `sqrt`

```
sqrt() -> stream<scalar T^(1/2)>
```

Square root of a squared quantity. Every exponent of the input's dimension
must be even, or the protocol is refused at resolve: `sqrt(uV2)` is `uV`,
`sqrt(dimensionless)` is dimensionless, and `sqrt(uV)` has no unit to return
because these exponents are integers.

Mean-square and variance already composed out of `*` and `smooth`; this is the
root that was missing, so it makes RMS, standard deviation and the coefficient
of variation expressible together. Coefficient of variation is the headline
diagnostic in the pelvic-floor sEMG tradition.

```refrain
derive "square"      { formula  = "raw" * "raw" }                      // uV2
derive "mean_square" { from = "square"; pipeline = [ smooth(tau: 250 ms) ] }
derive "rms"         { from = "mean_square"; pipeline = [ sqrt() ] }    // uV
```

Standard deviation is the same shape with the mean removed:

```refrain
derive "mean"     { from = "raw"; pipeline = [ smooth(tau: 250 ms) ] }
derive "variance" { formula = "mean_square" - "mean" * "mean" }        // uV2
derive "sd"       { from = "variance"; pipeline = [ sqrt() ] }          // uV
```

**Negative input is clamped to zero, not rooted.** That is the defined
behaviour on both backends, not defensive rounding. The dimension rule means
the input is a squared quantity whose true value cannot be negative — but
`mean_square - mean*mean` on a steady signal cancels to a few float epsilons
either side of zero, and a NaN there would travel down the whole feedback path
and silence the session. Zero is the one honest answer.

Rooting a *power* measure back into the amplitude a practitioner reads is the
other common use: `bandpower` returns `uV2`, so `bandpower(...) -> sqrt()` is
a band amplitude.

**Pipeline stage only.** `sqrt()` has to see the stream it is rooting in order
to say what unit it returns, and a `formula` call hands its argument to a
primitive that has no parameter slot for it. So `formula = sqrt("mean_square")`
is refused at resolve, with a message naming the spelling above. Nothing is
lost — the two are the same computation — but the refusal is deliberate rather
than incidental: every other zero-parameter primitive falls back to `uV` in
that position, which is harmless for `rectify` and a silently wrong unit for a
root.

### `decimate` *(planned; not in the v0.22.0 registry — would be compiler-inserted)*

```
decimate(target_rate: Hz) -> stream<scalar T>
```

Resamples a stream to a lower rate via polyphase FIR with anti-aliasing. The compiler inserts decimators automatically when downstream primitives declare lower input rates; explicit usage is rare.

> **Not implemented in v0.22.0** — absent from the primitive registry, and
> nothing inserts it, since the evaluator runs at one rate throughout.

---

## Statistics

### `auto_range`

```
auto_range(window: duration,
           percentile: (low_pct, high_pct) = (5, 95))
           -> stream<scalar dimensionless [0, 1]>
```

Maps an input stream to [0, 1] based on rolling percentile statistics. The 5th percentile of recent values maps to 0; the 95th maps to 1; values outside are clipped. Used to provide drift-immune dynamic range maintenance for reward signals.

```refrain
auto_range(window: 5 min, percentile: (5, 95))
```

The percentile estimator keeps the full trailing window and calls `numpy.percentile` (Python) / `percentile_linear` (Rust) once per sample — memory is O(window), not constant. The P² online algorithm (constant-memory, five running markers) is not implemented; see `docs/DESIGN-NOTES.md`. This matters beyond `auto_range`: control baseline seeding (`seed = percentile { ... }`, see `docs/SPEC.md`) leans on the full-buffer representation to read a percentile straight off the warmup prefill. If a P² estimator ever lands, seeding needs rework — P² state is five markers, not a buffer a percentile can be read from directly.

**Cross-session persistence (seed/export).** `auto_range` (and `percentile`)
trackers start cold each session. To carry a user-adaptive ceiling across
sessions, the host can read the final compact state with
`Evaluator.export_state()` — `{ "<entity>.auto_range": {low, high, n_eff}, … }` —
persist it to the session record, and re-prime the next run with
`Evaluator.live(..., seed_state=<prior export>)`. State is a small,
rate-independent summary (not a raw buffer) and is runtime-only — it does not
change the protocol IR. See `docs/EMBEDDING.md`.

### `absolute`

```
absolute(value: T) -> threshold_type
absolute(value: stream<scalar T>) -> threshold_type
```

Fixed threshold. `value` carries the dimensions of the signal the enclosing
`threshold` names — `absolute(8 uV)` against a uV envelope, `absolute(55 uV2)`
against a bandpower metric — and a mismatched unit is rejected at resolve. The
bare positional form `absolute(8 uV)` and the named form
`absolute(value: 8 uV)` are equivalent.

```refrain
threshold "smr_t" { signal = "smr_envelope"; type = absolute(8 uV) }
```

`value` may instead name an **input or derive**, which makes the threshold
track that stream sample for sample rather than sit at a constant — one
envelope compared against a slower version of itself, say. The dimension check
is the same: the named stream has to match the signal's units.

```refrain
derive "slow" { from = "raw"; pipeline = [ smooth(tau: 4 s) ] }
threshold "rising" { signal = "env"; type = absolute(value: "slow") }
```

A `threshold` is **not** a legal target here: thresholds are evaluated in
declaration order and nothing topologically sorts them, so a forward reference
would have no value to read. Use a `derive` as the intermediate.

> `backend="rust"` does not accept the stream form — see
> `docs/MIGRATING-TO-RUST-BACKEND.md` §2.

### `percentile`

```
percentile(target_pct: float, window: duration) -> stream<scalar T>
```

Tracks a running percentile of an input stream. Used inside `threshold` declarations as an adaptive threshold. `target_pct` is on a 0-100 scale and is used raw — `70` is the 70th percentile, not the 0.7th (see the note on `%` in `refrain/types_.py`).

```refrain
threshold "smr_t" {
  signal = "smr_envelope"
  type   = percentile(target_pct: 70, window: 2 min)
}
```

It is also a **derive pipeline stage**, which makes a running percentile a
signal in its own right — the form occupational-EMG work needs, where the
10th/50th/90th percentiles of an exposure over a shift are each a measure
rather than a trigger level.

```refrain
derive "emg_p90" {
  from = "emg_envelope"
  pipeline = [ percentile(target_pct: 90, window: 60 s) ]
}
```

> `backend="rust"` does not accept the pipeline-stage form — see
> `docs/MIGRATING-TO-RUST-BACKEND.md` §2.

### `autocorr`

```
autocorr(lag: duration, window: duration) -> stream<scalar in [-1, 1]>
```

Rolling lag-`k` Pearson autocorrelation of a stream over a sliding `window`,
emitted per sample. Returns `0.0` during warm-up (until `lag + 2` samples
accumulate) and `0.0` for a constant window (zero variance). This is the
**critical-slowing-down** early-warning indicator: as a system nears a
phase-state transition it recovers more slowly from perturbations, so its lag-1
autocorrelation rises (Scheffer et al., *Nature* 2009, 461:53–59; validated in
EEG by Maturana et al., *Nat. Commun.* 2020, 11:2172).

```refrain
derive "ac1" {
  from = "alpha_envelope"
  pipeline = [ autocorr(lag: 125 ms, window: 1 s) ]
}
```

**Avoid the oversampling footgun.** At 256 Hz, lag-1-*sample* autocorrelation is
≈1 always (adjacent samples are nearly identical). Compute `autocorr` on a slow
signal (a band *envelope*) and set `lag` to a meaningful interval (e.g.
`125 ms`). `autocorr` mean-centers within its window but does not remove a slow
linear trend — detrend upstream (subtract a long `smooth`) if the signal drifts.

---

## Mappings

### `sigmoid`

```
sigmoid(input: stream<scalar T>, midpoint: T, steepness: float)
  -> stream<scalar [0, 1]>
```

Logistic curve: `1 / (1 + exp(-steepness * (input - midpoint)))`. Used for reward mapping.

```refrain
continuous = sigmoid("reward_signal", midpoint: 0.5, steepness: 4)
```

### `linear`

```
linear(input: stream<scalar T>, midpoint: T, slope: float) -> stream<scalar>
```

Linear function: `slope * (input - midpoint)`. Output is *not* clamped; downstream output bindings clamp to [0, 1] for analog channels.

### `dead_zone` *(planned, v0.1)*

```
dead_zone(input, center: T, width: T) -> stream<scalar>
```

Output is zero within `width / 2` of `center`, then linearly increases. Useful for protocols where small deviations should not modulate reward.

> **v0.0:** named for forward compatibility; not yet implemented.

---

## Conditions

Conditions consume scalar streams and produce boolean streams.

### `above`, `at_or_above`, `below`, `inside`

```
above(signal_ref, threshold_ref)             -> stream<boolean>
at_or_above(signal_ref, threshold_ref)       -> stream<boolean>
below(signal_ref, threshold_ref)             -> stream<boolean>
inside(signal_ref, low: T, high: T)          -> stream<boolean>
```

Compare a signal to a threshold or range. `above` is strict; `at_or_above`
includes equality. The threshold may be a literal value or a `threshold` block
reference.

```refrain
above("smr_envelope", "smr_t")
below("theta_envelope", "theta_t")
inside("alpha_envelope", low: 5 uV, high: 25 uV)
at_or_above("theta_alpha_ratio", 1.0)
```

### `all_of`, `any_of`

```
all_of([condition, condition, ...]) -> stream<boolean>
any_of([condition, condition, ...]) -> stream<boolean>
```

Boolean reduction over a list of condition streams.

```refrain
condition = all_of([
  above("smr_envelope", "smr_t"),
  below("theta_envelope", "theta_t"),
])
```

---

## Event-producing primitives

These primitives produce `event_stream` values. An event_stream supports two consumption modes:

- **Direct binding** to event-channel outputs — emits on rising edges of the underlying condition (chime-style)
- **`.holds` member access** — yields `stream<boolean>` indicating current state

A single event_stream supports both consumption modes simultaneously; the runtime maintains the underlying state once.

### `dwell`

```
dwell(condition: stream<boolean>, duration: time, tolerance: time = 0 ms) -> event_stream
```

Emits an event when a boolean condition has been continuously true for at least `duration`. The `.holds` view reports current condition state. The rising-edge event fires on the transition from "duration not yet met" to "duration just met."

```refrain
reward {
  event = dwell(
    condition: above("smr_envelope", "smr_t"),
    duration: 250 ms
  )
}

output {
  audio_chime = reward.event             // chime on rising edge
  game_speed  = reward.event.holds ? 1.0 : 0.5
}
```

`dwell` is the canonical way to express the operant reward pattern. It replaces the older `condition + dwell + continuous` reward shape from earlier strawman drafts.

#### Dip tolerance

`tolerance` is optional. Absent means zero, which reproduces the behaviour
refrain had before it existed, sample for sample.

```refrain
reward {
  event = dwell(
    condition: above("smr_envelope", "smr_t"),
    duration:  250 ms,
    tolerance: 100 ms
  )
}
```

**Forgive, don't credit.** A run of false samples no longer than `tolerance`
leaves the streak exactly where it was — it neither advances nor resets it. The
moment a dip grows longer than `tolerance`, the streak resets to zero. So a
streak of N samples always means N samples genuinely above threshold, and
`duration` keeps its literal meaning; reward-time numbers stay comparable
across protocols that declare different tolerances. Crediting the dip samples
toward the hold instead would read more like "invisible", but then a condition
true for one sample in every 100 ms would accrue a 250 ms hold in 250 ms of
wall clock, on 10 ms of real signal.

**No lookahead, no added latency.** While a dip is in progress the streak is
held; the moment the dip passes `tolerance` the streak is zeroed. Nothing is
deferred, so a tolerance never delays an event that would have fired without
it.

**A forgiven dip keeps the reward sounding.** If the hold was already satisfied
when the dip began, `.holds` stays true straight through it and drops only if
the dip exceeds `tolerance`. A protocol that gates continuous audio on
`reward.event.holds` therefore keeps playing the reward tone across the dip.
That is what "invisible" has to mean: if the tone drops out, the dip was not
invisible, it was merely unpunished.

**What it forgives, and what it does not.** `tolerance` is about the signal
dipping. Everything else that makes the condition false keeps the behaviour it
has today: an inhibit or a muted output, a phase that mutes output and a
channel outside the active block all still reset a hold bound in `output { }`,
where the mute gate is AND-ed into the condition, and none of them has ever
been folded into a hold inside `reward { ... }` (§7.4 of `docs/SPEC.md` has
the per-path table and the `kind = "artifact"` exception).

A frozen transport clock and a host call to `Evaluator.reset_held_outputs()`
are not about the condition at all — they say the samples that would have come
next did not come — and they reach a set of their own, which both engines
agree on sample for sample:

| Where the hold is written | A freeze or `reset_held_outputs()` |
|---|---|
| `hold_for(...)`, wherever it sits — an `output { }` binding, a reward event's condition, `reward { continuous = ... }`, a weighted composite's component `signal`, a derive formula, an inhibit metric | restarts it |
| `dwell(...)` or `dwell_rearm(...)` bound directly in `output { }` | restarts it |
| the `dwell` of a `reward { event = dwell(...) }`, top-level or per-bundle | leaves it running |

The last row is the dominant shape, so it is stated rather than deduced: a
reward dwell's first rising edge lands on the same sample with and without a
freeze, measured at 256 Hz on both engines. It is today's behaviour in both
rather than a reasoned exception, and the 0.25.0 release notes record it as an
open question.

Rules the compiler enforces:

- `tolerance` must be a fixed duration literal with a time unit. It cannot bind
  a control, which is how `dwell_rearm`'s `rearm` behaves and not how `dwell`'s
  `duration` behaves. A control-bound tolerance would make the IR version gate
  unknowable when the protocol is emitted, and retuning a duration control
  resets the hold — which, mid-dip, would zero a streak that was being held.
- `tolerance` must be shorter than `duration`. A hold that forgives its own
  duration never drops once satisfied, because every dip long enough to end it
  is first long enough to be forgiven. The compiler can only check that against
  a literal `duration`: binding `duration` to a control leaves the comparison
  unknowable when the protocol compiles, so it is skipped rather than guessed.
  Keep such a control's range above the tolerance. A `duration` retuned to at
  or below `tolerance` mid-session gives a hold that never drops once it is
  satisfied, and gated audio that never stops — nothing will refuse it.
- `tolerance` converts to samples as `round(tolerance_ms / 1000 × rate)` and is
  **not** floored at 1, unlike `duration`. A tolerance too short to reach one
  sample at the session rate forgives nothing, which is what it asked for.

Four invariants hold, and are the specification as much as the prose is:

| Invariant | What it means |
|---|---|
| Monotone in tolerance | Raising `tolerance` can only move a reward earlier in the sample stream or leave it where it was. It never moves one later and never removes one. |
| No free rewards | The number of samples genuinely above threshold behind any reward is at least `duration`. |
| Zero is identity | `tolerance: 0 ms` produces sample-identical output to the same protocol with no `tolerance` at all. |
| Idempotent under dip-filling | A condition stream whose sub-tolerance false runs have been filled in by hand produces the same reward times as the original does with that tolerance. |

### `dwell_rearm`

```
dwell_rearm(condition: stream<boolean>, duration: time, rearm: time, tolerance: time = 0 ms) -> event_stream
```

For a discrete feedback cue, this emits once after a continuous qualifying
hold. A second cue requires `condition` to remain false for the full `rearm`
interval before another qualifying hold. Short false intervals reset the hold
timer but do not rearm the cue. Inhibits and muted output count as false;
`Evaluator.reset_held_outputs()` resets the timer after an input gap or audio
interruption. Both durations must be positive. `duration` may be a live
duration control; changing it resets the current hold. `rearm` is a fixed
duration. The primitive is supported as a direct `output` binding;
`reward.event` continues to require `dwell(...)`.

`tolerance` works as it does on `dwell` (see *Dip tolerance* above), with one
addition: the re-arm countdown is held through a forgiven dip, so a dip can
never re-arm the cue and hand out a second ding for one burst. When a dip does
exceed `tolerance`, the re-arm counter is credited with the whole dip so far,
counted from the dip's first sample — the condition was genuinely false from
then, and counting only from the moment tolerance expired would make re-arming
slower than it is without a tolerance, whenever `tolerance` is shorter than
`rearm`.

Where `tolerance` is at least as long as `rearm`, the forgiven window itself
delays re-arming, because the counter does not start until the dip exceeds the
tolerance. Nothing refuses that combination, and nothing in the output changes
because of it: the streak is frozen through the forgiven window, so no hold can
rise while the cue is disarmed. It only means the cue re-arms later than it
would with no tolerance at all. If that matters for a protocol, keep `tolerance`
shorter than `rearm`.

```refrain
output {
  sustained_cue = dwell_rearm(
    condition: at_or_above("theta_alpha_ratio", 1.0),
    duration: sustained_dwell,
    rearm: 3 s
  )
}
```

### `hold_for`

```
hold_for(condition: stream<boolean>, duration: time, tolerance: time = 0 ms) -> stream<boolean>
```

Use `hold_for` when an output needs a sustained state without creating a
reward event. Its result becomes true only after the condition has remained
true for the full duration. Inhibited or muted output, a frozen phase clock,
or a host call to `Evaluator.reset_held_outputs()` clears its timer. Hosts
should call that reset on a detected input gap or audio interruption before
resuming feedback. A live duration-control change also clears the affected
timer in both Python and Rust. `tolerance` works as it does on `dwell` (see
*Dip tolerance* above): a false run no longer than `tolerance` leaves the
result true rather than dropping it.

```refrain
output {
  feedback_crossover = hold_for(
    condition: at_or_above("theta_alpha_ratio", 1.0),
    duration: crossover_dwell
  )
}
```

---

## Inhibit actions

### `mute`, `freeze`, `hold`, `flag`

```
mute(release: duration)
freeze(release: duration)
hold(release: duration)
flag()
```

Specifies how an inhibit modifies the values delivered to output bindings when active:

- **`mute(release: ...)`** — gate output to zero; hold for `release` after metric clears.
- **`freeze(release: ...)`** — gates output to zero exactly as `mute` does, with the same hangover; release after `release`. Neither engine holds the last value — the name is historical. See `docs/SPEC.md` §4.6.
- **`hold(release: ...)`** — suspend feedback where it was: while the inhibit is active, and for `release` after, every value output repeats the value it emitted at the most recent sample with no `mute`/`freeze` and no `hold` gate up (0 if there is none yet), and event outputs do not fire. A `mute`/`freeze` gate, an output-muted phase and an inactive block all win and read 0. `release` is required and must be a duration with a unit; nothing else is accepted. Reported through the `held` tap, not `muted`. A protocol using it emits IR-JSON 0.9. See `docs/SPEC.md` §4.6.
- **`flag()`** — emit telemetry only; do not modify output. Used for logging.

Inhibits modify what reaches the person via output bindings. They do *not* modify `reward.continuous` or `reward.event` directly. Downstream protocol logic that consumes reward sees the unmodified value.

---

## Outputs

Output bindings are declarative named channels. The standard set:

| Channel | Type | Range | Description |
|---|---|---|---|
| `audio_gain` | scalar | [0, 1] | Multiplicative gain on audio source |
| `audio_chime` | event | — | Discrete chime on event |
| `video_clarity` | scalar | [0, 1] | Clarity / unblur of video source |
| `video_brightness` | scalar | [0, 1] | Brightness multiplier |
| `ambient_density` | scalar | [0, 1] | Density of ambient particle effect |
| `score_increment` | event | — | Discrete score increment |

Custom output channels (research labs adding haptic feedback, etc.) are out of scope for v0.0.

---

## Vector reductions *(sketches; v0.0 does not yet specify all of these)*

### `pct_in_range`

```
pct_in_range(stream<vector<N>>, range: (low, high)) -> stream<scalar percent>
```

Counts the fraction of vector components that fall within `[low, high]`, returns as a percentage. Used for live z-score training.

### `weighted_sum`

```
weighted_sum(stream<vector<N>>, weights: array<float, N>) -> stream<scalar>
```

Linear combination of vector components.

> Vector reduction primitives are sketched for completeness. The v0.0 surface syntax for these is incomplete; SPEC §10 lists this as an open question.

---

## External providers

Some primitives consume runtime-supplied external assets, accessed via the `norms.*` and `client.*` namespaces.

### `norms`

```
norms.power_db.lookup(age: int, channel: channel_name, band: band_name)
  -> scalar uV2
```

A normative database lookup. The runtime supplies the actual database; the protocol references it abstractly. Open-source recorder ships an interface but no normative data; commercial runtimes ship their licensed norms.

### `client`

```
client.age          -> int
client.handedness   -> enum
client.session_n    -> int
```

Session-time values supplied by the recorder UI. Treated as constants within a session.

---

## Coverage

The v0.0 standard library is sufficient for these protocol families:

- **SMR / theta-beta** — fully expressible.
- **Othmer ILF** — fully expressible.
- **Alpha-theta (Peniston)** — fully expressible.
- **Asymmetry training** — expressible with `formula` and existing primitives.
- **Live z-score training (LZT)** — sketched but vector-reduction syntax is incomplete.
- **Coherence training** — fully expressible via `coherence(input_a, input_b, band, window)` (Spectral operators section).
- **Source-space NF** — `source_project` is stubbed; needs concrete semantics.
- **Phase-based protocols** — outside scope of v0.0.

The list of additions for v0.1 will be driven by the protocols people actually want to express that v0.0 can't.

---

## Custom primitives — the escape hatch

If your protocol needs a primitive the standard library doesn't have, declare a custom one:

```refrain
custom "plv" {
  module    = "mylab.phase:plv"
  signature = (stream<vector<19> uV>) -> stream<scalar dimensionless>
  budget    = { state_kb: 16, worst_case_us: 80 }
}

derive "phase_lock" {
  formula = plv("raw_19ch")
}
```

The runtime imports the named Python function, validates its signature on first call, accounts the declared budget, and treats it as a first-class primitive thereafter. Custom primitives can be packaged with their protocols for sharing.

This is how the standard library stays small without the language being limiting. See `SPEC.md` §4.11 for the formal definition.
