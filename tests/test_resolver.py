# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Resolver pipeline tests.

Three layers:
  1. Happy-path: bits of expected structure in the IR.
  2. Error paths: each kind of static failure must raise with a useful loc.
  3. End-to-end on the three example files against the Q21 profile.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from refrain import ast as A
from refrain.amp_profile import AmpProfile, load_amp_profile
from refrain.ir import (
    IRBinaryOp,
    IRCall,
    IRConditional,
    IRControlRef,
    IRMeta,
    IRNumberLit,
    IRProtocol,
    IRRequires,
    IRRewardField,
    IRStreamRef,
    IRStringLit,
    IRThresholdRef,
)
from refrain.parser import parse, parse_file
from refrain.resolver import ResolveError, resolve
from refrain.types_ import BOOLEAN_STREAM, EVENT_STREAM, FREQUENCY, TIME, VOLTAGE
from tests._inhibit_fixtures import inhibit_protocol  # verified one-inhibit fixture


EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
AMP_PATH = Path(__file__).resolve().parent.parent / "src" / "refrain" / "amp_profiles" / "q21.json"


@pytest.fixture(scope="module")
def amp() -> AmpProfile:
    return load_amp_profile(AMP_PATH)


# ---------------------------------------------------------------------------
# Smoke
# ---------------------------------------------------------------------------


def _minimal(src: str):
    return resolve(parse(src))


def test_minimal_protocol_resolves():
    src = '''
        protocol "minimal" {
          meta {
            version = "1.0"
            evidence = "demo"
            description = "tiny"
          }
        }
    '''
    ir = _minimal(src)
    assert isinstance(ir, IRProtocol)
    assert ir.name == "minimal"
    assert ir.meta.fields["version"].value == "1.0"


# ---------------------------------------------------------------------------
# String classification (SPEC §5.4)
# ---------------------------------------------------------------------------


def test_string_referring_to_input_becomes_stream_ref():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "a" {
            from = "raw"
            pipeline = [smooth(tau: 100 ms)]
          }
        }
    '''
    ir = _minimal(src)
    a = ir.derives["a"]
    # The pipeline lowers to smooth(@input/raw, tau: 100 ms).
    assert isinstance(a.expression, IRCall) and a.expression.callee == "smooth"
    first_arg = a.expression.args[0]
    assert isinstance(first_arg.value, IRStreamRef)
    assert first_arg.value.target == "input/raw"


def test_string_referring_to_threshold_becomes_threshold_ref():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "env" {
            from = "raw"
            pipeline = [smooth(tau: 100 ms)]
          }
          threshold "t1" {
            signal = "env"
            type = absolute(8 uV)
          }
          reward {
            event = dwell(condition: above("env", "t1"), duration: 100 ms)
          }
        }
    '''
    ir = _minimal(src)
    event = ir.reward.event
    # event = dwell(condition: above("env", "t1"), ...)
    cond = next(a for a in event.args if a.name == "condition").value
    assert isinstance(cond, IRCall) and cond.callee == "above"
    sig_arg, thr_arg = cond.args
    assert isinstance(sig_arg.value, IRStreamRef)
    assert sig_arg.value.target == "derive/env"
    assert isinstance(thr_arg.value, IRThresholdRef)
    assert thr_arg.value.target == "threshold/t1"


def test_string_with_no_referent_stays_a_string():
    src = '''
        protocol "P" {
          meta {
            description = "this is just text"
          }
        }
    '''
    ir = _minimal(src)
    desc = ir.meta.fields["description"]
    assert isinstance(desc, IRStringLit)
    assert desc.value == "this is just text"


# ---------------------------------------------------------------------------
# NameRef resolution (for controls)
# ---------------------------------------------------------------------------


def test_control_reference_in_derive():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "band" {
            from = "raw"
            pipeline = [bandpass(center: orf, bandwidth: ratio(0.5))]
          }
          controls {
            orf = frequency {
              default = 0.01 Hz
              range = (0.001 Hz, 1 Hz)
              live_tunable = true
            }
          }
        }
    '''
    ir = _minimal(src)
    band = ir.derives["band"]
    assert "control/orf" in band.upstream


def test_undefined_name_ref_raises():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "band" {
            from = "raw"
            pipeline = [bandpass(center: nonexistent, bandwidth: ratio(0.5))]
          }
        }
    '''
    with pytest.raises(ResolveError, match="unknown identifier 'nonexistent'"):
        _minimal(src)


# ---------------------------------------------------------------------------
# Unit / dimension consistency
# ---------------------------------------------------------------------------


def test_voltage_division_yields_dimensionless():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "env" {
            from = "raw"
            pipeline = [smooth(tau: 100 ms)]
          }
          threshold "t" {
            signal = "env"
            type = absolute(8 uV)
          }
          reward {
            continuous = sigmoid("env" / "t", midpoint: 1.0, steepness: 3)
          }
        }
    '''
    ir = _minimal(src)
    sigmoid = ir.reward.continuous
    division = sigmoid.args[0].value
    assert isinstance(division, IRBinaryOp) and division.op == "/"
    assert division.stream_type.dimensions.is_dimensionless


def test_unit_mismatch_in_addition_is_an_error():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "env" {
            from = "raw"
            pipeline = [smooth(tau: 100 ms)]
          }
          reward {
            continuous = sigmoid("env" + 1 Hz, midpoint: 1.0, steepness: 3)
          }
        }
    '''
    with pytest.raises(ResolveError, match="matching dimensions"):
        _minimal(src)


def test_differentiate_produces_voltage_per_time():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "d" {
            from = "raw"
            pipeline = [differentiate()]
          }
        }
    '''
    ir = _minimal(src)
    assert ir.derives["d"].stream_type.dimensions.time == -1
    assert ir.derives["d"].stream_type.dimensions.voltage == 1


# ---------------------------------------------------------------------------
# Reward / reward.event member access
# ---------------------------------------------------------------------------


def test_reward_member_access_resolves():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "env" {
            from = "raw"
            pipeline = [smooth(tau: 100 ms)]
          }
          reward {
            event = dwell(condition: above("env", 5 uV), duration: 100 ms)
            continuous = sigmoid("env", midpoint: 5 uV, steepness: 1)
          }
          output {
            audio_chime = reward.event
            audio_gain = reward.event.holds ? reward.continuous : 0
          }
        }
    '''
    ir = _minimal(src)
    chime = ir.output["audio_chime"]
    assert isinstance(chime, IRRewardField) and chime.field_path == "event"
    assert chime.stream_type == EVENT_STREAM

    gain = ir.output["audio_gain"]
    assert isinstance(gain, IRConditional)
    cond = gain.cond
    assert isinstance(cond, IRRewardField) and cond.field_path == "event.holds"
    assert cond.stream_type == BOOLEAN_STREAM


def test_reward_event_without_dwell_raises():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          reward {
            event = above("raw", 5 uV)
          }
        }
    '''
    # above() returns a boolean stream, not an event_stream. Reward event
    # must be event_stream.
    with pytest.raises(ResolveError, match="event_stream"):
        _minimal(src)


# ---------------------------------------------------------------------------
# Hardware validation
# ---------------------------------------------------------------------------


def test_missing_channel_against_amp_raises(amp):
    src = '''
        protocol "P" {
          requires {
            channels = ["NotAChannel"]
          }
          meta { version = "1.0" }
        }
    '''
    with pytest.raises(ResolveError, match="missing required channels"):
        resolve(parse(src), amp)


def test_unsupported_coupling_against_amp_raises():
    cyton = load_amp_profile(
        AMP_PATH.parent / "openbci_cyton.json"
    )
    src = '''
        protocol "P" {
          requires {
            coupling = "dc"
          }
          meta { version = "1.0" }
        }
    '''
    with pytest.raises(ResolveError, match="does not support 'dc' coupling"):
        resolve(parse(src), cyton)


def test_sample_rate_above_amp_capability_raises():
    cyton = load_amp_profile(AMP_PATH.parent / "openbci_cyton.json")
    src = '''
        protocol "P" {
          requires {
            sample_rate = ">= 1024 Hz"
          }
          meta { version = "1.0" }
        }
    '''
    with pytest.raises(ResolveError, match="no sample rate >= 1024 Hz"):
        resolve(parse(src), cyton)


def test_resolver_picks_highest_rate_at_least_requested(tmp_path):
    # Uses a synthetic multi-rate amp: the shipped Q21 is CANbus-capped at a
    # single 256 Hz rate, so a fixture-built profile is needed to prove the
    # resolver picks the *highest* supported rate >= the protocol minimum.
    prof = tmp_path / "multi.json"
    prof.write_text(json.dumps({
        "schema": "refrain-amp-profile/v0", "model": "m", "vendor": "v",
        "coupling": ["dc"], "sample_rates_hz": [256, 512, 1024, 2048],
        "channels": [{"name": "Cz", "kind": "eeg"}],
    }))
    multi = load_amp_profile(prof)
    src = '''
        protocol "P" {
          requires {
            sample_rate = ">= 256 Hz"
            channels = ["Cz"]
          }
          meta { version = "1.0" }
        }
    '''
    ir = resolve(parse(src), multi)
    assert ir.requires.sample_rate_chosen_hz == 2048
    assert ir.requires.sample_rate_min_hz == 256


def test_no_amp_profile_skips_hardware_checks():
    src = '''
        protocol "P" {
          requires {
            channels = ["NotARealChannel"]
            coupling = "dc"
          }
          meta { version = "1.0" }
        }
    '''
    ir = resolve(parse(src), amp=None)
    assert "NotARealChannel" in ir.requires.channels


# ---------------------------------------------------------------------------
# Acyclicity / source-order enforcement
# ---------------------------------------------------------------------------


def test_forward_reference_raises():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "a" {
            formula = "later" + 1 uV
          }
          derive "later" {
            from = "raw"
            pipeline = [smooth(tau: 100 ms)]
          }
        }
    '''
    # "later" is forward-referenced from "a"; per SPEC §5.4 it falls back
    # to a string literal value, and then `+ 1 uV` fails because string
    # has dimensionless dims that don't match uV.
    with pytest.raises(ResolveError):
        _minimal(src)


# ---------------------------------------------------------------------------
# Composition wiring (full coverage in test_compose.py)
# ---------------------------------------------------------------------------


def test_extends_without_loader_raises_with_helpful_message():
    src = '''
        protocol "child" extends "library/parent@1.0" {
          meta { version = "1.0" }
        }
    '''
    with pytest.raises(ResolveError, match="no parent loader"):
        _minimal(src)


def test_amend_outside_extends_raises():
    src = '''
        protocol "orphan_amend" {
          amend reward { continuous = sigmoid("x", midpoint: 0, steepness: 1) }
        }
    '''
    with pytest.raises(ResolveError, match="requires an `extends`"):
        _minimal(src)


def test_remove_outside_extends_raises():
    src = '''
        protocol "orphan_remove" {
          remove inhibit "emg"
        }
    '''
    with pytest.raises(ResolveError, match="requires an `extends`"):
        _minimal(src)


# ---------------------------------------------------------------------------
# Filter `kind:` validation (Phase 0d)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["butterworth", "bessel", "chebyshev2"])
def test_bandpass_kind_butterworth_bessel_chebyshev2_accepted(kind):
    src = f'''
        protocol "P" {{
          input "raw" {{ montage = bipolar(plus: "T3", minus: "T4") }}
          derive "env" {{
            from = "raw"
            pipeline = [bandpass(band: (12 Hz, 15 Hz), order: 4, kind: "{kind}")]
          }}
        }}
    '''
    _minimal(src)


def test_bandpass_kind_elliptic_rejected_with_clear_message():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "env" {
            from = "raw"
            pipeline = [bandpass(band: (12 Hz, 15 Hz), kind: "elliptic")]
          }
        }
    '''
    with pytest.raises(ResolveError, match="not a supported filter family"):
        _minimal(src)


def test_bandpass_kind_typo_rejected():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "env" {
            from = "raw"
            pipeline = [bandpass(band: (12 Hz, 15 Hz), kind: "butterwroth")]
          }
        }
    '''
    with pytest.raises(ResolveError, match="not a supported filter family"):
        _minimal(src)


def test_hilbert_kind_fir_accepted():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "env" {
            from = "raw"
            pipeline = [hilbert(kind: "fir", taps: 65), magnitude()]
          }
        }
    '''
    _minimal(src)


def test_hilbert_kind_unknown_rejected():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          derive "env" {
            from = "raw"
            pipeline = [hilbert(kind: "wavelet"), magnitude()]
          }
        }
    '''
    with pytest.raises(ResolveError, match="not a supported filter family"):
        _minimal(src)


# ---------------------------------------------------------------------------
# Reward shape rules
# ---------------------------------------------------------------------------


def test_reward_must_declare_continuous_or_event():
    src = '''
        protocol "P" {
          reward { }
          meta { version = "1.0" }
        }
    '''
    with pytest.raises(ResolveError, match="continuous`, `event`"):
        _minimal(src)


# ---------------------------------------------------------------------------
# Threshold + inhibit
# ---------------------------------------------------------------------------


def test_threshold_signal_must_be_a_stream():
    src = '''
        protocol "P" {
          threshold "t" {
            signal = "no_such_thing"
            type = absolute(8 uV)
          }
          meta { version = "1.0" }
        }
    '''
    with pytest.raises(ResolveError, match="not a stream"):
        _minimal(src)


def test_inhibit_action_kind_captured():
    src = '''
        protocol "P" {
          input "raw" { montage = bipolar(plus: "T3", minus: "T4") }
          inhibit "emg" {
            metric = bandpower(input: "raw", band: (50 Hz, 100 Hz), window: 100 ms)
            threshold = absolute(8 uV2)
            action = mute(release: 200 ms)
          }
          meta { version = "1.0" }
        }
    '''
    ir = _minimal(src)
    inh = ir.inhibits["emg"]
    assert inh.action_kind == "mute"
    assert inh.action_release_ms == 200.0


# ---------------------------------------------------------------------------
# `kind` on an inhibit (SPEC §4.6)
# ---------------------------------------------------------------------------


def test_kind_artifact_resolves_on_a_mute_inhibit():
    ir = resolve(parse(inhibit_protocol(kind="artifact")))
    assert ir.inhibits["emg"].action_kind == "mute"
    assert ir.inhibits["emg"].kind == "artifact"


def test_kind_artifact_resolves_on_a_freeze_inhibit():
    """`freeze` is OR-ed into the same output gate as `mute`, so the label
    means the same thing on it."""
    ir = resolve(parse(inhibit_protocol(action="freeze(release: 200 ms)", kind="artifact")))
    assert ir.inhibits["emg"].action_kind == "freeze"
    assert ir.inhibits["emg"].kind == "artifact"


def test_kind_trained_resolves():
    ir = resolve(parse(inhibit_protocol(kind="trained")))
    assert ir.inhibits["emg"].kind == "trained"


def test_kind_artifact_on_a_flag_inhibit_resolves():
    """`action` says what happens to the audio, `kind` says how the sample is
    scored, and this is the pair that separates them: do not credit this
    sample, do not silence the output either (SPEC §4.6).

    Refused before v0.26, on the reasoning that a flag gates nothing so the
    label could only be a silent no-op. That held only while the artifact mask
    was built solely from inhibits that gate output."""
    ir = resolve(parse(inhibit_protocol(action="flag()", kind="artifact")))
    assert ir.inhibits["emg"].kind == "artifact"
    assert ir.inhibits["emg"].action_kind == "flag"


def test_kind_trained_on_a_flag_inhibit_is_still_refused():
    """The original refusal survives for `"trained"`, and for the original
    reason. A trained label asserts the sample RESETS a hold, which is what an
    unlabelled inhibit bound in `output { }` already does; a flag changes
    neither the gate nor the scoring, so there the label really is the silent
    no-op this check was written to catch."""
    with pytest.raises(ResolveError, match='kind = "trained" is not allowed'):
        resolve(parse(inhibit_protocol(action="flag()", kind="trained")))


def test_exempt_on_an_artifact_inhibit_resolves_to_the_named_channels():
    """`exempt` names the output channels an artifact label does NOT pause.

    The criterion and a detector want opposite things from a contaminated
    sample: the criterion must not bank it, the detector should still fire on
    it. Before this field the observability mask was one array shared by every
    channel and the reward stage, so one declaration could not give them
    different answers (SPEC §4.6)."""
    ir = resolve(parse(inhibit_protocol(
        action="flag()", kind="artifact", exempt='["det"]', detector=True)))
    assert ir.inhibits["emg"].exempt == ("det",)


def test_exempt_defaults_to_pausing_everything():
    """Absent is the conservative reading and what every protocol written
    before the field existed gets: an artifact is an artifact whoever is
    listening."""
    ir = resolve(parse(inhibit_protocol(action="flag()", kind="artifact")))
    assert ir.inhibits["emg"].exempt == ()


def test_exempt_without_an_artifact_label_is_refused():
    """Nothing to be exempt from. The artifact label is the only thing that
    pauses a hold clock, so `exempt` elsewhere is the silent no-op this check
    exists to refuse."""
    with pytest.raises(ResolveError, match='`exempt` needs kind = "artifact"'):
        resolve(parse(inhibit_protocol(exempt='["fb"]')))


def test_exempt_on_a_trained_label_is_refused_too():
    """Reached through a mute, where the trained-on-flag refusal does not fire
    first. A `"trained"` label is documentation the engine does not act on, so
    there is still no pause to be exempt from."""
    with pytest.raises(ResolveError, match='`exempt` needs kind = "artifact"'):
        resolve(parse(inhibit_protocol(kind="trained", exempt='["fb"]')))


def test_exempt_naming_an_unbound_channel_is_refused():
    """A misspelled channel would leave the hold it was meant to free still
    frozen — the exact failure the field was added to fix — so the name is
    checked against the output block rather than ignored."""
    with pytest.raises(ResolveError, match='`exempt` names "dett"'):
        resolve(parse(inhibit_protocol(
            action="flag()", kind="artifact", exempt='["dett"]', detector=True)))


def test_exempting_a_channel_with_no_hold_of_its_own_is_refused():
    """`fb = reward.continuous` carries no hold: the reward stage ran before
    the output loop and takes the shared mask, which is never exempt. So the
    exemption could only be a silent no-op, and the author would believe a
    detector fires through contamination while nothing changed."""
    with pytest.raises(ResolveError, match="so the exemption would do nothing"):
        resolve(parse(inhibit_protocol(action="flag()", kind="artifact", exempt='["fb"]')))


def test_the_no_op_refusal_names_the_reward_stage_as_the_reason():
    """The message has to say WHY, or the author retries with another channel."""
    with pytest.raises(ResolveError, match="has its hold in the reward"):
        resolve(parse(inhibit_protocol(action="flag()", kind="artifact", exempt='["fb"]')))


def test_an_empty_exempt_list_is_refused():
    """`[]` reads as "exempt nothing", which is what absent already means.
    Accepting both spellings of the default invites the author to believe the
    empty list did something."""
    with pytest.raises(ResolveError, match="`exempt` must be a non-empty"):
        resolve(parse(inhibit_protocol(action="flag()", kind="artifact", exempt="[]")))


def test_duplicate_exempt_entries_are_refused():
    with pytest.raises(ResolveError, match="`exempt` entries must be unique"):
        resolve(parse(inhibit_protocol(
            action="flag()", kind="artifact", exempt='["det", "det"]', detector=True)))


def test_every_exempt_entry_must_be_a_string_literal():
    """Same reasoning as `kind`: `_resolve_inhibit` has no unknown-field
    check, so an unvalidated read would drop a malformed entry in silence."""
    with pytest.raises(ResolveError, match="must be a string literal"):
        resolve(parse(inhibit_protocol(action="flag()", kind="artifact", exempt="[123]")))


def test_an_unknown_kind_is_refused():
    with pytest.raises(ResolveError, match='kind must be "artifact" or "trained"'):
        resolve(parse(inhibit_protocol(kind="artefact")))


def test_kind_must_be_a_string_literal():
    """`_resolve_inhibit` has no unknown-field check, so a `kind` read with no
    type check at all would be dropped on the floor."""
    src = inhibit_protocol(kind="artifact").replace('"artifact"', "artifact")
    with pytest.raises(ResolveError, match="kind"):
        resolve(parse(src))


def test_an_unlabelled_inhibit_still_resolves():
    """Absence is recorded as unlabelled; the compiler must not refuse it."""
    assert resolve(parse(inhibit_protocol())).inhibits["emg"].kind is None


# ---------------------------------------------------------------------------
# End-to-end on real examples
# ---------------------------------------------------------------------------


EXAMPLE_FILES = ["smr_cz.refrain", "othmer_ilf_t3t4.refrain", "alpha_theta.refrain"]


@pytest.mark.parametrize("name", EXAMPLE_FILES)
def test_example_resolves_against_q21(name, amp):
    f = parse_file(EXAMPLES / name)
    ir = resolve(f, amp)
    assert isinstance(ir, IRProtocol)
    # Basic invariants:
    assert ir.requires.sample_rate_chosen_hz in amp.sample_rates_hz
    for ch in ir.requires.channels:
        assert amp.has_channel(ch), f"{name}: channel {ch} should be on the Q21"
    # Topological order has at least the inputs.
    for inp_name in ir.inputs:
        assert f"input/{inp_name}" in ir.topological_order


def test_smr_dwells_on_three_conditions(amp):
    ir = resolve(parse_file(EXAMPLES / "smr_cz.refrain"), amp)
    event = ir.reward.event
    cond_arg = next(a for a in event.args if a.name == "condition").value
    assert cond_arg.callee == "all_of"
    conditions_array = cond_arg.args[0].value
    assert len(conditions_array.elements) == 3


def test_othmer_ilf_has_log_scale_frequency_control(amp):
    ir = resolve(parse_file(EXAMPLES / "othmer_ilf_t3t4.refrain"), amp)
    orf = ir.controls["orf"]
    assert orf.type_kind == "frequency"
    assert orf.log_scale is True
    assert orf.live_tunable is True
    assert orf.dims == FREQUENCY


def test_number_control_resolves_dimensionless():
    """`number` — a unitless scalar control. The honest kind for relative
    weights / gains (vs `percent`, which wears a misleading unit). Same
    DIMENSIONLESS dims as percent; the value is used raw (no /100)."""
    from refrain.types_ import DIMENSIONLESS
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "demo"; description = "x" }
          controls { w = number { default = 1.0; range = (0, 4); label = "Weight" } }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    ir = resolve(parse(src))
    c = ir.controls["w"]
    assert c.type_kind == "number"
    assert c.dims == DIMENSIONLESS


def test_number_control_works_as_composite_weight():
    """The motivating use: weights in a weighted composite resolve as `number`
    (unitless relative weights), not `percent`."""
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "demo"; description = "x" }
          requires { sample_rate = ">= 256 Hz"; channels = ["Cz"] }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          derive "smr" { from = "raw"; pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude(), smooth(tau: 250 ms) ] }
          reward "a" { signal = sigmoid("smr", midpoint: 6 uV, steepness: 1); weight = w }
          reward { combine = "weighted"; continuous = reward.composite }
          output { audio_gain = reward.composite }
          controls { w = number { default = 1.0; range = (0, 4); label = "weight" } }
        }
    '''
    ir = resolve(parse(src))
    assert ir.controls["w"].type_kind == "number"


def test_othmer_ilf_derive_band_depends_on_orf_control(amp):
    ir = resolve(parse_file(EXAMPLES / "othmer_ilf_t3t4.refrain"), amp)
    band = ir.derives["band"]
    assert "control/orf" in band.upstream
    assert "input/ilf" in band.upstream


def test_alpha_theta_uses_formula_form(amp):
    ir = resolve(parse_file(EXAMPLES / "alpha_theta.refrain"), amp)
    crossover = ir.derives["theta_minus_alpha"]
    assert isinstance(crossover.expression, IRBinaryOp)
    assert crossover.expression.op == "-"


def test_resource_budgets_summed(amp):
    ir = resolve(parse_file(EXAMPLES / "smr_cz.refrain"), amp)
    # Budgets should be positive and under amp limits.
    assert ir.budget.state_kb > 0
    assert ir.budget.worst_case_us > 0
    assert ir.budget.state_kb <= amp.resource_limits.max_state_kb
    assert ir.budget.worst_case_us <= amp.resource_limits.max_worst_case_us_per_step


# ---------------------------------------------------------------------------
# Placement control type (Task 1)
# ---------------------------------------------------------------------------


def test_placement_control_active_resolves():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls { site = placement { kind = "active"; default = "Cz"; allowed = ["Cz","C3","C4"]; label = "Training site" } }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    ir = resolve(parse(src))
    c = ir.controls["site"]
    assert c.type_kind == "placement"
    assert c.kind == "active"
    assert c.allowed == ("Cz", "C3", "C4")
    assert c.final is False
    assert c.default_placement == ("Cz",)


def test_placement_empty_allowed_rejected():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls { site = placement { kind = "active"; default = "Cz"; allowed = [] } }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    with pytest.raises(ResolveError, match="non-empty|any"):
        resolve(parse(src))


def test_placement_default_must_be_in_allowed():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls { site = placement { kind = "active"; default = "Fz"; allowed = ["Cz","C3"] } }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    with pytest.raises(ResolveError, match="not in allowed"):
        resolve(parse(src))


def test_placement_rejects_live_tunable():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls { site = placement { kind = "active"; default = "Cz"; allowed = "any"; live_tunable = true } }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    with pytest.raises(ResolveError, match="live_tunable|frozen"):
        resolve(parse(src))


# ---------------------------------------------------------------------------
# Placement control type — Task 2: resolve-time binding (active site, montage)
# ---------------------------------------------------------------------------

from refrain.amp_profile import load_amp_profile  # noqa: E402 (re-import OK; same object)
_AMP = load_amp_profile(Path(__file__).resolve().parent.parent / "src" / "refrain" / "amp_profiles" / "q21.json")

_SITE_PROTO = '''
    protocol "poise" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls { site = placement { kind = "active"; default = "Cz"; allowed = ["Cz","C3","C4"] } }
      input "raw" { montage = referential(active: site, reference: "linked_ears") }
      reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
      output { audio_gain = reward.continuous }
    }
'''


def _active_channel(ir):
    """Read the bound channel string from the resolved montage IRCall."""
    call = ir.inputs["raw"].montage
    return next(a.value.value for a in call.args if a.name == "active")


def test_placement_binds_default_site():
    ir = resolve(parse(_SITE_PROTO), _AMP)
    assert _active_channel(ir) == "Cz"


def test_placement_binds_override_site():
    ir = resolve(parse(_SITE_PROTO), _AMP, bindings={"site": "C3"})
    assert _active_channel(ir) == "C3"


def test_placement_binding_not_in_allowed_fails():
    with pytest.raises(ResolveError, match="not in allowed|allowed"):
        resolve(parse(_SITE_PROTO), _AMP, bindings={"site": "Fz"})


def test_placement_binding_not_device_capable_fails():
    src = _SITE_PROTO.replace('allowed = ["Cz","C3","C4"]', 'allowed = "any"')
    with pytest.raises(ResolveError, match="missing|capable|channel"):
        resolve(parse(src), _AMP, bindings={"site": "ZZ9"})


def test_placement_binding_non_string_rejected():
    # A non-string active binding (e.g. an int from a JSON deserializer) must
    # fail with a clear error, not silently flow into the channel name.
    with pytest.raises(ResolveError, match="must be a channel-name string|string"):
        resolve(parse(_SITE_PROTO), _AMP, bindings={"site": 42})


# ---------------------------------------------------------------------------
# Mode control type — Task 1: declare, resolve, and validate
# ---------------------------------------------------------------------------

_MODE_DECL_PROTO = '''
    protocol "styled" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls {
        threshold_style = mode { choices = ["adaptive", "baseline"]; default = "adaptive"; label = "Threshold style" }
        reward_pct = percent { default = 70 }
      }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "env" {
        from = "raw"
        pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude() ]
      }
      threshold "env_t" { signal = "env"; type = percentile(target_pct: reward_pct, window: 2 min) }
      reward { continuous = sigmoid("env" / "env_t", midpoint: 1.0, steepness: 3) }
      output { audio_gain = reward.continuous }
    }
'''


def test_mode_control_resolves():
    ir = resolve(parse(_MODE_DECL_PROTO), _AMP)
    ctl = ir.controls["threshold_style"]
    assert ctl.type_kind == "mode"
    assert ctl.choices == ("adaptive", "baseline")
    assert ctl.default_mode == "adaptive"
    assert ctl.label == "Threshold style"
    assert ctl.live_tunable is False


def _mode_proto(*, choices='["adaptive", "baseline"]', default='"adaptive"', extra=""):
    return f'''
        protocol "styled" {{
          meta {{ version = "1.0"; evidence = "clinical"; description = "x" }}
          controls {{ m = mode {{ choices = {choices}; default = {default}{extra} }} }}
          input "raw" {{ montage = referential(active: "Cz", reference: "linked_ears") }}
          reward {{ continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }}
          output {{ audio_gain = reward.continuous }}
        }}
    '''


def test_mode_default_not_in_choices_fails():
    with pytest.raises(ResolveError, match="not in choices|choices"):
        resolve(parse(_mode_proto(default='"other"')), _AMP)


def test_mode_empty_choices_fails():
    with pytest.raises(ResolveError, match="non-empty|choices"):
        resolve(parse(_mode_proto(choices="[]")), _AMP)


def test_mode_non_string_choice_fails():
    with pytest.raises(ResolveError, match="string"):
        resolve(parse(_mode_proto(choices='["adaptive", 3]')), _AMP)


def test_mode_live_tunable_rejected():
    with pytest.raises(ResolveError, match="live_tunable"):
        resolve(parse(_mode_proto(extra="; live_tunable = true")), _AMP)


# ---------------------------------------------------------------------------
# Mode control folded into threshold type — Task 2: adaptive/baseline collapse
# ---------------------------------------------------------------------------

_MODE_THRESHOLD_PROTO = '''
    protocol "styled" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls {
        threshold_style = mode { choices = ["adaptive", "baseline"]; default = "adaptive" }
        reward_pct = percent { default = 70 }
        thr_uv = voltage { default = 2.0 uV }
      }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "env" {
        from = "raw"
        pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude() ]
      }
      threshold "env_t" {
        signal = "env"
        type = threshold_style == "baseline"
                 ? absolute(value: thr_uv)
                 : percentile(target_pct: reward_pct, window: 2 min)
      }
      reward { continuous = sigmoid("env" / "env_t", midpoint: 1.0, steepness: 3) }
      output { audio_gain = reward.continuous }
    }
'''


def test_mode_threshold_default_is_percentile():
    ir = resolve(parse(_MODE_THRESHOLD_PROTO), _AMP)
    assert ir.thresholds["env_t"].threshold_call.callee == "percentile"


def test_mode_threshold_baseline_binding_is_absolute():
    ir = resolve(parse(_MODE_THRESHOLD_PROTO), _AMP,
                 bindings={"threshold_style": "baseline"})
    assert ir.thresholds["env_t"].threshold_call.callee == "absolute"


def test_mode_threshold_invalid_binding_fails():
    with pytest.raises(ResolveError, match="not in choices|choices"):
        resolve(parse(_MODE_THRESHOLD_PROTO), _AMP,
                bindings={"threshold_style": "nonsense"})


def test_mode_final_rejects_override():
    proto = _MODE_THRESHOLD_PROTO.replace(
        'default = "adaptive" }',
        'default = "adaptive"; final = true }')
    with pytest.raises(ResolveError, match="final"):
        resolve(parse(proto), _AMP, bindings={"threshold_style": "baseline"})


def test_binding_unknown_control_name_rejected():
    # A silently ignored binding is a wrong-variant delivery path for service
    # consumers (they'd cache the default IR under the variant's name).
    with pytest.raises(ResolveError, match="no_such_control"):
        resolve(parse(_MODE_THRESHOLD_PROTO), _AMP,
                bindings={"no_such_control": "x"})


def test_binding_non_bindable_control_rejected():
    # Numeric controls are session-time knobs; bindings only cover mode and
    # placement controls. Anything else must fail loudly, not no-op.
    with pytest.raises(ResolveError, match="reward_pct"):
        resolve(parse(_MODE_THRESHOLD_PROTO), _AMP,
                bindings={"reward_pct": 50})


_NO_MODE_PROTO = '''
    protocol "plain" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls {
        reward_pct = percent { default = 70 }
      }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "env" {
        from = "raw"
        pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude() ]
      }
      threshold "env_t" {
        signal = "env"
        type = percentile(target_pct: reward_pct, window: 2 min)
      }
      reward { continuous = sigmoid("env" / "env_t", midpoint: 1.0, steepness: 3) }
      output { audio_gain = reward.continuous }
    }
'''


def test_binding_on_protocol_without_mode_controls_rejected():
    # Sanity: the protocol itself resolves fine without bindings.
    resolve(parse(_NO_MODE_PROTO), _AMP)
    with pytest.raises(ResolveError, match="threshold_style"):
        resolve(parse(_NO_MODE_PROTO), _AMP, bindings={"threshold_style": "baseline"})


# ---------------------------------------------------------------------------
# Mode control folded into output bindings — Task 3: discrete/modulating
# ---------------------------------------------------------------------------

_MODE_OUTPUT_PROTO = '''
    protocol "styled" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls {
        feedback_mode = mode { choices = ["discrete", "modulating"]; default = "discrete" }
        reward_pct = percent { default = 70 }
      }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "env" {
        from = "raw"
        pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude() ]
      }
      threshold "env_t" { signal = "env"; type = percentile(target_pct: reward_pct, window: 2 min) }
      reward {
        event = dwell(condition: above("env", "env_t"), duration: 250 ms)
        continuous = sigmoid("env" / "env_t", midpoint: 1.0, steepness: 3)
      }
      output {
        audio_chime = reward.event
        audio_gain  = feedback_mode == "modulating"
                        ? reward.continuous
                        : (reward.event.holds ? reward.continuous : 0)
      }
    }
'''


def test_feedback_mode_default_is_gated_conditional():
    ir = resolve(parse(_MODE_OUTPUT_PROTO), _AMP)
    gain = ir.output["audio_gain"]
    assert isinstance(gain, IRConditional)
    # Discriminates the resolve-time mode fold: once the outer
    # `feedback_mode == "modulating"` ternary is folded away (default binds
    # to "discrete"), the surviving conditional is the inner runtime ternary
    # gated on `reward.event.holds`. Without the fold wire-in, `.cond` would
    # instead be the unfolded mode comparison, an IRBinaryOp.
    assert isinstance(gain.cond, IRRewardField) and gain.cond.field_path == "event.holds"
    assert not isinstance(gain.cond, IRBinaryOp)


def test_feedback_mode_modulating_is_ungated():
    ir = resolve(parse(_MODE_OUTPUT_PROTO), _AMP,
                 bindings={"feedback_mode": "modulating"})
    assert not isinstance(ir.output["audio_gain"], IRConditional)


def test_final_placement_rejects_override():
    src = _SITE_PROTO.replace('allowed = ["Cz","C3","C4"]', 'allowed = ["Cz"]; final = true')
    with pytest.raises(ResolveError, match="final|locked|cannot override"):
        resolve(parse(src), _AMP, bindings={"site": "C3"})


def test_coherence_two_active_placements_bind():
    # Two inputs, each with its own active placement — exercises coherence of
    # independent bindings without requiring Task 3 (requires.channels).
    src = '''
        protocol "coh" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls {
            site_a = placement { kind = "active"; default = "C3"; allowed = ["C3","F3"] }
            site_b = placement { kind = "active"; default = "C4"; allowed = ["C4","F4"] }
          }
          input "a" { montage = referential(active: site_a, reference: "linked_ears") }
          input "b" { montage = referential(active: site_b, reference: "linked_ears") }
          derive "coh" { formula = coherence("a", "b", band: (8 Hz, 12 Hz)) }
          reward { continuous = sigmoid("coh", midpoint: 0.5, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    ir = resolve(parse(src), _AMP, bindings={"site_a": "F3", "site_b": "F4"})
    a_call = ir.inputs["a"].montage
    b_call = ir.inputs["b"].montage
    assert next(x.value.value for x in a_call.args if x.name == "active") == "F3"
    assert next(x.value.value for x in b_call.args if x.name == "active") == "F4"


# ---------------------------------------------------------------------------
# Task 3: requires.channels derives from bound placement
# ---------------------------------------------------------------------------

_SITE_PROTO_REQ = '''
    protocol "poise" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls { site = placement { kind = "active"; default = "Cz"; allowed = ["Cz","C3"] } }
      requires { channels = [site] }
      input "raw" { montage = referential(active: site, reference: "linked_ears") }
      reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
      output { audio_gain = reward.continuous }
    }
'''


def test_requires_channels_from_placement():
    ir = resolve(parse(_SITE_PROTO_REQ), _AMP, bindings={"site": "C3"})
    assert ir.requires.channels == ("C3",)


# ---------------------------------------------------------------------------
# Task 4: bipolar placement + bipolar(pair: site) montage form
# ---------------------------------------------------------------------------

_BIPOLAR_PROTO = '''
    protocol "ilf" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls { site = placement { kind = "bipolar"; default = ("T3","T4"); allowed = [("T3","T4"),("C3","C4")] } }
      requires { channels = [site] }
      input "raw" { montage = bipolar(pair: site) }
      reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
      output { audio_gain = reward.continuous }
    }
'''


def _bipolar_legs(ir):
    call = ir.inputs["raw"].montage
    args = {a.name: a.value.value for a in call.args}
    return (args["plus"], args["minus"])


def test_bipolar_placement_binds_default():
    ir = resolve(parse(_BIPOLAR_PROTO), _AMP)
    assert _bipolar_legs(ir) == ("T3", "T4")
    assert ir.requires.channels == ("T3", "T4")


def test_bipolar_placement_binds_override():
    ir = resolve(parse(_BIPOLAR_PROTO), _AMP, bindings={"site": ("C3", "C4")})
    assert _bipolar_legs(ir) == ("C3", "C4")


def test_bipolar_pair_not_in_allowed_fails():
    with pytest.raises(ResolveError, match="not in allowed|allowed"):
        resolve(parse(_BIPOLAR_PROTO), _AMP, bindings={"site": ("F3", "F4")})


def test_bipolar_placement_binds_json_array():
    """JSON has no tuple type, so an over-the-wire binding for a two-leg
    placement arrives as a 2-element array. `set` already normalizes
    list -> tuple; bipolar must too, or /compile cannot bind one at all."""
    ir = resolve(parse(_BIPOLAR_PROTO), _AMP, bindings={"site": ["C3", "C4"]})
    assert _bipolar_legs(ir) == ("C3", "C4")


def test_bipolar_json_array_of_wrong_arity_still_fails():
    """Normalizing list -> tuple must not weaken the 2-leg arity check."""
    with pytest.raises(ResolveError, match="2-tuple"):
        resolve(parse(_BIPOLAR_PROTO), _AMP, bindings={"site": ["C3", "C4", "Cz"]})


# ---------------------------------------------------------------------------
# Task 1 (Mode 2): kind="pair" — coherence pairs with .a/.b leg member access
# ---------------------------------------------------------------------------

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


def _active_of(ir, input_name):
    call = ir.inputs[input_name].montage
    return next(x.value.value for x in call.args if x.name == "active")


def test_pair_legs_bind_default(amp):
    ir = resolve(parse(_PAIR_PROTO), amp)
    assert _active_of(ir, "a") == "C3"
    assert _active_of(ir, "b") == "C4"
    assert set(ir.requires.channels) == {"C3", "C4"}


def test_pair_legs_bind_override(amp):
    ir = resolve(parse(_PAIR_PROTO), amp, bindings={"coh": ("F3", "F4")})
    assert _active_of(ir, "a") == "F3"
    assert _active_of(ir, "b") == "F4"


def test_pair_legs_bind_json_array(amp):
    """The wire shape for a coherence pair: JSON renders a tuple as an array,
    so `{"coh": ["F3","F4"]}` is what /compile actually receives."""
    ir = resolve(parse(_PAIR_PROTO), amp, bindings={"coh": ["F3", "F4"]})
    assert _active_of(ir, "a") == "F3"
    assert _active_of(ir, "b") == "F4"


def test_pair_not_in_allowed_fails(amp):
    with pytest.raises(ResolveError, match="not in allowed|allowed"):
        resolve(parse(_PAIR_PROTO), amp, bindings={"coh": ("Cz", "Pz")})


# ---------------------------------------------------------------------------
# Task 2 (Mode 2): kind="set" — multi-site list declaration + binding
# ---------------------------------------------------------------------------

_SET_DECL = '''
    protocol "ms" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls { sites = placement { kind = "set"; default = ["Cz"]; allowed = ["C3","Cz","C4","Pz"]; min = 1; max = 3 } }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
      output { audio_gain = reward.continuous }
    }
'''


def test_set_control_resolves(amp):
    ir = resolve(parse(_SET_DECL), amp)
    c = ir.controls["sites"]
    assert c.kind == "set"
    assert c.allowed == ("C3", "Cz", "C4", "Pz")
    assert c.set_min == 1 and c.set_max == 3
    assert c.default_placement == ("Cz",)


def test_set_count_below_min_fails(amp):
    src = _SET_DECL.replace("min = 1", "min = 2")
    with pytest.raises(ResolveError, match="at least|min"):
        resolve(parse(src), amp, bindings={"sites": ["Cz"]})


def test_set_count_above_max_fails(amp):
    with pytest.raises(ResolveError, match="at most|max"):
        resolve(parse(_SET_DECL), amp, bindings={"sites": ["C3", "Cz", "C4", "Pz"]})


def test_set_member_not_in_allowed_fails(amp):
    with pytest.raises(ResolveError, match="not in allowed|allowed"):
        resolve(parse(_SET_DECL), amp, bindings={"sites": ["C3", "Fz"]})


# ---------------------------------------------------------------------------
# Task 3 (Mode 2): reward.combine field ("all" | "any")
# ---------------------------------------------------------------------------

_REWARD_COMBINE_PROTO = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "env" { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
      threshold "t" { signal = "env"; type = absolute(8 uV) }
      reward { combine = "any"; event = dwell(condition: above("env","t"), duration: 100 ms) }
      output { audio_chime = reward.event }
    }
'''

_REWARD_COMBINE_NO_COMBINE_PROTO = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "env" { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
      threshold "t" { signal = "env"; type = absolute(8 uV) }
      reward { event = dwell(condition: above("env","t"), duration: 100 ms) }
      output { audio_chime = reward.event }
    }
'''

_REWARD_COMBINE_INVALID_PROTO = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "env" { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
      threshold "t" { signal = "env"; type = absolute(8 uV) }
      reward { combine = "most"; event = dwell(condition: above("env","t"), duration: 100 ms) }
      output { audio_chime = reward.event }
    }
'''


def test_reward_combine_parsed(amp):
    ir = resolve(parse(_REWARD_COMBINE_PROTO), amp)
    assert ir.reward.combine == "any"


def test_reward_combine_defaults_all(amp):
    ir = resolve(parse(_REWARD_COMBINE_NO_COMBINE_PROTO), amp)
    assert ir.reward.combine == "all"


def test_reward_combine_invalid_fails(amp):
    with pytest.raises(ResolveError):
        resolve(parse(_REWARD_COMBINE_INVALID_PROTO), amp)


# ---------------------------------------------------------------------------
# Named groups — Task 2: resolver builds + validates group table
# ---------------------------------------------------------------------------


def test_groups_table_built():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          groups { smr = ["C3","Cz","C4"] }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    ir = resolve(parse(src))           # resolving succeeds; group declared but unused is fine
    assert ir is not None


def test_groups_empty_rejected():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          groups { smr = [] }
        }
    '''
    with pytest.raises(ResolveError, match="empty"):
        resolve(parse(src))


def test_groups_duplicate_channel_rejected():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          groups { smr = ["C3","C3"] }
        }
    '''
    with pytest.raises(ResolveError, match="more than once"):
        resolve(parse(src))


def test_group_name_collides_with_control_rejected():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          groups { site = ["C3","C4"] }
          controls { site = placement { kind = "active"; default = "C3"; allowed = ["C3","C4"] } }
        }
    '''
    with pytest.raises(ResolveError, match="collides"):
        resolve(parse(src))


# ---------------------------------------------------------------------------
# Named groups — Task 3: expand group refs in placement allowed
# ---------------------------------------------------------------------------


def test_group_expands_in_active_allowed():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          groups { smr = ["C3","Cz","C4"] }
          controls { site = placement { kind = "active"; default = "Cz"; allowed = smr } }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    ir = resolve(parse(src))
    assert ir.controls["site"].allowed == ("C3", "Cz", "C4")


def test_group_allowed_matches_inline_form():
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
    assert grouped.controls["site"].allowed == inline.controls["site"].allowed


def test_unknown_group_in_allowed_rejected():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          controls { site = placement { kind = "active"; default = "Cz"; allowed = nosuch } }
        }
    '''
    with pytest.raises(ResolveError, match="unknown group 'nosuch'"):
        resolve(parse(src))


# ---------------------------------------------------------------------------
# Named groups — Task 4: expand group refs in set default
# ---------------------------------------------------------------------------


def test_group_expands_in_set_default():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          groups { smr = ["C3","Cz","C4"] }
          controls { sites = placement { kind = "set"; default = smr; allowed = smr; min = 1; max = 3 } }
          input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
          reward { continuous = sigmoid("raw", midpoint: 0 uV, steepness: 1) }
          output { audio_gain = reward.continuous }
        }
    '''
    ir = resolve(parse(src))
    assert ir.controls["sites"].default_placement == ("C3", "Cz", "C4")
    assert ir.controls["sites"].allowed == ("C3", "Cz", "C4")


def test_group_default_exceeding_max_rejected():
    src = '''
        protocol "p" {
          meta { version = "1.0"; evidence = "clinical"; description = "x" }
          groups { smr = ["C3","Cz","C4"] }
          controls { sites = placement { kind = "set"; default = smr; allowed = smr; min = 1; max = 2 } }
        }
    '''
    with pytest.raises(ResolveError):       # existing min/max count check fires on the expanded default
        resolve(parse(src))


# ---------------------------------------------------------------------------
# Task 2 (Stage 1): IR — IRRewardComponent + IRReward.components dataclass shape
# ---------------------------------------------------------------------------

_COMPONENTS_PROTO = '''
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


def test_reward_components_resolve_with_roles_and_weights(amp):
    ir = resolve(parse(_COMPONENTS_PROTO), amp)
    comps = {c.name: c for c in ir.reward.components}
    assert set(comps) == {"smr", "theta"}
    assert comps["smr"].role == "reward"
    assert comps["theta"].role == "suppress"
    assert comps["smr"].canonical_name == "reward/smr"
    # Weight resolves to a control ref (weights are ordinary controls).
    assert comps["smr"].weight.target == "control/w_smr"
    assert ir.reward.combine == "weighted"
    # The suppress-band inhibit is NOT a hard-gate IRInhibit.
    assert "theta" not in ir.inhibits


def test_ir_reward_component_dataclass_shape():
    from refrain.ir import IRRewardComponent, IRReward, IRNumberLit, IRControlRef
    from refrain.types_ import DIMENSIONLESS
    comp = IRRewardComponent(
        name="smr",
        canonical_name="reward/smr",
        role="reward",
        signal=IRNumberLit(value=0.5, dims=DIMENSIONLESS),
        weight=IRControlRef(target="control/w_smr", dims=DIMENSIONLESS),
    )
    assert comp.role == "reward"
    assert comp.canonical_name == "reward/smr"
    r = IRReward(continuous=None, event=None, combine="weighted", components=(comp,))
    assert r.components[0].name == "smr"
    assert r.combine == "weighted"
    # Back-compat default: empty components tuple, combine "all".
    r0 = IRReward(continuous=None, event=None)
    assert r0.components == ()
    assert r0.combine == "all"


# ---------------------------------------------------------------------------
# Task 4 (Stage 1): Resolver — wire components, accept combine=weighted,
#                    require ≥1 positive weight
# ---------------------------------------------------------------------------


def test_reward_combine_weighted_accepted(amp):
    ir = resolve(parse(_COMPONENTS_PROTO), amp)
    assert ir.reward.combine == "weighted"
    assert len(ir.reward.components) == 2


_WEIGHTED_NO_COMPONENTS_PROTO = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      reward { combine = "weighted"; continuous = reward.composite }
      output { audio_gain = reward.composite }
    }
'''


def test_reward_weighted_requires_at_least_one_component(amp):
    with pytest.raises(ResolveError):
        resolve(parse(_WEIGHTED_NO_COMPONENTS_PROTO), amp)


_ALL_ZERO_WEIGHTS_PROTO = '''
    protocol "p" {
      meta { version = "1.0"; evidence = "clinical"; description = "x" }
      controls { w0 = percent { default = 0; range = (0, 0) } }
      input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
      derive "env" { from = "raw"; pipeline = [smooth(tau: 100 ms)] }
      reward  "a" { signal = sigmoid("env", midpoint: 6 uV, steepness: 1); weight = w0 }
      reward { combine = "weighted"; continuous = reward.composite }
      output { audio_gain = reward.composite }
    }
'''


def test_reward_weighted_all_zero_weights_rejected(amp):
    with pytest.raises(ResolveError):
        resolve(parse(_ALL_ZERO_WEIGHTS_PROTO), amp)


# ---------------------------------------------------------------------------
# Task 5 (Stage 1): Resolver — reward.composite and reward.<name>.signal access
# ---------------------------------------------------------------------------


def test_reward_composite_member_access_resolves(amp):
    ir = resolve(parse(_COMPONENTS_PROTO), amp)
    # output.audio_gain = reward.composite
    field = ir.output["audio_gain"]
    assert isinstance(field, IRRewardField)
    assert field.field_path == "composite"
    assert field.stream_type.value_kind == "scalar"


_COMPONENT_NAME_ACCESS_PROTO = _COMPONENTS_PROTO.replace(
    "output { audio_gain = reward.composite }",
    "output { audio_gain = reward.composite; video_clarity = reward.smr.signal }",
)


def test_reward_component_signal_access_resolves(amp):
    ir = resolve(parse(_COMPONENT_NAME_ACCESS_PROTO), amp)
    field = ir.output["video_clarity"]
    assert isinstance(field, IRRewardField)
    assert field.field_path == "smr.signal"


def test_reward_unknown_component_access_rejected(amp):
    bad = _COMPONENTS_PROTO.replace("reward.composite }", "reward.nope.signal }")
    with pytest.raises(ResolveError):
        resolve(parse(bad), amp)


# ---------------------------------------------------------------------------
# Stage 2: dip tolerance on the hold primitives
# ---------------------------------------------------------------------------


def _dwell_protocol(*, duration: str = "500 ms", tolerance: str | None = None) -> str:
    """A minimal protocol whose reward is a single `dwell`.

    `duration` and `tolerance` are written into the call verbatim, so
    `"100 ms"` is a literal and `"tol_ms"` or `"hold_ms"` binds one of the
    duration controls declared below. The default `duration` is far longer
    than any tolerance these tests pass, because a tolerance at or above the
    duration is itself refused.
    """
    tol = "" if tolerance is None else f", tolerance: {tolerance}"
    return f'''
        protocol "dwelling" {{
          meta {{ version = "1.0"; evidence = "clinical"; description = "x" }}
          controls {{
            tol_ms  = duration {{ default = 100 ms; range = (0 ms, 500 ms); label = "Dip" }}
            hold_ms = duration {{ default = 500 ms; range = (100 ms, 2 s); label = "Hold" }}
          }}
          input "raw" {{ montage = referential(active: "Cz", reference: "linked_ears") }}
          derive "env" {{ from = "raw"; pipeline = [smooth(tau: 100 ms)] }}
          threshold "t" {{ signal = "env"; type = absolute(8 uV) }}
          reward {{ event = dwell(condition: above("env", "t"), duration: {duration}{tol}) }}
          output {{ audio_chime = reward.event }}
        }}
    '''


def test_dwell_protocol_helper_resolves_without_a_tolerance():
    """The helper itself must be a protocol, or every refusal below is vacuous."""
    ir = resolve(parse(_dwell_protocol()))
    assert isinstance(ir.reward.event, IRCall) and ir.reward.event.callee == "dwell"


def test_a_tolerance_literal_resolves():
    ir = resolve(parse(_dwell_protocol(tolerance="100 ms")))
    tol = next(a.value for a in ir.reward.event.args if a.name == "tolerance")
    assert isinstance(tol, IRNumberLit) and tol.value == 100.0 and tol.unit == "ms"


def test_tolerance_may_not_bind_a_control():
    with pytest.raises(ResolveError, match="tolerance must be a fixed duration"):
        resolve(parse(_dwell_protocol(tolerance="tol_ms")))


def test_tolerance_at_or_above_duration_is_refused():
    """Once satisfied, such a hold never drops."""
    with pytest.raises(ResolveError, match="tolerance .* must be shorter than"):
        resolve(parse(_dwell_protocol(duration="250 ms", tolerance="250 ms")))


def test_tolerance_must_be_a_duration_literal():
    with pytest.raises(ResolveError, match="tolerance"):
        resolve(parse(_dwell_protocol(tolerance="100")))


def test_a_negative_tolerance_is_refused():
    """`max(0, ...)` in the impl would silently read it as no tolerance."""
    with pytest.raises(ResolveError, match="tolerance must not be negative"):
        resolve(parse(_dwell_protocol(tolerance="-100 ms")))


def test_tolerance_under_a_control_bound_duration_is_not_compared():
    """The comparison is unknowable when `duration` is a live control, so it
    is skipped rather than guessed."""
    ir = resolve(parse(_dwell_protocol(duration="hold_ms", tolerance="100 ms")))
    assert isinstance(ir.reward.event, IRCall)


# ---------------------------------------------------------------------------
# `action = hold(release: ...)` (§4.6). Stricter than `mute`/`freeze`, which
# accept a missing, unitless or misspelt release in silence and fall back to
# 200 ms: a hold is new, so there is no existing document for the strict check
# to break.
# ---------------------------------------------------------------------------


def test_a_hold_action_resolves_with_its_release():
    ir = resolve(parse(inhibit_protocol(action="hold(release: 300 ms)")))
    assert ir.inhibits["emg"].action_kind == "hold"
    assert ir.inhibits["emg"].action_release_ms == 300.0


def test_kind_artifact_resolves_on_a_hold_inhibit():
    ir = resolve(parse(inhibit_protocol(action="hold(release: 200 ms)", kind="artifact")))
    assert ir.inhibits["emg"].kind == "artifact"


@pytest.mark.parametrize("action, says", [
    ("hold()", "needs `release:"),
    ("hold(200 ms)", "needs `release:"),
    ("hold(release: 3)", "duration"),
    ("hold(release: 200 ms, attack: 50 ms)", "attack"),
    ("hold(release: -5 ms)", "longer than zero"),
    # 0 is refused rather than passed on: the Python evaluator reads a release
    # of 0 as "unset" and falls back to 200 ms, the Rust core keeps it as 0.
    ("hold(release: 0 ms)", "longer than zero"),
])
def test_a_hold_without_a_valid_release_is_refused(action, says):
    with pytest.raises(ResolveError) as exc:
        resolve(parse(inhibit_protocol(action=action)))
    msg = str(exc.value)
    assert "hold" in msg and says in msg, msg
