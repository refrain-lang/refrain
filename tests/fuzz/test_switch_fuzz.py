# Copyright 2026 Refrain Language Authors.
# Licensed under the Apache License, Version 2.0 (see LICENSE).
"""A protocol whose thresholds are chosen by run-time switches fuzzes exactly
as its hard-coded twin does (SPEC §4.9.6).

The fuzzer predicts thresholds from the IR, independently of the engine, so it
has to read a switch conditional at its declared default — the protocol a mode
in that same position would have folded to. The twin here is `realistic_smr`
itself; the switched copy routes its SMR target and its high-beta limit
through switches that start on.
"""

from __future__ import annotations

import warnings
from pathlib import Path

from refrain.fuzz.runner import fuzz_protocol
from refrain.fuzz.surface import build_surface
from refrain.parser import parse
from refrain.resolver import resolve

REPO = Path(__file__).resolve().parents[2]
SMR = (REPO / "bench" / "protocols" / "realistic_smr.refrain").read_text()

SWITCHED = SMR.replace(
    "type         = percentile(target_pct: smr_target_pct, window: 2 min)",
    "type         = percentile(target_pct: adaptive ? smr_target_pct : 100, window: 2 min)",
).replace(
    "type   = absolute(8 uV)",
    "type   = absolute(hb_guard ? 8 uV : 1000000000 uV)",
).replace(
    "  controls {\n",
    "  controls {\n"
    '    adaptive = boolean { default = true; label = "Adaptive SMR"; live_tunable = true }\n'
    '    hb_guard = boolean { default = true; label = "High-beta guard"; live_tunable = true }\n',
)


def _ir(src):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return resolve(parse(src))


def test_the_switched_copy_really_is_switched():
    assert "adaptive ? smr_target_pct" in SWITCHED and "hb_guard ? 8 uV" in SWITCHED


def test_the_surface_reads_a_switch_at_its_default():
    twin, switched = build_surface(_ir(SMR)), build_surface(_ir(SWITCHED))
    assert switched.thresholds == twin.thresholds


def test_the_switched_protocol_fuzzes_with_the_twins_verdict():
    kw = dict(max_scenarios=4, chunk_size=32)
    twin = fuzz_protocol(_ir(SMR), path="twin", **kw)
    switched = fuzz_protocol(_ir(SWITCHED), path="switched", **kw)
    assert (switched.status, switched.passed, switched.reason) == (
        twin.status, twin.passed, twin.reason)
    assert switched.report == twin.report
