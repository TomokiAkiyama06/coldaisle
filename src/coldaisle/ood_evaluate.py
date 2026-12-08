"""合成の起点: OOD 判定の FP / FN を offline dataset で数える CLI ``coldaisle-ood-evaluate``。

#85 / 決定記録 0191（段 1）。

Registry に登録された反実仮想 Thermal Model artifact v2 を、**その artifact を学習した dataset の
test split だけ**で、runtime と同じ経路（anchor 推論 ``predict`` と
``CounterfactualConfidenceAssessor.assess``）で判定し、正解の出どころごとに表を分けた報告を
``--out`` に書く。

```bash
uv run coldaisle-ood-evaluate --registry-root var/model-registry --registry-limits config \\
    --artifact rack-thermal@0.1.0 --dataset var/datasets/dataset-<32 hex> \\
    --validation-start-ms <学習の split の境界> --test-start-ms <学習の split の境界> \\
    --control-config var/control-config --ood-evaluation-config var/ood-evaluation.yaml \\
    --metrics-config config/metrics.yaml --calibration config/calibration.json \\
    --out var/ood-evaluation/rack-thermal-0.1.0.json
```

- **R（residual）**: 実際の action 列のもとでの予測（0172 §2.3 と同じ ``recorded_trajectory``）の
  誤差を Profile の ``residual_scales`` で割った値の最大が ``k`` を超える example を positive に
  する。判定は anchor 推論で作り、正解の予測と分ける（0191 §2.1）。``k`` の列ごとに表を出す
- **S（synthetic）**: 実際の test example の入力を決まった規則で壊したものを positive にする。
  構成要素の配線の確認で、**判定の閾値の根拠にはしない**（0191 §2.1 / §3）
- **H（held-out regime）は段 2**（0191 §2.8）。この版は作らない
- **residual drift は評価しない。** 判定には ``residual = None`` を渡す（0191 §2.1 / §5 の 6）
- **合否を出さない。** 報告に ``outcome`` / gate を持たない。Registry の ref にならず、
  ``coldaisle-registry validate``・fand・learnd は読まない（0191 §2.4）
- **読み取りだけ。** 書くのは ``--out`` の1ファイルだけで、Registry・設定・DB に書かない。
  ``model_confidence`` の候補の値を設定へ写す経路を持たない（0191 §2.3 / §2.5）
- **どこからも import しない**（``train.py`` / ``thermal_evaluate.py`` と同じ扱い）。LLM に
  依らない。人が手で実行する。``requested_demand``・PWM・hwmon・Authority Stage へ届く経路を
  持たない（0191 §2.7）
- 壁時計を読まない。乱数を使わない。同じ入力からは同じ bytes の報告を書く

失敗は構造化ログに段（``stage``）を出して終了コード 1（``--out`` は作らない）。
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from coldaisle import logs
from coldaisle.control.config import ControlConfig, GateConfidenceThresholds, ModelConfidencePolicy
from coldaisle.control.model.confidence import (
    MAX_EVALUATION_CASES,
    MAX_EVALUATION_MISSES,
    ConfidenceAssessment,
    ConfidenceComponent,
    OodEvaluationReport,
)
from coldaisle.control.model.counterfactual import ZONE_ORDER, RegistryCounterfactualThermalModel
from coldaisle.control.model.counterfactual_confidence import CounterfactualConfidenceAssessor
from coldaisle.control.model.counterfactual_training import recorded_trajectory
from coldaisle.control.model.dataset import DatasetExampleV2
from coldaisle.control.model.thermal import ObservedThermalInput, ThermalPrediction
from coldaisle.control.model_registry import ModelRegistry
from coldaisle.measurement import Quality
from coldaisle.offline_evaluation_inputs import (
    EVALUATION_ERRORS,
    EvaluationStopped,
    ReferenceInputs,
    absolute_out,
    action_changed,
    artifact_section,
    load_registered_model,
    parse_artifact,
    read_config_bytes,
    read_reference_inputs,
    room_stratum,
    sha256_hex,
    verify_training_split,
    workload_stratum,
    write_once,
)
from coldaisle.thermal_evaluation_report import (
    ArtifactSection,
    ConfigValue,
    DatasetSection,
    SplitSection,
    TemperatureBand,
    WorkloadBands,
    canonical_json_bytes,
    check_bands,
    load_unique_key_yaml_mapping,
)

LOGGER = logging.getLogger("coldaisle.ood_evaluate")

EXIT_OK = 0
EXIT_FAILED = 1

REPORT_SCHEMA_VERSION: Literal[1] = 1
"""報告（``--out``）の schema の版。"""

PROCEDURE_VERSION: Literal[1] = 1
"""評価の手順（正解の作り方・判定の経路・表の作り方）の版。手順を変えたら上げる。"""

MAX_CANDIDATES = 8
"""``--ood-evaluation-config`` の ``model_confidence`` の候補の数の上限（0191 §2.3）。"""

MAX_RESIDUAL_K = 16
"""R の ``k`` の列の長さの構造上の上限（報告の大きさを抑える。運用の閾値ではない）。"""

CURRENT_CANDIDATE = "current"
"""``--control-config`` の ``fan-policy.yaml`` の ``model_confidence`` の表の名前。"""

# 除外の理由（example 単位）
EXCLUDED_OBSERVED_INPUT = "observed_input"
EXCLUDED_ACTION_TRAJECTORY = "action_trajectory"
EXCLUDED_PREDICTION = "prediction"
"""実際の action 列のもとでの予測（R の正解）が作れない。"""
EXCLUDED_ANCHOR_PREDICTION = "anchor_prediction"
"""anchor 推論（判定の入力）が作れない。"""
EXCLUDED_NO_SCORED_OUTPUT = "no_scored_output"
"""target が欠測・``quality != ok`` で、R の正解を決める出力が1つも無い。"""
EXCLUDED_ASSESSMENT_INPUT = "assessment_input"
"""判定器が入力の形を受け付けない（runtime ならば ``LearnedFailure`` で Fallback）。"""

SyntheticKind = Literal["feature_range", "missing_pattern", "fan_demand", "model_binding"]
"""S の壊し方（0191 §2.1）。"""

SYNTHETIC_KINDS: tuple[tuple[SyntheticKind, ConfidenceComponent], ...] = (
    ("feature_range", ConfidenceComponent.FEATURE_RANGE),
    ("missing_pattern", ConfidenceComponent.MISSING_PATTERN),
    ("fan_demand", ConfidenceComponent.FAN_STATE_RANGE),
    ("model_binding", ConfidenceComponent.MODEL_BINDING),
)
"""壊し方と、それを捕まえるはずの構成要素。"""

StratumAxis = Literal["room_temperature", "workload", "action_change"]
"""層の軸（0172 §2.4 と同じ。0191 §2.2）。"""

STRATUM_AXES: tuple[StratumAxis, ...] = ("room_temperature", "workload", "action_change")

GateStage = Literal["limited", "expanded", "full"]

_NAME_PATTERN = r"^[a-z][a-z0-9_]*$"
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
NonNegativeInt = Annotated[int, Field(ge=0)]
PositiveInt = Annotated[int, Field(gt=0)]
PositiveFloat = Annotated[float, Field(gt=0.0, allow_inf_nan=False)]
UnitFraction = Annotated[float, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
MultipleAboveOne = Annotated[float, Field(gt=1.0, allow_inf_nan=False)]
MetricName = Annotated[str, Field(min_length=1, max_length=120)]
CandidateName = Annotated[str, Field(pattern=_NAME_PATTERN, max_length=32)]


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


# ---------------------------------------------------------------- 設定（0191 §2.3 / §2.5）


class SyntheticConfig(_Strict):
    """S の大きさ。壊した値が判定の境界の外へ確実に出るよう、倍率は 1 より大きくする。"""

    feature_range_multiple: ConfigValue[MultipleAboveOne]
    """feature の1つを学習範囲の外へ、幅 × ``range_margin`` × この倍率だけずらす。"""
    fan_demand_multiple: ConfigValue[MultipleAboveOne]
    """Fan の effective demand の1つを学習範囲の外へ、幅 × ``range_margin`` × この倍率だけ。"""


class CandidateConfig(_Strict):
    """試す ``model_confidence`` の候補（``ModelConfidencePolicy`` の検証を通す）。"""

    name: CandidateName
    model_confidence: ModelConfidencePolicy

    @model_validator(mode="after")
    def _name_is_not_reserved(self) -> Self:
        if self.name == CURRENT_CANDIDATE:
            raise ValueError(
                f"候補の名前に {CURRENT_CANDIDATE!r} は使えない（fan-policy.yaml の表）"
            )
        return self


class MinimumConfig(_Strict):
    """層の件数の下限（届かない層は ``insufficient``。数字は出す）。"""

    stratum_examples: ConfigValue[PositiveInt]


class OodEvaluationConfig(_Strict):
    """``--ood-evaluation-config``（schema v1）。**コードに既定値を置かない**（0191 §2.5）。"""

    schema_version: Literal[1]
    residual_k: ConfigValue[tuple[PositiveFloat, ...]]
    """R の ``k`` の列（重複なしの昇順）。``k`` ごとに表を出す。"""
    synthetic: SyntheticConfig
    candidates: tuple[CandidateConfig, ...] = Field(max_length=MAX_CANDIDATES)
    room_temperature_metric: MetricName
    room_temperature_bands: tuple[TemperatureBand, ...] = Field(min_length=1)
    workload_bands: WorkloadBands
    minimum: MinimumConfig

    @model_validator(mode="after")
    def _shape_is_consistent(self) -> Self:
        values = self.residual_k.value
        if not 1 <= len(values) <= MAX_RESIDUAL_K:
            raise ValueError(f"residual_k は 1〜{MAX_RESIDUAL_K} 個にする")
        if any(later <= earlier for earlier, later in pairwise(values)):
            raise ValueError("residual_k は重複なしの昇順にする")
        names = [candidate.name for candidate in self.candidates]
        if len(set(names)) != len(names):
            raise ValueError("candidates の名前が重複している")
        check_bands(
            [band.name for band in self.room_temperature_bands],
            [
                None if band.below_c is None else band.below_c.value
                for band in self.room_temperature_bands
            ],
            what="room_temperature_bands",
        )
        return self


def parse_ood_evaluation_config(payload: bytes) -> OodEvaluationConfig:
    """読んだ bytes から設定を作る。形が外れれば ``ValueError``。"""
    loaded = load_unique_key_yaml_mapping(payload)
    try:
        return OodEvaluationConfig.model_validate(loaded)
    except ValidationError as error:
        raise ValueError(f"OOD 評価の設定の形が違う: {error}") from error


# ---------------------------------------------------------------- 報告（0191 §2.2）


class Confusion(_Strict):
    """positive = OOD であるべき・判定 = ``ood``（または Gate の Fallback）。"""

    true_positive: NonNegativeInt
    false_positive: NonNegativeInt
    true_negative: NonNegativeInt
    false_negative: NonNegativeInt
    false_positive_rate: UnitFraction | None
    """negative が無ければ ``None``。"""
    false_negative_rate: UnitFraction | None
    """positive が無ければ ``None``。"""


class Miss(_Strict):
    """誤判定した1件。生の時系列は載せない（0191 §2.2）。"""

    example_id: Annotated[str, Field(min_length=1, max_length=200)]
    action_ts_ms: NonNegativeInt
    components: tuple[str, ...]
    """OOD と判定した構成要素（FN なら空）。"""


class GateMatrix(_Strict):
    """Gate の判断（``ood`` か confidence が stage の ``gate_min_confidence`` 未満で Fallback）。"""

    limited: Confusion
    expanded: Confusion
    full: Confusion


class GateFalseNegatives(_Strict):
    limited: NonNegativeInt
    expanded: NonNegativeInt
    full: NonNegativeInt


class UnderpredictionRow(_Strict):
    """R の positive のうち、``k`` を超えたのが underprediction（観測 > 予測）の向きのもの。"""

    positives: NonNegativeInt
    ood_false_negative: NonNegativeInt
    gate_false_negative: GateFalseNegatives


class ComponentRow(_Strict):
    """1つの構成要素の OOD を、正解の positive / negative ごとに数える。

    ``sole_*`` はその構成要素だけで OOD になった件数。FN は特定の構成要素に帰せないので、
    構成要素を1つの検出器と見たときの FN（positive のうちこの構成要素が OOD と言わなかった数）を
    ``false_negative`` に出す。
    """

    component: str
    ood_positive: NonNegativeInt
    ood_negative: NonNegativeInt
    sole_positive: NonNegativeInt
    sole_negative: NonNegativeInt
    false_negative: NonNegativeInt


class StratumRow(_Strict):
    axis: StratumAxis
    name: Annotated[str, Field(min_length=1, max_length=80)]
    status: Literal["sufficient", "insufficient"]
    examples: NonNegativeInt
    ood: Confusion


class CellRow(_Strict):
    """support cell ごとの判定の正誤（0050 §5 の 2 の材料）。cell を決められなければ ``None``。"""

    bins: tuple[int, ...] | None
    ood: Confusion


class ResidualTable(_Strict):
    """R の1つの ``k`` の表。"""

    k: PositiveFloat
    ood: OodEvaluationReport
    """既存の型（``control/model/confidence.py``）。ラベルは ``example_id``。"""
    gate: GateMatrix
    underprediction: UnderpredictionRow
    components: tuple[ComponentRow, ...]
    strata: tuple[StratumRow, ...]
    cells: tuple[CellRow, ...]
    false_positives: tuple[Miss, ...] = Field(max_length=MAX_EVALUATION_MISSES)
    false_negatives: tuple[Miss, ...] = Field(max_length=MAX_EVALUATION_MISSES)


class SyntheticRow(_Strict):
    """S の1つの壊し方。negative は壊していない元の example（全種で共通）。"""

    kind: SyntheticKind
    expected_component: str
    not_constructible: NonNegativeInt
    """その example では壊せなかった（範囲が無い・幅が 0・demand の範囲の外へ出せない など）。"""
    prediction_failed: NonNegativeInt
    """壊した入力で anchor 推論か判定が失敗した（runtime では ``LearnedFailure`` で Fallback）。"""
    ood: Confusion
    detected_by_expected_component: NonNegativeInt
    false_negatives: tuple[Miss, ...] = Field(max_length=MAX_EVALUATION_MISSES)


class CandidateResult(_Strict):
    """1つの ``model_confidence`` の候補の表（候補ごとに独立。0191 §2.3）。"""

    name: Annotated[str, Field(pattern=_NAME_PATTERN, max_length=32)]
    source: Literal["control_config", "evaluation_config"]
    model_confidence_sha256: Sha256
    residual: tuple[ResidualTable, ...]
    synthetic: tuple[SyntheticRow, ...]


class SupportBinRow(_Strict):
    axis: MetricName
    bin: NonNegativeInt
    train_count: NonNegativeInt
    test_count: NonNegativeInt


class SupportCellRow(_Strict):
    bins: tuple[int, ...]
    train_count: NonNegativeInt
    test_count: NonNegativeInt


class SupportSection(_Strict):
    """support 軸の bin ごと・cell ごとの件数（train は Profile、test はこの評価の example）。"""

    axes: tuple[MetricName, ...]
    bins: tuple[SupportBinRow, ...]
    cells: tuple[SupportCellRow, ...]
    test_unavailable: NonNegativeInt
    """cell を決められなかった test example の数。"""


class GateThresholds(_Strict):
    limited: UnitFraction
    expanded: UnitFraction
    full: UnitFraction


class EvaluationSection(_Strict):
    test_examples: NonNegativeInt
    evaluated_examples: NonNegativeInt
    excluded_examples: dict[str, NonNegativeInt]
    gate_min_confidence: GateThresholds
    """``fan-policy.yaml`` の値（全候補で共通）。"""
    support: SupportSection
    candidates: tuple[CandidateResult, ...] = Field(min_length=1)


class InputsSection(_Strict):
    """入力の bytes の SHA-256（parse と同じ buffer から。fan-policy は fand の loader の値）。"""

    ood_evaluation_config_sha256: Sha256
    fan_policy_sha256: Sha256
    metrics_config_sha256: Sha256
    calibration_sha256: Sha256


class CodeSection(_Strict):
    report_schema_version: Literal[1]
    procedure_version: Literal[1]


class OodOfflineEvaluationReport(_Strict):
    """``--out`` の報告（schema v1）。**合否・gate の欄を持たない**（0191 §2.4）。壁時計も。"""

    schema_version: Literal[1]
    artifact: ArtifactSection
    dataset: DatasetSection
    split: SplitSection
    inputs: InputsSection
    code: CodeSection
    evaluation: EvaluationSection
    conditions_sha256: Sha256


def canonical_report_bytes(report: OodOfflineEvaluationReport) -> bytes:
    """報告の canonical bytes（``--out`` に書く bytes そのもの）。"""
    return canonical_json_bytes(report.model_dump(mode="json"))


def conditions_sha256(report: OodOfflineEvaluationReport) -> str:
    """評価の条件（識別・入力の digest・split の境界・版）をすべて覆う digest。"""
    document = {
        "artifact": report.artifact.model_dump(mode="json"),
        "dataset": report.dataset.model_dump(mode="json"),
        "split": {
            "validation_start_ms": report.split.validation_start_ms,
            "test_start_ms": report.split.test_start_ms,
            "split_sha256": report.split.split_sha256,
        },
        "inputs": report.inputs.model_dump(mode="json"),
        "code": report.code.model_dump(mode="json"),
    }
    return hashlib.sha256(canonical_json_bytes(document)).hexdigest()


# ------------------------------------------------------- 1 example の素材（候補に依らない）


@dataclass(frozen=True, slots=True)
class EvaluatedExample:
    """判定の入力（anchor 推論）と、R の正解の素材（実際の action 列の予測の誤差）。"""

    example_id: str
    action_ts_ms: int
    observed: ObservedThermalInput
    anchor: ThermalPrediction
    ratio_max: float
    """全出力の ``|予測 − 観測| / residual_scale`` の最大。"""
    under_max: float
    """全出力の ``max(0, 観測 − 予測) / residual_scale`` の最大。"""
    strata: Mapping[StratumAxis, str]
    cell: tuple[int, ...] | None
    missing_pattern: tuple[str, ...]


def _residual_ratios(
    example: DatasetExampleV2,
    recorded: ThermalPrediction,
    scales: Mapping[tuple[int, str], float],
) -> tuple[float, float] | None:
    """(誤差の比の最大, underprediction の比の最大)。比べられる出力が無ければ ``None``。"""
    targets = {target.horizon_ms: target for target in example.targets}
    ratio_max: float | None = None
    under_max = 0.0
    for predicted in recorded.targets:
        target = targets.get(predicted.horizon_ms)
        if target is None:
            continue
        for metric, value in predicted.values.items():
            scale = scales.get((predicted.horizon_ms, metric))
            if (
                scale is None
                or metric not in target.values
                or target.values[metric] is None
                or target.missing_mask[metric]
                or target.quality[metric] is not Quality.OK
            ):
                continue
            observed = target.values[metric]
            assert observed is not None
            ratio = abs(value - observed) / scale
            ratio_max = ratio if ratio_max is None else max(ratio_max, ratio)
            under_max = max(under_max, max(0.0, observed - value) / scale)
    if ratio_max is None:
        return None
    return ratio_max, under_max


def prepare_examples(
    test: Sequence[DatasetExampleV2],
    *,
    model: RegistryCounterfactualThermalModel,
    reference_assessor: CounterfactualConfidenceAssessor,
    config: OodEvaluationConfig,
) -> tuple[tuple[EvaluatedExample, ...], dict[str, int]]:
    """test の example ごとに、判定の入力と R の正解の素材を1回だけ作る（I/O も時計も持たない）。"""
    if len(test) > MAX_EVALUATION_CASES:
        raise ValueError("OOD 評価の件数が上限を超えている")
    scales = {
        (scale.horizon_ms, scale.metric): scale.scale
        for scale in model.confidence_profile.residual_scales
    }
    excluded: Counter[str] = Counter()
    prepared: list[EvaluatedExample] = []
    for example in sorted(test, key=lambda item: (item.action_ts_ms, item.example_id)):
        try:
            observed = ObservedThermalInput.from_example_v2(example)
        except ValueError:
            excluded[EXCLUDED_OBSERVED_INPUT] += 1
            continue
        try:
            trajectory = recorded_trajectory(example, model.action_schema)
        except ValueError:
            excluded[EXCLUDED_ACTION_TRAJECTORY] += 1
            continue
        try:
            recorded = model.predict_trajectory(observed, trajectory)
        except ValueError:
            excluded[EXCLUDED_PREDICTION] += 1
            continue
        try:
            anchor = model.predict(observed)
        except ValueError:
            excluded[EXCLUDED_ANCHOR_PREDICTION] += 1
            continue
        ratios = _residual_ratios(example, recorded, scales)
        if ratios is None:
            excluded[EXCLUDED_NO_SCORED_OUTPUT] += 1
            continue
        try:
            coverage = reference_assessor.coverage(observed)
        except ValueError:
            excluded[EXCLUDED_ASSESSMENT_INPUT] += 1
            continue
        prepared.append(
            EvaluatedExample(
                example_id=example.example_id,
                action_ts_ms=example.action_ts_ms,
                observed=observed,
                anchor=anchor,
                ratio_max=ratios[0],
                under_max=ratios[1],
                strata={
                    "room_temperature": room_stratum(
                        example, config.room_temperature_metric, config.room_temperature_bands
                    ),
                    "workload": workload_stratum(example, config.workload_bands),
                    "action_change": "changed" if action_changed(example) else "held",
                },
                cell=coverage.support_bins,
                missing_pattern=coverage.missing_pattern,
            )
        )
    return tuple(prepared), dict(sorted(excluded.items()))


# ---------------------------------------------------------------- 表（0191 §2.1 / §2.2）


@dataclass(frozen=True, slots=True)
class _Judged:
    example: EvaluatedExample
    assessment: ConfidenceAssessment


def _confusion(pairs: Sequence[tuple[bool, bool]]) -> Confusion:
    """``(positive, 判定)`` の列の混同行列。"""
    tp = sum(1 for positive, flagged in pairs if positive and flagged)
    fp = sum(1 for positive, flagged in pairs if not positive and flagged)
    tn = sum(1 for positive, flagged in pairs if not positive and not flagged)
    fn = sum(1 for positive, flagged in pairs if positive and not flagged)
    return Confusion(
        true_positive=tp,
        false_positive=fp,
        true_negative=tn,
        false_negative=fn,
        false_positive_rate=None if fp + tn == 0 else fp / (fp + tn),
        false_negative_rate=None if tp + fn == 0 else fn / (tp + fn),
    )


def _miss(item: _Judged) -> Miss:
    return Miss(
        example_id=item.example.example_id,
        action_ts_ms=item.example.action_ts_ms,
        components=tuple(component.value for component in item.assessment.ood_components),
    )


def falls_back(
    assessment: ConfidenceAssessment, thresholds: GateConfidenceThresholds, stage: GateStage
) -> bool:
    """Gate が Fallback を選ぶか（0191 §2.2。``classify_confidence`` が LOW を返す条件と同じ）。"""
    required = {
        "limited": thresholds.limited.value,
        "expanded": thresholds.expanded.value,
        "full": thresholds.full.value,
    }[stage]
    return assessment.ood or assessment.confidence < required


def _ood_report(labelled: Sequence[tuple[bool, _Judged]]) -> OodEvaluationReport:
    """既存の型 ``OodEvaluationReport`` を ``evaluate_ood_detection()`` と同じ数え方で作る。"""
    tp = fp = tn = fn = 0
    by_component: dict[str, int] = {item.value: 0 for item in ConfidenceComponent}
    fp_labels: list[str] = []
    fn_labels: list[str] = []
    for positive, item in labelled:
        assessment = item.assessment
        for component in assessment.ood_components:
            by_component[component.value] += 1
        if assessment.ood and positive:
            tp += 1
        elif assessment.ood:
            fp += 1
            if len(fp_labels) < MAX_EVALUATION_MISSES:
                fp_labels.append(item.example.example_id)
        elif positive:
            fn += 1
            if len(fn_labels) < MAX_EVALUATION_MISSES:
                fn_labels.append(item.example.example_id)
        else:
            tn += 1
    return OodEvaluationReport(
        true_positive=tp,
        false_positive=fp,
        true_negative=tn,
        false_negative=fn,
        false_positive_rate=None if fp + tn == 0 else fp / (fp + tn),
        false_negative_rate=None if tp + fn == 0 else fn / (tp + fn),
        ood_by_component=by_component,
        false_positive_labels=tuple(fp_labels),
        false_negative_labels=tuple(fn_labels),
    )


def _components(labelled: Sequence[tuple[bool, _Judged]]) -> tuple[ComponentRow, ...]:
    positives = sum(1 for positive, _item in labelled if positive)
    rows: list[ComponentRow] = []
    for component in ConfidenceComponent:
        ood_positive = ood_negative = sole_positive = sole_negative = 0
        for positive, item in labelled:
            flagged = item.assessment.ood_components
            if component not in flagged:
                continue
            sole = len(flagged) == 1
            if positive:
                ood_positive += 1
                sole_positive += sole
            else:
                ood_negative += 1
                sole_negative += sole
        rows.append(
            ComponentRow(
                component=component.value,
                ood_positive=ood_positive,
                ood_negative=ood_negative,
                sole_positive=sole_positive,
                sole_negative=sole_negative,
                false_negative=positives - ood_positive,
            )
        )
    return tuple(rows)


def _strata(
    labelled: Sequence[tuple[bool, _Judged]], minimum: MinimumConfig
) -> tuple[StratumRow, ...]:
    rows: list[StratumRow] = []
    for axis in STRATUM_AXES:
        for name in sorted({item.example.strata[axis] for _positive, item in labelled}):
            members = [
                (positive, item.assessment.ood)
                for positive, item in labelled
                if item.example.strata[axis] == name
            ]
            rows.append(
                StratumRow(
                    axis=axis,
                    name=name,
                    status=(
                        "sufficient"
                        if len(members) >= minimum.stratum_examples.value
                        else "insufficient"
                    ),
                    examples=len(members),
                    ood=_confusion(members),
                )
            )
    return tuple(rows)


def _cell_key(bins: tuple[int, ...] | None) -> tuple[bool, tuple[int, ...]]:
    return (bins is None, () if bins is None else bins)


def _cells(labelled: Sequence[tuple[bool, _Judged]]) -> tuple[CellRow, ...]:
    by_cell: dict[tuple[int, ...] | None, list[tuple[bool, bool]]] = {}
    for positive, item in labelled:
        by_cell.setdefault(item.example.cell, []).append((positive, item.assessment.ood))
    return tuple(
        CellRow(bins=bins, ood=_confusion(by_cell[bins])) for bins in sorted(by_cell, key=_cell_key)
    )


_STAGES: tuple[GateStage, ...] = ("limited", "expanded", "full")


def residual_table(
    judged: Sequence[_Judged],
    *,
    k: float,
    thresholds: GateConfidenceThresholds,
    minimum: MinimumConfig,
) -> ResidualTable:
    """R の1つの ``k`` の表（positive は誤差の比の最大が ``k`` を**超える** example）。"""
    labelled = [(item.example.ratio_max > k, item) for item in judged]
    gate = {
        stage: _confusion(
            [
                (positive, falls_back(item.assessment, thresholds, stage))
                for positive, item in labelled
            ]
        )
        for stage in _STAGES
    }
    under = [item for item in judged if item.example.under_max > k]
    fps = [_miss(item) for positive, item in labelled if not positive and item.assessment.ood]
    fns = [_miss(item) for positive, item in labelled if positive and not item.assessment.ood]
    return ResidualTable(
        k=k,
        ood=_ood_report(labelled),
        gate=GateMatrix(limited=gate["limited"], expanded=gate["expanded"], full=gate["full"]),
        underprediction=UnderpredictionRow(
            positives=len(under),
            ood_false_negative=sum(1 for item in under if not item.assessment.ood),
            gate_false_negative=GateFalseNegatives(
                **{
                    stage: sum(
                        1 for item in under if not falls_back(item.assessment, thresholds, stage)
                    )
                    for stage in _STAGES
                }
            ),
        ),
        components=_components(labelled),
        strata=_strata(labelled, minimum),
        cells=_cells(labelled),
        false_positives=tuple(fps[:MAX_EVALUATION_MISSES]),
        false_negatives=tuple(fns[:MAX_EVALUATION_MISSES]),
    )


# ---------------------------------------------------------------- S の壊し方（0191 §2.1）


def _observed_with(
    observed: ObservedThermalInput, change: Callable[[dict[str, Any]], None]
) -> ObservedThermalInput:
    document = observed.model_dump(mode="python")
    change(document)
    return ObservedThermalInput.model_validate(document)


def _usable_in_frame(observed: ObservedThermalInput, index: int, metric: str) -> bool:
    frame = observed.window[index]
    return not (
        frame.missing_mask[metric] or frame.stale_mask[metric] or frame.suspect_mask[metric]
    )


def corrupt_feature_range(
    example: EvaluatedExample,
    model: RegistryCounterfactualThermalModel,
    policy: ModelConfidencePolicy,
    multiple: float,
) -> ObservedThermalInput | None:
    """feature の1つ（schema の順で最初に壊せるもの）の最後のフレームの値を学習範囲の外へずらす。"""
    shift = policy.range_margin.value * multiple
    if shift <= 0.0:
        return None
    ranges = {item.source: item for item in model.confidence_profile.feature_ranges}
    for metric in model.feature_schema.observation_schema().metrics:
        known = ranges.get(metric)
        if known is None or known.minimum is None or known.maximum is None:
            continue
        width = known.maximum - known.minimum
        if width <= 0.0 or not _usable_in_frame(example.observed, -1, metric):
            continue
        value = known.maximum + width * shift
        if not math.isfinite(value):
            continue

        def change(document: dict[str, Any], metric: str = metric, value: float = value) -> None:
            document["window"][-1]["values"][metric] = value

        return _observed_with(example.observed, change)
    return None


def corrupt_missing_pattern(
    example: EvaluatedExample,
    model: RegistryCounterfactualThermalModel,
    policy: ModelConfidencePolicy,
) -> ObservedThermalInput | None:
    """feature の1つを最初のフレームで欠測にし、学習に（下限の件数）無い欠測の組み合わせにする。"""
    patterns = {
        item.unavailable_metrics: item.count for item in model.confidence_profile.missing_patterns
    }
    minimum = policy.min_missing_pattern_count.value
    current = set(example.missing_pattern)
    for metric in model.feature_schema.observation_schema().metrics:
        if metric in current:
            continue
        pattern = tuple(sorted(current | {metric}))
        if patterns.get(pattern, 0) >= minimum:
            continue

        def change(document: dict[str, Any], metric: str = metric) -> None:
            frame = document["window"][0]
            frame["values"][metric] = None
            frame["missing_mask"][metric] = True
            frame["stale_mask"][metric] = False
            frame["suspect_mask"][metric] = False
            frame["source_ts_ms"][metric] = None

        return _observed_with(example.observed, change)
    return None


def corrupt_fan_demand(
    example: EvaluatedExample,
    model: RegistryCounterfactualThermalModel,
    policy: ModelConfidencePolicy,
    multiple: float,
) -> ObservedThermalInput | None:
    """Fan の effective demand の1つ（zone の順で最初に壊せるもの）を学習範囲の外へずらす。

    demand は 0〜1 の外へ出せないので、上へ出せなければ下へ、どちらも出せなければ次の zone。
    """
    shift = policy.range_margin.value * multiple
    if shift <= 0.0:
        return None
    for zone in ZONE_ORDER:
        known = model.confidence_profile.fan_ranges.get(zone)
        if known.minimum is None or known.maximum is None:
            continue
        width = known.maximum - known.minimum
        if width <= 0.0:
            continue
        for value in (known.maximum + width * shift, known.minimum - width * shift):
            if 0.0 <= value <= 1.0:

                def change(
                    document: dict[str, Any], zone: str = zone.value, value: float = value
                ) -> None:
                    document["action"][zone]["effective_demand"] = value

                return _observed_with(example.observed, change)
    return None


def rebound_prediction(prediction: ThermalPrediction) -> ThermalPrediction:
    """別の artifact を名乗る予測（model binding を替える）。値は同じ。"""
    other = hashlib.sha256(f"ood-evaluate:{prediction.artifact_sha256}".encode()).hexdigest()
    document = prediction.model_dump(mode="python")
    document["artifact_sha256"] = other
    return ThermalPrediction.model_validate(document)


def synthetic_rows(
    examples: Sequence[EvaluatedExample],
    originals: Sequence[_Judged],
    *,
    model: RegistryCounterfactualThermalModel,
    assessor: CounterfactualConfidenceAssessor,
    synthetic: SyntheticConfig,
) -> tuple[SyntheticRow, ...]:
    """S の各壊し方の表。negative は壊していない元の example の判定（0191 §2.1）。"""
    policy = assessor.policy
    negatives = [(False, item.assessment.ood) for item in originals]
    rows: list[SyntheticRow] = []
    for kind, expected in SYNTHETIC_KINDS:
        not_constructible = prediction_failed = by_expected = 0
        positives: list[tuple[bool, bool]] = []
        misses: list[Miss] = []
        for example in examples:
            prediction: ThermalPrediction | None
            if kind == "model_binding":
                observed: ObservedThermalInput | None = example.observed
                prediction = rebound_prediction(example.anchor)
            else:
                if kind == "feature_range":
                    observed = corrupt_feature_range(
                        example, model, policy, synthetic.feature_range_multiple.value
                    )
                elif kind == "missing_pattern":
                    observed = corrupt_missing_pattern(example, model, policy)
                else:
                    observed = corrupt_fan_demand(
                        example, model, policy, synthetic.fan_demand_multiple.value
                    )
                if observed is None:
                    not_constructible += 1
                    continue
                try:
                    prediction = model.predict(observed)
                except ValueError:
                    prediction_failed += 1
                    continue
            assert observed is not None
            try:
                assessment = assessor.assess(observed, prediction, None)
            except ValueError:
                prediction_failed += 1
                continue
            positives.append((True, assessment.ood))
            if expected in assessment.ood_components:
                by_expected += 1
            if not assessment.ood and len(misses) < MAX_EVALUATION_MISSES:
                misses.append(
                    Miss(
                        example_id=example.example_id,
                        action_ts_ms=example.action_ts_ms,
                        components=(),
                    )
                )
        rows.append(
            SyntheticRow(
                kind=kind,
                expected_component=expected.value,
                not_constructible=not_constructible,
                prediction_failed=prediction_failed,
                ood=_confusion([*positives, *negatives]),
                detected_by_expected_component=by_expected,
                false_negatives=tuple(misses),
            )
        )
    return tuple(rows)


# ---------------------------------------------------------------- 候補ごとの評価


def _policy_sha256(policy: ModelConfidencePolicy) -> str:
    return hashlib.sha256(canonical_json_bytes(policy.model_dump(mode="json"))).hexdigest()


def evaluate_candidate(
    name: str,
    source: Literal["control_config", "evaluation_config"],
    policy: ModelConfidencePolicy,
    *,
    model: RegistryCounterfactualThermalModel,
    examples: Sequence[EvaluatedExample],
    thresholds: GateConfidenceThresholds,
    config: OodEvaluationConfig,
) -> CandidateResult:
    """1つの候補で全 example を判定し、R と S の表を作る。**他の候補の結果を読まない。**

    判定は runtime と同じ ``CounterfactualConfidenceAssessor``（同梱 Profile と held の列の
    support を含む）で、residual drift は評価しない（``residual = None``。0191 §2.1）。
    """
    assessor = CounterfactualConfidenceAssessor.for_model(model, policy)
    judged = [
        _Judged(example=example, assessment=assessor.assess(example.observed, example.anchor, None))
        for example in examples
    ]
    return CandidateResult(
        name=name,
        source=source,
        model_confidence_sha256=_policy_sha256(policy),
        residual=tuple(
            residual_table(judged, k=k, thresholds=thresholds, minimum=config.minimum)
            for k in config.residual_k.value
        ),
        synthetic=synthetic_rows(
            examples, judged, model=model, assessor=assessor, synthetic=config.synthetic
        ),
    )


def support_section(
    model: RegistryCounterfactualThermalModel, examples: Sequence[EvaluatedExample]
) -> SupportSection:
    """support 軸の bin ごと・cell ごとの train（Profile）と test の件数（0191 §2.2）。"""
    profile = model.confidence_profile
    axes = profile.spec.support_axes
    train_cells = {item.bins: item.count for item in profile.support_cells}
    test_cells: Counter[tuple[int, ...]] = Counter()
    unavailable = 0
    for example in examples:
        if example.cell is None:
            unavailable += 1
        else:
            test_cells[example.cell] += 1
    bins: list[SupportBinRow] = []
    for index, axis in enumerate(axes):
        for value in range(len(axis.edges) + 1):
            bins.append(
                SupportBinRow(
                    axis=axis.source,
                    bin=value,
                    train_count=sum(
                        count for cell, count in train_cells.items() if cell[index] == value
                    ),
                    test_count=sum(
                        count for cell, count in test_cells.items() if cell[index] == value
                    ),
                )
            )
    return SupportSection(
        axes=tuple(axis.source for axis in axes),
        bins=tuple(bins),
        cells=tuple(
            SupportCellRow(
                bins=cell, train_count=train_cells.get(cell, 0), test_count=test_cells.get(cell, 0)
            )
            for cell in sorted(set(train_cells) | set(test_cells))
        ),
        test_unavailable=unavailable,
    )


def evaluate_test_split(
    test: Sequence[DatasetExampleV2],
    *,
    model: RegistryCounterfactualThermalModel,
    current: ModelConfidencePolicy,
    thresholds: GateConfidenceThresholds,
    config: OodEvaluationConfig,
) -> EvaluationSection:
    """test の example を判定し、候補ごとの表をまとめる。I/O も時計も持たない。"""
    reference = CounterfactualConfidenceAssessor.for_model(model, current)
    examples, excluded = prepare_examples(
        test, model=model, reference_assessor=reference, config=config
    )
    candidates: list[
        tuple[str, Literal["control_config", "evaluation_config"], ModelConfidencePolicy]
    ]
    candidates = [(CURRENT_CANDIDATE, "control_config", current)]
    candidates.extend(
        (candidate.name, "evaluation_config", candidate.model_confidence)
        for candidate in config.candidates
    )
    return EvaluationSection(
        test_examples=len(test),
        evaluated_examples=len(examples),
        excluded_examples=excluded,
        gate_min_confidence=GateThresholds(
            limited=thresholds.limited.value,
            expanded=thresholds.expanded.value,
            full=thresholds.full.value,
        ),
        support=support_section(model, examples),
        candidates=tuple(
            evaluate_candidate(
                name,
                source,
                policy,
                model=model,
                examples=examples,
                thresholds=thresholds,
                config=config,
            )
            for name, source, policy in candidates
        ),
    )


# ---------------------------------------------------------------- 入力と報告


@dataclass(frozen=True, slots=True)
class OodEvaluationInputs:
    """1回だけ読んだ設定と、同じ bytes の SHA-256。"""

    config: OodEvaluationConfig
    config_sha256: str
    control: ControlConfig
    reference: ReferenceInputs


def read_inputs(args: argparse.Namespace) -> OodEvaluationInputs:
    """評価の設定・制御設定（fand と同じ loader）・metrics・較正・Registry の上限を読む。"""
    config_bytes = read_config_bytes(args.ood_evaluation_config, label="--ood-evaluation-config")
    config = parse_ood_evaluation_config(config_bytes)
    try:
        control = ControlConfig.from_directory(args.control_config)
    except yaml.YAMLError as error:
        raise ValueError(f"--control-config を読めない: {error}") from error
    reference = read_reference_inputs(
        metrics_config=args.metrics_config,
        calibration=args.calibration,
        registry_limits=args.registry_limits,
    )
    return OodEvaluationInputs(
        config=config,
        config_sha256=sha256_hex(config_bytes),
        control=control,
        reference=reference,
    )


def build_report(args: argparse.Namespace, inputs: OodEvaluationInputs) -> bytes:
    """0191 §2.1〜§2.3。照合が1つでも外れれば例外（``--out`` を作らない）。"""
    ref = parse_artifact(args.artifact)
    registry = ModelRegistry(args.registry_root, limits=inputs.reference.registry_limits)
    loaded = load_registered_model(ref, registry, inputs.reference)
    verified = verify_training_split(
        loaded.model,
        args.dataset,
        validation_start_ms=args.validation_start_ms,
        test_start_ms=args.test_start_ms,
    )
    policy = inputs.control.policy
    evaluation = evaluate_test_split(
        verified.split.test,
        model=loaded.model,
        current=policy.model_confidence,
        thresholds=policy.gate_min_confidence,
        config=inputs.config,
    )
    draft = OodOfflineEvaluationReport(
        schema_version=REPORT_SCHEMA_VERSION,
        artifact=artifact_section(loaded),
        dataset=verified.dataset,
        split=verified.section,
        inputs=InputsSection(
            ood_evaluation_config_sha256=inputs.config_sha256,
            fan_policy_sha256=inputs.control.sources.policy.sha256,
            metrics_config_sha256=inputs.reference.metrics_sha256,
            calibration_sha256=inputs.reference.calibration_sha256,
        ),
        code=CodeSection(
            report_schema_version=REPORT_SCHEMA_VERSION, procedure_version=PROCEDURE_VERSION
        ),
        evaluation=evaluation,
        conditions_sha256="0" * 64,
    )
    report = draft.model_copy(update={"conditions_sha256": conditions_sha256(draft)})
    report = OodOfflineEvaluationReport.model_validate(report.model_dump(mode="python"))
    return canonical_report_bytes(report)


# ---------------------------------------------------------------- 入口


def _log_stopped(stop: EvaluationStopped) -> None:
    LOGGER.error(
        str(stop),
        extra={logs.FIELDS_KEY: {"stage": stop.stage, "stages": [stop.stage], **stop.fields}},
    )


def run(args: argparse.Namespace) -> int:
    """1回の評価。報告を書けたら 0、失敗で 1（段は構造化ログ）。"""
    out = absolute_out(args.out)
    try:
        inputs = read_inputs(args)
    except EVALUATION_ERRORS as error:
        raise EvaluationStopped(
            f"設定を読めない: {error}", stage="inputs", fields={"error": str(error)}
        ) from error
    payload = write_once(out, lambda: build_report(args, inputs))
    report = OodOfflineEvaluationReport.model_validate_json(payload)
    LOGGER.info(
        "OOD 評価の報告を書いた（Registry・設定は書いていない。合否は出さない）",
        extra={
            logs.FIELDS_KEY: {
                "out": str(out),
                "artifact": f"{report.artifact.model_id}@{report.artifact.version}",
                "registry_status": report.artifact.registry_status,
                "evaluated_examples": report.evaluation.evaluated_examples,
                "candidates": [candidate.name for candidate in report.evaluation.candidates],
                "report_sha256": sha256_hex(payload),
            }
        },
    )
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    """引数（0191 §2.3。すべて必須・既定値を置かない）。"""
    parser = argparse.ArgumentParser(
        prog="coldaisle-ood-evaluate",
        description=(
            "OOD 判定の FP / FN を、artifact を学習した dataset の test で数える"
            "（読み取りのみ・合否を出さない。#85 / 0191）"
        ),
    )
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--registry-root", type=Path, required=True, help="Model Registry の root")
    parser.add_argument(
        "--registry-limits", type=Path, required=True, help="model-registry.yaml のあるディレクトリ"
    )
    parser.add_argument("--artifact", required=True, help="<model_id>@<version>")
    parser.add_argument("--dataset", type=Path, required=True, help="artifact を学習した dataset")
    parser.add_argument("--validation-start-ms", type=int, required=True)
    parser.add_argument("--test-start-ms", type=int, required=True)
    parser.add_argument(
        "--control-config",
        type=Path,
        required=True,
        help="制御設定の 4 ファイルのディレクトリ（fan-policy.yaml の model_confidence を読む）",
    )
    parser.add_argument("--ood-evaluation-config", type=Path, required=True, help="OOD 評価の設定")
    parser.add_argument("--metrics-config", type=Path, required=True, help="config/metrics.yaml")
    parser.add_argument(
        "--calibration", type=Path, required=True, help="学習期間に効いていた calibration.json"
    )
    parser.add_argument("--out", type=Path, required=True, help="報告の JSON（まだ無いこと）")
    return parser


def main(argv: list[str] | None = None) -> int:
    """1回の評価を実行し、終了コードを返す。"""
    args = build_parser().parse_args(argv)
    logs.configure(args.log_level)
    try:
        return run(args)
    except EvaluationStopped as stop:
        _log_stopped(stop)
        return EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
