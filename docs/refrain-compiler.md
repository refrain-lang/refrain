# refrain-compiler service

Wraps the canonical Python compiler as an HTTP service for the coherence-portal
(Option A sub-project #2). Stateless `compile in → IR out`; author-time only,
never on the runtime hot path. Trusted-network sidecar — **no auth; do not expose
publicly.**

## Run

    pip install ".[server]"
    uvicorn refrain.server:app --host 0.0.0.0 --port 8000

Or build the image:

    docker build -t refrain-compiler .
    docker run --rm -p 8000:8000 refrain-compiler

## Endpoints

- `POST /compile` — body `{ "refrain": "<source>", "sample_rate_hz": 250 }` →
  `{ ir_json, ir_json_text, meta, errors }`. Compile errors return **200** with
  `ir_json: null` and a populated `errors[]` (located for resolve errors). Malformed
  request → **422**; emitted-IR schema failure (compiler bug) → **500**.
- `GET /healthz` — liveness.
- `GET /version` — compiler + supported IR/schema versions.

`meta` carries `refrain_version`, `ir_version`, `sample_rate_hz`,
`content_hash` (`sha256:` over the canonical IR bytes), `bindings`, `settings`,
`amp`, `seeds` and `inputs_fingerprint`.

**Variant baking / `bindings`.** The request may carry
`"bindings": { "<control>": <value>, ... }` — resolve-time overrides for `mode`
and `placement` controls (e.g. `{"threshold_style": "baseline"}` to bake the
baseline variant of a mode-bearing protocol). Omitted / `null` / `{}` is
byte-identical to today's output — existing `content_hash` values do not move.
A binding that does not name a declared mode/placement control, or names an
invalid choice, is a normal `stage: "resolve"` diagnostic (**200**). `meta.bindings`
echoes exactly what was applied (`{}` when none): callers baking variants must
treat a missing or mismatched echo as failure — an older service image ignores
unknown request fields and would silently return the default variant.

**Compile-time settings / `settings`.** The request may carry
`"settings": { "<control>": <number>, ... }` for any declared control that is not a
mode or placement (those stay in `bindings`); a `boolean` switch takes `true`/`false`
or `1`/`0`, the position it starts in. Each value, in the control's declared
unit (seconds, Hz, uV, plain for percent/number), becomes that control's `default` in
the compiled IR: filter band edges bake from it, live controls start at it, and a
value for a seeded control removes that control's `seed`. Omitted / `null` / `{}`
(or a value equal to the declared default) is byte-identical to today's output.
`meta.settings` echoes what was applied, the same capability probe as
`meta.bindings`. Refused settings are a **200** with `ir_json: null` and one
`stage: "settings"` entry per refused setting:

```json
{ "stage": "settings", "setting": "smr_reward_pct", "reason": "out_of_range",
  "allowed": [50.0, 90.0], "message": "setting 'smr_reward_pct' = 95 is outside its range 50 to 90", ... }
```

`reason` is one of `unknown`, `out_of_range` (with `allowed`), `wrong_type`, `final`,
`mode_or_placement` or `unused` (nothing in the protocol reads the control); every refused setting is listed, not just the first.

**`meta.inputs_fingerprint`.** `sha256:` over a canonical encoding of everything the
compile reads: the source (and request-supplied `parents`), the refrain version, the
sample rate, the amp name, `bindings` and `settings`. Key order and `55` vs `55.0` do
not move it. Unlike `content_hash`, it is computed from the inputs, so it does not
depend on the numerical library that bakes filter coefficients — use it as a cache
key for "has this exact compile been done", and `content_hash` for integrity of the
bytes. It is present on errors too.

**Integrity / `ir_json_text`.** `content_hash` covers `json.dumps(ir_json, indent=2)` —
the exact bytes in **`ir_json_text`**, *not* a re-serialization of the `ir_json` object.
A non-Python consumer (the Go portal, the browser editor) cannot reproduce Python's
serialization byte-for-byte (key order / unicode escaping / float formatting differ), so
to keep `sha256(bytes) == content_hash` valid it must **forward and store the
`ir_json_text` bytes verbatim** — use `ir_json` only for display/inspection. The
`refrain compile-json` CLI prints exactly these bytes.

## CLI (same compile path)

    refrain compile-json protocol.refrain --sample-rate 250        # prints IR-JSON
    refrain compile-json protocol.refrain --meta                   # prints compile metadata
    refrain compile-json protocol.refrain --settings settings.json # compile-time settings
