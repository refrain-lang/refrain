# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Tests for the IR -> JSON emitter (the wire format for a non-Python runtime).

The emitter serializes a fully-resolved `IRProtocol` into a JSON-compatible
object tree that an out-of-process runtime (e.g. a Rust core) can deserialize
and evaluate without re-parsing `.refrain` source. These tests pin the
contract: the structure a consumer relies on, and numerical fidelity of any
baked DSP coefficients against the live evaluator.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from refrain.amp_profile import load_amp_profile
from refrain.ir_json import ir_to_json, ir_to_json_obj
from refrain.parser import parse, parse_file
from refrain.primitive_impls import BandpassImpl, HilbertFirImpl, SmoothImpl
from refrain.resolver import resolve
from tests._inhibit_fixtures import inhibit_protocol  # verified one-inhibit fixture
from tests.conftest_staged import HET as _HET_SRC
from tests.test_feedback_declaration import resolved as feedback_resolved
from tests.test_resolver import _dwell_protocol

REPO = Path(__file__).resolve().parent.parent
EXAMPLES = REPO / "examples"
BENCH_PROTOCOLS = REPO / "bench" / "protocols"
AMP_PATH = REPO / "src" / "refrain" / "amp_profiles" / "q21.json"

_AMP = load_amp_profile(AMP_PATH)


def test_feedback_declaration_uses_versioned_wire_contract():
    obj = ir_to_json_obj(feedback_resolved())
    assert obj["refrain_ir_version"] == "0.5"
    assert obj["feedback"] == {
        "version": 1,
        "external_background": False,
        "entries": [
            {"name": "approach", "output": "gain", "kind": "layer", "role": "approach",
             "label": "Approach", "priority": 10, "asset_role": "approach", "preview": True,
             "suppress_on_inhibit": True, "suppress_on_mute": True, "reset_on_gap": True,
             "attack_ms": 4000.0, "release_ms": 8000.0,
             "rearm_ms": None, "min_interval_ms": None},
            {"name": "crossing", "output": "chime", "kind": "event", "role": "crossing",
             "label": "Crossing", "priority": 20, "asset_role": "crossing", "preview": True,
             "suppress_on_inhibit": True, "suppress_on_mute": True, "reset_on_gap": True,
             "attack_ms": None, "release_ms": None,
             "rearm_ms": 3000.0, "min_interval_ms": 20000.0},
        ],
    }
    assert json.loads(ir_to_json(feedback_resolved())) == obj
    import jsonschema
    schema = json.loads((REPO / "src/refrain/schema/ir-json-v0.5.schema.json").read_text())
    jsonschema.validate(obj, schema)


@pytest.fixture(scope="module")
def smr_ir():
    return resolve(parse_file(EXAMPLES / "smr_cz.refrain"), load_amp_profile(AMP_PATH))


def test_top_level_carries_name_rate_and_channels(smr_ir):
    obj = ir_to_json_obj(smr_ir)
    assert obj["name"] == smr_ir.name
    assert obj["sample_rate_hz"] == smr_ir.requires.sample_rate_chosen_hz
    assert obj["channels"] == list(smr_ir.requires.channels)


def test_output_is_json_serializable(smr_ir):
    # ir_to_json must produce a string that round-trips through json,
    # and the parsed object must equal the structured form.
    text = ir_to_json(smr_ir)
    assert isinstance(text, str)
    assert json.loads(text) == ir_to_json_obj(smr_ir)


def _walk(node):
    """Yield every expression node dict in a serialized expression tree."""
    if isinstance(node, dict) and "node" in node:
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        for v in node.values():
            yield from _walk(v)


def _callees(expr):
    return [n["callee"] for n in _walk(expr) if n.get("node") == "call"]


def test_derive_serializes_discriminated_expression_tree(smr_ir):
    obj = ir_to_json_obj(smr_ir)
    smr = obj["derives"]["smr_envelope"]
    assert smr["canonical_name"] == "derive/smr_envelope"
    assert "stream_type" in smr
    assert "input/raw" in smr["upstream"]

    # The pipeline desugars to smooth(magnitude(hilbert(bandpass(raw)))).
    callees = _callees(smr["expression"])
    assert set(callees) == {"bandpass", "hilbert", "magnitude", "smooth"}

    # The innermost input is a stream reference, tagged so a consumer can
    # distinguish it from a literal.
    stream_refs = [n for n in _walk(smr["expression"]) if n.get("node") == "stream_ref"]
    assert any(n["target"] == "input/raw" for n in stream_refs)


def _find_call(expr, callee):
    return next(n for n in _walk(expr) if n.get("node") == "call" and n["callee"] == callee)


def test_bandpass_bakes_sos_matching_live_evaluator(smr_ir):
    # The de-risk move: Python owns scipy filter *design*; the baked SOS in
    # the IR-JSON must equal what the live evaluator computes, bit-for-bit,
    # because both go through the same design code path.
    obj = ir_to_json_obj(smr_ir)
    fs = smr_ir.requires.sample_rate_chosen_hz
    bp = _find_call(obj["derives"]["smr_envelope"]["expression"], "bandpass")
    baked = np.asarray(bp["coeffs"]["sos"])
    ref = BandpassImpl(band=(12.0, 15.0), order=4, kind="butterworth", sample_rate_hz=fs).sos
    assert baked.shape == ref.shape
    np.testing.assert_array_equal(baked, ref)


def test_sample_rate_override_bakes_at_target_rate(smr_ir):
    # The runtime rate is a host choice: the emitter must bake coefficients at
    # the rate the runtime will actually use, not the resolver's default. Use a
    # target != the resolver default (smr_cz resolves to 256 Hz against the Q21)
    # so the override is observable.
    target = 512.0
    assert smr_ir.requires.sample_rate_chosen_hz != target  # guard: they differ here
    obj = ir_to_json_obj(smr_ir, sample_rate_hz=target)
    assert obj["sample_rate_hz"] == target
    bp = _find_call(obj["derives"]["smr_envelope"]["expression"], "bandpass")
    ref = BandpassImpl(band=(12.0, 15.0), order=4, kind="butterworth", sample_rate_hz=target).sos
    np.testing.assert_array_equal(np.asarray(bp["coeffs"]["sos"]), ref)


def test_hilbert_and_smooth_bake_matching_live_evaluator(smr_ir):
    obj = ir_to_json_obj(smr_ir)
    fs = smr_ir.requires.sample_rate_chosen_hz
    expr = obj["derives"]["smr_envelope"]["expression"]

    hil = _find_call(expr, "hilbert")
    ref_hil = HilbertFirImpl(taps=65, sample_rate_hz=fs)
    np.testing.assert_array_equal(np.asarray(hil["coeffs"]["fir_taps"]), ref_hil.h)
    assert hil["coeffs"]["group_delay"] == ref_hil.group_delay

    sm = _find_call(expr, "smooth")
    ref_sm = SmoothImpl(tau_ms=250.0, sample_rate_hz=fs)
    assert sm["coeffs"]["alpha"] == ref_sm.alpha


def test_full_protocol_shapes_present(smr_ir):
    obj = ir_to_json_obj(smr_ir)

    # Input montage.
    assert obj["inputs"]["raw"]["montage"]["callee"] == "referential"

    # Thresholds: signal binding + tunability + constructor.
    smr_t = obj["thresholds"]["smr_t"]
    assert smr_t["signal"] == "derive/smr_envelope"
    assert smr_t["live_tunable"] is True
    assert smr_t["threshold_call"]["callee"] == "percentile"

    # Reward: both arms present, with the expected outermost calls.
    assert obj["reward"]["continuous"]["callee"] == "sigmoid"
    assert obj["reward"]["event"]["callee"] == "dwell"

    # Output channels.
    assert set(obj["output"]) == {"audio_chime", "audio_gain", "game_speed"}

    # Controls with their declared default.
    assert obj["controls"]["smr_target_pct"]["default"]["value"] == 70

    # Session phases preserve order, names, and the muted warmup.
    phases = obj["session"]["phases"]
    assert [p["name"] for p in phases] == ["warmup", "training", "cooldown"]
    assert phases[0]["output_muted"] is True

    # Topological order drives evaluation; it must be present and non-empty.
    assert isinstance(obj["topological_order"], list)
    assert "input/raw" in obj["topological_order"]


@pytest.mark.parametrize(
    "protocol_path",
    sorted(BENCH_PROTOCOLS.glob("*.refrain")),
    ids=lambda p: p.stem,
)
def test_bench_corpus_emits_and_round_trips(protocol_path):
    # Every protocol in the validation corpus must serialize end-to-end
    # (no unhandled IR node) and survive a JSON round-trip.
    ir = resolve(parse_file(protocol_path), load_amp_profile(AMP_PATH))
    obj = ir_to_json_obj(ir)
    assert json.loads(ir_to_json(ir)) == obj
    assert obj["name"] == ir.name
    assert obj["sample_rate_hz"] == ir.requires.sample_rate_chosen_hz


# ---------------------------------------------------------------------------
# Task 6: placement control omission — no-wire-change invariant
# ---------------------------------------------------------------------------


def test_ir_json_omits_placement_controls():
    src = '''
        protocol "poise" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls {
            site = placement { kind = "active"; default = "Cz"; allowed = ["Cz","C3"] }
            gain_pct = percent { default = 65 %; range = (50%, 90%); live_tunable = true }
          }
          input "raw" { montage = referential(active: site, reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    ir = resolve(parse(src), _AMP, bindings={"site": "C3"})
    obj = ir_to_json_obj(ir)
    assert "site" not in obj["controls"]      # placement omitted (resolve-time only)
    assert "gain_pct" in obj["controls"]      # numeric/live control still emitted


_PAIR_PROTO = '''
    protocol "coh" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls { coh = placement { kind = "pair"; default = ("C3","C4"); allowed = [("C3","C4"),("F3","F4")] } }
      requires { channels = [coh] }
      input "a" { montage = referential(active: coh.a, reference: "linked_ears") }
      input "b" { montage = referential(active: coh.b, reference: "linked_ears") }
      derive "c" { from = "a"; pipeline = [smooth(tau: 100 ms)] }
      reward { continuous = sigmoid("c", midpoint: 0 uV, steepness: 1) }
      output { audio_gain = reward.continuous }
    }
'''

_REPL = """
    protocol "poise_ms" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls { sites = placement { kind = "set"; default = ["Cz"]; allowed = ["C3","Cz","C4"]; min = 1; max = 3 } }
      input "raw" { montage = referential(active: sites, reference: "linked_ears") }
      derive "smr" { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
      threshold "smr_t" { signal = "smr"; type = absolute(8 uV) }
      reward { combine = "all"; event = dwell(condition: above("smr","smr_t"), duration: 100 ms) }
      output { audio_chime = reward.event }
    }
"""


def test_pair_and_set_controls_omitted_from_ir_json():
    # A pair-bound protocol emits NO placement control in ir_to_json_obj(ir)["controls"].
    ir = resolve(parse(_PAIR_PROTO), _AMP)
    obj = ir_to_json_obj(ir)
    assert "coh" not in obj["controls"]


def test_set_bound_ir_json_is_flat_multisite():
    # A set-bound protocol's IR-JSON has per-site inputs and no "sites" placement control.
    ir = resolve(parse(_REPL), _AMP, bindings={"sites": ["C3", "Cz", "C4"]})
    obj = ir_to_json_obj(ir)
    assert {"raw@C3", "raw@Cz", "raw@C4"} <= set(obj["inputs"])
    assert "sites" not in obj["controls"]   # set placement omitted


def test_placement_bound_ir_json_matches_literal_site():
    site_src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls { site = placement { kind = "active"; default = "C3"; allowed = ["C3"] } }
          input "raw" { montage = referential(active: site, reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    literal_src = site_src.replace(
        'controls { site = placement { kind = "active"; default = "C3"; allowed = ["C3"] } }', ''
    ).replace('referential(active: site,', 'referential(active: "C3",')
    a = ir_to_json_obj(resolve(parse(site_src), _AMP, bindings={"site": "C3"}))
    b = ir_to_json_obj(resolve(parse(literal_src), _AMP))
    # Same montage/input/output shape; placement control absent from wire in both cases.
    assert a["inputs"] == b["inputs"]
    assert a["output"] == b["output"]


# ---------------------------------------------------------------------------
# Named groups — Task 6: wire-invariant test
# ---------------------------------------------------------------------------


def test_groups_form_emits_identical_ir_json():
    """A protocol using a group emits IR-JSON byte-identical to the inline-list form."""
    base = '''
        protocol "p" {{
          meta {{ version = "1.0"; evidence = "clinical"; description = "x" }}
          {groups}controls {{ site = placement {{ kind = "active"; default = "Cz"; allowed = {allowed} }} }}
          input "raw" {{ montage = referential(active: "Cz", reference: "linked_ears") }}
          reward {{ continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }}
          output {{ audio_gain = reward.continuous }}
        }}
    '''
    grouped = resolve(parse(base.format(groups='groups { smr = ["C3","Cz","C4"] } ', allowed="smr")))
    inline = resolve(parse(base.format(groups="", allowed='["C3","Cz","C4"]')))
    assert ir_to_json_obj(grouped) == ir_to_json_obj(inline)
    # placement controls are omitted from IR-JSON either way; groups never appear
    assert "groups" not in ir_to_json_obj(grouped)


# ---------------------------------------------------------------------------
# Task 8 (Stage 1): IR-JSON — version-aware v0.1/v0.2 emission
# ---------------------------------------------------------------------------

_V01_PROTO = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
      output { audio_gain = reward.continuous }
    }
'''

_V02_PROTO = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls {
        w_smr   = percent { default = 1; range = (0, 4) }
        w_theta = percent { default = 0.6; range = (0, 4) }
      }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "smr_env"   { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
      derive "theta_env" { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
      reward  "smr"   { signal = sigmoid("smr_env",   midpoint: 6 uV, steepness: 1); weight = w_smr }
      inhibit "theta" { signal = sigmoid("theta_env", midpoint: 8 uV, steepness: 1); weight = w_theta }
      reward { combine = "weighted"; continuous = reward.composite }
      output { audio_gain = reward.composite }
    }
'''


def test_single_reward_protocol_emits_v01_unchanged():
    ir = resolve(parse(_V01_PROTO), _AMP)
    obj = ir_to_json_obj(ir)
    assert obj["refrain_ir_version"] == "0.1"
    # v0.1 reward shape: exactly continuous + event keys, no components/combine.
    assert set(obj["reward"]) == {"continuous", "event"}


def test_weighted_protocol_emits_v02_with_components():
    ir = resolve(parse(_V02_PROTO), _AMP)
    obj = ir_to_json_obj(ir)
    assert obj["refrain_ir_version"] == "0.2"
    assert obj["reward"]["combine"] == "weighted"
    comps = {c["name"]: c for c in obj["reward"]["components"]}
    assert set(comps) == {"smr", "theta"}
    assert comps["smr"]["role"] == "reward"
    assert comps["theta"]["role"] == "suppress"
    # Weight is emitted as a control_ref node (weights are controls).
    assert comps["smr"]["weight"]["node"] == "control_ref"
    assert comps["smr"]["signal"]["callee"] == "sigmoid"
    # The composite is reachable via the continuous binding as a reward_field.
    assert obj["reward"]["continuous"]["node"] == "reward_field"
    assert obj["reward"]["continuous"]["field_path"] == "composite"


# ---------------------------------------------------------------------------
# Task 9 (Stage 1): Back-compat byte-identity guard for shipped examples
# ---------------------------------------------------------------------------


def test_v01_emission_byte_identical_for_examples():
    # Every shipped example is single-reward (v0.1). Their emitted JSON must
    # be unchanged by the v0.2 work: version "0.1", reward has exactly
    # continuous/event keys, and the doc validates against the v0.1 schema.
    import jsonschema
    schema_path = REPO / "src" / "refrain" / "schema" / "ir-json-v0.1.schema.json"
    validator = jsonschema.Draft202012Validator(json.loads(schema_path.read_text()))
    for path in sorted(EXAMPLES.glob("*.refrain")):
        if path.name in {
            "othmer_ilf_cz_pz.refrain",            # needs a library loader (extends)
            "dyadic_alpha_coherence_pz.refrain",   # two-participant layout (Pz_A/Pz_B), not on Q21
            "staged_beta_alpha.refrain",           # staged protocol: blocks/bundles => v0.2 by design
            "alpha_theta_autopilot.refrain",       # a 0.4 protocol by design; Task 19 adds it
        }:
            continue
        ir = resolve(parse_file(path), _AMP)
        obj = ir_to_json_obj(ir)
        assert obj["refrain_ir_version"] == "0.1", path.name
        assert set(obj["reward"]) == {"continuous", "event"}, path.name
        errors = list(validator.iter_errors(obj))
        assert not errors, f"{path.name}: {[e.message for e in errors]}"


def test_existing_examples_gain_no_autopilot_keys():
    """Review Focus #4: no existing example emits any new key or changes IR
    version (the byte-identical guarantee follows: new keys are the only
    emitter change, and they are omitted when unused)."""
    for path in sorted(EXAMPLES.glob("*.refrain")):
        if path.name in {"othmer_ilf_cz_pz.refrain", "dyadic_alpha_coherence_pz.refrain",
                         "alpha_theta_autopilot.refrain"}:
            continue
        obj = ir_to_json_obj(resolve(parse_file(path), _AMP))
        text = json.dumps(obj)
        assert '"autopilot"' not in text and '"check_names"' not in text, path.name
        assert obj["refrain_ir_version"] in ("0.1", "0.2", "0.3"), path.name


# ---------------------------------------------------------------------------
# Task 6: emit phase mode/block, blocks, reward_bundles
# ---------------------------------------------------------------------------


def test_ir_json_emits_blocks_and_phase_fields():
    obj = ir_to_json_obj(resolve(parse(_HET_SRC)))
    phases = obj["session"]["phases"]
    assert phases[1]["mode"] == "timed_with_floor"
    assert phases[1]["block"] == "beta_up"
    assert obj["blocks"]["beta_up"]["reward"] == "br"
    assert obj["blocks"]["beta_up"]["output"] == ["audio"]
    assert "br" in obj["reward_bundles"]
    assert obj["reward_bundles"]["br"]["continuous"] is not None


# ---------------------------------------------------------------------------
# autocorr: bakes window_samples + lag_samples at the target rate
# ---------------------------------------------------------------------------


def test_autocorr_bakes_window_and_lag_samples():
    src = '''
    protocol "ac_emit" {
      meta { version="0.1.0" evidence="demo" description="x" }
      requires { sample_rate=">= 256 Hz" channels=["Cz"] }
      input "raw" { montage = referential(active:"Cz", reference:"linked_ears") }
      derive "env" { from="raw" pipeline=[ bandpass(band:(8 Hz,12 Hz)), hilbert(), magnitude() ] }
      derive "ac1" { from="env" pipeline=[ autocorr(lag: 125 ms, window: 1 s) ] }
      output { audio_gain = 0 }
    }'''
    obj = ir_to_json_obj(resolve(parse(src)), sample_rate_hz=256.0)
    ac = _find_call(obj["derives"]["ac1"]["expression"], "autocorr")
    assert ac["coeffs"]["window_samples"] == 256   # 1 s * 256 Hz
    assert ac["coeffs"]["lag_samples"] == 32        # 125 ms * 256 Hz


# ---------------------------------------------------------------------------
# Task 4: mode controls resolve away, they are not emitted in numeric controls
# ---------------------------------------------------------------------------


def test_ir_json_excludes_mode_controls():
    src = '''
        protocol "styled" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls {
            threshold_style = mode { choices = ["adaptive", "baseline"]; default = "adaptive" }
            reward_pct = percent { default = 70 }
          }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          derive "env" { from = "raw"; pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude() ] }
          threshold "env_t" { signal = "env"; type = percentile(target_pct: reward_pct, window: 2 min) }
          reward { continuous = sigmoid("env" / "env_t", midpoint: 1.0, steepness: 3) }
          output { audio_gain = reward.continuous }
        }
    '''
    ir = resolve(parse(src))
    obj = ir_to_json_obj(ir, sample_rate_hz=250)
    assert "threshold_style" not in obj["controls"]
    assert "reward_pct" in obj["controls"]



# ---------------------------------------------------------------------------
# Effective channel list — `requires.channels` is optional (a montage may name
# electrodes it omits; the BrainBit `placement_*` protocols declare none at
# all), but the schema pins top-level `channels` to minItems 1. The emitter
# must fall back to the electrodes the montages name.
# ---------------------------------------------------------------------------

_NO_REQUIRES_CHANNELS = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      requires { sample_rate = ">= 256 Hz" }
      input "raw" { montage = bipolar(plus: "C3", minus: "C4") }
      reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
      output { audio_gain = reward.continuous }
    }
'''

_PLACEMENT_NO_REQUIRES_CHANNELS = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      requires { sample_rate = ">= 256 Hz" }
      controls { site = placement { kind = "active"; default = "C3"; allowed = ["C3","Cz"] } }
      input "raw" { montage = referential(active: site, reference: "device") }
      reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
      output { audio_gain = reward.continuous }
    }
'''


def test_channels_fall_back_to_montage_when_requires_omits_them():
    """A protocol that declares no `requires.channels` must still emit the
    electrodes its montages name — not an empty (schema-invalid) list."""
    obj = ir_to_json_obj(resolve(parse(_NO_REQUIRES_CHANNELS)), sample_rate_hz=250)
    assert obj["channels"] == ["C3", "C4"]


def test_unbound_placement_channels_come_from_its_default():
    """A placement substitutes its bound site into the montage at resolve time
    without appearing in `requires.channels`; baking with no binding must still
    yield the default-resolved electrode rather than an empty list."""
    obj = ir_to_json_obj(resolve(parse(_PLACEMENT_NO_REQUIRES_CHANNELS)), sample_rate_hz=250)
    assert obj["channels"] == ["C3"]


def test_declared_requires_channels_win_over_montage():
    """When the author declares `requires.channels`, it is the contract with
    the amp and is emitted verbatim — deriving must not renumber or extend it
    (channel index == position, and `content_hash` covers this list)."""
    src = _NO_REQUIRES_CHANNELS.replace(
        'sample_rate = ">= 256 Hz"',
        'sample_rate = ">= 256 Hz"; channels = ["C4", "C3", "A1"]',
    )
    obj = ir_to_json_obj(resolve(parse(src)), sample_rate_hz=250)
    assert obj["channels"] == ["C4", "C3", "A1"]


def test_requires_block_echoes_the_declaration_not_the_derived_list():
    """`requires` echoes what the author wrote; only top-level `channels` is
    the effective acquisition list. An omitted declaration stays empty."""
    obj = ir_to_json_obj(resolve(parse(_NO_REQUIRES_CHANNELS)), sample_rate_hz=250)
    assert obj["requires"]["channels"] == []
    assert obj["channels"] == ["C3", "C4"]


# ---------------------------------------------------------------------------
# Hold dip tolerance (IR-JSON v0.6)
# ---------------------------------------------------------------------------


def _dwell_coeffs(obj: dict) -> dict:
    """Baked coefficients of `_dwell_protocol`'s single `reward.event` dwell."""
    return obj["reward"]["event"]["coeffs"]


def test_a_hold_with_tolerance_emits_ir_0_6():
    j = ir_to_json_obj(resolve(parse(_dwell_protocol(tolerance="100 ms"))), sample_rate_hz=256)
    assert j["refrain_ir_version"] == "0.6"


def test_tolerance_bakes_to_samples():
    j = ir_to_json_obj(resolve(parse(_dwell_protocol(tolerance="100 ms"))), sample_rate_hz=256)
    assert _dwell_coeffs(j)["tolerance_samples"] == 26  # round(0.100 * 256)


def test_a_tolerance_that_bakes_to_zero_samples_does_not_bump_the_version():
    """`tolerance: 1 ms` at 256 Hz rounds to 0 samples, so it forgives nothing
    and must not be refused by a 0.24 engine."""
    j = ir_to_json_obj(resolve(parse(_dwell_protocol(tolerance="1 ms"))), sample_rate_hz=256)
    assert j["refrain_ir_version"] == "0.1"
    assert "tolerance_samples" not in _dwell_coeffs(j)


def test_the_same_tolerance_bumps_the_version_at_a_rate_where_it_reaches_a_sample():
    """The predicate is behaviour at the session rate, not syntax: the one
    document is 0.1 at 256 Hz and 0.6 at 2000 Hz, because `1 ms` is 0 samples
    at the first rate and 2 at the second."""
    src = _dwell_protocol(tolerance="1 ms")
    assert ir_to_json_obj(resolve(parse(src)), sample_rate_hz=2000)["refrain_ir_version"] == "0.6"


def test_a_protocol_without_tolerance_emits_no_tolerance_key():
    j = ir_to_json_obj(resolve(parse(_dwell_protocol())), sample_rate_hz=256)
    assert "tolerance_samples" not in _dwell_coeffs(j)
    assert j["refrain_ir_version"] == "0.1"


_OUTPUT_HOLD = '''
protocol "held output" {
  meta { version = "1.0"; evidence = "clinical"; description = "x" }
  requires { sample_rate = ">= 256 Hz"; channels = ["Cz"] }
  input "raw" { montage = passthrough() }
  derive "env" { from = "raw"; pipeline = [rectify()] }
  threshold "t" { signal = "env"; type = absolute(8 uV) }
  output { cue = CALL }
}
'''


def _output_hold(call: str, *, rate: float = 256) -> dict:
    return ir_to_json_obj(
        resolve(parse(_OUTPUT_HOLD.replace("CALL", call))), sample_rate_hz=rate
    )


def test_a_dwell_rearm_output_with_tolerance_emits_ir_0_6():
    """`dwell_rearm` and `hold_for` only ever appear as output bindings, so
    the predicate has to walk the outputs, not just `reward`."""
    j = _output_hold(
        'dwell_rearm(condition: above("env", "t"), duration: 500 ms, '
        'rearm: 250 ms, tolerance: 100 ms)'
    )
    assert j["refrain_ir_version"] == "0.6"
    assert j["output"]["cue"]["coeffs"]["tolerance_samples"] == 26


def test_a_hold_for_output_with_tolerance_emits_ir_0_6():
    j = _output_hold(
        'hold_for(condition: above("env", "t"), duration: 500 ms, tolerance: 100 ms)'
    )
    assert j["refrain_ir_version"] == "0.6"
    assert j["output"]["cue"]["coeffs"]["tolerance_samples"] == 26


def test_an_output_hold_without_tolerance_keeps_its_version():
    """`dwell_rearm` in an output position is already a 0.5 feature; the
    tolerance clause must not drag an untolerant one up to 0.6."""
    j = _output_hold('dwell_rearm(condition: above("env", "t"), duration: 500 ms, rearm: 250 ms)')
    assert j["refrain_ir_version"] == "0.5"
    assert "tolerance_samples" not in j["output"]["cue"]["coeffs"]


# A staged protocol whose block-scoped reward bundle carries the tolerance.
# `cost._all_stream_exprs` does not walk reward bundles, so this is the one
# shape where the version predicate has to look somewhere the complex-FIR
# predicate above it never needed to.
_STAGED_TOLERANCE = _HET_SRC.replace(
    'reward "br" { continuous = sigmoid("be" / "bt", midpoint: 1.0, steepness: 3) }',
    'reward "br" { continuous = sigmoid("be" / "bt", midpoint: 1.0, steepness: 3)\n'
    '               event = dwell(condition: above("be", "bt"), '
    'duration: 500 ms, tolerance: 100 ms) }',
)


def test_a_tolerance_inside_a_staged_reward_bundle_emits_ir_0_6():
    j = ir_to_json_obj(resolve(parse(_STAGED_TOLERANCE)), sample_rate_hz=256)
    assert j["refrain_ir_version"] == "0.6"
    assert j["reward_bundles"]["br"]["event"]["coeffs"]["tolerance_samples"] == 26


def _carries_a_tolerance(obj) -> bool:
    """True when `tolerance_samples` appears anywhere in an emitted document."""
    if isinstance(obj, dict):
        return "tolerance_samples" in obj or any(
            _carries_a_tolerance(v) for v in obj.values()
        )
    if isinstance(obj, list):
        return any(_carries_a_tolerance(v) for v in obj)
    return False


def test_the_version_tag_and_the_baked_tolerance_never_disagree():
    """A document carries `tolerance_samples` exactly when it is tagged 0.6.

    The emitter and the version predicate are two separate walks over the
    same IR, and a disagreement is the failure this release cannot absorb: a
    document carrying the field under a 0.5 tag loads happily on a 0.5
    engine, which ignores the field and forgives nothing while the author
    believes it forgives a third of a second. `test_ir_json_schema.py` is the
    corpus-wide net for the committed golden vectors (v0.5 closes `Coeffs`,
    so such a document fails validation outright); this covers the emitter
    paths no golden vector exercises.
    """
    documents = {
        "reward dwell, 100 ms": _dwell_protocol(tolerance="100 ms"),
        "reward dwell, 1 ms (bakes to zero samples)": _dwell_protocol(tolerance="1 ms"),
        "reward dwell, 0 ms": _dwell_protocol(tolerance="0 ms"),
        "reward dwell, no tolerance": _dwell_protocol(),
        "staged reward bundle": _STAGED_TOLERANCE,
        "dwell_rearm output": _OUTPUT_HOLD.replace(
            "CALL",
            'dwell_rearm(condition: above("env", "t"), duration: 500 ms, '
            'rearm: 250 ms, tolerance: 100 ms)',
        ),
        "hold_for output": _OUTPUT_HOLD.replace(
            "CALL",
            'hold_for(condition: above("env", "t"), duration: 500 ms, tolerance: 100 ms)',
        ),
        "hold_for output, no tolerance": _OUTPUT_HOLD.replace(
            "CALL", 'hold_for(condition: above("env", "t"), duration: 500 ms)'
        ),
    }
    documents["micro_14_tolerance"] = (BENCH_PROTOCOLS / "micro_14_tolerance.refrain").read_text()

    tagged_0_6 = set()
    for label, src in documents.items():
        obj = ir_to_json_obj(resolve(parse(src), _AMP), sample_rate_hz=256)
        carries = _carries_a_tolerance(obj)
        is_0_6 = obj["refrain_ir_version"] == "0.6"
        assert carries == is_0_6, (
            f"{label}: tolerance_samples present={carries} but version="
            f"{obj['refrain_ir_version']}"
        )
        if is_0_6:
            tagged_0_6.add(label)
    # Both halves of the invariant must actually be exercised, or the loop
    # passes over nine documents that all agree trivially.
    assert len(tagged_0_6) == 5, sorted(tagged_0_6)
    assert len(documents) - len(tagged_0_6) == 4


# ---------------------------------------------------------------------------
# `kind` on an inhibit (SPEC §4.6) — emitted only when declared, and only
# `"artifact"` moves the document's version.
# ---------------------------------------------------------------------------


def test_kind_artifact_emits_ir_0_6_and_the_kind_key():
    """An artifact label changes what the engine scores, so a 0.24 engine that
    ignored the key would run a different protocol than the author wrote."""
    j = ir_to_json_obj(resolve(parse(inhibit_protocol(kind="artifact"))), sample_rate_hz=256)
    assert j["refrain_ir_version"] == "0.6"
    assert j["inhibits"]["emg"]["kind"] == "artifact"


def test_kind_trained_keeps_the_current_version_and_emits_the_kind_key():
    """It runs identically on a 0.24 engine, so refusing the document at load
    would be a refusal for documentation."""
    j = ir_to_json_obj(resolve(parse(inhibit_protocol(kind="trained"))), sample_rate_hz=256)
    assert j["refrain_ir_version"] == "0.1" and j["inhibits"]["emg"]["kind"] == "trained"


def test_an_unlabelled_inhibit_emits_no_kind_key():
    """Absence stays absent on the wire: an emitted `"kind": null` would be a
    new key in every existing document and move every pinned IR hash."""
    j = ir_to_json_obj(resolve(parse(inhibit_protocol())), sample_rate_hz=256)
    assert j["refrain_ir_version"] == "0.1"
    assert "kind" not in j["inhibits"]["emg"]


def test_an_artifact_label_on_a_freeze_inhibit_also_emits_0_6():
    """`freeze` gates output exactly as `mute` does, so the label is just as
    load-bearing there — a syntax-blind version predicate would miss it."""
    j = ir_to_json_obj(
        resolve(parse(inhibit_protocol(action="freeze(release: 200 ms)", kind="artifact"))),
        sample_rate_hz=256,
    )
    assert j["refrain_ir_version"] == "0.6"
    assert j["inhibits"]["emg"]["kind"] == "artifact"


def test_an_artifact_label_on_a_flag_inhibit_emits_0_7():
    """The one case where the fields were never the problem.

    `kind` and `flag()` both exist in 0.6, so a 0.6 document can carry this
    pair whole — and a 0.6 engine still runs a different protocol with it,
    because through 0.25.x it refused the pair at resolve time and builds its
    artifact mask only from inhibits that gate output. It would leave a hold
    running through exactly the samples the author declared unreadable. The
    version is the only thing that can carry that, so 0.7 exists and its
    schema is a copy of 0.6's."""
    j = ir_to_json_obj(
        resolve(parse(inhibit_protocol(action="flag()", kind="artifact"))),
        sample_rate_hz=256,
    )
    assert j["refrain_ir_version"] == "0.7"
    assert j["inhibits"]["emg"]["kind"] == "artifact"
    assert j["inhibits"]["emg"]["action_kind"] == "flag"
    # no release on the wire either: a hangover exists to stop an audio gate
    # chattering, and this inhibit has no audio gate
    assert j["inhibits"]["emg"]["action_release_ms"] is None


def test_an_unlabelled_flag_inhibit_stays_on_its_old_version():
    """Only the pairing moves the version. A flag with no label modifies
    nothing on any engine that has ever existed, so dragging it to 0.7 would
    be a refusal for documentation."""
    j = ir_to_json_obj(
        resolve(parse(inhibit_protocol(action="flag()"))), sample_rate_hz=256
    )
    assert j["refrain_ir_version"] == "0.1"
    assert "kind" not in j["inhibits"]["emg"]


def test_a_trained_flag_cannot_reach_the_wire_at_all():
    """The resolver refuses it, so there is no 0.7-vs-0.6 question to answer
    for `kind = "trained"` on a flag."""
    import pytest

    from refrain.resolver import ResolveError
    with pytest.raises(ResolveError, match='kind = "trained" is not allowed'):
        resolve(parse(inhibit_protocol(action="flag()", kind="trained")))


# ---------------------------------------------------------------------------
# `hold` emits 0.9, and only `hold` does.
# ---------------------------------------------------------------------------


def test_a_hold_inhibit_emits_0_9():
    """An engine that does not know `hold` must refuse the document rather
    than run it: the Rust core of 0.28 and earlier would fail to build an
    inhibit with an unknown action, and the version is what makes that a clean
    refusal at load instead."""
    j = ir_to_json_obj(resolve(parse(inhibit_protocol(action="hold(release: 200 ms)"))),
                       sample_rate_hz=256)
    assert j["refrain_ir_version"] == "0.9"
    assert j["inhibits"]["emg"]["action_kind"] == "hold"


@pytest.mark.parametrize("action, version", [
    ("mute(release: 200 ms)", "0.1"),
    ("freeze(release: 200 ms)", "0.1"),
    ("flag()", "0.1"),
])
def test_a_protocol_without_hold_keeps_its_version(action, version):
    j = ir_to_json_obj(resolve(parse(inhibit_protocol(action=action))), sample_rate_hz=256)
    assert j["refrain_ir_version"] == version


def test_0_9_outranks_every_other_reason_for_a_version():
    """A hold beside an `exempt` (0.8) still emits 0.9: the newest feature in
    the document sets the version."""
    src = inhibit_protocol(action="hold(release: 200 ms)", kind="artifact",
                           exempt='["det"]', detector=True)
    j = ir_to_json_obj(resolve(parse(src)), sample_rate_hz=256)
    assert j["refrain_ir_version"] == "0.9"


def test_the_0_8_schema_refuses_a_hold_document_and_0_9_accepts_it():
    """What an engine pinned to the old maximum sees. The schema's version
    `const` is the published form of `SUPPORTED_IR_VERSIONS`."""
    jsonschema = pytest.importorskip("jsonschema")
    schema_dir = Path(__file__).resolve().parents[1] / "src" / "refrain" / "schema"
    j = ir_to_json_obj(resolve(parse(inhibit_protocol(action="hold(release: 200 ms)"))),
                       sample_rate_hz=256)
    v08 = json.loads((schema_dir / "ir-json-v0.8.schema.json").read_text())
    v09 = json.loads((schema_dir / "ir-json-v0.9.schema.json").read_text())
    assert not jsonschema.Draft202012Validator(v08).is_valid(j)
    errors = list(jsonschema.Draft202012Validator(v09).iter_errors(j))
    assert not errors, [e.message for e in errors]
