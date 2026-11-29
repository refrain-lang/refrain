"""Session length as compile-time settings.

A phase's `duration` may name a compile-time `duration` control, and
`repeat { count; phase; rest }` inside `session.phases` expands to a flat,
literal phase list (`block1, rest1, block2, ...`) before any seed or reseed
check runs. The compiled IR keeps today's literal `session.phases`.
"""

from pathlib import Path

import pytest

from refrain.compile_json import compile_to_ir_json
from refrain.parser import parse, parse_file
from refrain.resolver import ResolveError, resolve

STAGED = '''protocol "staged_demo" {
  meta { version = "1.0.0"; evidence = "demo"; description = "staged session demo" }
  requires { sample_rate = ">= 250 Hz"; channels = ["Cz"] }
  controls {
    reward_pct  = percent  { default = 70; range = (50, 90); live_tunable = true }
    block_len   = duration { default = 4 min; range = (2 min, 10 min); label = "Block length" }
    block_count = number   { default = 3; range = (1, 8); label = "Blocks" }
    thr_uv = voltage {
      default = 2.0 uV; range = (0.5 uV, 10 uV); live_tunable = true
      seed = percentile { from = "env"; window = %(window)s; target_pct = reward_pct }
    }
  }
  input "raw" { montage = referential(active: "Cz", reference: "linked_ears") }
  derive "env" {
    from = "raw"
    pipeline = [ bandpass(band: (12 Hz, 15 Hz), order: 4), hilbert(), magnitude() ]
  }
  threshold "env_t" { signal = "env"; type = absolute(value: thr_uv) }
  reward { continuous = sigmoid("env" / "env_t", midpoint: 1.0, steepness: 3) }
  output { audio_gain = reward.continuous }
  session { phases = [
    phase { name = "warmup"; duration = 90 s; output_muted = true },
    %(repeat)s,
    phase { name = "cooldown"; duration = 30 s; output_muted = true },
  ] }
}'''

REPEAT = '''repeat {
      count = block_count
      phase = phase { name = "block"; duration = block_len; mode = timed_with_floor }
      rest  = phase { name = "rest"; duration = 2 min; output_muted = true }
    }'''


def _src(repeat=REPEAT, window="60 s"):
    return STAGED % {"repeat": repeat, "window": window}


def _phases(src, **settings):
    ir = resolve(parse(src), settings=settings or None)
    return [(p.name, p.duration_ms, p.output_muted, p.mode) for p in ir.session.phases]


MIN = 60_000.0


def test_repeat_expands_to_literal_phases():
    assert _phases(_src()) == [
        ("warmup", 90_000.0, True, "timed"),
        ("block1", 4 * MIN, False, "timed_with_floor"),
        ("rest1", 2 * MIN, True, "timed"),
        ("block2", 4 * MIN, False, "timed_with_floor"),
        ("rest2", 2 * MIN, True, "timed"),
        ("block3", 4 * MIN, False, "timed_with_floor"),
        ("cooldown", 30_000.0, True, "timed"),
    ]


def test_settings_change_block_count_and_length():
    names = [p[0] for p in _phases(_src(), block_count=2, block_len=300)]
    assert names == ["warmup", "block1", "rest1", "block2", "cooldown"]
    durations = {n: d for n, d, *_ in _phases(_src(), block_count=2, block_len=300)}
    assert durations["block1"] == durations["block2"] == 300_000.0


def test_settings_change_block_count_through_compile_service():
    r = compile_to_ir_json(_src(), sample_rate_hz=250.0,
                           settings={"block_count": 1, "block_len": 600})
    assert r.errors == []
    assert [(p["name"], p["duration_ms"]) for p in r.ir_json["session"]["phases"]] == [
        ("warmup", 90_000.0), ("block1", 600_000.0), ("cooldown", 30_000.0),
    ]


def test_repeat_without_rest():
    # Two long blocks, no rests between them.
    repeat = '''repeat {
      count = 2
      phase = phase { name = "block"; duration = 15 min }
    }'''
    assert [(n, d) for n, d, *_ in _phases(_src(repeat))] == [
        ("warmup", 90_000.0),
        ("block1", 15 * MIN),
        ("block2", 15 * MIN),
        ("cooldown", 30_000.0),
    ]


def test_single_repetition_has_no_rest():
    names = [p[0] for p in _phases(_src(), block_count=1)]
    assert names == ["warmup", "block1", "cooldown"]


def test_block_len_out_of_range_is_error():
    r = compile_to_ir_json(_src(), sample_rate_hz=250.0, settings={"block_len": 30})
    assert r.ir_json is None
    (e,) = r.errors
    assert (e.setting, e.reason, e.allowed) == ("block_len", "out_of_range", (120.0, 600.0))


def test_block_count_must_be_whole():
    r = compile_to_ir_json(_src(), sample_rate_hz=250.0, settings={"block_count": 2.5})
    assert r.ir_json is None
    (e,) = r.errors
    assert (e.setting, e.reason) == ("block_count", "wrong_type")


def test_seed_window_still_checked_after_expansion():
    # A warmup shorter than the seed window still fails with repeat present.
    with pytest.raises(ResolveError, match="exceeds the warmup phase"):
        resolve(parse(_src(window="120 s")))


def test_repeat_as_first_entry_starts_at_block1():
    # No warmup: the first expanded block is phase 0. It is not muted, so the
    # seed has no warmup to fill in, exactly as for a literal first block.
    src = _src().replace(
        'phase { name = "warmup"; duration = 90 s; output_muted = true },', "")
    phases = _phases(src)
    assert phases[0][0] == "block1"


def test_duration_ref_to_live_control_is_error():
    src = _src().replace(
        'block_len   = duration { default = 4 min; range = (2 min, 10 min); label = "Block length" }',
        'block_len   = duration { default = 4 min; range = (2 min, 10 min); live_tunable = true }')
    with pytest.raises(ResolveError, match="live_tunable"):
        resolve(parse(src))


@pytest.mark.parametrize("bad, match", [
    ("duration = reward_pct", "duration control"),
    ("duration = no_such", "does not name a declared control"),
])
def test_duration_ref_must_name_a_duration_control(bad, match):
    src = _src().replace("duration = block_len", bad)
    with pytest.raises(ResolveError, match=match):
        resolve(parse(src))


@pytest.mark.parametrize("count, match", [
    ("count = block_len", "number control"),
    ("count = 0", "whole number of at least 1"),
    ("count = 1.5", "whole number of at least 1"),
    ("count = reward_pct", "number control"),
])
def test_repeat_count_must_be_a_whole_number(count, match):
    src = _src(REPEAT.replace("count = block_count", count))
    with pytest.raises(ResolveError, match=match):
        resolve(parse(src))


def test_repeat_count_control_must_be_compile_time():
    src = _src().replace(
        'block_count = number   { default = 3; range = (1, 8); label = "Blocks" }',
        'block_count = number   { default = 3; range = (1, 8); live_tunable = true }')
    with pytest.raises(ResolveError, match="live_tunable"):
        resolve(parse(src))


@pytest.mark.parametrize("body, match", [
    ("count = 2", "needs a `phase ="),
    ('phase = phase { name = "b"; duration = 1 min }', "needs a `count`"),
    ('count = 2; phase = phase { name = "b"; duration = 1 min }; every = 3', "unexpected field"),
    ('count = 2; phase = 5', "must be a `phase { ... }` block"),
    ('count = 2; phase = repeat { count = 2; phase = phase { name = "b"; duration = 1 min } }',
     "must be a `phase { ... }` block"),
])
def test_repeat_shape_errors(body, match):
    src = _src("repeat { " + body + " }")
    with pytest.raises(ResolveError, match=match):
        resolve(parse(src))


def test_expanded_names_must_not_collide():
    src = _src().replace('name = "cooldown"', 'name = "block2"')
    with pytest.raises(ResolveError, match="block2"):
        resolve(parse(src))


def test_plain_phase_duration_may_name_a_compile_time_control():
    src = _src().replace('name = "cooldown"; duration = 30 s',
                         'name = "cooldown"; duration = block_len')
    assert _phases(src)[-1][:2] == ("cooldown", 4 * MIN)


def test_ir_json_session_is_flat_and_literal():
    r = compile_to_ir_json(_src(), sample_rate_hz=250.0)
    assert r.errors == []
    for p in r.ir_json["session"]["phases"]:
        assert set(p) == {"name", "duration_ms", "output_muted", "mode", "block"}
        assert isinstance(p["duration_ms"], float)


EXAMPLES = sorted(Path(__file__).resolve().parent.parent.joinpath("examples").glob("*.refrain"))


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_ir_session_shape_unchanged_for_literal_protocols(path):
    # Protocols that write their phases out literally resolve to exactly the
    # phases written: same names, same order, durations from the literals.
    from refrain import ast as A
    from refrain.resolver import _to_milliseconds

    file_ast = parse_file(path)
    session = next((s for s in file_ast.protocol.body
                    if isinstance(s, A.SectionBlock) and s.keyword == "session"), None)
    if session is None:
        pytest.skip("no session block")
    try:
        ir = resolve(file_ast)
    except ResolveError:
        pytest.skip("example needs an amp or a parent to resolve")
    phases_ast = next(a.value for a in session.body
                      if isinstance(a, A.Assignment) and a.target == "phases")
    expected = []
    for blk in phases_ast.elements:
        f = {a.target: a.value for a in blk.body if isinstance(a, A.Assignment)}
        dur = f.get("duration")
        expected.append((f["name"].value, _to_milliseconds(dur) if dur is not None else 0.0))
    assert [(p.name, p.duration_ms) for p in ir.session.phases] == expected

