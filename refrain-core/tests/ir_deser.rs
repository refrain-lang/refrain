//! The Rust core consumes the IR-JSON wire format emitted by the Python
//! front-end. This test pins that it deserializes a real emitted fixture.

use refrain_core::ir::{check_ir_version, Protocol, SUPPORTED_IR_VERSIONS};

#[test]
fn deserializes_feedback_v05_and_rejects_newer_wire_versions() {
    let json = r#"{
        "refrain_ir_version": "0.5", "sample_rate_hz": 256.0,
        "channels": ["Cz"], "inputs": {}, "derives": {}, "output": {},
        "feedback": {"version": 1, "external_background": false, "entries": [
            {"name":"approach","output":"gain","kind":"layer","role":"approach",
             "label":"Approach","priority":10,"asset_role":"approach","preview":true,
             "suppress_on_inhibit":true,"suppress_on_mute":true,"reset_on_gap":true,
             "attack_ms":4000.0,"release_ms":8000.0,"rearm_ms":null,"min_interval_ms":null}
        ]}
    }"#;
    let p: Protocol = serde_json::from_str(json).unwrap();
    assert!(check_ir_version(&p).is_ok());
    let feedback = p.feedback.unwrap();
    assert_eq!(feedback.entries[0].role, "approach");
    // The refusal has to be on a tag this build genuinely does not know.
    // v0.10 (run-time switches: computed controls, seed `live_when`) is
    // supported now, so the gate moved up one; this assertion fails loudly when the next version
    // lands without someone moving it again, which is the whole point of the
    // gate. Both lines move together: the tag used to prove the refusal must
    // stay one ahead of the newest supported one, or it proves nothing.
    assert_eq!(SUPPORTED_IR_VERSIONS.last(), Some(&"0.10"));
    let future: Protocol = serde_json::from_str(&json.replace("\"0.5\"", "\"0.11\"")).unwrap();
    assert!(check_ir_version(&future).is_err());
}

fn load(stem: &str) -> Protocol {
    let path = format!("tests/fixtures/{stem}.ir.json");
    let s = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("read {path}: {e}"));
    serde_json::from_str(&s).unwrap_or_else(|e| panic!("parse {path}: {e}"))
}

#[test]
fn deserializes_micro_03_ir_json() {
    let p = load("micro_03_envelope");
    assert_eq!(p.sample_rate_hz, 256.0);
    // `channels` is the protocol's *required* channels (a constraint), not
    // the host's runtime acquisition layout (which carries reference
    // electrodes). The runtime layout is supplied separately, like the rate.
    assert_eq!(p.channels, vec!["Cz"]);
    assert!(p.derives.contains_key("smr_envelope"));
    assert!(p.inputs.contains_key("raw"));
}

#[test]
fn deserializes_v02_reward_with_components() {
    // Minimal v0.2 reward block (the shape `_emit_reward` produces): a
    // weighted combine + a reward component + a suppress component with a
    // control-ref weight. v0.1 docs (no combine/components) still deserialize
    // because both fields are `#[serde(default)]`.
    let json = r#"{
        "refrain_ir_version": "0.2",
        "sample_rate_hz": 256.0,
        "channels": ["Cz"],
        "inputs": {},
        "derives": {},
        "output": {},
        "topological_order": [],
        "reward": {
            "continuous": {"node": "reward_field", "field_path": "composite", "stream_type": {}},
            "event": null,
            "combine": "weighted",
            "components": [
                {"name": "smr", "canonical_name": "reward/smr", "role": "reward",
                 "signal": {"node": "call", "callee": "sigmoid", "args": []},
                 "weight": {"node": "control_ref", "target": "control/w_smr", "default": 1.0}},
                {"name": "theta", "canonical_name": "reward/theta", "role": "suppress",
                 "signal": {"node": "call", "callee": "sigmoid", "args": []},
                 "weight": null}
            ]
        }
    }"#;
    let p: Protocol = serde_json::from_str(json).unwrap();
    let r = p.reward.expect("reward present");
    assert_eq!(r.combine, "weighted");
    assert_eq!(r.components.len(), 2);
    assert_eq!(r.components[0].name, "smr");
    assert_eq!(r.components[0].role, "reward");
    assert!(r.components[0].weight.is_some());
    assert_eq!(r.components[1].role, "suppress");
    assert!(r.components[1].weight.is_none());
}

#[test]
fn v01_reward_defaults_combine_all_no_components() {
    // A v0.1 reward (continuous/event only) must still deserialize: combine
    // defaults to "all", components to empty.
    let json = r#"{
        "sample_rate_hz": 256.0, "channels": ["Cz"], "inputs": {}, "derives": {},
        "output": {}, "topological_order": [],
        "reward": {"continuous": null, "event": null}
    }"#;
    let p: Protocol = serde_json::from_str(json).unwrap();
    let r = p.reward.unwrap();
    assert_eq!(r.combine, "all");
    assert!(r.components.is_empty());
}

#[test]
fn deserializes_phase_mode_block_and_staging() {
    // Staged-protocol IR-JSON: phases carry mode/block, plus top-level
    // `blocks` and `reward_bundles`. Older fixtures omit all of these and
    // still deserialize because every new field is `#[serde(default)]`.
    let json = r#"{
        "refrain_ir_version": "0.2",
        "sample_rate_hz": 256.0,
        "channels": ["Cz"],
        "inputs": {},
        "derives": {},
        "thresholds": {},
        "inhibits": {},
        "output": {},
        "controls": {},
        "topological_order": [],
        "session": { "phases": [
            { "name": "warm", "duration_ms": 1000.0, "output_muted": true },
            { "name": "b1", "duration_ms": 2000.0, "output_muted": false,
              "mode": "timed_with_floor", "block": "beta_up" },
            { "name": "rest", "duration_ms": 0.0, "output_muted": true, "mode": "open" }
        ]},
        "blocks": { "beta_up": {
            "name": "beta_up", "thresholds": ["bt"], "reward": "br",
            "output": ["audio"], "inhibits": []
        }},
        "reward_bundles": { "br": {
            "continuous": {"node": "number", "value": 0.5},
            "event": null, "combine": "all", "components": []
        }}
    }"#;
    let p: Protocol = serde_json::from_str(json).expect("parse staged IR");
    let s = p.session.as_ref().unwrap();
    assert_eq!(s.phases[0].mode, "timed"); // serde default
    assert_eq!(s.phases[0].block, None);
    assert_eq!(s.phases[1].mode, "timed_with_floor");
    assert_eq!(s.phases[1].block.as_deref(), Some("beta_up"));
    assert_eq!(s.phases[2].mode, "open");
    let b = p.blocks.get("beta_up").expect("beta_up block");
    assert_eq!(b.thresholds, vec!["bt"]);
    assert_eq!(b.reward.as_deref(), Some("br"));
    assert_eq!(b.output, vec!["audio"]);
    assert!(p.reward_bundles.contains_key("br"));
    assert!(p.reward_bundles["br"].continuous.is_some());
}

#[test]
fn deserializes_a_control_seed() {
    let json = r#"{
      "sample_rate_hz":256.0,"channels":["Cz"],"inputs":{},"derives":{},
      "controls":{"thr_uv":{"canonical_name":"control/thr_uv","seed":{
        "statistic":"percentile","from":"derive/env","window_samples":15360,
        "target_pct":{"node":"number","value":70.0}}}}
    }"#;
    let p: refrain_core::ir::Protocol = serde_json::from_str(json).unwrap();
    let seed = p.controls["thr_uv"].seed.as_ref().unwrap();
    assert_eq!(seed.window_samples, 15360);
    assert_eq!(seed.from, "derive/env");
}

/// IR-JSON v0.6: a block may carry `reseed` plus the hold set the front end
/// baked for it. Both are `#[serde(default)]`, so a staged document written
/// before the field existed still deserializes — with empty vectors, which is
/// how the evaluator reads "this block re-seeds nothing".
#[test]
fn deserializes_a_block_reseed_and_its_hold_set() {
    let json = r#"{
        "refrain_ir_version": "0.6",
        "sample_rate_hz": 256.0, "channels": ["Cz"], "inputs": {}, "derives": {},
        "output": {},
        "blocks": {
          "one": { "name": "one", "thresholds": [], "reward": "one",
                   "output": ["audio"], "inhibits": [] },
          "two": { "name": "two", "thresholds": [], "reward": "two",
                   "output": ["audio"], "inhibits": [],
                   "reseed": ["smr_threshold_uv"],
                   "reseed_holds": ["output/audio", "reward_bundle/two"] }
        }
    }"#;
    let p: Protocol = serde_json::from_str(json).expect("parse reseed IR");
    assert!(check_ir_version(&p).is_ok());
    let one = &p.blocks["one"];
    assert!(one.reseed.is_empty() && one.reseed_holds.is_empty());
    let two = &p.blocks["two"];
    assert_eq!(two.reseed, vec!["smr_threshold_uv"]);
    assert_eq!(two.reseed_holds, vec!["output/audio", "reward_bundle/two"]);
}

#[test]
fn control_without_seed_still_deserializes() {
    let json = r#"{"sample_rate_hz":256.0,"channels":["Cz"],"inputs":{},"derives":{},
      "controls":{"reward_pct":{"canonical_name":"control/reward_pct"}}}"#;
    let p: refrain_core::ir::Protocol = serde_json::from_str(json).unwrap();
    assert!(p.controls["reward_pct"].seed.is_none());
}

/// SPEC 9.3: a protocol whose schema is newer than this runtime supports must
/// be refused at load with a clear diagnostic — never silently ignored. An
/// unknown field is invisible to serde, so without this gate a newer protocol
/// runs with its new semantics dropped and nobody is told.
#[test]
fn refuses_ir_version_newer_than_supported() {
    let mut v: serde_json::Value = serde_json::from_str(
        &std::fs::read_to_string("tests/fixtures/micro_03_envelope.ir.json").unwrap(),
    )
    .unwrap();
    v["refrain_ir_version"] = serde_json::Value::String("99.0".into());

    let p: Protocol = serde_json::from_str(&v.to_string()).expect("still deserializes");
    let err = refrain_core::ir::check_ir_version(&p)
        .expect_err("must refuse IR newer than supported");
    assert!(
        err.contains("99.0") && err.contains("refrain_ir_version"),
        "diagnostic must name the offending version and the field, got: {err}"
    );
}

/// The versions this core claims to support must pass the gate. Guards against
/// it being over-eager.
#[test]
fn accepts_supported_ir_versions() {
    for stem in ["micro_03_envelope", "realistic_smr"] {
        let p = load(stem);
        let tag = p.refrain_ir_version.clone().unwrap_or_else(|| "0.1".into());
        assert!(
            refrain_core::ir::SUPPORTED_IR_VERSIONS.contains(&tag.as_str()),
            "{stem} is tagged {tag}, which this core does not claim to support"
        );
        refrain_core::ir::check_ir_version(&p)
            .unwrap_or_else(|e| panic!("{stem} ({tag}) must pass the gate: {e}"));
    }
}

/// A document with no version tag predates versioning; treat it as 0.1 and
/// accept it.
#[test]
fn accepts_ir_with_no_version_tag() {
    let mut v: serde_json::Value = serde_json::from_str(
        &std::fs::read_to_string("tests/fixtures/micro_03_envelope.ir.json").unwrap(),
    )
    .unwrap();
    v.as_object_mut().unwrap().remove("refrain_ir_version");

    let p: Protocol = serde_json::from_str(&v.to_string()).expect("untagged must deserialize");
    assert!(p.refrain_ir_version.is_none());
    refrain_core::ir::check_ir_version(&p).expect("untagged must pass the gate");
}

#[test]
fn v04_autopilot_fields_deserialize() {
    let doc = serde_json::json!({
        "refrain_ir_version": "0.4",
        "sample_rate_hz": 256.0, "channels": ["Cz"], "inputs": {}, "derives": {},
        "reward": {"continuous": null, "event": null, "check_names": ["theta", null]},
        "controls": {"xover": {
            "canonical_name": "control/xover", "type_kind": "number", "label": "X",
            "live_tunable": true,
            "default": {"node": "number", "value": 0.6},
            "autopilot": {"strategy": "fixed_step", "fixes": "crossover", "higher_is": "harder",
                          "apply": "auto", "limits": [0.5, 1.0], "round_to": 0.01,
                          "decimals": 2, "step": 0.05, "citation": []}
        }},
        "autopilot": {"evidence": "exploratory", "citation": ["x"], "rationale": "y",
                      "reward_target": [0.1, 0.35], "watch_samples": 5120,
                      "guards": {"emg": {"max": 0.15, "say": null}}, "tighten_first": ["crossover"]},
        "output": {}, "topological_order": []
    });
    let p: refrain_core::ir::Protocol = serde_json::from_value(doc).unwrap();
    refrain_core::ir::check_ir_version(&p).unwrap();
    assert_eq!(p.reward.as_ref().unwrap().check_names, vec![Some("theta".to_string()), None]);
    let c = &p.controls["xover"];
    assert_eq!(c.type_kind, "number");
    assert!(c.live_tunable);
    let pol = c.autopilot.as_ref().unwrap();
    assert_eq!((pol.step, pol.decimals), (Some(0.05), 2));
    let ap = p.autopilot.as_ref().unwrap();
    assert_eq!(ap.watch_samples, Some(5120));
    assert_eq!(ap.guards["emg"].max, 0.15);
}
