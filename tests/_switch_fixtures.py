# tests/_switch_fixtures.py — protocol fixtures for run-time switches
# (`boolean` controls, switch conditionals, computed controls; SPEC §4.9.6).
#
# One template, four switchable sites. Substitute with `%` (the body is full
# of literal braces): TEMPLATE % {"thresh": ..., "inhib": ..., "formula": ...,
# "chime": ...}. `switch_variant()` / `literal_variant()` / `mode_variant()`
# build the three spellings of the same protocol the equivalence tests compare.

TEMPLATE = '''protocol "switch_demo" {
  meta { version = "1.0.0"; evidence = "clinical"; description = "run-time switch demo" }
  requires { sample_rate = ">= 256 Hz"; channels = ["Cz"] }
  input "raw" { montage = passthrough() }
  derive "emg_power" { formula = bandpower(input: "raw", band: (50 Hz, 100 Hz), window: 100 ms) }
  derive "emg" { from = "emg_power"; pipeline = [ sqrt() ] }
  derive "smr" {
    from = "raw"
    pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude() ]
  }
  derive "ratio" { formula = "smr" / (%(formula)s) }
  threshold "smr_t" { signal = "smr"; type = %(thresh)s }
  inhibit "emg_gate" {
    metric    = rectify("emg")
    threshold = absolute(value: %(inhib)s)
    action    = mute(release: 200 ms)
  }
  reward {
    event      = dwell(condition: above("smr", "smr_t"), duration: 250 ms)
    continuous = sigmoid("ratio", midpoint: 1.0, steepness: 3)
  }
  output { audio_gain = reward.continuous; audio_chime = reward.event }
  controls {
    guard  = boolean { default = %(default)s; label = "Guard"; live_tunable = true }
    style  = mode { choices = ["on", "off"]; default = "%(mode)s"; label = "Guard style" }
    emg_uv = voltage { default = 6 uV; range = (1 uV, 50 uV); live_tunable = true }
    smr_uv = voltage { default = 2 uV; range = (0.5 uV, 20 uV); live_tunable = true }
    pct    = percent { default = 70; range = (50, 95); live_tunable = true }
    margin = number { default = 2; range = (0.5, 4); live_tunable = true }
  }
  session { phases = [
    phase { name = "warmup"; duration = 2 s; output_muted = true },
    phase { name = "run";    mode = open }
  ] }
}'''

BIG = "1000000000 uV"

# Per site: (switch form, on literal/ref, off literal/ref), for an ABSOLUTE
# threshold. The percentile form is `PCT_*`.
ABS_SITES = {
    "thresh": ("absolute(value: guard ? smr_uv : %s)" % BIG,
               "absolute(value: smr_uv)", "absolute(value: %s)" % BIG),
    "inhib": ("guard ? emg_uv : %s" % BIG, "emg_uv", BIG),
    "formula": ("guard ? margin : 1", "margin", "1"),
}
PCT_THRESH = ("percentile(target_pct: guard ? pct : 100, window: 2 s)",
              "percentile(target_pct: pct, window: 2 s)",
              "percentile(target_pct: 100, window: 2 s)")


def _fill(sites, idx, *, default="true", mode="on", mode_form=False):
    values = {}
    for key, forms in sites.items():
        if mode_form:
            sw = forms[0].replace("guard ?", 'style == "on" ?')
            values[key] = sw
        else:
            values[key] = forms[idx]
    values.setdefault("default", default)
    values["mode"] = mode
    return TEMPLATE % values


def switch_variant(*, default="true", percentile=False):
    sites = dict(ABS_SITES)
    if percentile:
        sites["thresh"] = PCT_THRESH
    return _fill(sites, 0, default=default)


def literal_variant(on: bool, *, percentile=False):
    sites = dict(ABS_SITES)
    if percentile:
        sites["thresh"] = PCT_THRESH
    return _fill(sites, 1 if on else 2)


def mode_variant(on: bool, *, percentile=False):
    sites = dict(ABS_SITES)
    if percentile:
        sites["thresh"] = PCT_THRESH
    return _fill(sites, 0, mode="on" if on else "off", mode_form=True)
