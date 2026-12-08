"""Workload Regime 推定を Mock / Replay 相当の snapshot だけで検証する。#87。"""

from __future__ import annotations

import random

import pytest

from coldaisle.clock import SimulatedClock
from coldaisle.control import WorkloadPowerBand, WorkloadRegime, WorkloadRegimeConfig
from coldaisle.control.config import regime_gap_threshold_ms
from coldaisle.control.state import (
    ControlStateSnapshot,
    SnapshotSignal,
    TelemetryHealth,
    TelemetryImportance,
)
from coldaisle.control.supervisor import (
    RegimeReason,
    WorkloadRegimeEstimate,
    WorkloadRegimeEstimator,
)
from coldaisle.metrics import MetricCatalog, MetricMeta
from coldaisle.store.models import Quality

BASE_TS_MS = 1_800_000_000_000
CPU_METRIC = "power.cpu.package"
GPU_METRIC = "power.gpu.0"
TICK_MS = 1_000
"""``safety.tick_ms`` に当たる値。間隔の閾値は ``max_snapshot_gap_ticks`` との積（0193）。"""


def config() -> WorkloadRegimeConfig:
    return WorkloadRegimeConfig(
        cpu_power=WorkloadPowerBand(
            metric=CPU_METRIC,
            idle_below_w=30.0,
            active_above_w=60.0,
        ),
        gpu_power=WorkloadPowerBand(
            metric=GPU_METRIC,
            idle_below_w=40.0,
            active_above_w=100.0,
        ),
        activity_window_ms=1,
        history_window_ms=30_000,
        minimum_observation_ms=2_000,
        sustained_after_ms=4_000,
        cooldown_ms=3_000,
        minimum_transition_ms=1_000,
        confidence_full_window_ms=10_000,
        max_snapshot_gap_ticks=1.5,
    )


def catalog(*, cpu_unit: str = "W", gpu_unit: str = "W") -> MetricCatalog:
    return MetricCatalog(
        metrics={
            CPU_METRIC: MetricMeta(unit=cpu_unit, label="CPU package power"),
            GPU_METRIC: MetricMeta(unit=gpu_unit, label="GPU power"),
        }
    )


def signal(
    metric: str,
    value: float | None,
    quality: Quality | None = None,
) -> SnapshotSignal:
    actual_quality = quality or (Quality.OK if value is not None else Quality.MISSING)
    return SnapshotSignal(
        metric=metric,
        importance=TelemetryImportance.DEGRADED,
        enabled=True,
        value=value,
        quality=actual_quality,
        source_ts_ms=BASE_TS_MS,
        last_changed_mono_ms=0,
        age_ms=0,
    )


def snapshot(
    second: int,
    *,
    cpu_w: float | None,
    gpu_w: float | None,
    cpu_quality: Quality | None = None,
    gpu_quality: Quality | None = None,
    monotonic_ms: int | None = None,
) -> ControlStateSnapshot:
    """``second`` 秒目の snapshot。

    ``monotonic_ms`` を渡すと ms 単位の時刻で作る（tick の揺れ用）。
    """
    mono_ms = second * 1_000 if monotonic_ms is None else monotonic_ms
    cpu_signal = signal(CPU_METRIC, cpu_w, cpu_quality)
    gpu_signal = signal(GPU_METRIC, gpu_w, gpu_quality)
    missing = not cpu_signal.available or not gpu_signal.available
    return ControlStateSnapshot(
        tick_id=second,
        ts_ms=BASE_TS_MS + mono_ms,
        monotonic_ms=mono_ms,
        signals=(cpu_signal, gpu_signal),
        derived=(),
        trends=(),
        telemetry_health=TelemetryHealth.DEGRADED if missing else TelemetryHealth.NORMAL,
        critical_unavailable=(),
    )


def estimate(history: list[ControlStateSnapshot]):
    clock = SimulatedClock(history[-1].ts_ms if history else BASE_TS_MS)
    return WorkloadRegimeEstimator(config(), catalog(), clock, tick_period_ms=TICK_MS).estimate(
        history
    )


def test_missing_or_short_history_is_unknown_instead_of_normal_load() -> None:
    assert estimate([]).regime is WorkloadRegime.UNKNOWN

    short = [snapshot(0, cpu_w=10.0, gpu_w=20.0), snapshot(1, cpu_w=10.0, gpu_w=20.0)]
    assert estimate(short).regime is WorkloadRegime.UNKNOWN

    missing = [*short, snapshot(2, cpu_w=10.0, gpu_w=None)]
    result = estimate(missing)
    assert result.regime is WorkloadRegime.UNKNOWN
    assert result.confidence == 0.0
    assert result.reason is RegimeReason.MISSING_SIGNALS


def test_idle_requires_observation_and_minimum_transition_duration() -> None:
    history = [snapshot(second, cpu_w=10.0, gpu_w=20.0) for second in range(4)]

    before_hold = estimate(history[:3])
    confirmed = estimate(history)

    assert before_hold.regime is WorkloadRegime.UNKNOWN
    assert before_hold.reason is RegimeReason.TRANSITION_PENDING
    assert confirmed.regime is WorkloadRegime.IDLE
    assert confirmed.confidence == pytest.approx(0.3)


@pytest.mark.parametrize(
    ("cpu_w", "gpu_w", "transient", "sustained"),
    [
        (90.0, 20.0, WorkloadRegime.TRANSIENT_CPU, WorkloadRegime.SUSTAINED_CPU),
        (10.0, 180.0, WorkloadRegime.TRANSIENT_GPU, WorkloadRegime.SUSTAINED_GPU),
    ],
)
def test_replay_distinguishes_transient_burst_from_sustained_load(
    cpu_w: float,
    gpu_w: float,
    transient: WorkloadRegime,
    sustained: WorkloadRegime,
) -> None:
    history = [snapshot(second, cpu_w=cpu_w, gpu_w=gpu_w) for second in range(8)]

    assert estimate(history[:4]).regime is transient
    assert estimate(history).regime is sustained


def test_simultaneous_cpu_gpu_load_becomes_sustained_combined() -> None:
    history = [snapshot(second, cpu_w=90.0, gpu_w=180.0) for second in range(8)]

    assert estimate(history).regime is WorkloadRegime.SUSTAINED_CPU_GPU


@pytest.mark.parametrize(
    ("cpu_w", "gpu_w"),
    [
        (200.0, 101.0),  # CPU の閾値超過が大きくても片方に丸めない
        (61.0, 180.0),  # GPU の閾値超過が大きくても片方に丸めない
    ],
)
def test_simultaneous_burst_keeps_both_axes_as_transient_combined(
    cpu_w: float, gpu_w: float
) -> None:
    combined = [snapshot(second, cpu_w=cpu_w, gpu_w=gpu_w) for second in range(4)]

    result = estimate(combined)

    assert result.regime is WorkloadRegime.TRANSIENT_CPU_GPU
    assert result.trace_fields()["workload_regime"] is WorkloadRegime.TRANSIENT_CPU_GPU


def test_simultaneous_burst_becomes_sustained_combined_then_single_axis() -> None:
    combined = [snapshot(second, cpu_w=90.0, gpu_w=180.0) for second in range(8)]
    cpu_only = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(8, 11)]

    assert estimate(combined[:4]).regime is WorkloadRegime.TRANSIENT_CPU_GPU
    assert estimate(combined).regime is WorkloadRegime.SUSTAINED_CPU_GPU
    assert estimate(combined + cpu_only).regime is WorkloadRegime.SUSTAINED_CPU


def test_short_combined_burst_can_become_single_axis_transient() -> None:
    combined = [snapshot(second, cpu_w=90.0, gpu_w=180.0) for second in range(4)]
    cpu_only = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(4, 7)]

    assert estimate(combined).regime is WorkloadRegime.TRANSIENT_CPU_GPU
    assert estimate(combined + cpu_only).regime is WorkloadRegime.TRANSIENT_CPU


def test_finished_burst_enters_cooldown_then_idle_without_predicting_its_future() -> None:
    burst = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(4)]
    cooling = [snapshot(second, cpu_w=10.0, gpu_w=20.0) for second in range(4, 9)]

    assert estimate(burst).regime is WorkloadRegime.TRANSIENT_CPU
    assert estimate(burst + cooling[:3]).regime is WorkloadRegime.COOLDOWN
    assert estimate(burst + cooling).regime is WorkloadRegime.IDLE


def test_deadband_hysteresis_does_not_flip_an_active_axis_to_idle() -> None:
    active = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(4)]
    deadband = [snapshot(second, cpu_w=45.0, gpu_w=20.0) for second in range(4, 6)]

    result = estimate(active + deadband)

    assert result.regime is WorkloadRegime.TRANSIENT_CPU
    assert result.reason is RegimeReason.OBSERVED_HISTORY


def test_unconfirmed_second_axis_spike_does_not_reset_sustained_cpu_age() -> None:
    cpu_load = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(8)]
    gpu_spike = snapshot(8, cpu_w=90.0, gpu_w=180.0)
    cpu_again = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(9, 12)]

    assert estimate(cpu_load).regime is WorkloadRegime.SUSTAINED_CPU
    assert estimate([*cpu_load, gpu_spike]).regime is WorkloadRegime.SUSTAINED_CPU
    assert all(
        estimate([*cpu_load, gpu_spike, *cpu_again[:end]]).regime is WorkloadRegime.SUSTAINED_CPU
        for end in range(1, len(cpu_again) + 1)
    )


def test_unconfirmed_idle_dip_does_not_reset_sustained_cpu_age() -> None:
    cpu_load = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(8)]
    idle_dip = snapshot(8, cpu_w=10.0, gpu_w=20.0)
    cpu_again = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(9, 12)]

    assert estimate([*cpu_load, idle_dip]).regime is WorkloadRegime.SUSTAINED_CPU
    assert all(
        estimate([*cpu_load, idle_dip, *cpu_again[:end]]).regime is WorkloadRegime.SUSTAINED_CPU
        for end in range(1, len(cpu_again) + 1)
    )


def test_gap_resets_history_and_requires_a_new_contiguous_observation() -> None:
    old = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(4)]
    after_gap = snapshot(6, cpu_w=90.0, gpu_w=20.0)

    result = estimate([*old, after_gap])

    assert result.regime is WorkloadRegime.UNKNOWN
    assert result.evidence.observed_window_ms == 0

    recovered = [
        *old,
        after_gap,
        snapshot(7, cpu_w=90.0, gpu_w=20.0),
        snapshot(8, cpu_w=90.0, gpu_w=20.0),
        snapshot(9, cpu_w=90.0, gpu_w=20.0),
    ]
    assert estimate(recovered).regime is WorkloadRegime.TRANSIENT_CPU


def test_missing_and_stale_inputs_recover_only_after_a_new_contiguous_history() -> None:
    missing = [
        snapshot(0, cpu_w=10.0, gpu_w=20.0),
        snapshot(1, cpu_w=10.0, gpu_w=None),
    ]
    recovered = [
        *missing,
        *(snapshot(second, cpu_w=10.0, gpu_w=20.0) for second in range(2, 6)),
    ]
    stale = snapshot(
        6,
        cpu_w=10.0,
        gpu_w=20.0,
        gpu_quality=Quality.STALE,
    )

    assert estimate(recovered).regime is WorkloadRegime.IDLE
    assert estimate([*recovered, stale]).regime is WorkloadRegime.UNKNOWN


def test_threshold_and_gap_boundaries_are_inclusive() -> None:
    exactly_idle = [snapshot(second, cpu_w=30.0, gpu_w=40.0) for second in range(4)]
    exactly_active = [snapshot(second, cpu_w=60.0, gpu_w=40.0) for second in range(4)]
    gap_at_limit = [
        snapshot(0, cpu_w=30.0, gpu_w=40.0),
        snapshot(1, cpu_w=30.0, gpu_w=40.0),
        snapshot(2, cpu_w=30.0, gpu_w=40.0),
        snapshot(3, cpu_w=30.0, gpu_w=40.0),
    ]

    assert estimate(exactly_idle).regime is WorkloadRegime.IDLE
    assert estimate(exactly_active).regime is WorkloadRegime.TRANSIENT_CPU
    assert estimate(gap_at_limit).regime is WorkloadRegime.IDLE


def test_same_mock_replay_and_clock_produce_the_same_transition() -> None:
    history = [snapshot(second, cpu_w=10.0, gpu_w=180.0) for second in range(8)]
    first_clock = SimulatedClock(history[-1].ts_ms)
    second_clock = SimulatedClock(history[-1].ts_ms)

    first = WorkloadRegimeEstimator(
        config(), catalog(), first_clock, tick_period_ms=TICK_MS
    ).estimate(history)
    second = WorkloadRegimeEstimator(
        config(), catalog(), second_clock, tick_period_ms=TICK_MS
    ).estimate(tuple(history))
    first_transitions = [
        WorkloadRegimeEstimator(config(), catalog(), first_clock, tick_period_ms=TICK_MS)
        .estimate(history[:end])
        .regime
        for end in range(1, len(history) + 1)
    ]
    second_transitions = [
        WorkloadRegimeEstimator(config(), catalog(), second_clock, tick_period_ms=TICK_MS)
        .estimate(history[:end])
        .regime
        for end in range(1, len(history) + 1)
    ]

    assert first == second
    assert first_transitions == second_transitions
    assert first.computed_at_ms == history[-1].ts_ms
    assert first.trace_fields() == {
        "workload_regime": WorkloadRegime.SUSTAINED_GPU,
        "regime_confidence": 0.7,
    }


def test_wall_clock_is_only_recorded_and_never_used_for_elapsed_time() -> None:
    history = [snapshot(second, cpu_w=10.0, gpu_w=20.0) for second in range(4)]
    clock = SimulatedClock(BASE_TS_MS - 1)

    result = WorkloadRegimeEstimator(config(), catalog(), clock, tick_period_ms=TICK_MS).estimate(
        history
    )

    assert result.regime is WorkloadRegime.IDLE
    assert result.computed_at_ms == BASE_TS_MS - 1


def test_out_of_order_monotonic_history_is_rejected() -> None:
    history = [
        snapshot(1, cpu_w=10.0, gpu_w=20.0),
        snapshot(0, cpu_w=10.0, gpu_w=20.0),
    ]
    with pytest.raises(ValueError, match="monotonic_ms"):
        WorkloadRegimeEstimator(
            config(), catalog(), SimulatedClock(BASE_TS_MS + 1_000), tick_period_ms=TICK_MS
        ).estimate(history)


def test_power_metrics_must_be_distinct_known_watt_signals() -> None:
    with pytest.raises(ValueError, match=r"CPU workload Power metric.*電力\(W\)"):
        WorkloadRegimeEstimator(
            config(),
            catalog(cpu_unit="C"),
            SimulatedClock(BASE_TS_MS),
            tick_period_ms=TICK_MS,
        )

    missing_cpu = MetricCatalog(metrics={GPU_METRIC: MetricMeta(unit="W", label="GPU power")})
    with pytest.raises(ValueError, match=r"CPU workload Power metric.*unit=None"):
        WorkloadRegimeEstimator(
            config(),
            missing_cpu,
            SimulatedClock(BASE_TS_MS),
            tick_period_ms=TICK_MS,
        )


@pytest.mark.parametrize(
    ("crossing_cpu_w", "latched"),
    [
        (90.0, WorkloadRegime.SUSTAINED_CPU),
        (10.0, WorkloadRegime.IDLE),
    ],
)
def test_schmitt_latch_survives_deadband_longer_than_history_window(
    crossing_cpu_w: float, latched: WorkloadRegime
) -> None:
    crossing = [snapshot(second, cpu_w=crossing_cpu_w, gpu_w=20.0) for second in range(2)]
    # history_window_ms=30s を超えて deadband に留まり、閾値を跨いだ sample は窓から落ちる。
    deadband = [snapshot(second, cpu_w=45.0, gpu_w=20.0) for second in range(2, 45)]

    result = estimate(crossing + deadband)

    assert result.regime is latched
    assert result.reason is RegimeReason.OBSERVED_HISTORY
    assert result.confidence == pytest.approx(1.0)


def test_latch_is_not_carried_across_a_gap_before_the_history_window() -> None:
    crossing = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(2)]
    # 5s の gap（閾値 1.5 tick = 1500 ms 超）の後は、跨いだ latch を引き継がない。
    deadband = [snapshot(second, cpu_w=45.0, gpu_w=20.0) for second in range(7, 50)]

    result = estimate(crossing + deadband)

    assert result.regime is WorkloadRegime.UNKNOWN
    assert result.reason is RegimeReason.AMBIGUOUS_POWER


def test_confirmed_regime_survives_short_spikes_longer_than_history_window() -> None:
    cpu_load = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(8)]
    # minimum_transition_ms=1s 未満で終わる1 tick の GPU spike を history_window_ms=30s より
    # 長く繰り返す。確定済み Regime・候補・active 継続時間を窓で失わないこと。
    spikes = [
        snapshot(second, cpu_w=90.0, gpu_w=180.0 if second % 2 else 20.0) for second in range(8, 50)
    ]

    assert estimate(cpu_load).regime is WorkloadRegime.SUSTAINED_CPU
    assert all(
        estimate([*cpu_load, *spikes[:end]]).regime is WorkloadRegime.SUSTAINED_CPU
        for end in range(1, len(spikes) + 1)
    )


def step_all(
    history: list[ControlStateSnapshot], regime_config: WorkloadRegimeConfig | None = None
) -> list[WorkloadRegimeEstimate]:
    estimator = WorkloadRegimeEstimator(
        regime_config or config(),
        catalog(),
        SimulatedClock(BASE_TS_MS),
        tick_period_ms=TICK_MS,
    )
    state = estimator.initial_state()
    results = []
    for item in history:
        state, result = estimator.step(state, item)
        results.append(result)
    return results


def random_history(length: int, seed: int) -> list[ControlStateSnapshot]:
    """負荷・deadband・欠測・gap を混ぜた決定論的な長い系列。"""
    rng = random.Random(seed)
    levels_cpu = (10.0, 45.0, 90.0)
    levels_gpu = (20.0, 70.0, 180.0)
    history: list[ControlStateSnapshot] = []
    # gap は比から求める（0193 §2.4）。閾値をちょうど 1 ms 超える間隔にする
    gap_ms = regime_gap_threshold_ms(config().max_snapshot_gap_ticks, TICK_MS) + 1
    mono_ms = 0
    cpu_w, gpu_w = levels_cpu[0], levels_gpu[0]
    while len(history) < length:
        if rng.random() < 0.08:
            cpu_w = rng.choice(levels_cpu)
        if rng.random() < 0.08:
            gpu_w = rng.choice(levels_gpu)
        roll = rng.random()
        if roll < 0.005:
            mono_ms += gap_ms - TICK_MS  # 閾値を超える gap
        tick = len(history)
        if roll > 0.995:
            history.append(snapshot(tick, cpu_w=cpu_w, gpu_w=None, monotonic_ms=mono_ms))
        elif rng.random() < 0.1:
            # 1 tick だけの spike（minimum_transition_ms 未満）
            history.append(snapshot(tick, cpu_w=cpu_w, gpu_w=levels_gpu[2], monotonic_ms=mono_ms))
        else:
            history.append(snapshot(tick, cpu_w=cpu_w, gpu_w=gpu_w, monotonic_ms=mono_ms))
        mono_ms += TICK_MS
    return history


def test_incremental_steps_equal_folding_the_whole_history() -> None:
    history = random_history(3_000, seed=87)
    estimator = WorkloadRegimeEstimator(
        config(), catalog(), SimulatedClock(BASE_TS_MS), tick_period_ms=TICK_MS
    )
    stepped = step_all(history)

    for end in range(0, len(history), 97):
        assert stepped[end] == estimator.estimate(history[: end + 1])
    assert stepped[-1] == estimator.estimate(history)
    assert {result.regime for result in stepped} >= {
        WorkloadRegime.UNKNOWN,
        WorkloadRegime.IDLE,
        WorkloadRegime.COOLDOWN,
        WorkloadRegime.SUSTAINED_CPU,
    }


def test_checkpoint_size_is_bounded_by_the_smoothing_window() -> None:
    wide = config().model_copy(update={"activity_window_ms": 3_000})
    estimator = WorkloadRegimeEstimator(
        wide, catalog(), SimulatedClock(BASE_TS_MS), tick_period_ms=TICK_MS
    )
    state = estimator.initial_state()
    longest = 0
    for second in range(10_000):
        cpu_w = 90.0 if (second // 500) % 2 else 10.0
        state, _ = estimator.step(state, snapshot(second, cpu_w=cpu_w, gpu_w=20.0))
        longest = max(longest, len(state.cpu.samples), len(state.gpu.samples))

    # 1s 周期で activity_window_ms=3s なら窓内は最大4 sample。稼働時間では増えない。
    assert longest == 4
    assert all(sample[0] >= 9_999_000 - 3_000 for sample in state.cpu.samples)


def test_step_rejects_out_of_order_snapshots() -> None:
    estimator = WorkloadRegimeEstimator(
        config(), catalog(), SimulatedClock(BASE_TS_MS), tick_period_ms=TICK_MS
    )
    state, _ = estimator.step(estimator.initial_state(), snapshot(5, cpu_w=10.0, gpu_w=20.0))

    with pytest.raises(ValueError, match="monotonic_ms"):
        estimator.step(state, snapshot(5, cpu_w=10.0, gpu_w=20.0))


def test_latch_published_and_cooldown_survive_past_the_window_when_stepping() -> None:
    crossing = [snapshot(second, cpu_w=90.0, gpu_w=20.0) for second in range(8)]
    # history_window_ms=30s より長い deadband と 1 tick の GPU spike。
    held = [
        snapshot(second, cpu_w=45.0, gpu_w=180.0 if second % 2 else 20.0) for second in range(8, 60)
    ]
    released = [snapshot(second, cpu_w=10.0, gpu_w=20.0) for second in range(60, 66)]

    results = step_all(crossing + held + released)

    assert results[7].regime is WorkloadRegime.SUSTAINED_CPU
    assert all(result.regime is WorkloadRegime.SUSTAINED_CPU for result in results[8:60])
    assert results[60 + 2].regime is WorkloadRegime.COOLDOWN
    assert results[-1].regime is WorkloadRegime.IDLE


# --- 決定記録 0193: snapshot の間隔を tick_ms の比で判定する -------------------------------


def series_from_intervals(
    intervals_ms: list[int], *, cpu_w: float = 90.0, gpu_w: float = 20.0
) -> list[ControlStateSnapshot]:
    """先頭を 0 ms とし、与えた間隔で並べた同じ負荷の snapshot 列。"""
    mono_ms = 0
    history = [snapshot(0, cpu_w=cpu_w, gpu_w=gpu_w, monotonic_ms=mono_ms)]
    for index, interval in enumerate(intervals_ms, start=1):
        mono_ms += interval
        history.append(snapshot(index, cpu_w=cpu_w, gpu_w=gpu_w, monotonic_ms=mono_ms))
    return history


def reset_count(results: list[WorkloadRegimeEstimate]) -> int:
    """推定器が初期化された回数（観測窓が 0 に戻った回数。先頭の 1 件は数えない）。"""
    return sum(1 for result in results[1:] if result.evidence.observed_window_ms == 0)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_jitter_between_999_and_1001_ms_never_resets_and_reaches_sustained(seed: int) -> None:
    rng = random.Random(seed)
    # fand の起床の遅れと ms への切り捨てで、隣り合う tick の差は 999 / 1000 / 1001 ms に揺れる
    intervals = [rng.choice((999, 1_001)) for _ in range(120)]
    intervals[:6] = [999, 1_001, 1_001, 999, 1_001, 999]  # 交互も必ず含める
    results = step_all(series_from_intervals(intervals))

    assert reset_count(results) == 0
    assert results[-1].regime is WorkloadRegime.SUSTAINED_CPU
    assert results[-1].confidence == pytest.approx(1.0)


def test_consecutive_1001_ms_intervals_do_not_reset() -> None:
    # 閾値と tick の周期が同じ値だった旧設定（1000 / 1000）で初期化していた場合の回帰
    results = step_all(series_from_intervals([1_001] * 60))

    assert reset_count(results) == 0
    assert results[-1].regime is WorkloadRegime.SUSTAINED_CPU
    assert results[-1].confidence == pytest.approx(1.0)


@pytest.mark.parametrize("interval_ms", [1_499, 1_500])
def test_intervals_up_to_the_threshold_are_carried(interval_ms: int) -> None:
    # 閾値は floor(1.5 * 1000) = 1500 ms。比較は `>` なので 1500 ちょうどは引き継ぐ
    before = series_from_intervals([1_000] * 10)
    after_ms = before[-1].monotonic_ms + interval_ms
    results = step_all([*before, snapshot(11, cpu_w=90.0, gpu_w=20.0, monotonic_ms=after_ms)])

    assert results[-1].evidence.observed_window_ms > 0
    assert results[-2].regime is WorkloadRegime.SUSTAINED_CPU
    assert results[-1].regime is WorkloadRegime.SUSTAINED_CPU


@pytest.mark.parametrize("interval_ms", [1_501, 1_999, 2_000, 2_001, 5_000])
def test_intervals_beyond_the_threshold_reset_the_estimator(interval_ms: int) -> None:
    before = series_from_intervals([1_000] * 10)
    after_ms = before[-1].monotonic_ms + interval_ms
    results = step_all([*before, snapshot(11, cpu_w=90.0, gpu_w=20.0, monotonic_ms=after_ms)])

    assert results[-2].regime is WorkloadRegime.SUSTAINED_CPU
    assert results[-1].evidence.observed_window_ms == 0
    assert results[-1].regime is WorkloadRegime.UNKNOWN
    assert results[-1].confidence == 0.0


def test_latch_is_not_carried_across_a_multi_tick_gap_with_the_ratio_setting() -> None:
    crossing = series_from_intervals([1_000])
    # 5000 ms（数 tick の欠け）の後は deadband で latch を引き継がない
    start = crossing[-1].monotonic_ms + 5_000
    deadband = [
        snapshot(index, cpu_w=45.0, gpu_w=20.0, monotonic_ms=start + offset * 1_000)
        for index, offset in enumerate(range(43), start=2)
    ]
    result = step_all(crossing + deadband)[-1]

    assert result.regime is WorkloadRegime.UNKNOWN
    assert result.reason is RegimeReason.AMBIGUOUS_POWER


@pytest.mark.parametrize(
    ("tick_ms", "ratio", "threshold_ms"),
    [
        (500, 1.5, 750),
        (1_000, 1.25, 1_250),
        (1_000, 1.5, 1_500),
        (333, 1.5, 499),  # 499.5 の端数は切り捨てる
        (100, 1.15, 115),  # 2 進の積（114.999…）でなく、書いた 10 進の値で切り捨てる
    ],
)
def test_threshold_is_the_floor_of_ratio_times_tick(
    tick_ms: int, ratio: float, threshold_ms: int
) -> None:
    regime_config = config().model_copy(update={"max_snapshot_gap_ticks": ratio})
    estimator = WorkloadRegimeEstimator(
        regime_config, catalog(), SimulatedClock(BASE_TS_MS), tick_period_ms=tick_ms
    )

    assert regime_gap_threshold_ms(ratio, tick_ms) == threshold_ms
    assert estimator.max_snapshot_gap_ms == threshold_ms

    first = snapshot(0, cpu_w=10.0, gpu_w=20.0, monotonic_ms=0)
    state, _ = estimator.step(estimator.initial_state(), first)
    _, carried = estimator.step(
        state, snapshot(1, cpu_w=10.0, gpu_w=20.0, monotonic_ms=threshold_ms)
    )
    _, reset = estimator.step(
        state, snapshot(1, cpu_w=10.0, gpu_w=20.0, monotonic_ms=threshold_ms + 1)
    )
    assert carried.evidence.observed_window_ms == threshold_ms
    assert reset.evidence.observed_window_ms == 0


@pytest.mark.parametrize("tick_ms", [0, -1000, True, 1000.0])
def test_tick_period_must_be_a_positive_integer(tick_ms: object) -> None:
    with pytest.raises((TypeError, ValueError), match="tick_period_ms"):
        WorkloadRegimeEstimator(
            config(),
            catalog(),
            SimulatedClock(BASE_TS_MS),
            tick_period_ms=tick_ms,  # type: ignore[arg-type]
        )


def test_tick_period_is_keyword_only_and_required() -> None:
    positional: object = WorkloadRegimeEstimator
    with pytest.raises(TypeError):
        positional(config(), catalog(), SimulatedClock(BASE_TS_MS), TICK_MS)  # type: ignore[operator]
    with pytest.raises(TypeError):
        positional(config(), catalog(), SimulatedClock(BASE_TS_MS))  # type: ignore[operator]
