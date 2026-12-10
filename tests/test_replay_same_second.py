"""日次 CSV の同じ秒の 2 行を、照合した再生で両方とも欠測にする（決定記録 0195。#84）。

- manifest と照合した CSV で、同じ時刻の文字列がちょうど 2 行続く組は両方とも書かない。
  取りこぼし（``duplicates``）に数えず、dataset 用の再生は完了する
- 3 行以上の組と、manifest の無い CSV の再生は今どおり（``duplicates`` で未完了）
- ``read_replay_export_inputs`` が同じ bytes から同じ秒の一覧を計算する
- ``ReplayBindingV2.same_second_dropped`` は空なら直列化に出ない（既存の digest を変えない）
- builder は専用 DB にその秒の readings があれば拒否し、学習の入口は一覧の不一致を拒否する
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coldaisle.clock import SimulatedClock
from coldaisle.control.model.dataset import ReplayBindingV2, ThermalDatasetV2
from coldaisle.csv_export_manifest import manifest_name_for
from coldaisle.daemon import Daemon, Stats
from coldaisle.ingest.calibration import Calibration
from coldaisle.ingest.normalize import Normalizer
from coldaisle.ingest.replay import ReplaySource, read_replay_export_inputs
from coldaisle.store import Quality, QualityRules, Reading, Sample, SqliteStore
from coldaisle.training_entry import TrainingDatasetRefused, published_bytes
from test_thermal_dataset_v2 import COVERING_ROW_MS, RUN_ALIAS, T0, history_db
from test_training_entry import (
    DAY,
    UTC,
    build_from,
    edited,
    export_to,
    record_ticks,
    verify,
    write_readings,
)

PAIR_OFFSET_MS = 1_000
"""同じ秒の組の 1 行目（筋書きの秒の境）。window の中で、欠けても stale にならない秒。"""


def add_samples(prod: Path, rules: QualityRules, offsets: tuple[int, ...]) -> None:
    """同じ秒に別の ``ts_ms`` の sample を足す（取り込みの再起動の境の形。0195 §1.1）。"""
    with SqliteStore(prod, rules=rules, clock=SimulatedClock(10**13)) as store:
        for offset in offsets:
            store.insert_sample(
                Sample(
                    ts_ms=T0 + offset,
                    readings=(
                        Reading(metric="air.room", value=30.0, quality=Quality.OK),
                        Reading(metric="air.gpu_exhaust", value=50.0, quality=Quality.OK),
                    ),
                )
            )


def production(tmp_path: Path, rules: QualityRules, extra: tuple[int, ...]) -> tuple[Path, Path]:
    prod = Path(history_db(tmp_path / "prod.db", COVERING_ROW_MS))
    write_readings(prod, rules, range(0, 7_001, 1_000))
    add_samples(prod, rules, extra)
    record_ticks(prod, rules)
    return prod, export_to(prod, rules, tmp_path / "csv")


def replay_into(
    out: Path, rules: QualityRules, db: Path, *, dataset: bool = True
) -> tuple[ReplaySource, Stats, SqliteStore]:
    replay = ReplaySource(
        out, tz=UTC, timezone_explicit=False, bulk=True, dataset_provenance=dataset
    )
    store = SqliteStore(db, rules=rules, clock=replay.clock)
    stats = Daemon(
        source=replay,
        store=store,
        normalizer=Normalizer(rules=rules, calibration=Calibration(), clock=replay.clock),
        source_name="replay",
        dataset_run_alias=RUN_ALIAS if dataset else None,
    ).run()
    return replay, stats, store


def csv_lines(out: Path) -> list[str]:
    return next(out.glob("sensors_*.csv")).read_text(encoding="utf-8").splitlines()


# ---------------------------------------------------------------- 再生


def test_a_pair_of_same_second_rows_is_not_replayed_and_not_counted_as_a_loss(tmp_path, rules):
    _, out = production(tmp_path, rules, (PAIR_OFFSET_MS + 400,))
    pair_second = (T0 + PAIR_OFFSET_MS) // 1000
    stamps = [line.split(",")[0] for line in csv_lines(out)[1:]]
    assert len(stamps) - len(set(stamps)) == 1, "試験の前提: CSV に同じ時刻の 2 行がある"

    replay, stats, store = replay_into(out, rules, tmp_path / "dedicated.db")
    with store:
        assert store.series("air.room", pair_second * 1000, pair_second * 1000 + 1) == ()
        assert store.series("air.gpu_exhaust", pair_second * 1000, pair_second * 1000 + 1) == ()
        # 前後の秒は書かれている
        assert store.series("air.room", (pair_second + 1) * 1000, (pair_second + 2) * 1000)
        assert store.dataset_source_run_completed()
    assert replay.same_second_dropped == 2
    assert replay.same_second_dropped_seconds == (pair_second,)
    assert not any(replay.losses.values())
    assert stats.duplicates == 0
    assert stats.same_second_dropped == 2
    assert not stats.dataset_incomplete
    assert read_replay_export_inputs(out).same_second_dropped == (pair_second,)


def test_three_rows_in_the_same_second_stay_duplicates_and_incomplete(tmp_path, rules):
    _, out = production(tmp_path, rules, (PAIR_OFFSET_MS + 300, PAIR_OFFSET_MS + 600))
    replay, stats, store = replay_into(out, rules, tmp_path / "dedicated.db")
    with store:
        assert not store.dataset_source_run_completed()
    assert replay.same_second_dropped == 0
    assert replay.same_second_dropped_seconds == ()
    assert stats.duplicates > 0
    assert stats.dataset_incomplete
    assert read_replay_export_inputs(out).same_second_dropped == ()


def test_a_csv_without_a_manifest_replays_the_pair_as_before(tmp_path, rules):
    _, out = production(tmp_path, rules, (PAIR_OFFSET_MS + 400,))
    (out / manifest_name_for(DAY)).unlink()
    replay, stats, store = replay_into(out, rules, tmp_path / "plain.db", dataset=False)
    pair_second = (T0 + PAIR_OFFSET_MS) // 1000
    with store:
        assert store.series("air.room", pair_second * 1000, pair_second * 1000 + 1)
    assert replay.same_second_dropped == 0
    assert stats.duplicates > 0
    assert read_replay_export_inputs(out).same_second_dropped == ()


# ---------------------------------------------------------------- ReplayBindingV2 の欄


def test_an_empty_list_is_not_serialized_and_keeps_the_digest(tmp_path, rules):
    prod, out = production(tmp_path, rules, ())
    dataset = build_from(out, prod, rules, tmp_path / "dedicated.db")
    manifest, _ = published_bytes(dataset)
    assert b"same_second_dropped" not in manifest
    binding = dataset.manifest.replay_bindings[0]
    assert set(json.loads(binding.model_dump_json())) == {
        "run_id",
        "local_timezone",
        "export_binding_sha256",
        "exports",
    }
    # 欄の無い manifest を読み直すと空になり、同じ bytes に戻る
    reloaded = ThermalDatasetV2.model_validate_json(dataset.model_dump_json())
    assert published_bytes(reloaded) == published_bytes(dataset)


def binding_with(dataset: ThermalDatasetV2, seconds: list[int]) -> dict:
    raw = json.loads(dataset.manifest.replay_bindings[0].model_dump_json())
    raw["same_second_dropped"] = seconds
    return raw


def test_the_list_must_be_ascending_and_inside_the_export_days(tmp_path, rules):
    prod, out = production(tmp_path, rules, ())
    dataset = build_from(out, prod, rules, tmp_path / "dedicated.db")
    second = (T0 + PAIR_OFFSET_MS) // 1000
    accepted = ReplayBindingV2.model_validate_json(json.dumps(binding_with(dataset, [second])))
    assert json.loads(accepted.model_dump_json())["same_second_dropped"] == [second]
    for bad in ([second + 1, second], [second, second], [10**9]):
        with pytest.raises(ValueError, match="same_second_dropped"):
            ReplayBindingV2.model_validate_json(json.dumps(binding_with(dataset, bad)))


# ---------------------------------------------------------------- builder と学習の入口


@pytest.fixture
def pair_world(tmp_path: Path, rules: QualityRules) -> tuple[Path, Path, ThermalDatasetV2]:
    prod, out = production(tmp_path, rules, (PAIR_OFFSET_MS + 400,))
    dataset = build_from(out, prod, rules, tmp_path / "dedicated.db")
    assert dataset.examples, "試験の前提: example がある"
    return prod, out, dataset


def test_the_builder_records_the_dropped_seconds(pair_world):
    _, _, dataset = pair_world
    binding = dataset.manifest.replay_bindings[0]
    assert binding.same_second_dropped == ((T0 + PAIR_OFFSET_MS) // 1000,)
    assert b'"same_second_dropped"' in published_bytes(dataset)[0]


def test_the_builder_refuses_a_second_that_has_readings(tmp_path, rules):
    prod, out = production(tmp_path, rules, ())
    present = (T0 + PAIR_OFFSET_MS) // 1000
    with pytest.raises(ValueError, match="0195"):
        build_from(out, prod, rules, tmp_path / "dedicated.db", same_second_dropped=(present,))


def test_the_training_entry_accepts_a_dataset_with_dropped_seconds(pair_world, rules):
    prod, out, dataset = pair_world
    assert verify(dataset, prod, out, rules).rows


@pytest.mark.parametrize("seconds", [[], [(T0 + 2_000) // 1000]])
def test_the_training_entry_refuses_a_list_that_does_not_match_the_csv(pair_world, rules, seconds):
    prod, out, dataset = pair_world

    def tamper(raw: dict) -> None:
        binding = raw["manifest"]["replay_bindings"][0]
        if seconds:
            binding["same_second_dropped"] = seconds
        else:
            binding.pop("same_second_dropped")

    with pytest.raises(TrainingDatasetRefused, match="same_second_dropped"):
        verify(edited(dataset, tamper), prod, out, rules)
