"""OOD 判定の offline 評価の CLI ``coldaisle-ood-evaluate``（#85 / 決定記録 0191 §2.8 の段 1）。

``coldaisle-train --apply`` で candidate を登録し（``tests/thermal_evaluation_world.py`` の
合成の系）、その bytes を評価する。実機は要らない。

- 0172 §2.9 と同じ入力の拒否（split のずれ・別の split の artifact・別の dataset・空の test）
- S の各壊し方が、対応する構成要素で positive（OOD）になる
- R の ``k`` を跨ぐ example の数え方（``k`` を**超える**ものだけが positive）
- 候補ごとに表が独立である
- 同じ入力から報告の bytes が一致し、壁時計を読まない
- Registry・設定の bytes が変わらず、``--out`` の1ファイルのほかに何も作らない
- 報告に合否（``outcome`` / gate）の欄が無い
- import の約束（0150 §2.1 / 0172 §2.1 と同じ形。禁止に ``coldaisle.thermal_evaluate`` を足す）と、
  どこからも import されないこと
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from coldaisle import ood_evaluate, train
from coldaisle.control.config import ControlConfig, FanPolicyConfig
from coldaisle.control.fallback.gate import classify_confidence
from coldaisle.control.model.confidence import OodEvaluationCase, evaluate_ood_detection
from coldaisle.control.model.counterfactual_confidence import CounterfactualConfidenceAssessor
from coldaisle.control.model.counterfactual_training import load_training_dataset_artifact_v2
from coldaisle.control.model.dataset import split_temporally_v2
from coldaisle.control.model_registry import ModelRegistry
from coldaisle.control.schema import AuthorityStage, ConfidenceLevel
from coldaisle.offline_evaluation_inputs import (
    load_registered_model,
    parse_artifact,
    read_reference_inputs,
)
from coldaisle.store import QualityRules
from test_control_config import valid_documents, write_documents
from test_thermal_evaluate_cli import train_version
from test_train_cli import log_lines, registry_state
from test_train_inputs import SRC, _forbidden, _importers_of, direct_imports
from thermal_evaluation_world import (
    END_MS,
    TEST_START_MS,
    TRAINING_SPEC,
    VALIDATION_START_MS,
    make_world,
)
from train_world import World

ROOT = Path(__file__).resolve().parents[1]

CANDIDATE = """\
  - name: {name}
    model_confidence:
      high_min_confidence: {{value: 0.85, status: provisional}}
      medium_limit:
        limit_up: {{value: 0.1, status: provisional}}
        limit_down: {{value: 0.05, status: provisional}}
      range_margin: {{value: {margin}, status: provisional}}
      min_support_count: {{value: {min_support}, status: provisional}}
      full_support_count: {{value: 1000, status: provisional}}
      min_missing_pattern_count: {{value: 1, status: provisional}}
      residual_window: {{value: 20, status: provisional}}
      residual_min_samples: {{value: 5, status: provisional}}
      residual_match_tolerance_ms: {{value: 500, status: provisional}}
      residual_max_age_ms: {{value: 60000, status: provisional}}
      residual_drift_ood_ratio: {{value: 3.0, status: provisional}}
      cap_without_uncertainty: {{value: 0.9, status: provisional}}
      cap_before_residual_evidence: {{value: 0.7, status: provisional}}
"""

OOD_CONFIG_HEAD = """\
schema_version: 1
residual_k: {value: [0.5, 2.0, 5.0], status: provisional}
synthetic:
  feature_range_multiple: {value: 2.0, status: provisional}
  fan_demand_multiple: {value: 2.0, status: provisional}
"""

OOD_CONFIG_TAIL = """\
room_temperature_metric: air.room
room_temperature_bands:
  - name: cool
    below_c: {value: 20.5, status: provisional}
  - name: warm
workload_bands:
  window_ms: {value: 3000, status: provisional}
  cpu_metric: power.cpu.package
  gpu_metric: power.gpu.0
  cpu_power:
    - name: idle
      below_w: {value: 50.0, status: provisional}
    - name: busy
  gpu_power:
    - name: idle
      below_w: {value: 30.0, status: provisional}
    - name: busy
minimum:
  stratum_examples: {value: 5, status: provisional}
"""

# 「どの cell も足りない」候補（全 example が support で OOD）と、緩い候補
OOD_CONFIG = (
    OOD_CONFIG_HEAD
    + "candidates:\n"
    + CANDIDATE.format(name="strict_support", margin=0.1, min_support=1000)
    + CANDIDATE.format(name="wide_margin", margin=10.0, min_support=1)
    + OOD_CONFIG_TAIL
)


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory, rules: QualityRules) -> World:
    """candidate ``rack-thermal@0.1.0`` と制御設定・評価の設定を置いた世界。"""
    built = make_world(tmp_path_factory.mktemp("ood-cli") / "w", rules)
    assert train.main(built.apply_argv(built.outputs / "train-0.1.0")) == 0
    control = built.root / "control-config"
    control.mkdir()
    write_documents(control, valid_documents())
    (built.root / "ood-evaluation.yaml").write_text(OOD_CONFIG, encoding="utf-8")
    return built


def ood_argv(world: World, out: Path, **overrides: str | None) -> list[str]:
    values: dict[str, str | None] = {
        "--registry-root": str(world.registry),
        "--registry-limits": str(world.limits),
        "--artifact": "rack-thermal@0.1.0",
        "--dataset": str(world.dataset),
        "--validation-start-ms": str(VALIDATION_START_MS),
        "--test-start-ms": str(TEST_START_MS),
        "--control-config": str(world.root / "control-config"),
        "--ood-evaluation-config": str(world.root / "ood-evaluation.yaml"),
        "--metrics-config": str(world.metrics),
        "--calibration": str(world.calibration),
        "--out": str(out),
    }
    values.update(overrides)
    argv: list[str] = []
    for key, value in values.items():
        if value is not None:
            argv += [key, value]
    return argv


def errors_of(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [
        line
        for line in log_lines(capsys.readouterr().err)
        if line["logger"] == "coldaisle.ood_evaluate" and line["level"] == "error"
    ]


def control_state(world: World) -> list[tuple[str, bytes]]:
    control = world.root / "control-config"
    return sorted((path.name, path.read_bytes()) for path in control.iterdir())


def refused(world: World, out: Path, capsys: pytest.CaptureFixture[str], **overrides: str) -> str:
    """拒否されて ``--out`` が無く、Registry と設定が変わらないこと。理由の文を返す。"""
    capsys.readouterr()
    before = (registry_state(world), control_state(world))
    assert ood_evaluate.main(ood_argv(world, out, **overrides)) == 1
    assert not out.exists()
    assert (registry_state(world), control_state(world)) == before
    [error] = errors_of(capsys)
    message: str = error["msg"]
    return message


def report_of(world: World, name: str) -> ood_evaluate.OodOfflineEvaluationReport:
    out = world.outputs / name
    if not out.exists():
        assert ood_evaluate.main(ood_argv(world, out)) == 0
    return ood_evaluate.OodOfflineEvaluationReport.model_validate_json(out.read_bytes())


def candidate(
    report: ood_evaluate.OodOfflineEvaluationReport, name: str
) -> ood_evaluate.CandidateResult:
    [found] = [item for item in report.evaluation.candidates if item.name == name]
    return found


# ---------------------------------------------------------------- 成功・読み取りだけ・合否なし


def test_the_report_is_written_without_an_outcome(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    out = world.outputs / "ok.json"
    before = (registry_state(world), control_state(world))
    capsys.readouterr()
    assert ood_evaluate.main(ood_argv(world, out)) == 0
    assert (registry_state(world), control_state(world)) == before
    payload = out.read_bytes()
    report = ood_evaluate.OodOfflineEvaluationReport.model_validate_json(payload)
    assert ood_evaluate.canonical_report_bytes(report) == payload
    assert report.conditions_sha256 == ood_evaluate.conditions_sha256(report)
    assert report.artifact.registry_status == "candidate"
    assert report.evaluation.test_examples > 0
    assert report.evaluation.evaluated_examples == report.evaluation.test_examples
    assert [item.name for item in report.evaluation.candidates] == [
        "current",
        "strict_support",
        "wide_margin",
    ]
    assert (
        report.inputs.ood_evaluation_config_sha256
        == hashlib.sha256(OOD_CONFIG.encode("utf-8")).hexdigest()
    )
    control = ControlConfig.from_directory(world.root / "control-config")
    assert report.inputs.fan_policy_sha256 == control.sources.policy.sha256
    for result in report.evaluation.candidates:
        assert [table.k for table in result.residual] == [0.5, 2.0, 5.0]
        assert [row.kind for row in result.synthetic] == [
            "feature_range",
            "missing_pattern",
            "fan_demand",
            "model_binding",
        ]
    # 合否の欄を持たない（0191 §2.4）・壁時計の欄を持たない
    text = json.dumps(json.loads(payload))
    for word in ("outcome", "gate_result", "pass", "blocked", "created_at", "timestamp"):
        assert f'"{word}"' not in text
    [info] = [
        line
        for line in log_lines(capsys.readouterr().err)
        if line["logger"] == "coldaisle.ood_evaluate"
    ]
    assert info["report_sha256"] == hashlib.sha256(payload).hexdigest()


def test_same_inputs_give_the_same_bytes(world: World) -> None:
    first, second = world.outputs / "same-a.json", world.outputs / "same-b.json"
    assert ood_evaluate.main(ood_argv(world, first)) == 0
    assert ood_evaluate.main(ood_argv(world, second)) == 0
    assert first.read_bytes() == second.read_bytes()


def test_the_evaluation_does_not_read_the_wall_clock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = world.outputs / "clock.json"
    assert ood_evaluate.main(ood_argv(world, out)) == 0
    args = ood_evaluate.build_parser().parse_args(ood_argv(world, world.outputs / "unused.json"))
    inputs = ood_evaluate.read_inputs(args)

    def forbidden(*_args: object) -> float:
        raise AssertionError("壁時計を読んだ")

    for name in ("time", "time_ns", "monotonic", "monotonic_ns", "perf_counter"):
        monkeypatch.setattr(time, name, forbidden)
    payload = ood_evaluate.build_report(args, inputs)
    monkeypatch.undo()
    assert payload == out.read_bytes()


def test_only_the_out_file_is_created(world: World) -> None:
    before = sorted(path.relative_to(world.root) for path in world.root.rglob("*"))
    out = world.outputs / "only.json"
    assert ood_evaluate.main(ood_argv(world, out)) == 0
    after = sorted(path.relative_to(world.root) for path in world.root.rglob("*"))
    assert sorted(set(after) - set(before)) == [out.relative_to(world.root)]


def test_an_existing_out_is_refused_and_kept(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    out = world.outputs / "existing.json"
    out.write_bytes(b"keep\n")
    capsys.readouterr()
    assert ood_evaluate.main(ood_argv(world, out)) == 1
    assert out.read_bytes() == b"keep\n"
    [error] = errors_of(capsys)
    assert error["stage"] == "before_write"


# ---------------------------------------------------------------- 判定の経路と表


def _loaded(world: World) -> Any:
    args = ood_evaluate.build_parser().parse_args(ood_argv(world, world.outputs / "unused.json"))
    reference = read_reference_inputs(
        metrics_config=args.metrics_config,
        calibration=args.calibration,
        registry_limits=args.registry_limits,
    )
    registry = ModelRegistry(world.registry, limits=reference.registry_limits)
    return load_registered_model(parse_artifact("rack-thermal@0.1.0"), registry, reference)


def _test_split(world: World) -> Any:
    dataset = load_training_dataset_artifact_v2(world.dataset).dataset
    return split_temporally_v2(
        dataset.examples, validation_start_ms=VALIDATION_START_MS, test_start_ms=TEST_START_MS
    ).test


def test_the_ood_table_counts_like_evaluate_ood_detection(world: World) -> None:
    """判定は runtime と同じ経路（anchor 推論と CounterfactualConfidenceAssessor）。

    既存の ``evaluate_ood_detection()`` に同じ case（正解は R の ``k``）を渡した結果と一致する。
    """
    report = report_of(world, "table.json")
    model = _loaded(world).model
    control = ControlConfig.from_directory(world.root / "control-config")
    policy = control.policy.model_confidence
    assessor = CounterfactualConfidenceAssessor.for_model(model, policy)
    config = ood_evaluate.parse_ood_evaluation_config(OOD_CONFIG.encode("utf-8"))
    examples, _excluded = ood_evaluate.prepare_examples(
        _test_split(world), model=model, reference_assessor=assessor, config=config
    )
    # この系の current は室温の時間の傾きで全件 feature_range の OOD・wide_margin は全件 OOD でない
    policies = {"current": policy}
    policies.update({item.name: item.model_confidence for item in config.candidates})
    for name, candidate_policy in policies.items():
        candidate_assessor = CounterfactualConfidenceAssessor.for_model(model, candidate_policy)
        for table in candidate(report, name).residual:
            cases = [
                OodEvaluationCase(
                    label=example.example_id,
                    observed=example.observed,
                    expected_ood=example.ratio_max > table.k,
                )
                for example in examples
            ]
            assert evaluate_ood_detection(model, candidate_assessor, cases) == table.ood
    assert candidate(report, "current").residual[0].ood.ood_by_component["feature_range"] > 0
    assert candidate(report, "wide_margin").residual[0].ood.true_negative > 0


def test_r_counts_only_examples_above_k(world: World) -> None:
    """``k`` を跨ぐ合成の example: 比が ``k`` ちょうどは negative、超えれば positive。"""
    model = _loaded(world).model
    control = ControlConfig.from_directory(world.root / "control-config")
    assessor = CounterfactualConfidenceAssessor.for_model(model, control.policy.model_confidence)
    config = ood_evaluate.parse_ood_evaluation_config(OOD_CONFIG.encode("utf-8"))
    examples, _excluded = ood_evaluate.prepare_examples(
        _test_split(world), model=model, reference_assessor=assessor, config=config
    )
    ratios = (1.0, 2.0, 2.5, 3.0, 3.5)
    shaped = [
        dataclasses.replace(example, ratio_max=ratio, under_max=ratio if index % 2 else 0.0)
        for index, (example, ratio) in enumerate(zip(examples, ratios, strict=False))
    ]
    judged = [
        ood_evaluate._Judged(
            example=example, assessment=assessor.assess(example.observed, example.anchor, None)
        )
        for example in shaped
    ]
    flagged = [item.assessment.ood for item in judged]
    for k, expected_positive in ((2.0, 3), (3.0, 1), (0.5, 5), (3.5, 0)):
        table = ood_evaluate.residual_table(
            judged, k=k, thresholds=control.policy.gate_min_confidence, minimum=config.minimum
        )
        positives = table.ood.true_positive + table.ood.false_negative
        assert positives == expected_positive, k
        positive_flags = [
            ood for item, ood in zip(shaped, flagged, strict=True) if item.ratio_max > k
        ]
        assert table.ood.true_positive == sum(positive_flags)
        assert table.underprediction.positives == sum(1 for item in shaped if item.under_max > k)
        # Gate は ood を必ず Fallback にするので、Gate の FN は ood の FN 以下
        for stage in ("limited", "expanded", "full"):
            assert getattr(table.gate, stage).false_negative <= table.ood.false_negative


def test_candidate_tables_are_independent(world: World) -> None:
    """候補の表はその候補の設定だけで決まる（他の候補を足しても変わらない）。"""
    report = report_of(world, "table.json")
    alone = world.root / "only-strict.yaml"
    alone.write_text(
        OOD_CONFIG_HEAD
        + "candidates:\n"
        + CANDIDATE.format(name="strict_support", margin=0.1, min_support=1000)
        + OOD_CONFIG_TAIL,
        encoding="utf-8",
    )
    out = world.outputs / "only-strict.json"
    assert ood_evaluate.main(ood_argv(world, out, **{"--ood-evaluation-config": str(alone)})) == 0
    single = ood_evaluate.OodOfflineEvaluationReport.model_validate_json(out.read_bytes())
    assert candidate(single, "strict_support") == candidate(report, "strict_support")
    assert candidate(single, "current") == candidate(report, "current")
    # support の件数の下限が届かない候補では、どの example も support で OOD になる
    strict = candidate(report, "strict_support").residual[0]
    evaluated = report.evaluation.evaluated_examples
    assert strict.ood.ood_by_component["support"] == evaluated
    wide = candidate(report, "wide_margin").residual[0]
    assert wide.ood.ood_by_component["support"] < evaluated


def test_each_synthetic_corruption_is_caught_by_its_component(world: World) -> None:
    report = report_of(world, "table.json")
    evaluated = report.evaluation.evaluated_examples
    for name in ("current", "wide_margin"):
        for row in candidate(report, name).synthetic:
            constructed = row.ood.true_positive + row.ood.false_negative
            assert constructed + row.not_constructible + row.prediction_failed == evaluated
            if name == "wide_margin" and row.kind == "fan_demand":
                # 幅 0.4 × margin 10 × 倍率 2 は demand の 0〜1 の外。壊せないことを数える
                assert row.not_constructible == evaluated
                continue
            assert constructed > 0, (name, row.kind)
            assert row.detected_by_expected_component == constructed, (name, row.kind)
            assert row.ood.false_negative == 0
            assert row.false_negatives == ()


def test_gate_falls_back_exactly_when_classify_confidence_says_low(world: World) -> None:
    """Gate の行列の判断は runtime の ``classify_confidence`` の LOW と同じ条件。"""
    model = _loaded(world).model
    control = ControlConfig.from_directory(world.root / "control-config")
    policy: FanPolicyConfig = control.policy
    assessor = CounterfactualConfidenceAssessor.for_model(model, policy.model_confidence)
    config = ood_evaluate.parse_ood_evaluation_config(OOD_CONFIG.encode("utf-8"))
    examples, _excluded = ood_evaluate.prepare_examples(
        _test_split(world), model=model, reference_assessor=assessor, config=config
    )
    stages = {
        "limited": AuthorityStage.LIMITED,
        "expanded": AuthorityStage.EXPANDED,
        "full": AuthorityStage.FULL,
    }
    for example in examples:
        assessment = assessor.assess(example.observed, example.anchor, None)
        for name, stage in stages.items():
            low = (
                classify_confidence(
                    policy, confidence=assessment.confidence, ood=assessment.ood, stage=stage
                )
                is ConfidenceLevel.LOW
            )
            assert ood_evaluate.falls_back(assessment, policy.gate_min_confidence, name) is low


def test_support_counts_cover_the_profile_and_the_test(world: World) -> None:
    report = report_of(world, "table.json")
    support = report.evaluation.support
    assert support.axes == ("fan.front", "fan.rear", "fan.top")
    tested = sum(cell.test_count for cell in support.cells) + support.test_unavailable
    assert tested == report.evaluation.evaluated_examples
    model = _loaded(world).model
    assert sum(cell.train_count for cell in support.cells) == sum(
        cell.count for cell in model.confidence_profile.support_cells
    )
    for axis in support.axes:
        rows = [row for row in support.bins if row.axis == axis]
        assert sum(row.test_count for row in rows) == tested - support.test_unavailable
    current = candidate(report, "current").residual[0]
    assert (
        sum(
            cell.ood.true_positive
            + cell.ood.false_positive
            + cell.ood.true_negative
            + cell.ood.false_negative
            for cell in current.cells
        )
        == report.evaluation.evaluated_examples
    )


# ---------------------------------------------------------------- 入力の拒否（0172 §2.9 と同じ）


@pytest.mark.parametrize("flag", ["--validation-start-ms", "--test-start-ms"])
def test_a_boundary_shifted_by_one_ms_is_refused(
    world: World, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    value = VALIDATION_START_MS if flag == "--validation-start-ms" else TEST_START_MS
    message = refused(world, world.outputs / f"shift{flag}.json", capsys, **{flag: str(value + 1)})
    assert "split" in message


def test_an_artifact_trained_on_another_split_is_refused(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    train_version(
        world, "0.2.0", TRAINING_SPEC.replace(str(TEST_START_MS), str(TEST_START_MS + 4_000))
    )
    message = refused(
        world, world.outputs / "other-split.json", capsys, **{"--artifact": "rack-thermal@0.2.0"}
    )
    assert "split の digest" in message


def test_an_empty_test_is_refused(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    beyond = TEST_START_MS + END_MS
    train_version(world, "0.3.0", TRAINING_SPEC.replace(str(TEST_START_MS), str(beyond)))
    message = refused(
        world,
        world.outputs / "empty.json",
        capsys,
        **{"--artifact": "rack-thermal@0.3.0", "--test-start-ms": str(beyond)},
    )
    assert "test が空" in message


def test_another_dataset_is_refused(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    other = world.dataset.parent / ("dataset-" + "c" * 32)
    if not other.exists():
        shutil.copytree(world.dataset, other)
    message = refused(
        world, world.outputs / "other-dataset.json", capsys, **{"--dataset": str(other)}
    )
    assert "artifact を学習した dataset ではない" in message


def _config_refused(
    world: World, capsys: pytest.CaptureFixture[str], name: str, text: str
) -> dict[str, Any]:
    path = world.root / f"{name}.yaml"
    path.write_text(text, encoding="utf-8")
    capsys.readouterr()
    out = world.outputs / f"{name}.json"
    assert ood_evaluate.main(ood_argv(world, out, **{"--ood-evaluation-config": str(path)})) == 1
    assert not out.exists()
    [error] = errors_of(capsys)
    assert error["stage"] == "inputs"
    return error


def test_malformed_configs_are_refused_before_the_registry_is_read(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _config_refused(world, capsys, "unknown-key", OOD_CONFIG + "unknown_key: 1\n")
    _config_refused(world, capsys, "k-order", OOD_CONFIG.replace("[0.5, 2.0, 5.0]", "[2.0, 0.5]"))
    _config_refused(
        world,
        capsys,
        "multiple",
        OOD_CONFIG.replace(
            "feature_range_multiple: {value: 2.0", "feature_range_multiple: {value: 1.0"
        ),
    )
    _config_refused(
        world,
        capsys,
        "reserved",
        OOD_CONFIG_HEAD
        + "candidates:\n"
        + CANDIDATE.format(name="current", margin=0.1, min_support=1)
        + OOD_CONFIG_TAIL,
    )
    nine = "".join(
        CANDIDATE.format(name=f"c{index}", margin=0.1, min_support=1) for index in range(9)
    )
    _config_refused(
        world, capsys, "nine", OOD_CONFIG_HEAD + "candidates:\n" + nine + OOD_CONFIG_TAIL
    )
    # 候補は ModelConfidencePolicy の検証を通す（full_support_count < min_support_count は拒否）
    _config_refused(
        world,
        capsys,
        "policy",
        OOD_CONFIG_HEAD
        + "candidates:\n"
        + CANDIDATE.format(name="bad", margin=0.1, min_support=1000).replace(
            "full_support_count: {value: 1000", "full_support_count: {value: 10"
        )
        + OOD_CONFIG_TAIL,
    )


def test_a_broken_control_config_is_refused(
    world: World, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    control = tmp_path / "control"
    control.mkdir()
    documents = valid_documents()
    del documents["air-balance.yaml"]
    write_documents(control, documents)
    capsys.readouterr()
    out = world.outputs / "broken-control.json"
    assert ood_evaluate.main(ood_argv(world, out, **{"--control-config": str(control)})) == 1
    assert not out.exists()
    [error] = errors_of(capsys)
    assert error["stage"] == "inputs"


def test_the_example_config_is_valid() -> None:
    payload = (ROOT / "config" / "ood-evaluation.example.yaml").read_bytes()
    config = ood_evaluate.parse_ood_evaluation_config(payload)
    loaded = yaml.safe_load(payload)
    assert loaded["residual_k"]["status"] == "provisional"
    assert all(candidate.name != "current" for candidate in config.candidates)


# ---------------------------------------------------------------- import の約束（0191 §2.3 / §2.7）

_ALLOWED_PREFIXES = ("coldaisle.control.model.",)
_ALLOWED = {
    "coldaisle",
    "coldaisle.logs",
    "coldaisle.control.config",
    "coldaisle.control.model_registry",
    "coldaisle.measurement",
    "coldaisle.offline_evaluation_inputs",
    "coldaisle.thermal_evaluation_report",
}


def _allowed(module: str, names: tuple[str, ...]) -> bool:
    top = module.split(".")[0]
    if top != "coldaisle":
        return top in sys.stdlib_module_names or top in ("pydantic", "yaml")
    if module == "coldaisle":
        return set(names) <= {"logs"}
    return module in _ALLOWED or module.startswith(_ALLOWED_PREFIXES)


def _not_another_cli(module: str) -> bool:
    return not any(
        module == name or module.startswith(name + ".")
        for name in ("coldaisle.train", "coldaisle.thermal_evaluate")
    )


def test_ood_evaluate_imports_only_the_allowed_modules() -> None:
    for module, names in direct_imports(SRC / "ood_evaluate.py"):
        # 禁止の一覧は 0150 §2.1 と同じものに coldaisle.train と coldaisle.thermal_evaluate を足す
        assert not _forbidden(module), module
        assert _not_another_cli(module), module
        assert _allowed(module, names), module


def test_the_shared_input_module_reaches_no_control_path() -> None:
    for module, names in direct_imports(SRC / "offline_evaluation_inputs.py"):
        assert not _forbidden(module), module
        assert _not_another_cli(module), module
        assert module != "coldaisle.ood_evaluate", module
        if module == "coldaisle":
            assert not any(_forbidden(f"coldaisle.{name}") for name in names)


def test_nothing_imports_ood_evaluate() -> None:
    assert _importers_of("coldaisle.ood_evaluate") == []


def test_only_the_two_evaluation_clis_import_the_shared_input_module() -> None:
    assert _importers_of("coldaisle.offline_evaluation_inputs") == [
        "ood_evaluate.py",
        "thermal_evaluate.py",
    ]
