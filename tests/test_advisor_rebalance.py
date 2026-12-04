# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""Advisor v2 (SPEC §7.10.3 steps 6-7, §7.10.4): design rates, rebalancing a
slack band, easing the band furthest below its own design, and leaving a
practitioner's hand-set change alone.

The two_band() fixture runs at 100 Hz here: 1 chunk = 100 samples = 1 s, so a
pass rate of k% is k samples of a chunk. watch 20 s, between_moves 30 s,
target 45-65%. Designs after seeding: beta 80% (b_pct 20, above), alpha 60%
(a_pct 60, below); g_clear has no design (its limit is seeded from g_env but
the check compares g_level)."""

import numpy as np
import pytest

from refrain import parse
from refrain.advisor import AdviceError, Advisor, ChunkFacts
from refrain.advisor_trace import design_sources
from refrain.ir_json import ir_to_json_obj
from refrain.resolver import resolve
from tests._autopilot_fixtures import ap, two_band

SR = 100


def make(src=None, *, seed=True, a_pct=None, b_pct=None, **bindings):
    ir = ir_to_json_obj(resolve(parse(src or two_band()), bindings=bindings or None),
                        sample_rate_hz=SR)
    adv = Advisor(ir, SR)
    if a_pct is not None:
        adv.note_control("a_pct", a_pct, "manual")
    if b_pct is not None:
        adv.note_control("b_pct", b_pct, "manual")
    if seed:
        adv.note_control("b_uv", 1.0, "seed")
        adv.note_control("a_uv", 4.1, "seed")
    return adv


def chunk(beta, alpha, g=100, *, phase=1, name="train1", n=SR):
    """beta passes on the first `beta` samples, alpha on the last `alpha`, so
    both meet on max(0, beta + alpha - 100) of them."""
    idx = np.arange(n)
    no = np.zeros(n, dtype=bool)
    return ChunkFacts(
        n=n, running=True, phase_index=phase, phase_name=name, output_muted=False,
        clock_frozen=False, bundle=None, muted=no, inhibits={},
        checks=[idx < beta, idx >= n - alpha, idx < g], events=no,
    )


def run(adv, beta, alpha, g=100, k=20, **kw):
    for _ in range(k):
        adv.feed(chunk(beta, alpha, g, **kw))
    return adv.advice()


# ---- design rates -----------------------------------------------------------

def test_design_sources_need_a_fixed_line_seeded_from_the_compared_stream():
    ir = ir_to_json_obj(resolve(parse(two_band())), sample_rate_hz=SR)
    beta, alpha, guard = design_sources(ir)[""]
    assert beta == {"control": "b_uv", "above": True, "pct": None, "pct_control": "b_pct"}
    assert alpha == {"control": "a_uv", "above": False, "pct": None, "pct_control": "a_pct"}
    assert guard is None  # seeded from g_env, but the check compares g_level


def test_scaled_seed_rolling_percentile_and_any_of_have_no_design_rate():
    scaled = two_band().replace("target_pct = a_pct }", "target_pct = a_pct; scale = 2.0 }")
    ir = ir_to_json_obj(resolve(parse(scaled)), sample_rate_hz=SR)
    assert design_sources(ir)[""][1] is None
    anyof = ir_to_json_obj(resolve(parse(two_band(combine="any_of"))), sample_rate_hz=SR)
    assert design_sources(anyof)[""] == [None, None, None]
    rolling = ir_to_json_obj(resolve(parse(ap())), sample_rate_hz=SR)   # adaptive style
    assert design_sources(rolling)[""] == [None, None]


def test_design_rate_is_the_percentile_the_seed_used():
    adv = make(seed=False)
    run(adv, 30, 30)
    assert adv.advice()["limiter"]["design_rate"] is None     # no seed has fired
    adv.note_control("a_pct", 70, "manual")                   # before the seed: counts
    adv.note_control("a_uv", 4.1, "seed")
    adv.note_control("a_pct", 50, "manual")                   # after it: the line is unchanged
    a = run(adv, 100, 30)
    assert a["limiter"] == {"check": "alpha", "pass_rate": 0.3, "design_rate": 0.7}
    adv.note_control("a_uv", 3.9, "seed")                     # a re-seed re-captures
    assert run(adv, 100, 30)["limiter"]["design_rate"] == 0.5


def test_policy_reports_balance_margin():
    assert make().policy()["balance_margin"] == 0.1
    assert make(two_band(margin="")).policy()["balance_margin"] is None
    assert make().policy()["advisor_version"] == "2"


# ---- rebalance (step 7) -----------------------------------------------------

def test_saturated_band_in_range_is_rebalanced_once():
    adv = make()
    a = run(adv, 70, 85)                                       # total 55%, in range
    assert (a["state"], a["reason"], a["id"]) == ("adjust", "rebalance", "adv-0001")
    assert a["message"] == (
        "Reward met 55% of clean time (target 45-65%). alpha is met 85% of clean time, above "
        "its design rate of 60%, so it is hardly being trained. Lower Alpha line "
        "4.1 uV -> 3.7 uV.")
    assert a["limiter"] == {"check": "alpha", "pass_rate": 0.85, "design_rate": 0.6}
    assert a["control"]["direction"] == "harder" and a["control"]["auto_allowed"] is True
    adv.apply("adv-0001", "autopilot")
    a = run(adv, 80, 68, k=60)                                 # 48%, alpha 68 <= 70
    assert a["reason"] == "on_track"


def test_no_rebalance_without_margin_or_at_the_ceiling():
    assert run(make(two_band(margin="")), 70, 85)["reason"] == "on_track"
    # strict: alpha exactly at design + margin (75 + 10) is not rebalanced
    assert run(make(a_pct=75), 70, 85)["reason"] == "on_track"


def test_single_policy_any_of_and_cooldown_do_not_rebalance():
    assert run(make(two_band(b_ap="")), 70, 85)["reason"] == "on_track"
    # any_of: alpha 55% against a 40% design, union 55% in range
    assert run(make(two_band(combine="any_of"), a_pct=40), 0, 55, g=0)["reason"] == "on_track"
    adv = make()
    adv.note_control("b_uv", 1.1, "manual")                    # starts between_moves
    assert run(adv, 70, 85)["reason"] == "on_track"
    assert run(adv, 70, 85, k=10)["reason"] == "rebalance"     # 30 s after the change


def test_rebalance_that_drops_reward_eases_the_other_band_without_waiting():
    adv = make()
    run(adv, 70, 85)
    adv.apply("adv-0001", "autopilot")
    a = run(adv, 70, 72)                                       # 42%: below range, 20 s later
    assert (a["state"], a["reason"]) == ("adjust", "too_strict")
    assert a["control"]["name"] == "b_uv" and a["control"]["proposed"] == 0.9
    assert a["message"] == ("Reward met 42% of clean time (target 45-65%). The limiter is beta. "
                            "Lower Beta line 1.0 uV -> 0.9 uV.")
    adv.apply(a["id"], "autopilot")
    assert adv.values == {**adv.values, "a_uv": 3.7, "b_uv": 0.9}


def test_rebalance_reversed_when_no_other_band_is_short_then_latched():
    adv = make()
    run(adv, 70, 85)
    adv.apply("adv-0001", "autopilot")
    a = run(adv, 82, 60)                                       # 42%; beta above its design
    assert a["reason"] == "reversal"
    assert a["message"] == ("The last change made reward worse (42% of clean time). "
                            "Return Alpha line 3.7 uV -> 4.1 uV.")
    adv.apply(a["id"], "autopilot")
    assert run(adv, 70, 85, k=60)["reason"] == "on_track"      # latched for the phase
    assert run(adv, 70, 85, phase=3, name="train2")["reason"] == "rebalance"


def test_dismissing_the_follow_up_offers_the_reversal():
    adv = make()
    run(adv, 70, 85)
    adv.apply("adv-0001", "autopilot")
    a = run(adv, 70, 72)
    adv.dismiss(a["id"])
    assert adv.advice()["reason"] == "reversal"


def test_dismissing_a_rebalance_latches_it_for_the_phase():
    adv = make()
    run(adv, 70, 85)
    adv.dismiss("adv-0001")
    assert run(adv, 70, 85, k=60)["reason"] == "on_track"


# ---- which band to ease (§7.10.4) -------------------------------------------

def test_ease_the_band_furthest_below_its_own_design():
    a = run(make(), 72, 58)                                    # 30%; alpha 2 under, beta 8
    assert (a["reason"], a["control"]["name"]) == ("too_strict", "b_uv")
    assert a["limiter"] == {"check": "beta", "pass_rate": 0.72, "design_rate": 0.8}


def test_bands_at_design_and_guard_echo_still_ease_a_trained_band():
    a = run(make(), 80, 60, g=99)                              # 39%; g_clear 99%, no design
    assert (a["reason"], a["control"]["name"]) == ("too_strict", "b_uv")


def test_a_knobless_limiter_still_holds():
    a = run(make(), 100, 100, g=40)
    assert (a["state"], a["reason"]) == ("hold", "no_knob")
    assert a["limiter"] == {"check": "g_clear", "pass_rate": 0.4, "design_rate": None}


def test_unseeded_protocol_picks_the_lowest_rate_as_before():
    a = run(make(seed=False), 72, 58)
    assert (a["reason"], a["control"]["name"]) == ("too_strict", "a_uv")


# ---- a practitioner's hand-set change ---------------------------------------

def hand_set(adv, value=3.0):
    """A change made during the phase (the first feed of a phase clears it)."""
    adv.feed(chunk(70, 70))
    adv.note_control("a_uv", value, "manual")                  # lower alpha line = harder
    return adv


def test_undoing_a_hand_set_change_is_a_suggestion_only():
    adv = hand_set(make(a_pct=75, b_pct=28))                   # designs alpha 75, beta 72
    a = run(adv, 73, 58, k=30)                                 # 31%; beta above its design
    assert (a["reason"], a["control"]["name"]) == ("too_strict", "a_uv")
    assert a["control"]["auto_allowed"] is False
    assert a["message"].endswith(
        "Raise Alpha line 3.0 uV -> 3.3 uV. Alpha line was set by hand, so this is a "
        "suggestion only.")
    with pytest.raises(AdviceError):
        adv.apply(a["id"], "autopilot")
    adv.apply(a["id"], "practitioner")                         # clears the protection
    assert adv.hand_set == {}


def test_hand_set_band_prefers_another_band_below_its_design():
    adv = hand_set(make(a_pct=75, b_pct=28))
    a = run(adv, 70, 58, k=30)                                 # beta 70 < 72
    assert (a["control"]["name"], a["control"]["auto_allowed"]) == ("b_uv", True)


def test_further_in_the_hand_set_direction_is_automatic():
    adv = hand_set(make(two_band(margin='tighten_first = ["alpha"]')))
    a = run(adv, 100, 70, k=30)                                # 70%: too easy
    assert (a["reason"], a["control"]["name"]) == ("too_easy", "a_uv")
    assert a["control"]["auto_allowed"] is True


def test_hand_set_protection_clears_on_phase_seed_and_new_change():
    adv = hand_set(make())
    run(adv, 73, 58, phase=3, name="train2", k=1)
    assert adv.hand_set == {}
    hand_set(adv, 2.8).note_control("a_uv", 4.0, "seed")
    assert adv.hand_set == {}
    hand_set(adv, 3.0).note_control("a_uv", 3.5, "manual")     # raised: undo is harder now
    assert adv.hand_set == {"a_uv": "harder"}


def test_protected_band_is_not_rebalanced():
    adv = hand_set(make(), 4.5)                                # raised alpha line by hand
    assert run(adv, 70, 85, k=40)["reason"] == "on_track"
