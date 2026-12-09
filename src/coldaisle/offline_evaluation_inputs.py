"""合成の起点の部品: test split を読む offline 評価の CLI が共有する入力の検査と出力の書き方。

#84 / #85 / 決定記録 0172 §2.2 / 0191 §2.3。

``coldaisle-thermal-evaluate``（0172）と ``coldaisle-ood-evaluate``（0191）は、同じ入力（Registry の
artifact・それを学習した dataset・split の境界・metrics・較正）を**同じ関数**で検査する
（0191 §2.3「0172 §2.2 と同じ検査を、同じ関数で行う」・§3「規則を二重に持たない」）。
2つの CLI はどちらも「どこからも import しない」ので、共有する部分をここへ置く。

- **読み取りだけ。** Registry・設定・DB に書かない。書くのは :func:`write_once` が ``--out`` の
  1 ファイルだけ（``O_CREAT | O_EXCL``）
- 層の作り方（室温帯・CPU / GPU の電力の帯・``action_changed``）も 0172 §2.4 と 0191 §2.2 で
  同じ軸なのでここに置く
- 制御（``requested_demand``・PWM・hwmon・Authority Stage）へ届く module を import しない
"""

from __future__ import annotations

import hashlib
import math
import os
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from coldaisle.control.model.calibration_digest import RuntimeCalibration
from coldaisle.control.model.counterfactual import (
    FEATURE_SCHEMA_V2_VERSION,
    TARGET_SCHEMA_V2_VERSION,
    RegistryCounterfactualThermalModel,
    TimeWindow,
)
from coldaisle.control.model.counterfactual_training import load_training_dataset_artifact_v2
from coldaisle.control.model.dataset import (
    DatasetExampleV2,
    DatasetSplitV2,
    WindowFrame,
    split_temporally_v2,
)
from coldaisle.control.model.training import split_sha256
from coldaisle.control.model_registry import (
    MODEL_REGISTRY_CONFIG_FILENAME,
    ArtifactCapability,
    ArtifactKind,
    ArtifactLoadStatus,
    ArtifactRef,
    ArtifactStatus,
    ModelCompatibility,
    ModelRegistry,
    ModelRegistryError,
    ModelRegistryLimits,
)
from coldaisle.control.schema import AuthorityStage
from coldaisle.dataset import open_output_root
from coldaisle.ingest.calibration import Calibration
from coldaisle.measurement import Quality
from coldaisle.metrics import MetricCatalog
from coldaisle.thermal_evaluation_report import (
    UNKNOWN_STRATUM,
    ArtifactSection,
    DatasetSection,
    SplitSection,
    SplitWindow,
    TemperatureBand,
    WorkloadBands,
    band_of,
)
from coldaisle.training_output import UntrustedPathError, check_trusted_parent

MAX_EVALUATION_CONFIG_BYTES = 1024 * 1024
"""設定の入力を読む上限。

運用の閾値ではなくメモリを守る構造上の上限（0150 §5 の 12 と同じ値）。
"""

# O_NONBLOCK: 書き手の無い FIFO を開いて止まらない（regular file の読み込みには効かない）
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_CHUNK_BYTES = 64 * 1024

EVALUATION_ERRORS = (ValueError, TypeError, OSError, ModelRegistryError, RecursionError)
"""検査・評価の失敗として終了コード 1 にする例外（握りつぶさず、理由をログに出す）。"""


class EvaluationStopped(Exception):
    """1つの段で止まった。``stage`` と ``fields`` を構造化ログに出す。"""

    def __init__(self, message: str, *, stage: str, fields: dict[str, object]) -> None:
        super().__init__(message)
        self.stage = stage
        self.fields = dict(fields)


# ---------------------------------------------------------------- 設定の1回の読み


def read_config_bytes(path: Path, *, label: str) -> bytes:
    """上限＋1 byte まで**だけ**読む。symlink をたどらず regular file だけ（0150 §2.7 と同じ）。"""
    try:
        fd = os.open(path, _READ_FLAGS)
    except OSError as error:
        raise ValueError(f"{label} を開けない: {path}: {error}") from error
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{label} が regular file ではない: {path}")
        chunks: list[bytes] = []
        total = 0
        while total <= MAX_EVALUATION_CONFIG_BYTES:
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, MAX_EVALUATION_CONFIG_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    if total > MAX_EVALUATION_CONFIG_BYTES:
        raise ValueError(f"{label} が上限 {MAX_EVALUATION_CONFIG_BYTES} byte を超える: {path}")
    return b"".join(chunks)


def sha256_hex(payload: bytes) -> str:
    """bytes の SHA-256（64 hex）。"""
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True, slots=True)
class ReferenceInputs:
    """L9 と単位の照合に使う metrics・較正と、Registry の上限（0172 §2.2 / 0191 §2.3）。"""

    metric_catalog: MetricCatalog
    metrics_sha256: str
    calibration: Calibration
    calibration_sha256: str
    registry_limits: ModelRegistryLimits


def read_reference_inputs(
    *, metrics_config: Path, calibration: Path, registry_limits: Path
) -> ReferenceInputs:
    """3つの設定を上限で切って1回だけ読み、その bytes から parse して hash する。"""
    metrics_bytes = read_config_bytes(metrics_config, label="--metrics-config")
    try:
        catalog, metrics_sha256 = MetricCatalog.from_yaml_bytes_with_sha256(
            metrics_bytes, origin=str(metrics_config)
        )
    except RecursionError as error:
        raise ValueError("--metrics-config の入れ子が深すぎる") from error
    calibration_bytes = read_config_bytes(calibration, label="--calibration")
    try:
        loaded_calibration = Calibration.from_json_bytes(calibration_bytes, origin=str(calibration))
    except RecursionError as error:
        raise ValueError("--calibration の入れ子が深すぎる") from error
    limits_bytes = read_config_bytes(
        registry_limits / MODEL_REGISTRY_CONFIG_FILENAME, label="--registry-limits"
    )
    limits = ModelRegistryLimits.model_validate(_yaml_mapping(limits_bytes))
    return ReferenceInputs(
        metric_catalog=catalog,
        metrics_sha256=metrics_sha256,
        calibration=loaded_calibration,
        calibration_sha256=sha256_hex(calibration_bytes),
        registry_limits=limits,
    )


def _yaml_mapping(payload: bytes) -> dict[str, Any]:
    try:
        loaded: object = yaml.safe_load(payload.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError) as error:
        raise ValueError(f"--registry-limits を読めない: {error}") from error
    if not isinstance(loaded, dict):
        raise ValueError("--registry-limits が辞書ではない")
    return loaded


# ------------------------------------------------ artifact と dataset の照合（0172 §2.2）


def parse_artifact(value: str) -> ArtifactRef:
    """``<model_id>@<version>`` を thermal_model の ref にする。"""
    model_id, separator, version = value.partition("@")
    if not separator:
        raise ValueError("--artifact は <model_id>@<version> の形にする")
    return ArtifactRef(kind=ArtifactKind.THERMAL_MODEL, model_id=model_id, version=version)


RegistryStatus = Literal["candidate", "validated", "production", "retired"]
_STATUS: dict[ArtifactStatus, RegistryStatus] = {
    ArtifactStatus.CANDIDATE: "candidate",
    ArtifactStatus.VALIDATED: "validated",
    ArtifactStatus.PRODUCTION: "production",
    ArtifactStatus.RETIRED: "retired",
}


@dataclass(frozen=True, slots=True)
class LoadedModel:
    """Registry から読んだ封をした型と、記録の状態。"""

    model: RegistryCounterfactualThermalModel
    status: RegistryStatus


def load_registered_model(
    ref: ArtifactRef, registry: ModelRegistry, reference: ReferenceInputs
) -> LoadedModel:
    """Registry に登録された bytes を読み、L1〜L12 を通す（0172 §2.2。Registry に書かない）。

    状態は問わない（0191 §2.3 は試し用の Registry の candidate も評価する）。
    """
    snapshot = registry.inspect()
    record = snapshot.artifacts.get(ref.key)
    if record is None:
        raise ValueError(f"artifact が Registry に登録されていない: {ref.key}")
    metadata = record.metadata
    if metadata.capability is not ArtifactCapability.COUNTERFACTUAL_ACTION:
        raise ValueError(
            "反実仮想（counterfactual_action）の thermal model ではない: "
            f"{metadata.capability.value}"
        )
    compatibility = ModelCompatibility(
        feature_schema_version=FEATURE_SCHEMA_V2_VERSION,
        target_schema_version=TARGET_SCHEMA_V2_VERSION,
        authority_stage=AuthorityStage.SHADOW,
    )
    result = registry.load_version(ref, compatibility)
    if result.status is not ArtifactLoadStatus.LOADED or result.artifact is None:
        raise ValueError(f"load_version が読めない: {result.status.value}: {result.detail}")
    if result.artifact.metadata.sha256 != metadata.sha256:
        raise ValueError("読んだ artifact の checksum が Registry の記録と一致しない")
    model = RegistryCounterfactualThermalModel.from_verified_artifact(
        result.artifact,
        metric_catalog=reference.metric_catalog,
        calibration=RuntimeCalibration.available(reference.calibration.offsets_c),
    )
    return LoadedModel(model=model, status=_STATUS[record.status])


@dataclass(frozen=True, slots=True)
class VerifiedTestSplit:
    """artifact を学習した dataset と、その split を作り直して照合した結果。"""

    dataset: DatasetSection
    split: DatasetSplitV2
    section: SplitSection


def _time_window(examples: Sequence[DatasetExampleV2]) -> TimeWindow | None:
    if not examples:
        return None
    return TimeWindow(
        start_ms=min(example.history_start_ms for example in examples),
        end_ms=max(example.label_end_ms for example in examples),
    )


def _split_window(examples: Sequence[DatasetExampleV2]) -> SplitWindow:
    window = _time_window(examples)
    return SplitWindow(
        count=len(examples),
        start_ms=None if window is None else window.start_ms,
        end_ms=None if window is None else window.end_ms,
    )


def verify_training_split(
    model: RegistryCounterfactualThermalModel,
    dataset_dir: Path,
    *,
    validation_start_ms: int,
    test_start_ms: int,
) -> VerifiedTestSplit:
    """時間のリークを閉じる照合（0172 §2.2 の 1〜3）。1つでも外れれば ``ValueError``。

    - ``--dataset`` の alias・digest が artifact の ``training_data`` と一致する
    - split を作り直した ``split_sha256`` と test の期間が artifact の学習の split と一致する
    - test が空でない（空の評価を「何も落ちなかった」と読ませない）
    """
    training_data = model.manifest.training_data
    source = load_training_dataset_artifact_v2(dataset_dir)
    if (
        source.artifact_id != training_data.dataset_alias
        or source.manifest_sha256 != training_data.manifest_sha256
        or source.examples_sha256 != training_data.examples_sha256
    ):
        raise ValueError(
            "--dataset が artifact を学習した dataset ではない（alias・digest の不一致）"
        )
    split = split_temporally_v2(
        source.dataset.examples,
        validation_start_ms=validation_start_ms,
        test_start_ms=test_start_ms,
    )
    digest = split_sha256(split)
    if digest != training_data.split_sha256:
        raise ValueError(
            "split の digest が artifact の学習の split と一致しない（境界の取り違え）"
        )
    if _time_window(split.test) != training_data.window.test:
        raise ValueError("test の期間が artifact の学習の split と一致しない")
    if not split.test:
        raise ValueError("test が空（空の評価を合格と読ませない）")
    return VerifiedTestSplit(
        dataset=DatasetSection(
            alias=source.artifact_id,
            manifest_sha256=source.manifest_sha256,
            examples_sha256=source.examples_sha256,
        ),
        split=split,
        section=SplitSection(
            validation_start_ms=validation_start_ms,
            test_start_ms=test_start_ms,
            split_sha256=digest,
            train=_split_window(split.train),
            validation=_split_window(split.validation),
            test=_split_window(split.test),
            purged=len(split.purged),
        ),
    )


def artifact_section(loaded: LoadedModel) -> ArtifactSection:
    """報告の ``artifact`` の欄（Registry の記録の checksum と同梱 Profile の digest）。"""
    model = loaded.model
    return ArtifactSection(
        model_id=model.manifest.model_id,
        version=model.manifest.model_version,
        sha256=model.artifact_sha256,
        confidence_profile_sha256=model.manifest.confidence_profile_sha256,
        registry_status=loaded.status,
    )


# ---------------------------------------------------------------- 層（0172 §2.4 / 0191 §2.2）


def usable_value(frame: WindowFrame, metric: str) -> float | None:
    """frame の metric が欠測・stale・``quality != ok`` でなければ値。"""
    if metric not in frame.values:
        return None
    value = frame.values[metric]
    if (
        value is None
        or frame.missing_mask[metric]
        or frame.stale_mask[metric]
        or frame.quality[metric] is not Quality.OK
    ):
        return None
    return value


def room_stratum(example: DatasetExampleV2, metric: str, bands: tuple[TemperatureBand, ...]) -> str:
    """anchor の時点の window の最後のフレームの室温の帯。欠測・stale なら ``unknown``。"""
    value = usable_value(example.window[-1], metric)
    if value is None:
        return UNKNOWN_STRATUM
    return band_of(
        value,
        tuple((band.name, None if band.below_c is None else band.below_c.value) for band in bands),
    )


def _window_mean(example: DatasetExampleV2, metric: str, window_ms: int) -> float | None:
    start = example.action_ts_ms - window_ms
    values = [
        value
        for frame in example.window
        if frame.ts_ms > start
        for value in (usable_value(frame, metric),)
        if value is not None
    ]
    if not values:
        return None
    return math.fsum(values) / len(values)


def workload_stratum(example: DatasetExampleV2, bands: WorkloadBands) -> str:
    """CPU と GPU の電力の窓の平均の帯の組み合わせ（0172 §2.4 / §5 の 4）。"""
    window_ms = bands.window_ms.value
    cpu = _window_mean(example, bands.cpu_metric, window_ms)
    gpu = _window_mean(example, bands.gpu_metric, window_ms)
    if cpu is None or gpu is None:
        return UNKNOWN_STRATUM
    cpu_band = band_of(
        cpu,
        tuple(
            (band.name, None if band.below_w is None else band.below_w.value)
            for band in bands.cpu_power
        ),
    )
    gpu_band = band_of(
        gpu,
        tuple(
            (band.name, None if band.below_w is None else band.below_w.value)
            for band in bands.gpu_power
        ),
    )
    return f"cpu_{cpu_band}.gpu_{gpu_band}"


def action_changed(example: DatasetExampleV2) -> bool:
    """action 列のどこかの step が ``prior_action`` と違う（0172 §2.3）。

    step の値は区間の時間平均 ``step_demand``（決定記録 0182 §2.1）。
    """
    prior = example.prior_action.effective_demand
    return any(step.step_demand != prior for step in example.action_steps)


# ---------------------------------------------------------------- --out の1回の書き込み


def absolute_out(path: Path) -> Path:
    """``--out`` を絶対の path にする（``..`` は拒否）。"""
    if ".." in path.parts:
        raise EvaluationStopped(
            "--out に '..' は使えない", stage="untrusted_path", fields={"out": str(path)}
        )
    absolute = path if path.is_absolute() else Path.cwd() / path
    return Path(os.path.normpath(absolute))


def _refuse_existing_out(parent_fd: int, out: Path) -> None:
    try:
        os.stat(out.name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise EvaluationStopped(
        f"--out が既にある（上書きしない）: {out}",
        stage="before_write",
        fields={"out": str(out), "out_exists": True},
    )


def _write_report(parent_fd: int, name: str, payload: bytes) -> None:
    """``O_CREAT | O_EXCL`` で書いて fsync する。途中で失敗したら書きかけを消す。"""
    fd = os.open(name, _WRITE_FLAGS, 0o644, dir_fd=parent_fd)
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        os.unlink(name, dir_fd=parent_fd)
        raise
    os.close(fd)
    os.fsync(parent_fd)


def write_once(out: Path, build: Callable[[], bytes]) -> bytes:
    """``--out`` の親を検査して開き、まだ無いことを確かめてから ``build()`` の bytes を書く。

    ``build`` の失敗・書き込みの失敗は :class:`EvaluationStopped`（``--out`` を作らない）。
    """
    try:
        check_trusted_parent(out)
        parent_fd = open_output_root(out.parent, create=False)
    except UntrustedPathError as error:
        raise EvaluationStopped(str(error), stage=error.stage, fields=error.fields()) from error
    except EVALUATION_ERRORS as error:
        raise EvaluationStopped(
            f"--out の親を開けない: {error}",
            stage="before_write",
            fields={"out": str(out), "error": str(error)},
        ) from error
    try:
        _refuse_existing_out(parent_fd, out)
        try:
            payload = build()
        except EVALUATION_ERRORS as error:
            raise EvaluationStopped(
                f"評価の前の検査か評価に失敗した: {error}",
                stage="evaluate",
                fields={"error": str(error), "error_type": type(error).__name__},
            ) from error
        try:
            _write_report(parent_fd, out.name, payload)
        except FileExistsError as error:
            raise EvaluationStopped(
                str(error), stage="before_write", fields={"out": str(out), "out_exists": True}
            ) from error
        except OSError as error:
            raise EvaluationStopped(
                f"--out を書けない: {error}",
                stage="write",
                fields={"out": str(out), "error": str(error)},
            ) from error
    finally:
        os.close(parent_fd)
    return payload
