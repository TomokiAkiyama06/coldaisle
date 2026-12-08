"""#74 Control Engine / daemon の不変条件。

**不変条件を先に書き、1つずつ破ろうとする test を置く。**

1. 1 tick が使う State Snapshot は1つだけで、層をまたいでも読み直さない
2. tick を重ねない
3. 起動・再起動は必ず `STARTUP` の全 zone Max から始まる（危険な低回転で固定されない）
4. 再起動でモードは `AUTO` に戻り、`MANUAL` の低い値を持ち越さない
5. 上位層は PWM を表現できない（型に `pwm` が無く、余分なキーを拒む）
6. どの mode でも Critical Safety の floor と Reactive Guard を迂回できない
7. Top は CPU cooling floor を必ず守る（`CALIBRATION` でも外れない）
8. `MAX` はすべてに勝ち、requested では表さない
9. 上げる速さは制限せず、下げる速さだけを制限する
10. Guard / Fallback / Gate の例外は握りつぶさず fault へ翻訳する
11. Critical Safety と合成の例外は**捕まえない**
12. tick の締め切り超過を検出し、連続したら安全側へ縮退する
13. Telemetry の新しさは loop 自身の単調時計で、`ts_ms` の変化から数える
14. worker 結果の受信時刻は**初めて見た tick**に押し、毎 tick 更新しない
15. 締め切りを過ぎた tick では ML を通さない（安全側が I/O を待たない）
16. Supervisor / worker が止まっても Baseline で運転を続ける
17. Front / Rear / Top を独立に動かせる
18. 同じ入力・同じ時計・同じ設定なら decision trace が再現する
19. #103 で検証できた設定だけが active になる
20. 遅れた tick を後から取り戻して連続実行しない
21. heartbeat は書き込みと検証の直後に出し、記録や降格の I/O で遅らせない
22. 完了しなかった tick は heartbeat を出さない（deadman が効く）
23. 外部の deadman が無いことを黙って no-op にしない
24. deadman の有無は `WATCHDOG_USEC` で決め、通知先の存在を証拠にしない
25. decision trace の保存は heartbeat の間隔を食いつぶせない（待ちに上限がある）
26. 起動時の失敗を**別の種類**として報告しない（設定不正と環境の失敗を混ぜない）
27. worker の結果は、**この process が出した snapshot**に紐づくものだけを受け取る
28. 降格の書き残しは無期限に待たず、失敗が見える
29. Guard の介入の開始と解除は、理由とともに構造化ログへ残る（解除の理由を落とさない）
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from coldaisle import logs
from coldaisle.clock import ManualMonotonicClock, SimulatedClock
from coldaisle.control.air_balance import AirBalanceConfig
from coldaisle.control.config import ControlConfig, FanPolicyConfig, SafetyConfig
from coldaisle.control.fallback.controller import FallbackController
from coldaisle.control.fallback.gate import ControllerGate, LearnedControlStatus, SnapshotStatus
from coldaisle.control.hardware.simulated import SimulatedFanBackend, SimulatedFaultPlan
from coldaisle.control.learned_handoff import CalibrationUnavailableCode, UnavailableCalibration
from coldaisle.control.logging import ControlTraceLogger
from coldaisle.control.loop import (
    ControlLoop,
    ControlLoopBusyError,
    ModeCommand,
    StaticAuthority,
    TelemetrySample,
    build_input_contract,
)
from coldaisle.control.model_registry import ArtifactKind, ModelRegistry
from coldaisle.control.reactive.guard import ReactiveGuard, ReactiveGuardDecision
from coldaisle.control.safety.critical import (
    CriticalSafety,
    DemandComposer,
    create_control_runtime_binding,
)
from coldaisle.control.schema import (
    REGISTRY_ARTIFACT_KINDS,
    SCHEMA_VERSION,
    BoundBy,
    ControllerKind,
    ControlTick,
    FaultCode,
    GuardThresholdProfile,
    OperatingMode,
    PerZone,
    Reason,
    RegistryProvenance,
    SafetyState,
    TelemetryHealth,
    Zone,
    ZoneRequest,
    registry_reason_sha256,
)
from coldaisle.control.shadow.record import ShadowRecorder
from coldaisle.control.state import (
    ControlStateEstimator,
    ControlStateSnapshot,
    TelemetryImportance,
)
from coldaisle.control.supervisor.policy import SupervisorCoordinator
from coldaisle.control.supervisor.regime import WorkloadRegimeEstimator
from coldaisle.control_daemon import (
    EXIT_ACTUATION_NOT_APPROVED,
    EXIT_HARDWARE_CONFIG_INVALID,
    EXIT_STARTUP_ENVIRONMENT,
    EXIT_WATCHDOG_UNAVAILABLE,
    NOTIFY_SOCKET_ENV,
    WATCHDOG_DATAGRAM,
    WATCHDOG_PID_ENV,
    WATCHDOG_USEC_ENV,
    ActuationNotApprovedError,
    Config,
    ControlConfigInvalidError,
    ControlDaemon,
    ControlStats,
    StartupEnvironmentError,
    StoreTelemetrySource,
    SystemdWatchdog,
    UnsupervisedWatchdog,
    WatchdogNotifyIoError,
    WatchdogUnavailableError,
    build,
    create_watchdog,
    heartbeat_interval_ms,
    main,
    run_config_invalid_max,
)
from coldaisle.metrics import MetricCatalog
from coldaisle.store import SqliteStore
from coldaisle.store.models import Quality
from conftest import TEST_EPOCH_MS
from test_control_config import valid_documents, write_documents
from test_control_schema import TRACE_RUN_ID
from test_model_registry import (
    COMPATIBILITY as REGISTRY_COMPATIBILITY,
)
from test_model_registry import (
    LIMITS,
    NOW_MS,
    promote,
    register_and_validate,
    rollback_approval,
)
from test_model_registry import (
    metadata as registry_metadata,
)
from test_simulated_fan_backend import hardware_config

CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
METRICS_PATH = CONFIG_DIR / "metrics.yaml"
METRIC_CATALOG_SHA256 = hashlib.sha256(METRICS_PATH.read_bytes()).hexdigest()
"""fand が `config/metrics.yaml` から作る frame の `metric_catalog_sha256`（0107 §2.6）。"""

READINGS = {
    "cpu.package": 50.0,
    "gpu.0.core": 55.0,
    "gpu.0.hotspot": 65.0,
    "power.cpu.package": 80.0,
    "power.gpu.0": 200.0,
    "air.front_intake": 25.0,
    "air.gpu_intake": 27.0,
    "air.gpu_exhaust": 35.0,
    "air.top_exhaust": 33.0,
    "air.rear_exhaust": 32.0,
    "air.room": 24.0,
}
"""Guard が発火しない、落ち着いた運転の値。閾値との関係は test 側で崩す。"""


# ----------------------------------------------------------------- 足場


@pytest.fixture(scope="session")
def catalog() -> MetricCatalog:
    """**本番と同じ Metric Catalog** を読む。"""
    return MetricCatalog.from_yaml(METRICS_PATH)


def control_config(
    *,
    safety: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
    air_balance: dict[str, Any] | None = None,
    confirmed_hardware: bool = True,
) -> ControlConfig:
    """検証済みの ControlConfig。hardware は実機の識別子を含まない測定済み設定を使う。

    ``air_balance`` を省くとリポジトリの未校正の雛形（Air Balance は無効）を使う。
    """
    documents = valid_documents()
    safety_document = documents["safety.yaml"] | (safety or {})
    policy_document = documents["fan-policy.yaml"] | (policy or {})
    air_balance_document = air_balance if air_balance is not None else documents["air-balance.yaml"]
    sources = _sources(safety_document, policy_document, air_balance_document)
    return ControlConfig(
        fan_hardware=hardware_config(confirmed=confirmed_hardware),
        safety=SafetyConfig.model_validate(safety_document),
        policy=FanPolicyConfig.model_validate(policy_document),
        air_balance=AirBalanceConfig.model_validate(air_balance_document),
        sources=sources,
    )


T_SENSOR_METRIC = "board.connector_12v2x6"
"""本番の Metric Catalog に温度(C)で載っている、T_SENSOR 有効化の試験用 metric。"""


def confirmed_safety_document() -> dict[str, Any]:
    """暫定値を1つも含まず、T_SENSOR を有効にした safety.yaml（#78 の空の前提の試験用）。

    値は既定の試験用設定のまま status だけを confirmed にする。実機の承認記録ではない。
    """

    def confirm(node: Any) -> Any:
        if isinstance(node, dict):
            if node.get("status") == "provisional":
                return {**node, "status": "confirmed", "basis": "test fixture"}
            return {key: confirm(item) for key, item in node.items()}
        if isinstance(node, list):
            return [confirm(item) for item in node]
        return node

    document: dict[str, Any] = confirm(valid_documents()["safety.yaml"])
    document["telemetry"]["t_sensor"] = {
        "enabled": {"value": True, "status": "confirmed", "basis": "test fixture"},
        "stale_after_ms": {"value": 1_000, "status": "confirmed", "basis": "test fixture"},
        "absolute_ceiling_c": {"value": 80.0, "status": "confirmed", "basis": "test fixture"},
    }
    return document


def _sources(
    safety_document: dict[str, Any],
    policy_document: dict[str, Any],
    air_balance_document: dict[str, Any],
) -> Any:
    from hashlib import sha256

    from coldaisle.control.config import ConfigSource, ConfigSources

    def digest(document: dict[str, Any]) -> str:
        return sha256(yaml.safe_dump(document, sort_keys=True).encode("utf-8")).hexdigest()

    return ConfigSources(
        fan_hardware=ConfigSource(name="fan-hardware.yaml", schema_version=2, sha256="0" * 64),
        safety=ConfigSource(
            name="safety.yaml",
            schema_version=int(safety_document["schema_version"]),
            sha256=digest(safety_document),
        ),
        policy=ConfigSource(
            name="fan-policy.yaml",
            schema_version=int(policy_document["schema_version"]),
            sha256=digest(policy_document),
        ),
        air_balance=ConfigSource(
            name="air-balance.yaml",
            schema_version=int(air_balance_document["schema_version"]),
            sha256=digest(air_balance_document),
        ),
    )


@dataclass
class FakeTelemetry:
    """収集層の代わり。**`source_ts_ms` を止めれば、そのまま stale になる。**"""

    clock: SimulatedClock
    monotonic: ManualMonotonicClock
    values: dict[str, float] = field(default_factory=lambda: dict(READINGS))
    frozen_ts_ms: int | None = None
    frozen_metric_ts_ms: dict[str, int] = field(default_factory=dict)
    error: Exception | None = None
    cost_ms: int = 0
    reads: int = 0

    def read(self) -> tuple[TelemetrySample, ...]:
        self.reads += 1
        if self.cost_ms:
            self.monotonic.advance_ms(self.cost_ms)
        if self.error is not None:
            raise self.error
        ts_ms = self.clock.now_ms() if self.frozen_ts_ms is None else self.frozen_ts_ms
        return tuple(
            TelemetrySample(
                metric=metric,
                value=value,
                quality=Quality.OK,
                source_ts_ms=self.frozen_metric_ts_ms.get(metric, ts_ms),
            )
            for metric, value in sorted(self.values.items())
        )


@dataclass
class MutableMode:
    """人がいつでも変えられる運転モードの入口の代わり。"""

    command: ModeCommand = field(default_factory=ModeCommand)
    error: Exception | None = None

    def current(self) -> ModeCommand:
        if self.error is not None:
            raise self.error
        return self.command


@dataclass
class RecordingTrace:
    """decision trace の保存先。**制御の経路には触れない。**"""

    rows: list[str] = field(default_factory=list)
    error: Exception | None = None
    order: list[str] = field(default_factory=list)

    def record_control_trace(
        self, *, ts_ms: int, tick_id: int, schema_version: int, trace_json: str
    ) -> bool:
        self.order.append("trace")
        if self.error is not None:
            raise self.error
        self.rows.append(trace_json)
        return True


@dataclass
class RecordingWatchdog:
    """heartbeat の回数・時刻・tick の中での順番を記録する deadman。"""

    order: list[str] = field(default_factory=list)
    monotonic: ManualMonotonicClock | None = None
    beats: int = 0
    beats_at: list[int] = field(default_factory=list)
    error: Exception | None = None

    def notify(self) -> None:
        self.order.append("watchdog")
        self.beats += 1
        if self.monotonic is not None:
            self.beats_at.append(self.monotonic.monotonic_ms())
        if self.error is not None:
            raise self.error


@dataclass
class RecordingAuthority:
    """#92 の runtime の代わり。**journal の書き出しは I/O** なので順番を見る。"""

    inner: StaticAuthority
    order: list[str]

    def current_stage(self):  # type: ignore[no-untyped-def]
        return self.inner.current_stage()

    def observe(self, **kwargs: Any) -> None:
        self.order.append("authority")

    def apply_lowering(self, **kwargs: Any) -> bool:
        return self.inner.apply_lowering(**kwargs)

    def maintain(self) -> None:
        self.order.append("authority_maintain")

    def trace_record(self, *, command_id: int | None) -> Any:
        return self.inner.trace_record(command_id=command_id)


@dataclass(frozen=True)
class StubProposalOrigin:
    """worker が読んだ snapshot（`ControllerProposal.seq` / `computed_at_ms` と同じ）。"""

    seq: int
    computed_at_ms: int


@dataclass
class StubWorkerResult:
    """worker 結果の代わり。loop が使うのは識別子と `to_status` だけである。"""

    digest: str = "a" * 64
    proposal: Any = None
    """この結果が読んだ snapshot（`seq` / `computed_at_ms`）。None は worker の失敗。"""
    seen_received_ms: list[int] = field(default_factory=list)
    seen_source_ms: list[int | None] = field(default_factory=list)
    seen_deadline_exceeded: list[bool] = field(default_factory=list)
    seen_snapshot_status: list[SnapshotStatus] = field(default_factory=list)

    def result_digest(self) -> str:
        return self.digest

    def to_status(
        self,
        *,
        received_at_mono_ms: int,
        source_snapshot_mono_ms: int | None,
        snapshot_status: SnapshotStatus = SnapshotStatus.AVAILABLE,
        supervisor_available: bool = True,
        control_deadline_exceeded: bool = False,
    ) -> LearnedControlStatus:
        self.seen_received_ms.append(received_at_mono_ms)
        self.seen_source_ms.append(source_snapshot_mono_ms)
        self.seen_deadline_exceeded.append(control_deadline_exceeded)
        self.seen_snapshot_status.append(snapshot_status)
        return LearnedControlStatus(
            supervisor_available=supervisor_available,
            control_deadline_exceeded=control_deadline_exceeded,
            snapshot_status=snapshot_status,
        )


@dataclass
class StubWorkerSource:
    result: Any = None
    error: Exception | None = None

    def poll(self) -> Any:
        if self.error is not None:
            raise self.error
        return self.result


class Harness:
    """1つの ControlLoop と、それを進める時計・入力をまとめた足場。"""

    def __init__(
        self,
        catalog: MetricCatalog,
        *,
        config: ControlConfig | None = None,
        with_supervisor: bool = True,
        with_trace: bool = True,
        fault_plan: SimulatedFaultPlan | None = None,
        learned_source: Any = None,
        learned_health: Any = None,
        learned_sink: Any = None,
        learned_calibration: Any = None,
        learned_hint_certification: Any = None,
        watchdog: Any = None,
        authority: Any = None,
        guard: Any = None,
        fallback: Any = None,
        gate: Any = None,
        safety: Any = None,
        composer: Any = None,
        backend: Any = None,
        t_sensor_metric: str | None = None,
        registry: RegistryProvenance | None = None,
        admin_mode: Any = None,
        air_balance_coordinator: Any = None,
        rl_supervisor_source: Any = None,
        expected_rl_identity: Any = None,
        workload_hint_factory: Any = None,
    ) -> None:
        self.config = config if config is not None else control_config()
        self.clock = SimulatedClock(TEST_EPOCH_MS)
        self.monotonic = ManualMonotonicClock(0)
        self.telemetry = FakeTelemetry(self.clock, self.monotonic)
        self.mode = MutableMode()
        self.order: list[str] = []
        self.watchdog = watchdog or RecordingWatchdog(self.order, monotonic=self.monotonic)
        self.trace = RecordingTrace(order=self.order)
        self.contract = build_input_contract(self.config, catalog, t_sensor_metric=t_sensor_metric)
        binding = create_control_runtime_binding(self.config)
        self.backend = backend or SimulatedFanBackend(
            config=self.config.fan_hardware,
            runtime_binding=binding,
            fault_plan=fault_plan or SimulatedFaultPlan(),
        )
        self.authority = StaticAuthority()
        self.loop = ControlLoop(
            config=self.config,
            estimator=ControlStateEstimator(self.contract, catalog),
            fallback=fallback or FallbackController(self.config.policy, catalog),
            gate=gate
            or ControllerGate(
                self.config.policy,
                expected_model_version="thermal-vtest",
                # Learned MPC の worker を配線しない構成（#159 / 決定記録 0059 §2.1）。
                expected_artifact_sha256=None,
                authority=self.authority,
            ),
            guard=guard or ReactiveGuard(self.config.policy.reactive_guard, catalog),
            safety=safety
            or CriticalSafety(
                self.config.safety,
                input_contract=self.contract,
                runtime_binding=binding,
                approved_t_sensor_metric=t_sensor_metric,
                metric_catalog=catalog if t_sensor_metric is not None else None,
            ),
            composer=composer or DemandComposer(self.config.safety),
            backend=self.backend,
            telemetry=self.telemetry,
            clock=self.clock,
            monotonic=self.monotonic,
            registry=registry if registry is not None else RegistryProvenance.unbound(),
            # 管理ソケットの受け渡し口と同じ run_id を渡す（決定記録 0133 §2.9 / 0077 §2.3）
            run_id=TRACE_RUN_ID if admin_mode is None else admin_mode.run_id,
            mode_source=self.mode if admin_mode is None else None,
            admin_mode=admin_mode,
            supervisor=(
                SupervisorCoordinator(
                    self.config.policy.supervisor,
                    self.clock,
                    expected_rl_identity=expected_rl_identity,
                )
                if with_supervisor
                else None
            ),
            regime=(
                WorkloadRegimeEstimator(
                    self.config.policy.workload_regime,
                    catalog,
                    self.clock,
                    tick_period_ms=self.config.safety.tick_ms.value,
                )
                if with_supervisor
                else None
            ),
            learned_source=learned_source,
            learned_health=learned_health,
            learned_sink=learned_sink,
            rl_supervisor_source=rl_supervisor_source,
            # frame v3 の欄（決定記録 0101 / 0107）。既定は `--calibration` を省いた起動と同じ
            learned_calibration=(
                None
                if learned_sink is None
                else learned_calibration
                or UnavailableCalibration(reason=CalibrationUnavailableCode.PATH_NOT_GIVEN)
            ),
            metric_catalog_sha256=(None if learned_sink is None else METRIC_CATALOG_SHA256),
            # frame v4 の `hint_certification`（0152 §2.6）。B1 以上の tick でだけ frame に入る
            learned_hint_certification=learned_hint_certification,
            shadow=ShadowRecorder(self.config.policy.shadow),
            trace=ControlTraceLogger(self.trace) if with_trace else None,
            authority=authority or RecordingAuthority(self.authority, self.order),
            watchdog=self.watchdog,
            air_balance_coordinator=air_balance_coordinator,
            # Workload Hint の受け渡し口（#319）。factory は試験の時計を受け取って tracker を返す
            workload_hint=(
                None
                if workload_hint_factory is None
                else workload_hint_factory(self.clock, self.monotonic)
            ),
        )

    def tick(self, *, advance_ms: int | None = None) -> Any:
        """時計を進めてから1 tick 回す。**時計を進めるのは試験側だけ。**"""
        step = self.config.safety.tick_ms.value if advance_ms is None else advance_ms
        self.monotonic.advance_ms(step)
        self.clock.advance_to_ms(self.clock.now_ms() + step)
        return self.loop.tick()

    def run(self, ticks: int) -> list[Any]:
        return [self.tick() for _ in range(ticks)]

    def settle(self) -> Any:
        """`NORMAL` になるまで回す。STARTUP の settle と tach の確認を通す。"""
        result = None
        for _ in range(8):
            result = self.tick()
            if result.tick.state.safety_state is SafetyState.NORMAL:
                return result
        raise AssertionError(f"NORMAL にならなかった: {result.tick.state if result else None}")


def manual(front: float, rear: float, top: float) -> ModeCommand:
    return ModeCommand(
        mode=OperatingMode.MANUAL,
        requested=PerZone[ZoneRequest](
            front=ZoneRequest(demand=front, reason=Reason(code="operator")),
            rear=ZoneRequest(demand=rear, reason=Reason(code="operator")),
            top=ZoneRequest(demand=top, reason=Reason(code="operator")),
        ),
    )


# ------------------------------------------------- 1. 1 tick に snapshot は1つ


def test_invariant_1_one_tick_reads_telemetry_once_and_shares_one_snapshot(catalog) -> None:
    """**1 tick で入力を読み直さない。** 読み直すと層ごとに別の状態を見る。"""
    harness = Harness(catalog)
    harness.tick()

    assert harness.telemetry.reads == 1
    harness.tick()
    assert harness.telemetry.reads == 2


def test_invariant_1_every_layer_receives_the_same_snapshot_object(catalog) -> None:
    """Guard・Fallback・Safety が**同じ object**を受け取る（tick 中に作り直さない）。"""
    seen: list[int] = []

    class SpyGuard(ReactiveGuard):
        def evaluate(self, snapshot):  # type: ignore[no-untyped-def]
            seen.append(id(snapshot))
            return super().evaluate(snapshot)

    class SpyFallback(FallbackController):
        def propose(self, snapshot):  # type: ignore[no-untyped-def]
            seen.append(id(snapshot))
            return super().propose(snapshot)

    class SpySafety(CriticalSafety):
        def evaluate(self, snapshot, **kwargs):  # type: ignore[no-untyped-def]
            seen.append(id(snapshot))
            return super().evaluate(snapshot, **kwargs)

    config = control_config()
    contract = build_input_contract(config, catalog)
    binding = create_control_runtime_binding(config)
    harness = Harness(
        catalog,
        config=config,
        guard=SpyGuard(config.policy.reactive_guard, catalog),
        fallback=SpyFallback(config.policy, catalog),
        safety=SpySafety(config.safety, input_contract=contract, runtime_binding=binding),
        backend=SimulatedFanBackend(config=config.fan_hardware, runtime_binding=binding),
    )
    harness.tick()

    assert len(seen) == 3
    assert len(set(seen)) == 1


# ------------------------------------------------------------- 2. tick を重ねない


def test_invariant_2_a_tick_cannot_start_while_another_tick_is_running(catalog) -> None:
    """**tick の中から tick を呼べない。** 重なると2つの command が同じ Backend へ並ぶ。"""
    harness = Harness(catalog)
    real = harness.loop._backend
    reentered: list[str] = []

    class Reentrant:
        def apply(self, demands):  # type: ignore[no-untyped-def]
            with pytest.raises(ControlLoopBusyError):
                harness.loop.tick()
            reentered.append("refused")
            return real.apply(demands)

    harness.loop._backend = Reentrant()  # type: ignore[assignment]
    result = harness.tick()

    assert reentered == ["refused"]
    # 内側の呼び出しは tick にならない（tick_id も trace も増えない）。
    assert result.tick.tick_id == 0
    assert len(harness.trace.rows) == 1


def test_invariant_2_the_busy_flag_itself_refuses_a_second_tick(catalog) -> None:
    """重なりの判定は flag そのもので閉じる（呼び出し元の作法に頼らない）。"""
    harness = Harness(catalog)
    harness.loop._in_tick = True

    with pytest.raises(ControlLoopBusyError):
        harness.loop.tick()


# ------------------------------------------- 3 / 4. 起動・再起動は Max と AUTO から


def test_invariant_3_the_first_tick_forces_every_zone_to_max(catalog) -> None:
    """制御を取った直後は全 zone Max（0028 §2.5 (d)）。**低い値から始めない。**"""
    harness = Harness(catalog)
    result = harness.tick()

    assert result.tick.state.safety_state is SafetyState.STARTUP
    for zone in Zone:
        demand = result.tick.zones.get(zone).demand
        assert demand.forced_max is True
        assert demand.effective == 1.0
        assert demand.bound_by is BoundBy.FORCED_MAX
    assert result.hardware is not None
    assert all(result.hardware.get(zone).readback.pwm_raw == 255 for zone in Zone)


def test_invariant_3_a_restart_starts_again_from_startup_max_not_from_the_last_demand(
    catalog,
) -> None:
    """**再起動で低い値を引き継がない。** 落ちた瞬間の demand を復元しない。"""
    first = Harness(catalog)
    first.settle()
    first.mode.command = manual(0.0, 0.0, 0.0)
    settled = first.tick()
    assert settled.tick.zones.front.demand.effective < 1.0

    restarted = Harness(catalog)
    result = restarted.tick()

    assert result.tick.state.safety_state is SafetyState.STARTUP
    assert all(result.tick.zones.get(zone).demand.effective == 1.0 for zone in Zone)


def test_invariant_4_a_restart_returns_to_auto(catalog) -> None:
    """再起動後の mode は `AUTO`（0028 §2.5 (a)）。`MANUAL` を持ち越さない。"""
    first = Harness(catalog)
    first.settle()
    first.mode.command = manual(0.1, 0.1, 0.1)
    assert first.tick().tick.state.operating_mode is OperatingMode.MANUAL

    restarted = Harness(catalog)

    assert restarted.tick().tick.state.operating_mode is OperatingMode.AUTO


def test_invariant_4_a_failing_mode_source_keeps_the_previous_mode(catalog) -> None:
    """入口が壊れても**安全でない側へ勝手に戻さない**（`MAX` を解除しない）。"""
    harness = Harness(catalog)
    harness.settle()
    harness.mode.command = ModeCommand(mode=OperatingMode.MAX)
    assert harness.tick().tick.state.operating_mode is OperatingMode.MAX

    harness.mode.error = RuntimeError("ソケットが切れた")
    result = harness.tick()

    assert result.tick.state.operating_mode is OperatingMode.MAX
    assert all(result.tick.zones.get(zone).demand.effective == 1.0 for zone in Zone)


# ------------------------------------------------------ 5. 上位層は PWM を持てない


def test_invariant_5_upper_layers_cannot_express_a_raw_pwm() -> None:
    """requested の型に PWM が無く、余分なキーも通らない（0028 §2.3）。"""
    with pytest.raises(ValidationError):
        ZoneRequest.model_validate(
            {"demand": 0.5, "reason": {"code": "x"}, "pwm": 255},
        )
    with pytest.raises(ValidationError):
        ModeCommand.model_validate({"mode": "manual", "pwm": 255})
    assert "pwm" not in ZoneRequest.model_fields
    assert "pwm" not in ModeCommand.model_fields


def test_invariant_5_the_control_loop_never_touches_hwmon() -> None:
    """loop の source に hwmon / sysfs への経路が無い（書けるのは #77 だけ）。"""
    source = (Path(__file__).resolve().parents[1] / "src/coldaisle/control/loop.py").read_text(
        encoding="utf-8"
    )

    for forbidden in ("hwmon", "sysfs", "subprocess", "/sys/"):
        assert forbidden not in source


def test_invariant_5_a_human_request_cannot_carry_a_mode_without_demands() -> None:
    """`MAX` を requested で表さない（0028 §2.4 の「Max はすべてに勝つ」を崩さない）。"""
    with pytest.raises(ValidationError, match="MANUAL / CALIBRATION"):
        ModeCommand(
            mode=OperatingMode.MAX,
            requested=PerZone[ZoneRequest](
                front=ZoneRequest(demand=1.0, reason=Reason(code="x")),
                rear=ZoneRequest(demand=1.0, reason=Reason(code="x")),
                top=ZoneRequest(demand=1.0, reason=Reason(code="x")),
            ),
        )
    with pytest.raises(ValidationError, match="MANUAL / CALIBRATION"):
        ModeCommand(mode=OperatingMode.MANUAL)


# -------------------------------------------- 6 / 7. Safety と Guard を迂回できない


@pytest.mark.parametrize("mode", (OperatingMode.MANUAL, OperatingMode.CALIBRATION))
def test_invariant_6_human_modes_cannot_go_below_the_safety_floor(catalog, mode) -> None:
    """`MANUAL` / `CALIBRATION` の 0.0 でも Critical Safety の floor が掛かる。"""
    harness = Harness(catalog)
    harness.settle()
    command = manual(0.0, 0.0, 0.0)
    harness.mode.command = command.model_copy(update={"mode": mode})

    result = harness.tick()

    state = result.tick.state
    assert state.operating_mode is mode
    assert state.active_controller is None
    for zone in Zone:
        demand = result.tick.zones.get(zone).demand
        assert demand.requested == 0.0
        assert demand.effective >= demand.safety_floor


def test_invariant_7_top_keeps_the_cpu_cooling_floor_even_in_calibration(catalog) -> None:
    """Top の floor は CPU 温度・Power の曲線で決まり、測定中でも外れない（0028 §2.4）。"""
    harness = Harness(catalog)
    harness.settle()
    harness.mode.command = manual(0.0, 0.0, 0.0).model_copy(
        update={"mode": OperatingMode.CALIBRATION}
    )

    # ramp down の制限が解けるまで回し、floor だけが残る状態にする。
    result = harness.tick()
    for _ in range(30):
        result = harness.tick()
        if result.tick.zones.top.demand.bound_by is not BoundBy.RAMP_DOWN:
            break

    top = result.tick.zones.top.demand
    assert top.bound_by is BoundBy.SAFETY_FLOOR
    assert top.effective == top.safety_floor > 0.0
    assert result.tick.zones.front.demand.effective < top.effective


def test_invariant_6_a_guard_floor_is_never_bypassed(catalog) -> None:
    """Guard が floor を上げたら、requested が低くても effective は下がらない。"""
    harness = Harness(catalog)
    harness.settle()
    harness.mode.command = manual(0.0, 0.0, 0.0)
    for _ in range(30):
        result = harness.tick()
        if result.tick.zones.front.demand.bound_by is not BoundBy.RAMP_DOWN:
            break

    # GPU hotspot を発火閾値より上げる（activate_above=85.0）。
    harness.telemetry.values["gpu.0.hotspot"] = 95.0
    result = harness.tick()

    guard_floor = harness.config.policy.reactive_guard.floor.value
    for zone in (Zone.FRONT, Zone.REAR):
        demand = result.tick.zones.get(zone).demand
        assert demand.guard_floor == guard_floor
        assert demand.effective >= guard_floor


def test_a_never_recorded_gpu_hotspot_keeps_health_normal_and_the_guard_quiet(catalog) -> None:
    """記録しない hotspot（行が一度も無い）は、健全度を下げず Guard も発火させない。

    決定記録 0176 §2.4。導入先では collector が ``gpu.0.hotspot`` を記録しない。
    契約では ADVISORY の入力なので、行が無くても ``missing`` の行があるときと同じく、
    Demand を変えないことを固定する。
    """
    recorded = Harness(catalog, with_supervisor=False)
    recorded.settle()
    absent = Harness(catalog, with_supervisor=False)
    del absent.telemetry.values["gpu.0.hotspot"]
    absent.settle()

    for _ in range(5):
        with_row = recorded.tick()
        without_row = absent.tick()
        health, degraded, _ = _health(without_row.tick)
        assert health is TelemetryHealth.NORMAL
        assert "gpu.0.hotspot" not in degraded
        for zone in (Zone.FRONT, Zone.REAR):
            demand = without_row.tick.zones.get(zone).demand
            assert demand.guard_floor is None
            assert demand.effective == with_row.tick.zones.get(zone).demand.effective


def _guard_log_fields(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        getattr(record, logs.FIELDS_KEY)
        for record in caplog.records
        if record.getMessage().startswith("reactive guard ")
        and record.getMessage() != "reactive guard failed"
    ]


def test_invariant_29_a_sudden_gpu_rise_logs_the_start_in_the_same_tick(catalog, caplog) -> None:
    """急な上昇で floor を上げた tick に、開始の理由と発火した trigger が残る。

    Replay のように値を tick ごとに与え、学習側の提案を待たずに同じ tick で
    floor が効いていること、その理由がログから辿れることを確かめる。
    """
    harness = Harness(catalog, with_supervisor=False)
    harness.settle()
    with caplog.at_level("INFO", logger="coldaisle"):
        harness.telemetry.values["gpu.0.hotspot"] = 95.0
        result = harness.tick()

    guard_floor = harness.config.policy.reactive_guard.floor.value
    assert result.tick.zones.front.demand.guard_floor == guard_floor
    started = [f for f in _guard_log_fields(caplog) if f["transition"] == "started"]
    assert {f["zone"] for f in started} >= {"front", "rear"}
    for fields in started:
        assert fields["tick_id"] == result.tick.tick_id
        assert fields["reason_code"] == "reactive_guard_triggered"
        assert fields["trigger_codes"], "どの trigger で上げたかを落とさない"


def test_invariant_29_the_release_keeps_its_reason_after_the_hold(catalog, caplog) -> None:
    """解除 tick の GuardZoneOutput は理由を持てない。**ログから解除理由を失わない。**"""
    harness = Harness(catalog, with_supervisor=False)
    harness.settle()
    harness.telemetry.values["gpu.0.hotspot"] = 95.0
    harness.tick()

    harness.telemetry.values["gpu.0.hotspot"] = READINGS["gpu.0.hotspot"]
    hold_ms = harness.config.policy.reactive_guard.hold_ms.value
    tick_ms = harness.config.safety.tick_ms.value
    with caplog.at_level("INFO", logger="coldaisle"):
        results = harness.run(hold_ms // tick_ms + 3)

    released = [f for f in _guard_log_fields(caplog) if f["transition"] == "released"]
    assert {f["zone"] for f in released} >= {"front", "rear"}
    for fields in released:
        assert fields["reason_code"] == "reactive_guard_released"
        assert fields["trigger_codes"], "解除でも、何が発火していたかを残す"
    assert results[-1].tick.zones.front.demand.guard_floor is None


def test_invariant_29_the_log_is_written_after_the_fan_write_and_heartbeat(catalog) -> None:
    """ログの出力先が詰まっても、介入が要る tick の書き込みと heartbeat を遅らせない。

    Guard が発火した tick こそ冷却を急ぐ。ログは I/O なので、書き込み・heartbeat・
    decision trace の保存より**後**に出す（0060 §2.7 と同じ理由）。
    """
    import logging

    harness = Harness(catalog, with_supervisor=False)
    harness.settle()
    harness.order.clear()

    class OrderHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.getMessage().startswith("reactive guard started"):
                harness.order.append("guard_log")

    handler = OrderHandler(level=logging.INFO)
    logger = logging.getLogger("coldaisle.control")
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        harness.telemetry.values["gpu.0.hotspot"] = 95.0
        harness.tick()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)

    assert "guard_log" in harness.order
    first_log = harness.order.index("guard_log")
    assert harness.order.index("watchdog") < first_log
    assert harness.order.index("trace") < first_log


def test_invariant_29_a_quiet_run_logs_no_guard_transition(catalog, caplog) -> None:
    """発火していない間は開始も解除も記録しない（毎 tick の雑音にしない）。"""
    harness = Harness(catalog, with_supervisor=False)
    harness.settle()
    with caplog.at_level("INFO", logger="coldaisle"):
        harness.run(5)

    assert _guard_log_fields(caplog) == []


# ------------------------------------------------------------- 8. MAX はすべてに勝つ


def test_invariant_8_max_mode_forces_every_zone_and_keeps_fallback_active(catalog) -> None:
    """`MAX` は Safety の `forced_max` として掛かり、下で動く制御器は記録に残る。"""
    harness = Harness(catalog)
    harness.settle()
    harness.mode.command = ModeCommand(mode=OperatingMode.MAX)

    result = harness.tick()

    assert result.tick.state.operating_mode is OperatingMode.MAX
    assert result.tick.state.active_controller is ControllerKind.FALLBACK
    for zone in Zone:
        demand = result.tick.zones.get(zone).demand
        assert demand.forced_max is True
        assert demand.effective == 1.0


# ------------------------------------------------- 9. 上げるのは速く、下げるのは遅く


def test_invariant_9_demand_rises_at_once_but_falls_at_the_configured_rate(catalog) -> None:
    """下げる速さだけを制限する（0028 §2.4）。上げる向きに制限を掛けない。"""
    config = control_config(
        safety={"ramp_down_per_s": {"value": 0.1, "status": "provisional"}},
    )
    harness = Harness(catalog, config=config)
    harness.settle()

    harness.mode.command = manual(0.0, 0.0, 0.0)
    first = harness.tick().tick.zones.front.demand
    second = harness.tick().tick.zones.front.demand

    rate = config.safety.ramp_down_per_s.value
    step = rate * config.safety.tick_ms.value / 1_000
    assert first.bound_by is BoundBy.RAMP_DOWN
    assert second.bound_by is BoundBy.RAMP_DOWN
    assert second.effective == pytest.approx(first.effective - step)

    harness.mode.command = manual(1.0, 1.0, 1.0)
    risen = harness.tick().tick.zones.front.demand

    assert risen.effective == pytest.approx(1.0)
    assert risen.bound_by is BoundBy.REQUESTED


# ------------------------------------------------------------- 10 / 11. 例外の扱い


def test_invariant_10_a_guard_exception_becomes_an_emergency_fault(catalog) -> None:
    """Guard の例外を握りつぶさず `guard_exception` にする（0028 §2.7）。"""

    class BrokenGuard(ReactiveGuard):
        def evaluate(self, snapshot):  # type: ignore[no-untyped-def]
            raise RuntimeError("guard が壊れた")

    config = control_config()
    harness = Harness(
        catalog, config=config, guard=BrokenGuard(config.policy.reactive_guard, catalog)
    )
    result = harness.tick()

    codes = {fault.code for fault in result.tick.faults}
    assert FaultCode.GUARD_EXCEPTION in codes
    assert result.tick.state.safety_state is SafetyState.EMERGENCY
    assert all(result.tick.zones.get(zone).demand.effective == 1.0 for zone in Zone)


def test_invariant_10_a_fallback_exception_becomes_an_emergency_fault(catalog) -> None:
    """決定論的な制御器の例外も不具合として `EMERGENCY` にする。"""

    class BrokenFallback(FallbackController):
        def propose(self, snapshot):  # type: ignore[no-untyped-def]
            raise RuntimeError("fallback が壊れた")

        def propose_without_snapshot(self, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("fallback が壊れた")

    config = control_config()
    harness = Harness(catalog, config=config, fallback=BrokenFallback(config.policy, catalog))
    result = harness.tick()

    codes = {fault.code for fault in result.tick.faults}
    assert FaultCode.FALLBACK_EXCEPTION in codes
    assert result.tick.state.safety_state is SafetyState.EMERGENCY
    assert result.tick.state.active_controller is ControllerKind.FALLBACK


def test_invariant_10_a_gate_exception_keeps_control_and_is_recorded_next_tick(catalog) -> None:
    """Gate の例外でも運転は続き、理由の無い Fallback を trace に残さない。"""

    class BrokenGate(ControllerGate):
        def select(self, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("gate が壊れた")

    config = control_config()
    harness = Harness(
        catalog,
        config=config,
        gate=BrokenGate(
            config.policy,
            expected_model_version="thermal-vtest",
            expected_artifact_sha256=None,
            authority=StaticAuthority(),
        ),
    )
    harness.tick()
    second = harness.tick()

    assert second.tick.state.active_controller is ControllerKind.FALLBACK
    codes = {fault.code for fault in second.tick.faults}
    assert FaultCode.FALLBACK_EXCEPTION in codes


def test_invariant_11_a_critical_safety_exception_is_not_caught(catalog) -> None:
    """Safety の例外は**捕まえない**。プロセスを終わらせて引き継ぎで Max にする。"""

    class BrokenSafety:
        def evaluate(self, snapshot, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("safety が壊れた")

    harness = Harness(catalog, safety=BrokenSafety())
    with pytest.raises(RuntimeError, match="safety が壊れた"):
        harness.tick()


def test_invariant_11_a_composition_exception_is_not_caught(catalog) -> None:
    """合成の例外も捕まえない（安全の最終裁定を握りつぶさない）。"""

    class BrokenComposer:
        def compose(self, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("合成が壊れた")

    harness = Harness(catalog, composer=BrokenComposer())
    with pytest.raises(RuntimeError, match="合成が壊れた"):
        harness.tick()


# ----------------------------------------------------------- 12. 締め切りと縮退


def test_invariant_12_tick_overrun_is_detected_and_recorded(catalog) -> None:
    """締め切り超過を検出し、**同じ行に所要時間と一緒に**残す。"""
    harness = Harness(catalog)
    harness.telemetry.cost_ms = harness.config.safety.tick_deadline_ms.value + 50

    result = harness.tick()

    assert result.deadline_exceeded is True
    runtime = result.tick.runtime
    assert runtime is not None
    assert runtime.deadline_exceeded is True
    assert runtime.duration_ms > runtime.deadline_ms
    assert runtime.deadline_ms == harness.config.safety.tick_deadline_ms.value
    assert runtime.tick_period_ms == harness.config.safety.tick_ms.value
    assert runtime.config.safety_sha256 == harness.config.sources.safety.sha256
    assert runtime.snapshot_schema_version >= 1


def test_invariant_12_the_trace_records_the_premise_of_the_safety_decision(catalog) -> None:
    """Critical Safety の裁定の前提を**判断と同じ行に**残す（`ControlTick` v9。#78）。

    設定で外した入力（T_SENSOR）と暫定値の有無が trace に無いと、確定値で全入力を
    見ていた期間の trace と区別できない（docs/critical-safety.md の本番有効化の blocker）。
    """
    harness = Harness(catalog)

    results = [harness.tick(), harness.settle()]

    safety = harness.loop._safety
    for result in results:
        provenance = result.tick.safety_provenance
        assert provenance is not None
        assert provenance.disabled_inputs == safety.disabled_inputs
        assert provenance.config_is_provisional is safety.config_is_provisional
        assert "t_sensor_disabled" in {reason.code for reason in provenance.disabled_inputs}
    recorded = json.loads(harness.trace.rows[-1])
    assert recorded["schema_version"] == SCHEMA_VERSION
    assert recorded["safety_provenance"]["disabled_inputs"][0]["code"] == "t_sensor_disabled"


def test_invariant_12_a_confirmed_safety_with_t_sensor_records_an_empty_premise(
    catalog,
) -> None:
    """T_SENSOR を有効にし暫定値を含まない構成では、空タプルと false を**そのまま**写す（#78）。

    既定構成だけの試験では、裁定を写さず常に既定値を書く退行を検出できない。
    """
    safety_document = confirmed_safety_document()
    harness = Harness(
        catalog,
        config=control_config(safety=safety_document),
        t_sensor_metric=T_SENSOR_METRIC,
    )
    harness.telemetry.values[T_SENSOR_METRIC] = 40.0

    result = harness.tick()

    safety = harness.loop._safety
    assert safety.disabled_inputs == ()
    assert safety.config_is_provisional is False
    provenance = result.tick.safety_provenance
    assert provenance is not None
    assert provenance.disabled_inputs == ()
    assert provenance.config_is_provisional is False
    recorded = json.loads(harness.trace.rows[-1])
    assert recorded["safety_provenance"]["disabled_inputs"] == []
    assert recorded["safety_provenance"]["config_is_provisional"] is False


def test_t_sensor_over_its_ceiling_is_recorded_in_the_trace(catalog) -> None:
    """T_SENSOR が専用の上限に達した tick は trace の faults に値と上限が残る（0110 §2.3）。

    所有者は超えた回数を trace から数えて値を見直す。数えられる形で保存されていることを確かめる。
    """
    harness = Harness(
        catalog,
        config=control_config(safety=confirmed_safety_document()),
        t_sensor_metric=T_SENSOR_METRIC,
    )
    harness.telemetry.values[T_SENSOR_METRIC] = 40.0
    harness.settle()

    harness.telemetry.values[T_SENSOR_METRIC] = 80.0
    result = harness.tick()

    assert result.tick.state.safety_state is SafetyState.EMERGENCY
    recorded = json.loads(harness.trace.rows[-1])
    over = [fault for fault in recorded["faults"] if fault["code"] == "absolute_temperature_limit"]
    assert len(over) == 1
    assert f"{T_SENSOR_METRIC}=80C (ceiling 80C)" in over[0]["detail"]


def test_invariant_12_every_tick_records_that_no_registry_was_read(catalog) -> None:
    """registry を読んでいない構成は、それを**毎 tick 明示する**（v10。#104 / 0071 §2.5）。"""
    harness = Harness(catalog)

    results = [harness.tick(), harness.settle()]

    for result in results:
        assert result.tick.registry == RegistryProvenance.unbound()
    recorded = json.loads(harness.trace.rows[-1])
    assert recorded["schema_version"] == SCHEMA_VERSION == 18
    assert recorded["registry"] == {"schema_version": 1, "revision": None, "production": {}}


def test_every_tick_records_the_run_id_without_an_admin_entry(catalog) -> None:
    """管理ソケットを開かない構成（`--no-admin`）でも、毎 tick 起動ごとの run_id を載せる（v16）。

    ``hint_shadow_records`` との突き合わせは最上位の run_id を使う（決定記録 0133 §2.5a / §2.9）。
    ``mode_command.run_id`` は入口の無い構成で None なので、そちらに頼らない。
    """
    harness = Harness(catalog)

    results = [harness.tick(), harness.settle()]

    for result in results:
        assert result.tick.run_id == TRACE_RUN_ID
        assert result.tick.mode_command.run_id is None
    for row in harness.trace.rows:
        assert json.loads(row)["run_id"] == TRACE_RUN_ID


@pytest.mark.parametrize("run_id", ["", "0123", "0123456789ABCDEF" * 2])
def test_a_loop_refuses_a_run_id_of_another_shape(catalog, run_id: str) -> None:
    """既定値を置かず、形の違う値を起動時に拒む。tick の途中で trace を作れない状態にしない。"""
    loop = Harness(catalog).loop
    with pytest.raises(ValueError, match="run_id"):
        ControlLoop(
            config=loop._config,
            estimator=loop._estimator,
            fallback=loop._fallback,
            gate=loop._gate,
            guard=loop._guard,
            safety=loop._safety,
            composer=loop._composer,
            backend=loop._backend,
            telemetry=loop._telemetry,
            clock=loop._clock,
            monotonic=loop._monotonic,
            registry=loop._registry,
            run_id=run_id,
        )


def test_invariant_12_every_tick_records_the_production_pointer_it_used(
    catalog, tmp_path: Path
) -> None:
    """起動時に持った registry の版を**毎 tick** 載せる（決定記録 0071 §2.5）。

    起動した tick だけに載せると、保持期間より長く動いたデーモンでは「どの昇格の下で
    動いているか」が trace から言えなくなる。loop は registry を読み直さないので、起動後に
    registry が動いても、その tick が使っていた pointer のまま記録する。
    """
    registry = ModelRegistry(tmp_path / "registry", SimulatedClock(NOW_MS), limits=LIMITS)
    register_and_validate(registry, "1.0.0")
    promote(registry, "1.0.0")
    snapshot = registry.inspect()
    harness = Harness(catalog, registry=snapshot.trace_provenance())

    first = harness.tick()
    # 起動後の rollback 相当の変更（ここでは次の promotion）。loop は再起動まで反映しない。
    register_and_validate(registry, "2.0.0")
    promote(registry, "2.0.0")
    results = [first, harness.tick(), harness.settle()]

    promotion = snapshot.pointer_changes[-1]
    for result in results:
        provenance = result.tick.registry
        assert provenance is not None
        assert provenance.revision == snapshot.revision == 3
        thermal = provenance.production[ArtifactKind.THERMAL_MODEL.value]
        assert thermal.artifact_sha256 == registry_metadata("1.0.0").sha256
        assert thermal.established_by is not None
        assert thermal.established_by.model_dump() == promotion.tick_trace_metadata()
        # 自由記述の `reason` は全文を載せず digest だけ（決定記録 0075）。
        assert thermal.established_by.reason_sha256 == registry_reason_sha256(promotion.reason)
        # production の無い kind も欄を揃えて残す（0062 §2.5）。
        # hint_certificate は載せない（0152 §2.7a）。
        assert set(provenance.production) == REGISTRY_ARTIFACT_KINDS
        assert provenance.production[ArtifactKind.SUPERVISOR_POLICY.value].established_by is None
    stored = [json.loads(row) for row in harness.trace.rows]
    assert {row["registry"]["revision"] for row in stored} == {3}
    assert all(promotion.reason not in row for row in harness.trace.rows)


def test_invariant_12_a_restart_shows_the_revision_jump_and_the_pointer_in_use(
    catalog, tmp_path: Path
) -> None:
    """再起動の間の promotion / rollback は `revision` の飛びとして trace から検出できる。

    trace が持つのは tick が使っていた pointer だけで、途中の pointer は現れない。間の変更の
    全件は registry の audit が正本で、`registry_revision` で範囲に絞れる（0071 §2.5 / §5 #7）。
    """
    registry = ModelRegistry(tmp_path / "registry", SimulatedClock(NOW_MS), limits=LIMITS)
    register_and_validate(registry, "1.0.0")
    promote(registry, "1.0.0")
    before = Harness(catalog, registry=registry.inspect().trace_provenance())
    before.tick()

    # 停止中に promotion と rollback が両方起きる。
    register_and_validate(registry, "2.0.0")
    promote(registry, "2.0.0")
    revision = registry.inspect().revision
    registry.rollback(
        ArtifactKind.THERMAL_MODEL,
        REGISTRY_COMPATIBILITY,
        approval=rollback_approval("1.0.0", revision),
        expected_revision=revision,
    )
    snapshot = registry.inspect()
    after = Harness(catalog, registry=snapshot.trace_provenance())
    after.tick()

    old = json.loads(before.trace.rows[-1])["registry"]
    new = json.loads(after.trace.rows[-1])["registry"]
    assert (old["revision"], new["revision"]) == (3, 7)
    thermal = new["production"][ArtifactKind.THERMAL_MODEL.value]
    assert thermal["artifact_sha256"] == registry_metadata("1.0.0").sha256
    assert thermal["established_by"]["event"] == "rolled_back"
    assert thermal["established_by"]["registry_revision"] == 7
    # 飛んだ区間の変更は audit から全件引ける。途中の 2.0.0 は trace のどの tick にも無い。
    between = [
        event.trace_metadata()
        for event in snapshot.pointer_changes
        if old["revision"] < event.revision <= new["revision"]
    ]
    assert [(event["event"], event["model_version"]) for event in between] == [
        ("promoted", "2.0.0"),
        ("rolled_back", "1.0.0"),
    ]
    # trace は reason の digest だけを持ち、全文は audit から引いて照合する（決定記録 0075）。
    established = dict(thermal["established_by"])
    assert established.pop("reason_sha256") == registry_reason_sha256(str(between[-1]["reason"]))
    assert {key: value for key, value in between[-1].items() if key != "reason"} == established


def test_invariant_12_the_loop_requires_the_registry_state_explicitly() -> None:
    """渡し忘れを「registry を読んでいない」と同じ記録にしない。既定値を置かない。"""
    import inspect

    parameter = inspect.signature(ControlLoop).parameters["registry"]
    assert parameter.default is inspect.Parameter.empty


def test_invariant_12_a_recorded_overrun_cannot_disagree_with_its_duration() -> None:
    """記録した超過の有無を、同じ行の所要時間と食い違わせられない。"""
    from coldaisle.control.schema import ControlConfigDigest, ControlTickRuntime

    digest = ControlConfigDigest(
        fan_hardware_sha256="0" * 64, safety_sha256="1" * 64, policy_sha256="2" * 64
    )
    with pytest.raises(ValidationError, match="deadline_exceeded"):
        ControlTickRuntime(
            schema_version=1,
            tick_period_ms=1_000,
            deadline_ms=100,
            duration_ms=900,
            deadline_exceeded=False,
            snapshot_schema_version=1,
            config=digest,
        )
    with pytest.raises(ValidationError, match="締め切りを周期より長く"):
        ControlTickRuntime(
            schema_version=1,
            tick_period_ms=100,
            deadline_ms=1_000,
            duration_ms=10,
            deadline_exceeded=False,
            snapshot_schema_version=1,
            config=digest,
        )


def test_invariant_12_consecutive_overruns_degrade_to_emergency_max(catalog) -> None:
    """overrun が続いたら全 zone Max（0028 §2.7）。**縮退を先送りしない。**"""
    harness = Harness(catalog)
    harness.settle()
    harness.telemetry.cost_ms = harness.config.safety.tick_deadline_ms.value + 50

    limit = harness.config.safety.overrun_consecutive_limit.value
    result = None
    for _ in range(limit + 2):
        result = harness.tick()
        if result.tick.state.safety_state is SafetyState.EMERGENCY:
            break

    assert result is not None
    assert result.tick.state.safety_state is SafetyState.EMERGENCY
    assert FaultCode.TICK_OVERRUN in {fault.code for fault in result.tick.faults}
    assert all(result.tick.zones.get(zone).demand.effective == 1.0 for zone in Zone)


# ----------------------------------------------- 13. Telemetry の新しさは単調時計で


def test_invariant_13_an_unchanged_source_timestamp_goes_stale(catalog) -> None:
    """**同じ `ts_ms` を返し続ける供給を fresh と扱わない**（0028 §2.6）。"""
    harness = Harness(catalog)
    harness.settle()
    harness.telemetry.frozen_ts_ms = harness.clock.now_ms()

    stale_after_ms = harness.config.safety.telemetry.cpu_ms.value
    result = None
    for _ in range(stale_after_ms // harness.config.safety.tick_ms.value + 2):
        result = harness.tick()

    assert result is not None
    codes = {fault.code for fault in result.tick.faults}
    assert FaultCode.CPU_TELEMETRY_STALE in codes
    assert result.tick.zones.top.demand.forced_max is True


def test_invariant_13_cpu_power_goes_stale_after_its_own_limit_without_a_fault(catalog) -> None:
    """CPU Power だけが止まると、`cpu_power_ms` を**超えた** tick で power の項だけを外す。

    決定記録 0123 §2.2 (a)。
    実機では収集を止めると CPU の温度も同じ tick で古くなり、Top が `zone_fault_max` になって
    この reason が trace に出ない。境界はここで確かめる。
    """
    # 0123 が確定する値（5000 ms）を明示する。既定の試験用の設定（1000 ms）から読み戻すと、
    # 値が変わってもこのテストは通ってしまい、5000 ms の根拠にならない。
    limit_ms = 5_000
    safety_document = valid_documents()["safety.yaml"]
    safety_document["telemetry"]["cpu_power_ms"] = {"value": limit_ms, "status": "provisional"}
    harness = Harness(catalog, config=control_config(safety=safety_document))
    assert harness.config.safety.telemetry.cpu_power_ms.value == limit_ms
    harness.settle()
    # Top の requested を floor より下げ、safety floor の reason が毎 tick 残るようにする
    harness.mode.command = manual(1.0, 1.0, 0.0)
    frozen_ts_ms = harness.clock.now_ms()
    harness.telemetry.frozen_metric_ts_ms["power.cpu.package"] = frozen_ts_ms

    tick_ms = harness.config.safety.tick_ms.value
    for _ in range(limit_ms // tick_ms):
        top = harness.tick().tick.zones.top.demand
        floor_reasons = [r for r in top.reasons if r.code == "cpu_cooling_floor"]
        assert floor_reasons
        assert all("cpu_power_unavailable" not in reason.detail for reason in floor_reasons)
    # 古さがちょうど 5000 ms の tick までは外さない（境界を含む）
    assert harness.clock.now_ms() - frozen_ts_ms == limit_ms

    result = harness.tick()

    assert harness.clock.now_ms() - frozen_ts_ms > limit_ms
    top = result.tick.zones.top.demand
    assert any("cpu_power_unavailable" in reason.detail for reason in top.reasons)
    assert top.forced_max is False
    assert result.tick.faults == ()
    assert result.tick.state.safety_state is SafetyState.NORMAL


class RecordingGuard:
    """本物の Reactive Guard に渡った snapshot と、Guard が返した判断を覚える（値は変えない）。"""

    def __init__(self, inner: ReactiveGuard) -> None:
        self.inner = inner
        self.snapshots: list[ControlStateSnapshot] = []
        self.decisions: list[ReactiveGuardDecision] = []

    def evaluate(self, snapshot: ControlStateSnapshot) -> ReactiveGuardDecision:
        decision = self.inner.evaluate(snapshot)
        self.snapshots.append(snapshot)
        self.decisions.append(decision)
        return decision


def _health(tick: ControlTick) -> tuple[TelemetryHealth, tuple[str, ...], Any]:
    record = tick.telemetry_health
    assert record is not None
    return record.health, record.degraded_inputs, record.guard_threshold_profile


def test_cpu_power_staleness_alone_degrades_health_and_makes_the_guard_conservative(
    catalog, tmp_path, rules, clock
) -> None:
    """**CPU Power の古さから健全度と Guard の閾値までを、本番の経路で1本につなぐ。**

    決定記録 0136 §2.3 / 0137 §2.4（0123 §2.2 (b) の T9 (b) の 2 行目と、3 行目のうち健全度）。
    入力は本番と同じく `build_input_contract()` の契約・ControlLoop の古さの追跡・
    `ControlStateEstimator` を通り、本物の `ReactiveGuard` へ渡る。`power.cpu.package` の
    `source_ts_ms` だけを止め、ほかの入力は毎 tick 新しい時刻で渡す。
    既存の `test_one_air_probe_loss_is_degraded_but_not_the_critical_group`（空気のセンサー）と
    `test_degraded_snapshot_uses_the_configured_conservative_threshold_set`（Guard 単体）は
    規則を別々に確かめるだけなので、このテストの代わりにしない。
    """
    limit_ms = 5_000
    safety_document = valid_documents()["safety.yaml"]
    safety_document["telemetry"]["cpu_power_ms"] = {"value": limit_ms, "status": "provisional"}
    config = control_config(safety=safety_document)
    guard = RecordingGuard(ReactiveGuard(config.policy.reactive_guard, catalog))
    harness = Harness(catalog, config=config, guard=guard)
    # 本番の契約で CPU Power は DEGRADED の入力（0029 §2.1 / 0123 §1）
    specs = {spec.metric: spec for spec in harness.contract.signals}
    assert specs["power.cpu.package"].importance is TelemetryImportance.DEGRADED
    assert specs["power.cpu.package"].stale_after_ms == limit_ms
    harness.settle()
    tick_ms = harness.config.safety.tick_ms.value
    ticks: list[ControlTick] = []

    def step() -> ControlTick:
        recorded = harness.tick().tick
        ticks.append(recorded)
        # trace の欄は、Guard に渡った snapshot と Guard が返した判断をそのまま写している
        assert guard.decisions[-1].tick_id == recorded.tick_id
        assert _health(recorded) == (
            guard.snapshots[-1].telemetry_health,
            guard.snapshots[-1].degraded_inputs,
            guard.decisions[-1].threshold_profile,
        )
        return recorded

    # ほかの入力がそろっている間は NORMAL・normal
    assert _health(step()) == (TelemetryHealth.NORMAL, (), GuardThresholdProfile.NORMAL)

    frozen_ts_ms = harness.clock.now_ms()
    harness.telemetry.frozen_metric_ts_ms["power.cpu.package"] = frozen_ts_ms
    for _ in range(limit_ms // tick_ms):
        assert _health(step()) == (TelemetryHealth.NORMAL, (), GuardThresholdProfile.NORMAL)
    # 古さがちょうど stale_after の tick までは健全（境界を含む。0123 §2.2 (a) と同じ数え方）
    assert harness.clock.now_ms() - frozen_ts_ms == limit_ms

    stale = step()
    assert harness.clock.now_ms() - frozen_ts_ms > limit_ms
    assert _health(stale) == (
        TelemetryHealth.DEGRADED,
        ("power.cpu.package",),
        GuardThresholdProfile.CONSERVATIVE,
    )
    # 健全度だけが下がる。fault は上がらず、Critical Safety の状態は NORMAL のまま
    assert stale.faults == ()
    assert stale.state.safety_state is SafetyState.NORMAL
    # 古いままなら DEGRADED・conservative が続く
    assert _health(step())[2] is GuardThresholdProfile.CONSERVATIVE

    # 新しい sample を渡した最初の tick で NORMAL・normal に戻る
    del harness.telemetry.frozen_metric_ts_ms["power.cpu.package"]
    recovered = step()
    assert _health(recovered) == (TelemetryHealth.NORMAL, (), GuardThresholdProfile.NORMAL)
    assert recovered.faults == ()

    # 0137 §2.3 の SQL（決定記録の文面そのもの）で、同じ trace から割合を数えられる
    with SqliteStore(tmp_path / "traces.db", rules=rules, clock=clock) as store:
        for recorded in ticks:
            assert store.record_control_trace(
                ts_ms=recorded.ts_ms,
                tick_id=recorded.tick_id,
                schema_version=recorded.schema_version,
                trace_json=recorded.model_dump_json(),
            )
    connection = sqlite3.connect(tmp_path / "traces.db")
    try:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            _decision_0137_sql(),
            {"start_ms": ticks[0].ts_ms, "end_ms": ticks[-1].ts_ms + 1},
        ).fetchone()
    finally:
        connection.close()
    degraded = sum(1 for item in ticks if _health(item)[0] is TelemetryHealth.DEGRADED)
    assert degraded == 2
    assert dict(row) == {
        "ticks": len(ticks),
        "normal_ticks": len(ticks) - degraded,
        "conservative_ticks": degraded,
        "guard_unknown_ticks": 0,
    }


def _decision_0137_sql() -> str:
    """決定記録 0137 §2.3 の SQL。**文面をそのまま走らせ、記録と実装のずれを CI で落とす。**"""
    text = (
        Path(__file__).resolve().parents[1]
        / "docs"
        / "decisions"
        / "0137-trace-telemetry-health.md"
    ).read_text(encoding="utf-8")
    blocks = re.findall(r"```sql\n(.*?)```", text, flags=re.DOTALL)
    assert len(blocks) == 1
    return blocks[0].strip()


class RaisingGuard:
    def evaluate(self, snapshot: ControlStateSnapshot) -> ReactiveGuardDecision:
        raise RuntimeError("guard の不具合")


def test_a_tick_without_a_guard_decision_records_no_threshold_profile(catalog) -> None:
    """Guard が例外の tick だけ閾値の組を None にし、`guard_exception` を同じ行に残す。

    決定記録 0137 §2.1。`guard_exception` は EMERGENCY なので settle しない。
    """
    harness = Harness(catalog, guard=RaisingGuard())

    recorded = harness.tick().tick

    record = recorded.telemetry_health
    assert record is not None
    assert record.guard_threshold_profile is None
    assert record.health is TelemetryHealth.NORMAL
    assert FaultCode.GUARD_EXCEPTION in {fault.code for fault in recorded.faults}


def test_an_unreadable_telemetry_tick_is_degraded_and_conservative(catalog) -> None:
    """snapshot を作れない tick も Guard を通る。健全度は書ける。

    決定記録 0137 §2.1 の「Guard を通らない tick」は Guard の例外の tick だけ。
    """
    harness = Harness(catalog)
    harness.settle()
    harness.telemetry.error = RuntimeError("ストアが読めない")

    recorded = harness.tick().tick

    health, inputs, profile = _health(recorded)
    assert health is TelemetryHealth.DEGRADED
    assert profile is GuardThresholdProfile.CONSERVATIVE
    expected = sorted(
        spec.metric
        for spec in harness.contract.signals
        if spec.enabled and spec.importance is not TelemetryImportance.ADVISORY
    )
    assert list(inputs) == expected


def test_invariant_13_a_telemetry_failure_does_not_stop_the_loop(catalog) -> None:
    """収集層が落ちても待たず、欠測として安全側の裁定へ渡す。"""
    harness = Harness(catalog)
    harness.telemetry.error = RuntimeError("ストアが読めない")

    result = harness.tick()

    assert result.tick.state.safety_state is SafetyState.STARTUP
    assert all(result.tick.zones.get(zone).demand.effective == 1.0 for zone in Zone)
    harness.telemetry.error = None
    assert harness.tick().tick.tick_id == 1


# ------------------------------------------------ 14 / 15. worker 結果の扱い


def test_invariant_14_a_repeated_worker_result_keeps_its_first_receipt_time(catalog) -> None:
    """**同じ結果を返し続けても新しくならない。** 受信時刻は初めて見た tick に押す。"""
    result = StubWorkerResult()
    harness = Harness(catalog, learned_source=StubWorkerSource(result=result))
    harness.settle()

    first = list(result.seen_received_ms)
    harness.tick()
    harness.tick()

    assert len(result.seen_received_ms) > len(first)
    assert len(set(result.seen_received_ms)) == 1


def test_invariant_14_a_new_worker_result_gets_a_new_receipt_time(catalog) -> None:
    """別の結果は別の受信時刻になる（識別子で見分ける）。"""
    stub = StubWorkerResult()
    source = StubWorkerSource(result=stub)
    harness = Harness(catalog, learned_source=source)
    harness.settle()
    stub.digest = "b" * 64
    harness.tick()

    assert len(set(stub.seen_received_ms)) == 2


def test_invariant_14_an_empty_poll_does_not_refresh_a_cached_result(catalog) -> None:
    """worker が一時的に読めなくなっても、**同じ提案は新しくならない**。

    空の poll で識別子と受信時刻を捨てると、あとで同じ提案が出てきたときに新しい受信時刻を
    押してしまい、止まった worker の古い提案が何度でも有効期限を取り戻す
    （Codex 4057225329）。
    """
    stub = StubWorkerResult()
    source = StubWorkerSource(result=stub)
    harness = Harness(catalog, learned_source=source)
    harness.settle()
    first = stub.seen_received_ms[0]

    source.result = None
    harness.tick()
    harness.tick()
    source.result = stub
    harness.tick()

    assert set(stub.seen_received_ms) == {first}


def test_invariant_14_an_rl_output_from_another_process_is_not_bound(catalog) -> None:
    """RL 出力は **tick 番号だけ**で束縛しない（番号は再起動で 0 に戻る）。

    前の process の出力が新しい process の無関係な snapshot に結び付くと、
    古い戦略が「この tick のもの」として新鮮に見える（Codex 4057225330）。
    """
    harness = Harness(catalog)
    result = harness.tick()
    now_ms = harness.monotonic.monotonic_ms()
    same_tick_id_other_process = _rl_output(tick_id=result.tick.tick_id, ts_ms=1)

    harness.loop._rl_supervisor_source = StubWorkerSource(
        result=_delivered(same_tick_id_other_process)
    )
    candidate, reason = harness.loop._rl_candidate(now_ms)

    assert candidate is None
    assert reason is not None and reason.code == "supervisor_source_unknown"

    # 同じ snapshot（tick_id / ts_ms / snapshot schema）を指す出力なら束縛できる。
    matching = _rl_output(tick_id=result.tick.tick_id, ts_ms=result.tick.ts_ms)
    harness.loop._rl_supervisor_source = StubWorkerSource(result=_delivered(matching))
    candidate, reason = harness.loop._rl_candidate(now_ms)

    assert reason is None
    assert candidate is not None and candidate.output == matching
    # 識別は worker が運んだ値を写す。用途（origin）は loop が `unverified` のまま（0077 §2.8）
    assert candidate.identity == _delivered(matching).identity
    assert candidate.origin.value == "unverified"


def _delivered(output: Any) -> Any:
    from coldaisle.control.schema import SupervisorPolicyIdentity
    from coldaisle.control.supervisor.policy import DeliveredSupervisorOutput

    return DeliveredSupervisorOutput(
        output=output,
        identity=SupervisorPolicyIdentity(
            model_id="rl-test", version=output.version, artifact_sha256="d" * 64
        ),
    )


def _rl_output(*, tick_id: int, ts_ms: int) -> Any:
    from coldaisle.control.schema import (
        SupervisorObjectiveWeights,
        SupervisorOutput,
        SupervisorPolicyKind,
        SupervisorTargetBand,
        TemperatureTarget,
        WorkloadRegime,
    )

    return SupervisorOutput(
        snapshot_schema_version=1,
        tick_id=tick_id,
        ts_ms=ts_ms,
        policy=SupervisorPolicyKind.RL,
        version="rl-vtest",
        regime=WorkloadRegime.UNKNOWN,
        regime_confidence=0.0,
        weights=SupervisorObjectiveWeights(
            gpu_temperature=0.8, cpu_temperature=0.8, balance=0.5, acoustic=0.4, change=0.3
        ),
        strategy="balanced",
        target_band=SupervisorTargetBand(
            cpu_temperature=TemperatureTarget(lower_c=45.0, upper_c=75.0),
            gpu_temperature=TemperatureTarget(lower_c=45.0, upper_c=78.0),
        ),
        computed_at_ms=ts_ms,
    )


def test_invariant_27_a_learned_result_from_another_process_is_not_accepted(catalog) -> None:
    """**再起動をまたいだ worker 結果を新しく見せない**（Codex 4057590589）。

    受信時刻は「この loop が初めて見た時刻」なので、生き残った worker の古い結果を
    そのまま受け取ると、前の process のときに作られた提案へ新しい受信時刻を押す。
    `tick_id` は 0 から振り直されるため、番号だけでは見分けられない。
    """
    source = StubWorkerSource(result=None)
    harness = Harness(catalog, learned_source=source)
    first = harness.tick()

    ours = StubWorkerResult(
        digest="b" * 64,
        proposal=StubProposalOrigin(seq=first.tick.tick_id, computed_at_ms=first.tick.ts_ms),
    )
    source.result = ours
    harness.tick()
    assert ours.seen_received_ms, "この process の snapshot から作られた結果は受け取る"

    stale = StubWorkerResult(
        digest="c" * 64,
        proposal=StubProposalOrigin(seq=first.tick.tick_id, computed_at_ms=1),
    )
    source.result = stale
    harness.tick()

    assert stale.seen_received_ms == [], "別 process の snapshot の結果を Gate へ渡している"


def test_invariant_27_the_source_snapshot_time_comes_from_the_loop_record(catalog) -> None:
    """元 snapshot の単調時刻は**この loop が出した snapshot の記録**から取る（0077 §2.4 の4）。

    受信時刻を使えば滞留した提案が新しく見え、worker の名乗りを使えば worker が鮮度を決める。
    """
    source = StubWorkerSource(result=None)
    harness = Harness(catalog, learned_source=source)
    first = harness.tick()
    first_mono_ms = harness.monotonic.monotonic_ms()
    harness.tick()
    harness.tick()

    late = StubWorkerResult(
        digest="d" * 64,
        proposal=StubProposalOrigin(seq=first.tick.tick_id, computed_at_ms=first.tick.ts_ms),
    )
    source.result = late
    harness.tick()
    harness.tick()

    received = late.seen_received_ms[0]
    assert received > first_mono_ms
    assert late.seen_source_ms == [first_mono_ms, first_mono_ms]


def test_invariant_27_a_worker_failure_has_no_source_snapshot_time(catalog) -> None:
    """提案の無い結果（失敗）には元 snapshot が無い。None のまま Gate へ渡す。"""
    stub = StubWorkerResult()
    harness = Harness(catalog, learned_source=StubWorkerSource(result=stub))
    harness.tick()

    assert stub.seen_source_ms and set(stub.seen_source_ms) == {None}


def test_invariant_27_a_worker_failure_still_reaches_the_gate(catalog) -> None:
    """提案の無い結果（worker の失敗）は素通しする。**Fallback へ倒すだけで制御権を与えない。**"""
    stub = StubWorkerResult()
    harness = Harness(catalog, learned_source=StubWorkerSource(result=stub))
    harness.tick()

    assert stub.seen_received_ms


def test_invariant_28_the_authority_store_does_not_wait_forever_for_its_lock(
    tmp_path: Path,
) -> None:
    """降格の書き残しが lock を無期限に待たない（Codex 4057590594）。

    待ち続けると、control tick のあいだに他 process の lock が居座り、2つの heartbeat の
    あいだにその待ちが丸ごと入る。
    """
    import fcntl
    import os

    from coldaisle.control.authority import (
        AuthorityStore,
        AuthorityStoreError,
        AuthorityTrigger,
    )

    root = tmp_path / "authority"
    root.mkdir(parents=True)
    store = AuthorityStore(root, SimulatedClock(TEST_EPOCH_MS), lock_timeout_ms=20)
    held = os.open(root / ".authority.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(AuthorityStoreError, match="以内に取れなかった"):
            store.lower_stage(
                to_stage=StaticAuthority().current_stage(),
                actor="test",
                reason="lock",
                trigger=AuthorityTrigger.AUTOMATIC,
            )
    finally:
        os.close(held)

    with pytest.raises(AuthorityStoreError, match="lock の待ち上限"):
        # 待ち上限の無い store を control runtime に配線させない。
        from coldaisle.control.authority import AuthorityRuntime

        AuthorityRuntime(
            AuthorityStore(root, SimulatedClock(TEST_EPOCH_MS)),
            control_config().policy,
            loaded_artifact_sha256=None,
            loaded_config_sources=control_config().sources,
        )


def test_invariant_28_a_demotion_that_cannot_be_persisted_is_visible(catalog, caplog) -> None:
    """書き残せなかった降格を黙って流さない（再起動で戻るので運用者が直す）。"""

    @dataclass
    class FailingAuthority:
        inner: StaticAuthority

        def current_stage(self):  # type: ignore[no-untyped-def]
            return self.inner.current_stage()

        def observe(self, **kwargs: Any) -> Any:
            from types import SimpleNamespace

            return SimpleNamespace(
                to_stage=self.inner.current_stage(),
                persisted=False,
                persist_failure=Reason(code="authority_persist_failed", detail="disk full"),
            )

        def apply_lowering(self, **kwargs: Any) -> bool:
            return self.inner.apply_lowering(**kwargs)

        def maintain(self) -> None:
            return None

        def trace_record(self, *, command_id: int | None) -> Any:
            return self.inner.trace_record(command_id=command_id)

    harness = Harness(catalog, authority=FailingAuthority(StaticAuthority()))
    with caplog.at_level("ERROR"):
        result = harness.tick()

    assert result.hardware is not None, "記録できなくても制御は続ける"
    assert any("書き残せなかった" in record.message for record in caplog.records)


def test_invariant_15_a_late_tick_never_lets_the_learned_proposal_in(catalog) -> None:
    """締め切りを過ぎた tick では ML を通さない（安全側が I/O を待たない）。"""
    stub = StubWorkerResult()
    harness = Harness(catalog, learned_source=StubWorkerSource(result=stub))
    harness.settle()
    assert stub.seen_deadline_exceeded[-1] is False

    harness.telemetry.cost_ms = harness.config.safety.tick_deadline_ms.value + 50
    harness.tick()

    assert stub.seen_deadline_exceeded[-1] is True


def test_invariant_15_a_failing_worker_poll_does_not_stop_the_loop(catalog) -> None:
    """worker の入口が壊れても Baseline で続ける。"""
    harness = Harness(catalog, learned_source=StubWorkerSource(error=RuntimeError("worker 断")))
    result = harness.settle()

    assert result.tick.state.active_controller is ControllerKind.FALLBACK


# ---------------------------------------------- 16. ML / Supervisor が止まっても続く


def test_invariant_16_control_continues_without_any_learned_or_supervisor_layer(catalog) -> None:
    """Supervisor も worker も無い構成で、Baseline が3 zone を動かし続ける。"""
    harness = Harness(catalog, with_supervisor=False)
    harness.settle()
    harness.run(3)

    last = harness.loop._previous_snapshot
    assert last is not None
    recorded = [ControlTick.model_validate_json(row) for row in harness.trace.rows]
    assert len(recorded) >= 4
    assert all(tick.state.active_controller is ControllerKind.FALLBACK for tick in recorded)
    assert all(tick.supervisor is None for tick in recorded)


def test_invariant_16_a_broken_supervisor_falls_back_without_stopping_control(catalog) -> None:
    """Supervisor の失敗は運転戦略の欠落であって、制御の停止ではない。"""

    class BrokenSupervisor(SupervisorCoordinator):
        def evaluate(self, policy_input, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("supervisor が壊れた")

    config = control_config()
    harness = Harness(catalog, config=config)
    harness.loop._supervisor = BrokenSupervisor(config.policy.supervisor, harness.clock)
    result = harness.settle()

    assert result.tick.supervisor is None
    assert result.tick.state.supervisor_policy is None
    assert result.tick.state.active_controller is ControllerKind.FALLBACK


# ---------------------------------------------------------- 17. 3系統は独立に動く


def test_invariant_17_the_three_zones_take_independent_demands(catalog) -> None:
    """Front / Rear / Top を別々の値で動かせる（同じ値へ丸めない）。"""
    config = control_config(
        safety={"ramp_down_per_s": {"value": 1.0, "status": "provisional"}},
    )
    harness = Harness(catalog, config=config)
    harness.settle()
    harness.mode.command = manual(0.45, 0.6, 0.85)

    result = harness.tick()

    effective = {zone: result.tick.zones.get(zone).demand.effective for zone in Zone}
    assert effective[Zone.FRONT] == pytest.approx(0.45)
    assert effective[Zone.REAR] == pytest.approx(0.6)
    assert effective[Zone.TOP] == pytest.approx(0.85)
    assert result.hardware is not None
    pwms = {zone: result.hardware.get(zone).readback.pwm_raw for zone in Zone}
    assert len(set(pwms.values())) == 3


def test_invariant_17_a_zone_fault_only_forces_that_zone_to_max(catalog) -> None:
    """1つの zone の故障でその zone を Max にし、ほかの zone は運転を続ける（0028 §2.7）。"""
    harness = Harness(catalog)
    harness.settle()
    # 運転に入ってから front の tach だけを止める。起動前に止めると STARTUP のまま
    # 全 zone Max になり、「zone 単位の縮退」を確かめられない。
    harness.backend.fault_plan = SimulatedFaultPlan(tach_stall=frozenset({Zone.FRONT}))

    result = None
    for _ in range(8):
        result = harness.tick()
        if FaultCode.TACH_STALL in {fault.code for fault in result.tick.faults}:
            break

    assert result is not None
    stall = [fault for fault in result.tick.faults if fault.code is FaultCode.TACH_STALL]
    assert stall and stall[0].zone is Zone.FRONT
    assert result.tick.state.safety_state is SafetyState.DEGRADED
    assert result.tick.zones.front.demand.forced_max is True
    for zone in (Zone.REAR, Zone.TOP):
        demand = result.tick.zones.get(zone).demand
        assert demand.forced_max is False, f"{zone.value} まで Max にしている"
        assert demand.effective >= demand.safety_floor


# ----------------------------------------------------------------- 18. 再現できる


def test_invariant_18_the_same_inputs_produce_the_same_decision_trace(catalog) -> None:
    """同じ Replay・同じ時計・同じ設定なら tick の順序と中身が一致する。"""

    def run() -> list[dict[str, Any]]:
        harness = Harness(catalog)
        harness.settle()
        harness.run(3)
        return [json.loads(row) for row in harness.trace.rows]

    assert run() == run()


def test_invariant_18_each_tick_is_recorded_once_with_an_increasing_id(catalog) -> None:
    """tick ごとに1行。**保存に失敗しても制御は止めない。**"""
    harness = Harness(catalog)
    harness.settle()
    ids = [ControlTick.model_validate_json(row).tick_id for row in harness.trace.rows]
    assert ids == list(range(len(ids)))

    harness.trace.error = RuntimeError("保存先が落ちた")
    result = harness.tick()

    assert result.recorded is False
    assert result.hardware is not None


# -------------------------------------------- 19. 検証済み設定だけが active になる


def test_invariant_19_a_deadline_longer_than_the_period_is_rejected() -> None:
    """締め切りが周期より長い設定を採用しない（超過を検出する前に次が始まる）。"""
    documents = valid_documents()
    documents["safety.yaml"]["tick_deadline_ms"] = {"value": 2_000, "status": "provisional"}
    with pytest.raises(ValidationError, match="tick_deadline_ms"):
        SafetyConfig.model_validate(documents["safety.yaml"])


def test_invariant_19_a_watchdog_shorter_than_the_period_is_rejected() -> None:
    """1 周期ぶんの遅れで deadman が落ちる設定を採用しない。"""
    documents = valid_documents()
    documents["safety.yaml"]["watchdog_timeout_ms"] = {"value": 1_000, "status": "provisional"}
    with pytest.raises(ValidationError, match="watchdog_timeout_ms"):
        SafetyConfig.model_validate(documents["safety.yaml"])


def test_invariant_19_unapproved_hardware_mapping_never_takes_control(tmp_path: Path) -> None:
    """`provisional` の hardware mapping では制御を取らない（0028 §2.9 の承認点 3）。"""
    write_documents(tmp_path, valid_documents())
    config = Config(config_dir=tmp_path, db=tmp_path / "x.db", metrics=METRICS_PATH)

    with pytest.raises(ActuationNotApprovedError):
        build(config)
    assert main(_argv(tmp_path)) == EXIT_ACTUATION_NOT_APPROVED


def test_invariant_19_a_broken_hardware_mapping_leaves_the_bios_in_control(
    tmp_path: Path,
) -> None:
    """header を特定できない設定では**何も書かずに**終了する（0028 §2.7）。"""
    documents = valid_documents()
    write_documents(tmp_path, documents)
    (tmp_path / "fan-hardware.yaml").write_text("zones: {}\n", encoding="utf-8")

    assert main(_argv(tmp_path)) == EXIT_HARDWARE_CONFIG_INVALID


def test_invariant_19_invalid_safety_config_writes_max_only(tmp_path: Path) -> None:
    """hardware は正しく safety / policy が壊れているときは、全 zone Max だけを書く。"""
    documents = valid_documents()
    documents["fan-hardware.yaml"] = json.loads(hardware_config().model_dump_json())
    write_documents(tmp_path, documents)
    applied: list[Any] = []

    class Recorder:
        def __init__(self, config, binding) -> None:  # type: ignore[no-untyped-def]
            self._inner = SimulatedFanBackend(config=config, runtime_binding=binding)

        def apply(self, demands):  # type: ignore[no-untyped-def]
            applied.append(tuple(demands.get(zone).effective for zone in Zone))
            return self._inner.apply(demands)

    stats = run_config_invalid_max(
        Config(config_dir=tmp_path, metrics=METRICS_PATH),
        monotonic=ManualMonotonicClock(0),
        backend_factory=Recorder,
    )

    assert stats.emergency_max is True
    assert applied == [(1.0, 1.0, 1.0)]


def _argv(config_dir: Path) -> list[str]:
    return [
        "--config-dir",
        str(config_dir),
        "--db",
        str(config_dir / "control.db"),
        "--metrics",
        str(METRICS_PATH),
        "--max-ticks",
        "1",
    ]


# ------------------------------------------- 20. 遅れた tick を取り戻して連続実行しない


@dataclass
class FakeLoop:
    """scheduler だけを見るための最小の loop。制御の中身は持たない。"""

    tick_period_ms: int
    monotonic: ManualMonotonicClock
    cost_ms: int = 0
    calls: list[int] = field(default_factory=list)
    on_tick: Any = None

    def tick(self) -> Any:
        self.calls.append(self.monotonic.monotonic_ms())
        if self.cost_ms:
            self.monotonic.advance_ms(self.cost_ms)
        if self.on_tick is not None:
            self.on_tick()
        return _fake_result()


def _fake_result() -> Any:
    """`ControlDaemon` が読むぶんだけを持つ結果。"""
    from types import SimpleNamespace

    from coldaisle.control.loop import ControlTickResult

    zones = SimpleNamespace(get=lambda zone: SimpleNamespace(demand=SimpleNamespace(effective=1.0)))
    state = SimpleNamespace(
        operating_mode=OperatingMode.AUTO,
        safety_state=SafetyState.STARTUP,
        authority_stage=StaticAuthority().current_stage(),
        active_controller=None,
    )
    tick = SimpleNamespace(tick_id=0, ts_ms=0, state=state, faults=(), zones=zones)
    return ControlTickResult(
        tick=tick,  # type: ignore[arg-type]
        duration_ms=0,
        deadline_exceeded=False,
        recorded=False,
        trace_failed=False,
        hardware=None,
    )


def test_invariant_20_the_scheduler_skips_missed_slots_instead_of_catching_up() -> None:
    """周期を跨いだ tick のぶんを連続実行しない（0028 §2.6）。"""
    monotonic = ManualMonotonicClock(0)
    loop = FakeLoop(tick_period_ms=1_000, monotonic=monotonic, cost_ms=2_500)
    daemon = ControlDaemon(
        loop=loop,  # type: ignore[arg-type]
        monotonic=monotonic,
        sleep=lambda seconds: monotonic.advance_ms(round(seconds * 1_000)),
        stats=ControlStats(),
    )

    daemon.run(max_ticks=3)

    assert len(loop.calls) == 3
    # 1 tick が 2.5 周期かかるので、毎回 2 枠が飛ぶ。追いつくための連続実行はしない。
    assert daemon.stats.skipped_slots == 6
    gaps = [call - previous for previous, call in zip(loop.calls, loop.calls[1:], strict=False)]
    assert gaps == [3_000, 3_000]


def test_the_scheduler_stops_between_ticks_when_asked() -> None:
    """停止は tick の境目で効く。**tick の途中で止めない。**"""
    monotonic = ManualMonotonicClock(0)
    loop = FakeLoop(tick_period_ms=1_000, monotonic=monotonic)
    daemon = ControlDaemon(
        loop=loop,  # type: ignore[arg-type]
        monotonic=monotonic,
        sleep=lambda seconds: monotonic.advance_ms(1_000),
        stats=ControlStats(),
    )
    loop.on_tick = daemon.request_stop

    daemon.run()

    assert len(loop.calls) == 1
    assert daemon.stats.ticks == 1


# ------------------------------------------------- 21〜23. deadman（watchdog）


def test_invariant_21_the_heartbeat_is_sent_before_any_persistence(catalog) -> None:
    """**書き込みと検証の直後に heartbeat を出す。**

    降格の永続化（#92）と decision trace の保存（#82）はどちらも I/O を伴う。あとに置くと、
    保存先のロックで待たされているあいだ heartbeat が出ず、制御は終わっているのに
    deadman に殺される（Codex 4057225328）。
    """
    harness = Harness(catalog)
    harness.tick()

    # journal の書き残しと変化の検知（#92 / 決定記録 0072 §2.6）も trace の保存の後
    assert harness.order == ["watchdog", "authority", "trace", "authority_maintain"]
    assert harness.watchdog.beats == 1


def test_invariant_22_a_tick_that_never_completes_sends_no_heartbeat(catalog) -> None:
    """完了しなかった tick では heartbeat を出さない（deadman が効く）。"""

    class BrokenSafety:
        def evaluate(self, snapshot, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("safety が壊れた")

    harness = Harness(catalog, safety=BrokenSafety())
    with pytest.raises(RuntimeError):
        harness.tick()

    assert harness.watchdog.beats == 0


def test_invariant_22_a_failing_watchdog_does_not_stop_cooling(catalog) -> None:
    """heartbeat を送れなくても制御は続ける（本当に途切れていれば外の deadman が終わらせる）。"""
    harness = Harness(catalog)
    harness.watchdog.error = OSError("notify socket が詰まった")

    result = harness.tick()

    assert result.hardware is not None
    assert all(result.tick.zones.get(zone).demand.effective == 1.0 for zone in Zone)


def test_invariant_23_a_missing_notify_socket_is_not_a_silent_no_op(catalog, caplog) -> None:
    """deadman が無い環境を黙って no-op にしない（`--require-watchdog` なら起動しない）。"""
    monotonic = ManualMonotonicClock(0)
    with caplog.at_level("ERROR"):
        watchdog = create_watchdog(
            interval_ms=1_100, timeout_ms=5_000, monotonic=monotonic, environ={}
        )

    assert isinstance(watchdog, UnsupervisedWatchdog)
    assert any("deadman" in record.message for record in caplog.records)

    with pytest.raises(WatchdogUnavailableError):
        create_watchdog(
            interval_ms=1_100,
            timeout_ms=5_000,
            monotonic=monotonic,
            require=True,
            environ={},
        )


def test_invariant_23_the_unsupervised_watchdog_reports_a_late_heartbeat(caplog) -> None:
    """外の deadman が無くても、heartbeat の遅れを捨てない。"""
    monotonic = ManualMonotonicClock(0)
    watchdog = create_watchdog(interval_ms=400, timeout_ms=1_000, monotonic=monotonic, environ={})
    watchdog.notify()
    monotonic.advance_ms(500)
    with caplog.at_level("ERROR"):
        caplog.clear()
        watchdog.notify()
    assert caplog.records == []

    monotonic.advance_ms(5_000)
    with caplog.at_level("ERROR"):
        caplog.clear()
        watchdog.notify()

    assert any("heartbeat" in record.message for record in caplog.records)


def test_invariant_23_the_systemd_watchdog_sends_the_abi_datagram(tmp_path: Path) -> None:
    """`NOTIFY_SOCKET` へ送るのは固定の `WATCHDOG=1` だけ（値を組み立てない）。"""
    import socket

    address = str(tmp_path / "notify.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(address)
    try:
        watchdog = create_watchdog(
            interval_ms=1_100,
            timeout_ms=5_000,
            monotonic=ManualMonotonicClock(0),
            environ=_watchdog_env(address, 5_000),
        )
        assert isinstance(watchdog, SystemdWatchdog)
        assert listener.recv(64) == b"READY=1"
        watchdog.notify()
        assert listener.recv(64) == WATCHDOG_DATAGRAM
        watchdog.close()
    finally:
        listener.close()


def test_invariant_23_the_daemon_composition_always_wires_a_deadman(tmp_path: Path) -> None:
    """`build()` が deadman を配線する（`NullWatchdog` のまま本番に出ない）。"""
    documents = valid_documents()
    documents["fan-hardware.yaml"] = json.loads(hardware_config().model_dump_json())
    write_documents(tmp_path, documents)
    config = Config(
        config_dir=tmp_path,
        db=tmp_path / "control.db",
        metrics=METRICS_PATH,
        quality_rules=CONFIG_DIR / "quality.yaml",
    )

    daemon = build(config)
    try:
        assert isinstance(daemon.loop._watchdog, UnsupervisedWatchdog)
    finally:
        if daemon.store is not None:
            daemon.store.close()

    assert main([*_argv(tmp_path), "--require-watchdog"]) == EXIT_WATCHDOG_UNAVAILABLE


def test_invariant_23_the_startup_log_carries_the_premise_of_the_safety_decision(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """起動ログに Safety の裁定の前提を構造化で出す（#78）。

    tick が1つも保存されないまま止まった起動でも、T_SENSOR を外していたか・暫定値で
    回そうとしていたかを追えるようにする。decision trace と同じ内容である。
    """
    documents = valid_documents()
    documents["fan-hardware.yaml"] = json.loads(hardware_config().model_dump_json())
    write_documents(tmp_path, documents)
    config = Config(
        config_dir=tmp_path,
        db=tmp_path / "control.db",
        metrics=METRICS_PATH,
        quality_rules=CONFIG_DIR / "quality.yaml",
    )

    with caplog.at_level("INFO", logger="coldaisle"):
        daemon = build(config)
    try:
        safety = daemon.loop._safety
        fields = [
            getattr(record, logs.FIELDS_KEY)
            for record in caplog.records
            if record.getMessage() == "制御設定を読み込んだ"
        ]
        assert len(fields) == 1
        assert fields[0]["safety_config_is_provisional"] is safety.config_is_provisional
        assert fields[0]["safety_disabled_inputs"] == [
            reason.model_dump(mode="json") for reason in safety.disabled_inputs
        ]
        assert "t_sensor_disabled" in {item["code"] for item in fields[0]["safety_disabled_inputs"]}
        # JSON Lines へそのまま書ける形であること（AGENTS.md「ログは構造化」）。
        json.dumps(fields[0])
    finally:
        if daemon.store is not None:
            daemon.store.close()


def test_invariant_23_the_startup_log_carries_an_empty_premise_when_confirmed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """T_SENSOR 有効・暫定値なしなら、起動ログは空の一覧と false を出す（#78）。"""
    documents = valid_documents()
    documents["fan-hardware.yaml"] = json.loads(hardware_config().model_dump_json())
    documents["safety.yaml"] = confirmed_safety_document()
    write_documents(tmp_path, documents)
    config = Config(
        config_dir=tmp_path,
        db=tmp_path / "control.db",
        metrics=METRICS_PATH,
        quality_rules=CONFIG_DIR / "quality.yaml",
        t_sensor_metric=T_SENSOR_METRIC,
    )

    with caplog.at_level("INFO", logger="coldaisle"):
        daemon = build(config)
    try:
        fields = [
            getattr(record, logs.FIELDS_KEY)
            for record in caplog.records
            if record.getMessage() == "制御設定を読み込んだ"
        ]
        assert len(fields) == 1
        assert fields[0]["safety_config_is_provisional"] is False
        assert fields[0]["safety_disabled_inputs"] == []
    finally:
        if daemon.store is not None:
            daemon.store.close()


def _watchdog_env(address: str, usec_ms: int, *, pid: int | None = None) -> dict[str, str]:
    """`WatchdogSec` が有効なときに systemd が渡す環境。"""
    env = {NOTIFY_SOCKET_ENV: address, WATCHDOG_USEC_ENV: str(usec_ms * 1_000)}
    if pid is not None:
        env[WATCHDOG_PID_ENV] = str(pid)
    return env


def test_invariant_24_a_notify_socket_alone_is_not_proof_of_a_deadman(tmp_path: Path) -> None:
    """**通知先があることを deadman の証拠にしない**（Codex 4057548959）。

    `Type=notify` なら `WatchdogSec` が無くても `NOTIFY_SOCKET` は渡る。それだけで
    `--require-watchdog` を通すと、`WATCHDOG=1` は誰にも見られないまま「deadman あり」
    として運転してしまう。
    """
    import socket

    address = str(tmp_path / "notify.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(address)
    try:
        with pytest.raises(WatchdogUnavailableError, match=WATCHDOG_USEC_ENV):
            create_watchdog(
                interval_ms=1_100,
                timeout_ms=5_000,
                monotonic=ManualMonotonicClock(0),
                require=True,
                environ={NOTIFY_SOCKET_ENV: address},
            )
    finally:
        listener.close()


def test_invariant_24_a_watchdog_meant_for_another_process_is_not_ours(tmp_path: Path) -> None:
    """`WATCHDOG_PID` が別 process を指していれば、その deadman は自分を見ていない。"""
    import os
    import socket

    address = str(tmp_path / "notify.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(address)
    try:
        with pytest.raises(WatchdogUnavailableError):
            create_watchdog(
                interval_ms=1_100,
                timeout_ms=5_000,
                monotonic=ManualMonotonicClock(0),
                require=True,
                environ=_watchdog_env(address, 5_000, pid=os.getpid() + 1),
            )
        watchdog = create_watchdog(
            interval_ms=1_100,
            timeout_ms=5_000,
            monotonic=ManualMonotonicClock(0),
            environ=_watchdog_env(address, 5_000, pid=os.getpid()),
        )
        assert isinstance(watchdog, SystemdWatchdog)
        watchdog.close()
    finally:
        listener.close()


def test_invariant_24_a_watchdog_shorter_than_the_heartbeat_never_starts(tmp_path: Path) -> None:
    """時間切れが heartbeat の間隔に足りない unit では**制御を取らない。**

    起動できてしまうと、健全な運転のまま殺されて再起動を繰り返す。
    """
    import socket

    address = str(tmp_path / "notify.sock")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(address)
    try:
        with pytest.raises(WatchdogUnavailableError, match="短すぎる"):
            create_watchdog(
                interval_ms=1_100,
                timeout_ms=5_000,
                monotonic=ManualMonotonicClock(0),
                environ=_watchdog_env(address, 2_000),
            )
    finally:
        listener.close()


def test_invariant_26_a_dead_notify_socket_is_reported_as_a_watchdog_failure(
    tmp_path: Path,
) -> None:
    """通知先が消えている失敗を、素の `OSError` のまま外へ出さない（Codex 4057548964）。

    素通しすると、起動時の分類が「設定が不正」へ落ちて全 zone Max を書いてしまう。
    `READY=1` を送れないのは通知の I/O の失敗で、恒久的な食い違い（終了コード 4）とは
    分ける（決定記録 0080 §2.4。終了コード 6）。
    """
    stale = str(tmp_path / "gone.sock")

    with pytest.raises(WatchdogNotifyIoError, match=NOTIFY_SOCKET_ENV) as raised:
        create_watchdog(
            interval_ms=1_100,
            timeout_ms=5_000,
            monotonic=ManualMonotonicClock(0),
            environ=_watchdog_env(stale, 5_000),
        )
    assert not isinstance(raised.value, WatchdogUnavailableError)


def test_invariant_25_the_trace_store_cannot_wait_longer_than_a_tick_deadline(
    tmp_path: Path,
) -> None:
    """decision trace の保存の待ちに上限を掛ける（Codex 4057548962）。

    既定の 5 秒待つと、保存が終わるまで次の tick が始まらず、heartbeat の間隔が
    deadman の時間切れを超える。**制御を止めずに、落ちた記録は見えるようにする。**
    """
    documents = valid_documents()
    documents["fan-hardware.yaml"] = json.loads(hardware_config().model_dump_json())
    write_documents(tmp_path, documents)
    config = Config(
        config_dir=tmp_path,
        db=tmp_path / "control.db",
        metrics=METRICS_PATH,
        quality_rules=CONFIG_DIR / "quality.yaml",
    )

    daemon = build(config)
    try:
        assert daemon.store is not None
        busy_timeout_ms = daemon.store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        deadline_ms = daemon.loop.tick_deadline_ms
        assert busy_timeout_ms <= deadline_ms
        # 最悪でも「保存の待ち + 次の tick」が deadman の時間切れに収まる。
        assert (
            busy_timeout_ms + heartbeat_interval_ms(daemon.loop._config.safety)
            < daemon.loop._config.safety.watchdog_timeout_ms.value
        )
    finally:
        if daemon.store is not None:
            daemon.store.close()


def test_invariant_25_a_dropped_trace_is_counted_and_control_continues(catalog) -> None:
    """保存に失敗した記録を黙って捨てない。**制御は止めない。**"""
    harness = Harness(catalog)
    harness.trace.error = RuntimeError("保存先が落ちた")

    result = harness.tick()

    assert result.trace_failed is True
    assert result.recorded is False
    assert result.hardware is not None

    daemon = ControlDaemon(loop=harness.loop, monotonic=harness.monotonic)
    daemon._record(result)
    assert daemon.stats.trace_dropped == 1


def test_invariant_22_a_hung_tick_leaves_a_gap_longer_than_the_deadman(catalog) -> None:
    """**tick が固まれば heartbeat が途切れる。** 実運用の時間切れで確かめる。"""
    harness = Harness(catalog)
    harness.tick()
    watchdog_ms = harness.config.safety.watchdog_timeout_ms.value

    # 収集層が固まった tick を1つ作る（書き込みと検証が終わるまで heartbeat は出ない）。
    harness.telemetry.cost_ms = watchdog_ms + 1_000
    harness.tick()

    gaps = [
        later - earlier
        for earlier, later in zip(
            harness.watchdog.beats_at, harness.watchdog.beats_at[1:], strict=False
        )
    ]
    assert gaps and max(gaps) > watchdog_ms


def test_invariant_26_startup_failures_are_reported_by_their_own_kind(tmp_path: Path) -> None:
    """起動時の失敗を**種類ごとに**返す（設定不正と環境の失敗を混ぜない）。

    ここを1つの `Exception` にまとめると、Metric Catalog が読めないだけで
    0028 §2.7 の「設定不正なら全 zone Max」が走る。
    """
    documents = valid_documents()
    documents["fan-hardware.yaml"] = json.loads(hardware_config().model_dump_json())
    write_documents(tmp_path, documents)
    base = Config(
        config_dir=tmp_path,
        db=tmp_path / "control.db",
        metrics=METRICS_PATH,
        quality_rules=CONFIG_DIR / "quality.yaml",
    )

    # Metric Catalog が無い → 制御を取らない（BIOS の制御のまま）。
    with pytest.raises(StartupEnvironmentError):
        build(base_with(base, metrics=tmp_path / "missing-metrics.yaml"))
    assert (
        main(
            [
                *_argv(tmp_path),
                "--quality-rules",
                str(CONFIG_DIR / "quality.yaml"),
                "--metrics",
                str(tmp_path / "missing-metrics.yaml"),
            ]
        )
        == EXIT_STARTUP_ENVIRONMENT
    )

    # safety.yaml が不正 → 0028 §2.7 の「全 zone Max」。
    broken = valid_documents()
    broken["fan-hardware.yaml"] = json.loads(hardware_config().model_dump_json())
    broken["safety.yaml"]["tick_deadline_ms"] = {"value": 999_999, "status": "provisional"}
    write_documents(tmp_path, broken)
    with pytest.raises(ControlConfigInvalidError):
        build(base)
    assert main([*_argv(tmp_path), "--quality-rules", str(CONFIG_DIR / "quality.yaml")]) == 1


def base_with(config: Config, **overrides: Any) -> Config:
    from dataclasses import replace

    return replace(config, **overrides)


def test_invariant_19_a_watchdog_that_only_covers_one_period_is_rejected() -> None:
    """heartbeat は tick ごとにしか出ないので、時間切れは2周期ぶん以上にする。"""
    documents = valid_documents()
    documents["safety.yaml"]["watchdog_timeout_ms"] = {"value": 1_500, "status": "provisional"}
    with pytest.raises(ValidationError, match="watchdog_timeout_ms"):
        SafetyConfig.model_validate(documents["safety.yaml"])


# ------------------------------------------------------------- 入力契約の組み立て


def test_the_input_contract_is_derived_from_the_validated_config(catalog) -> None:
    """契約を手書きの表にせず、設定が指している metric から数え直す。"""
    config = control_config()
    contract = build_input_contract(config, catalog)

    metrics = {spec.metric: spec for spec in contract.signals}
    assert "gpu.0.hotspot" in metrics, "Guard の trigger が契約から漏れている"
    assert "air.room" in metrics, "派生 trigger の材料が契約から漏れている"
    assert metrics["cpu.package"].stale_after_ms == config.safety.telemetry.cpu_ms.value
    assert metrics["power.gpu.0"].stale_after_ms == config.safety.telemetry.gpu_ms.value
    assert contract.critical_groups[0].code == "air_telemetry"


def test_an_input_without_a_known_delay_is_rejected_before_startup(catalog) -> None:
    """許容遅延を決められない metric を、既定値で黙って通さない。"""
    documents = valid_documents()
    documents["fan-policy.yaml"]["workload_regime"]["cpu_power"]["metric"] = "power.cpu.package"
    config = control_config()
    policy = config.policy.model_copy(
        update={
            "fallback_temperature_inputs": config.policy.fallback_temperature_inputs.model_copy(
                update={
                    "top": config.policy.fallback_temperature_inputs.top.model_copy(
                        update={"metrics": ("board.chipset",)}
                    )
                }
            )
        }
    )
    broken = config.model_copy(update={"policy": policy})

    with pytest.raises(ValueError, match="許容遅延を決められない"):
        build_input_contract(broken, catalog)


def test_the_store_source_only_returns_metrics_in_the_contract(catalog, tmp_path: Path) -> None:
    """契約に無い metric を制御へ渡さない（State Estimator が拒む前に絞る）。"""

    class FakeStore:
        def latest(self):  # type: ignore[no-untyped-def]
            from coldaisle.store.models import LatestReading

            return {
                "cpu.package": LatestReading(
                    metric="cpu.package", ts_ms=1, value=50.0, quality=Quality.OK, age_ms=0
                ),
                "humidity.room": LatestReading(
                    metric="humidity.room", ts_ms=1, value=40.0, quality=Quality.OK, age_ms=0
                ),
            }

    source = StoreTelemetrySource(FakeStore(), frozenset({"cpu.package"}))  # type: ignore[arg-type]

    assert [sample.metric for sample in source.read()] == ["cpu.package"]
