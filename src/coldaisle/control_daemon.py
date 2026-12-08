"""3系統 Fan 制御デーモン（`coldaisle-fand`）の合成と常駐ループ。#74

決定記録 0028 §2.2 のとおり、**hwmon の PWM へ書き込むのはこのプロセスの Hardware Backend
だけ**である。backend は `--backend` で選ぶ（決定記録 0118 §2.5）。**既定は `simulated`**
（`SimulatedFanBackend`。実機へ書かない）で、`hwmon` のときだけ実機の `HwmonFanBackend` を組む。
開発機で引数を付け忘れて実機の Fan に書かないためである。

`hwmon` の backend は起動時に header を特定し、引き継ぎ記録（`safety_handoff.HANDOFF_RECORD_PATH`。
path はここから渡す。決定記録 0080 §2.7 の 6）を書いてから、最初の tick で takeover の Max を書く。
正常停止（SIGTERM・`--max-ticks`）では元の制御へ返し、全 zone を返せたときだけ記録を消す
（0080 §2.8）。例外・終了コード 7 の経路では返さず、記録を残して `ExecStopPost` の Max に任せる。

起動時の設定の扱いは 0028 §2.7 に従う。

| 状態 | 動作 |
|---|---|
| `fan-hardware.yaml` が不正 | **制御を取らない。** BIOS の制御のまま 0 以外で終了する |
| hardware は正しいが承認前（`provisional`） | 制御を取らない（0028 §2.9 の承認点 3） |
| hardware は正しく、ほかが不正・不在 | 制御を取り、**全 zone を Max**（`config_invalid`） |
| すべて正しく air-balance が `uncalibrated` | Air Balance を**無効**にして通常運転 |
| すべて正しく air-balance が `calibrated` | Air Balance を有効にして通常運転 |

「ほか」は `safety.yaml` / `fan-policy.yaml` / `air-balance.yaml`。Air Balance を無効にしても
Critical Safety と Reactive Guard は変わらない。

どの場合も `STARTUP` の Max を通ってから通常の制御へ入る。

制御権（Authority Stage）の正本は `--authority-root` の `authority.json`（`AuthorityStore`。
決定記録 0057）で、`AuthorityRuntime` が毎 tick 読み、管理ソケットの降格を受け、外の process
（人の CLI）が journal を変えたことを heartbeat の後の `stat` で知る（決定記録 0072 §2.6）。
**起動時に journal を読めなければ制御を取らない**（0057 §2.1。壊れた journal を「記録の無い
状態」と読み替えない）。走行中に読めなくなったら止めずに `SHADOW` へ下げる。

運転モードは管理ソケット（`config/control-admin.yaml`。決定記録 0072）から受ける。
**入口を開けなくても制御は止めない**（設定が不正・`SO_PEERCRED` が無いときは `AUTO` のまま
運転し、error を残す）。受付スレッドが走行中に死んだら、loop が自分で全 zone を Max にして
再起動まで保つ（0072 §2.2）。`air-balance.yaml` の扱いは
決定記録 0073 §2.2 に従う。「無い」を「無効」と読まない。

**動作中に設定を読み直さない**（0028 §2.7）。反映は再起動で行い、再起動は必ず
`STARTUP` の Max を通る。

終了コードは決定記録 0080 §2.4 に従う。unit の `RestartPreventExitStatus=3 4` と対になる
（3 と 4 は人が直すまで結果が変わらない失敗だけに使い、一時的でありうる失敗は 5〜7 にする）。

| 終了 | 意味 | 制御を取ったか | 再起動 |
|---|---|---|---|
| 1 | `config_invalid` で Max を書いた（未捕捉の例外も 1） | 取った | する |
| 2 | `fan-hardware.yaml` が不正・header を一意に特定できない | 取っていない | する |
| 3 | hardware mapping が `provisional` | 取っていない | しない |
| 4 | deadman が恒久的に使えない（`WATCHDOG_USEC` の不在・不正・長短） | 取っていない | しない |
| 5 | 制御設定以外（`db_not_writable`・未確認の driver・記録の失敗など） | 取っていない | する |
| 6 | 通知の I/O の失敗（socket を作れない・`READY=1` を送れない） | 取っていない | する |
| 7 | takeover 後に書き込みの失敗が `hardware_write_fail_exit_ms` 続いた | 取った | する |
"""

from __future__ import annotations

import argparse
import faulthandler
import logging
import os
import signal
import socket
import sqlite3
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType

from coldaisle import logs, safety_handoff
from coldaisle.clock import Clock, MonotonicClock, SystemMonotonicClock, WallClock
from coldaisle.control.authority import AuthorityRuntime, AuthorityStore
from coldaisle.control.config import (
    CONFIG_FILENAMES,
    ControlConfig,
    FanHardwareConfig,
    SafetyConfig,
    load_fan_hardware_document,
)
from coldaisle.control.fallback.controller import FallbackController
from coldaisle.control.fallback.gate import ControllerGate
from coldaisle.control.hardware import (
    FanHardwareBackend,
    FanHardwareResult,
    HandsBackOnStop,
    HwmonFanBackend,
    HwmonHeaderNotIdentifiedError,
    HwmonStartupError,
    SimulatedFanBackend,
)
from coldaisle.control.hint_gate import derive_hint_gate_spec
from coldaisle.control.learned_handoff import (
    AvailableCalibration,
    LearnedHintCertification,
    LearnedHintComponents,
    UnavailableCalibration,
)
from coldaisle.control.logging import ControlTraceLogger
from coldaisle.control.loop import (
    ControlLoop,
    ControlTickResult,
    StaticOperatingMode,
    SupervisorOutputSource,
    TelemetrySample,
    Watchdog,
    air_balance_input_metrics,
    build_input_contract,
)
from coldaisle.control.model.calibration_digest import RuntimeCalibration
from coldaisle.control.operating_mode import AdminAuthorityCommand
from coldaisle.control.reactive.guard import ReactiveGuard
from coldaisle.control.registry_binding import RegistryBinding
from coldaisle.control.safety.critical import (
    ControlRuntimeBinding,
    CriticalSafety,
    DemandComposer,
    create_control_runtime_binding,
    create_emergency_control_runtime,
)
from coldaisle.control.safety.write_fail_exit import (
    HardwareWriteFailureExit,
    HardwareWriteFailureExitError,
)
from coldaisle.control.schema import (
    HintCertificateRef,
    PerZone,
    WorkloadHintStage,
    Zone,
    workload_hint_stage_rank,
)
from coldaisle.control.shadow.record import ShadowRecorder
from coldaisle.control.state import ControlInputContract, ControlStateEstimator
from coldaisle.control.supervisor.policy import SupervisorCoordinator
from coldaisle.control.supervisor.regime import WorkloadRegimeEstimator
from coldaisle.control.supervisor.workload_hint import (
    HintCertificationLatch,
    WorkloadHintTracker,
    effective_stage,
)
from coldaisle.control_admin import ControlAdminEntry, open_control_admin
from coldaisle.control_admin.runtime import new_run_id
from coldaisle.hint_certification import (
    HintCertificateSource,
    HintCertificationResult,
    certificate_trace_ref,
    verify_hint_certificate,
)
from coldaisle.learned_channel import (
    DisabledLearnedChannel,
    LearnedChannelEntry,
    open_learned_channel,
)
from coldaisle.learned_channel.hint_shadow import (
    HintDomainTracker,
    HintShadowExpectations,
    HintShadowIntake,
    HintShadowWriter,
    hint_keys_by_band,
)
from coldaisle.learned_channel.mailbox import LearnedMailbox
from coldaisle.learned_channel.registry_watch import RegistryWatch, read_startup_registry
from coldaisle.metrics import MetricCatalog
from coldaisle.startup_calibration import read_runtime_calibration as read_runtime_calibration
from coldaisle.startup_calibration import read_startup_calibration
from coldaisle.store import QualityRules, SqliteStore
from coldaisle.workload_hint_reader import HintMailbox, WorkloadHintReader, open_events_reader

LOGGER = logging.getLogger("coldaisle.control")

DEFAULT_CONFIG_DIR = Path("config")
DEFAULT_DB = Path("var/coldaisle.db")
DEFAULT_METRICS = Path("config/metrics.yaml")
DEFAULT_QUALITY_RULES = Path("config/quality.yaml")
DEFAULT_ADMIN_CONFIG = Path("config/control-admin.yaml")
DEFAULT_AUTHORITY_ROOT = Path("var/authority")
"""`authority.json` を置くディレクトリ（`--db` と同じく場所であって閾値ではない）。

本番は `coldaisle-fand` の実行ユーザーと昇格を行う人だけが書ける場所を指定する（0072 §2.5）。
"""

DEFAULT_REGISTRY_LIMITS = Path("config")
"""`model-registry.yaml`（Registry の読み込みの上限）のディレクトリ。

`coldaisle-authority` の `--registry-limits` と同じ既定。
"""

EXIT_HARDWARE_CONFIG_INVALID = 2
"""`fan-hardware.yaml` が不正・header を一意に特定できず、制御を取らずに終えた（0028 §2.7）。"""

EXIT_ACTUATION_NOT_APPROVED = 3
"""hardware mapping が `provisional` で、実機の制御を取る承認が無い（0028 §2.9）。"""

EXIT_WATCHDOG_UNAVAILABLE = 4
"""外部の deadman が**恒久的に**使えない（0028 §2.6 / 決定記録 0060 §2.7 / 0080 §2.3・§2.4）。

unit か `safety.yaml` の食い違いで、人が直すまで結果が変わらない。**4 はこの意味だけに使う**
（`RestartPreventExitStatus` で再起動しない）。
"""

EXIT_STARTUP_ENVIRONMENT = 5
"""制御設定**以外**の理由で起動できない。**制御を取らない**（BIOS の制御のまま）。

DB に書けない（`db_not_writable`。決定記録 0080 §2.1）もここに入る。人が権限を直せば次の
起動でそのまま戻れるよう、再起動する側の終了コードにする。
"""

EXIT_NOTIFY_IO_FAILED = 6
"""通知の I/O の失敗（socket を作れない・`READY=1` を送れない。決定記録 0080 §2.4）。

fd の枯渇や systemd 側の一時的な不調など、同じ設定で次は通りうる。4 に混ぜると
`RestartPreventExitStatus` で一時的な失敗のまま制御が戻らない。**制御は取っていない**
（`READY=1` は takeover の前に送る）。
"""

EXIT_HARDWARE_WRITE_FAILED = 7
"""takeover 後、hwmon へ書けない状態が `hardware_write_fail_exit_ms` 続いた（0080 §2.6）。

**引き継ぎ記録を消さずに**終わり、`ExecStopPost` が root で Max を書いてから再起動する。
"""

NOTIFY_SOCKET_ENV = "NOTIFY_SOCKET"
"""systemd が `Type=notify` のサービスへ渡す通知先。**この名前は ABI で、調整値ではない。**"""

WATCHDOG_USEC_ENV = "WATCHDOG_USEC"
"""`WatchdogSec` が有効なときだけ渡る時間切れ（マイクロ秒）。**deadman の有無はこれで決まる。**"""

WATCHDOG_PID_ENV = "WATCHDOG_PID"
"""`WATCHDOG_USEC` が誰宛かを示す PID。自分宛でなければ deadman は自分を見ていない。"""

WATCHDOG_DATAGRAM = b"WATCHDOG=1"
READY_DATAGRAM = b"READY=1"
"""sd_notify の ABI。値を組み立てる余地を残さない。"""

HEARTBEAT_INTERVALS_PER_TIMEOUT = 2
"""時間切れのあいだに入れる heartbeat の最低回数。

systemd が `WatchdogSec` の半分の間隔で通知することを求めている ABI 側の前提で、
運用で調整する値ではない。`safety.yaml` の側も同じ式で検証している。
"""


def heartbeat_interval_ms(safety: SafetyConfig) -> int:
    """heartbeat の間隔として見込む最悪値（ミリ秒）。

    heartbeat は tick ごとにしか出ない。次の tick が始まるまで（最悪 `tick_ms`）と、
    その tick の処理（最悪 `tick_deadline_ms`）を合わせた分だけ空きうる。
    """
    return safety.tick_ms.value + safety.tick_deadline_ms.value


class WatchdogUnavailableError(RuntimeError):
    """外部の deadman が**恒久的に**使えない（終了コード 4。決定記録 0080 §2.4）。

    通知先が無い・時間切れが無効・間隔が足りない・`safety.yaml` より長い、のどれか。
    **通知の I/O の失敗はここに入れない**（`WatchdogNotifyIoError`）。
    """


class WatchdogNotifyIoError(RuntimeError):
    """通知の I/O の失敗（socket を作れない・送れない。終了コード 6。決定記録 0080 §2.4）。

    **`WatchdogUnavailableError` の派生にしない。** 派生にすると、呼び出し側の
    `except WatchdogUnavailableError` に吸われて終了コード 4（再起動しない）になり、
    一時的な失敗のまま制御が戻らない。
    """


class DbNotWritableError(RuntimeError):
    """DB（`--db`）に権限の理由で書けない（`db_not_writable`。決定記録 0080 §2.1）。

    ``fields`` は構造化ログにそのまま載せる。書けなかった path・mode・所有者・gid と、
    fand の uid・gid・補助グループを持つ。
    """

    def __init__(self, message: str, *, fields: dict[str, object]) -> None:
        super().__init__(message)
        self.fields = fields


class DbLockUnavailableError(RuntimeError):
    """DB の書き込みの lock を `busy_timeout` の間に取れなかった（`SQLITE_BUSY`）。

    **権限の失敗と取り違えない**（決定記録 0080 §2.1）。取り込みの書き込みと重なっただけで、
    権限を直す必要は無い。
    """


class ControlConfigInvalidError(RuntimeError):
    """`safety.yaml` / `fan-policy.yaml` / `air-balance.yaml` が無い・不正。

    0028 §2.7 の「全 zone Max」の条件。`air-balance.yaml` の不在と、`thermal_inputs` の
    metric を Metric Catalog で検証できないことも含む（決定記録 0073 §2.2 / §2.4）。
    """


class StartupEnvironmentError(RuntimeError):
    """制御設定**以外**（Metric Catalog・品質規則・ストアなど）の理由で起動できない。

    **0028 §2.7 の「設定不正なら Max」には当たらない。** あの規則は制御設定そのものが
    読めない場合のもので、ここに混ぜると「DB が一時的に開けない」だけで Max を書く
    ことになる。制御を取らず、BIOS の制御（Safety-0）のまま終了する。
    """


class SystemdWatchdog:
    """`NOTIFY_SOCKET` へ `WATCHDOG=1` を送る deadman（0028 §2.6）。

    **書けるのはこの2つの固定 datagram だけ**で、値を引数から組み立てない。
    送信に失敗したら例外にする。握りつぶすと、heartbeat が届いていないのに
    「通知した」ことになり、deadman が無いのと同じになる。
    """

    __slots__ = ("_address", "_socket")

    def __init__(self, address: str) -> None:
        if not address:
            raise WatchdogUnavailableError(f"{NOTIFY_SOCKET_ENV} が空")
        # systemd の abstract namespace（先頭が `@`）を AF_UNIX の表現へ直す。
        self._address = "\0" + address[1:] if address.startswith("@") else address
        try:
            self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)
        except OSError as error:
            # fd の枯渇など一時的でありうる。再起動する終了コード 6（決定記録 0080 §2.4）
            raise WatchdogNotifyIoError(f"通知用 socket を作れない: {error}") from error

    def ready(self) -> None:
        """起動を伝える（`Type=notify` の service が待っている）。"""
        self._send(READY_DATAGRAM)

    def notify(self) -> None:
        """1 tick を書き終えたことを伝える。"""
        self._send(WATCHDOG_DATAGRAM)

    def close(self) -> None:
        """socket を閉じる。"""
        self._socket.close()

    def _send(self, payload: bytes) -> None:
        """**失敗を素の `OSError` のまま外へ出さない。**

        通知先が消えている・権限が無いといった失敗を素通しすると、呼び出し側が
        「設定が不正」など**別の種類の失敗**として扱ってしまう（起動時の分類が狂う）。
        """
        try:
            self._socket.sendto(payload, self._address)
        except OSError as error:
            # 設定の食い違いではなく I/O の失敗。再起動する終了コード 6（決定記録 0080 §2.4）
            raise WatchdogNotifyIoError(f"{NOTIFY_SOCKET_ENV} へ通知できない: {error}") from error


class UnsupervisedWatchdog:
    """外部の deadman が無い環境（手元実行・試験）の代わり。**黙って何もしない訳ではない。**

    `NullWatchdog` をそのまま本番に置くと、hang しても誰も気づかない。この実装は
    起動時に「deadman が無い」ことを error として残し、heartbeat の間隔が
    `watchdog_timeout_ms` を超えたらそのつど記録する。**プロセスを殺す力は無い**ので、
    本番の service では `--require-watchdog` で `SystemdWatchdog` を必須にする。
    """

    __slots__ = ("_last_mono_ms", "_monotonic", "_timeout_ms")

    def __init__(self, *, timeout_ms: int, monotonic: MonotonicClock) -> None:
        self._timeout_ms = timeout_ms
        self._monotonic = monotonic
        self._last_mono_ms: int | None = None
        LOGGER.error(
            "外部の deadman が無い状態で起動する（hang しても停止させられない）",
            extra={
                logs.FIELDS_KEY: {
                    "notify_socket": None,
                    "watchdog_timeout_ms": timeout_ms,
                    "hint": "systemd の Type=notify と WatchdogSec、または --require-watchdog",
                }
            },
        )

    def notify(self) -> None:
        """heartbeat の間隔だけを見る。**遅れを黙って捨てない。**"""
        now_ms = self._monotonic.monotonic_ms()
        previous = self._last_mono_ms
        self._last_mono_ms = now_ms
        if previous is not None and now_ms - previous > self._timeout_ms:
            LOGGER.error(
                "control tick の heartbeat が deadman の時間切れを超えた",
                extra={
                    logs.FIELDS_KEY: {
                        "gap_ms": now_ms - previous,
                        "watchdog_timeout_ms": self._timeout_ms,
                    }
                },
            )


def enabled_watchdog_interval_ms(environ: Mapping[str, str]) -> int | None:
    """systemd が**この process に対して**有効にした deadman の時間切れ（ミリ秒。切り捨て）。

    **`NOTIFY_SOCKET` の有無を deadman の証拠にしない。** 通知先は `Type=notify` なら
    `WatchdogSec` が無くても渡るので、それだけを見ると「`WATCHDOG=1` は届くが誰も
    見ていない」状態を「deadman あり」と誤認する（sd_watchdog_enabled(3) と同じ判定にする）。
    """
    usec = enabled_watchdog_usec(environ)
    return None if usec is None else usec // 1_000


def enabled_watchdog_usec(environ: Mapping[str, str]) -> int | None:
    """`enabled_watchdog_interval_ms` と同じ判定で、値をマイクロ秒のまま返す。

    `safety.yaml` より長いかの比較（決定記録 0080 §2.3）はこちらで行う。ミリ秒へ切り捨てて
    から比べると、1ms 未満だけ長い `WatchdogSec` を「等しい」と読んで通してしまう。
    """
    raw = environ.get(WATCHDOG_USEC_ENV, "")
    if not raw:
        return None
    try:
        usec = int(raw)
    except ValueError:
        LOGGER.error(
            "watchdog の時間切れが整数ではない",
            extra={logs.FIELDS_KEY: {WATCHDOG_USEC_ENV: raw}},
        )
        return None
    if usec <= 0:
        return None
    owner = environ.get(WATCHDOG_PID_ENV, "")
    if owner:
        try:
            owner_pid = int(owner)
        except ValueError:
            LOGGER.error(
                "watchdog の宛先 PID が整数ではない",
                extra={logs.FIELDS_KEY: {WATCHDOG_PID_ENV: owner}},
            )
            return None
        if owner_pid != os.getpid():
            # 親から引き継いだ環境変数。この process の heartbeat は見られていない。
            LOGGER.error(
                "watchdog の宛先がこの process ではない",
                extra={logs.FIELDS_KEY: {WATCHDOG_PID_ENV: owner_pid, "pid": os.getpid()}},
            )
            return None
    return usec


def create_watchdog(
    *,
    interval_ms: int,
    timeout_ms: int,
    monotonic: MonotonicClock,
    require: bool = False,
    environ: Mapping[str, str] | None = None,
) -> Watchdog:
    """環境に応じた deadman を作る。**既定を無音の no-op にしない。**

    `timeout_ms` は `safety.yaml` が意図した時間切れ、実際に効くのは systemd が渡す
    `WATCHDOG_USEC` である。**効くほうで間隔を検証する。**

    `WATCHDOG_USEC` が `safety.yaml` の `watchdog_timeout_ms` より**長い**ときは起動しない
    （終了コード 4。決定記録 0080 §2.3）。所有者が承認した deadman より遅い deadman で
    運転することになるからである。短いときは起動する（より厳しい deadman）が warning を残す。
    どちらの検査も `READY=1` を送る前（takeover の前）に行う。

    恒久的な食い違いは `WatchdogUnavailableError`（終了コード 4）、通知の I/O の失敗は
    `WatchdogNotifyIoError`（終了コード 6）で返す（0080 §2.4）。
    """
    env = os.environ if environ is None else environ
    address = env.get(NOTIFY_SOCKET_ENV, "")
    enabled_usec = enabled_watchdog_usec(env)
    enabled_ms = None if enabled_usec is None else enabled_usec // 1_000
    if enabled_usec is not None and enabled_ms is not None:
        # 時間切れが有効でも、heartbeat が tick ごとにしか出ない以上、間隔が足りなければ
        # 健全な運転でも殺される。**再起動を繰り返す構成で制御を取らない。**
        required_ms = interval_ms * HEARTBEAT_INTERVALS_PER_TIMEOUT
        if enabled_ms < required_ms:
            raise WatchdogUnavailableError(
                f"{WATCHDOG_USEC_ENV} が heartbeat の間隔に対して短すぎる: "
                f"watchdog={enabled_ms}ms; heartbeat_interval={interval_ms}ms; "
                f"required>={required_ms}ms"
            )
        if enabled_usec > timeout_ms * 1_000:
            raise WatchdogUnavailableError(
                f"{WATCHDOG_USEC_ENV} が safety.yaml の watchdog_timeout_ms より長い: "
                f"watchdog={enabled_usec}us; watchdog_timeout_ms={timeout_ms}ms"
                "（WatchdogSec を watchdog_timeout_ms と同じ値にする。決定記録 0080 §2.3）"
            )
        if enabled_usec < timeout_ms * 1_000:
            LOGGER.warning(
                "systemd の WatchdogSec と safety.yaml の watchdog_timeout_ms が違う",
                extra={
                    logs.FIELDS_KEY: {
                        "systemd_watchdog_ms": enabled_ms,
                        "watchdog_timeout_ms": timeout_ms,
                    }
                },
            )
    if address and enabled_ms is not None:
        watchdog = SystemdWatchdog(address)
        watchdog.ready()
        LOGGER.info(
            "systemd の deadman へ heartbeat を送る",
            extra={
                logs.FIELDS_KEY: {
                    "systemd_watchdog_ms": enabled_ms,
                    "watchdog_timeout_ms": timeout_ms,
                    "heartbeat_interval_ms": interval_ms,
                }
            },
        )
        return watchdog
    if require:
        missing = []
        if not address:
            missing.append(NOTIFY_SOCKET_ENV)
        if enabled_ms is None:
            missing.append(f"有効な {WATCHDOG_USEC_ENV}")
        raise WatchdogUnavailableError(
            f"--require-watchdog が指定されているのに deadman が無い（{', '.join(missing)}）"
        )
    return UnsupervisedWatchdog(timeout_ms=timeout_ms, monotonic=monotonic)


DB_SIDE_FILE_SUFFIXES = ("-wal", "-shm", "-journal")
"""SQLite が DB の隣に作るファイル（ABI。調整値ではない）。1つでも書けなければ DB に書けない。"""

_SQLITE_PERMISSION_CODES = frozenset(
    {sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PERM, sqlite3.SQLITE_AUTH}
)
"""権限による失敗として報告する SQLite の主エラーコード（拡張コードの下位 8 bit）。"""

_SQLITE_BUSY_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
"""lock を取れなかっただけの失敗。**権限の問題と誤って報告しない**（決定記録 0080 §2.1）。"""


def _process_identity() -> dict[str, object]:
    """fand の uid・gid・補助グループ。権限の失敗の原因を journal だけで追えるようにする。"""
    return {
        "uid": os.geteuid(),
        "gid": os.getegid(),
        "supplementary_groups": sorted(os.getgroups()),
    }


def _path_fields(path: Path) -> dict[str, object]:
    """path の mode・所有者・gid。読めなければその理由を残す（推測で埋めない）。"""
    try:
        info = path.stat()
    except OSError as error:
        return {"path": str(path), "stat_error": f"{type(error).__name__}: {error}"}
    return {
        "path": str(path),
        "mode": f"{stat.S_IMODE(info.st_mode):04o}",
        "owner_uid": info.st_uid,
        "gid": info.st_gid,
    }


def _not_writable(path: Path, reason: str) -> DbNotWritableError:
    fields: dict[str, object] = {
        "event": "db_not_writable",
        **_path_fields(path),
        "reason": reason,
        "fand": _process_identity(),
    }
    return DbNotWritableError(f"DB に書けない: {path}（{reason}）", fields=fields)


def check_db_paths_writable(db: Path) -> None:
    """DB のディレクトリ・DB・あれば `-wal` / `-shm` / `-journal` に書けるかを見る（0080 §2.1）。

    **SQLite を開く前に見る。** 開いてから権限で落ちると、どのファイルが原因かが SQLite の
    文言からは分からない。既存の導入先で `-shm` だけが古い mode のまま残る場合を名指しできる
    ようにする。書けなければ `DbNotWritableError`（終了コード 5）。

    root では `os.access` が常に真になるので、この検査は何も見つけない（試験は skip する）。
    """
    directory = db.parent if str(db.parent) else Path(".")
    if not directory.is_dir():
        # 権限ではなく配置の誤り。db_not_writable と取り違えない（終了コード 5 は同じ）
        raise StartupEnvironmentError(f"DB のディレクトリが無い: {directory}")
    # ファイルを作るには書き込み権、名前を引くには実行権が要る
    if not os.access(directory, os.W_OK | os.X_OK):
        raise _not_writable(directory, "DB のディレクトリに書き込み・実行の権限が無い")
    for path in (db, *(db.with_name(db.name + suffix) for suffix in DB_SIDE_FILE_SUFFIXES)):
        if path.exists() and not os.access(path, os.R_OK | os.W_OK):
            raise _not_writable(path, "読み書きの権限が無い")


def classify_sqlite_open_error(db: Path, error: sqlite3.Error) -> RuntimeError:
    """SQLite の失敗を「権限」「lock を取れない」「その他」に分ける（0080 §2.1）。

    返すのは `DbNotWritableError` / `DbLockUnavailableError` / `StartupEnvironmentError`。
    どれも終了コード 5 だが、**報告の文言と event を取り違えない。**
    """
    code = getattr(error, "sqlite_errorcode", None)
    primary = None if code is None else code & 0xFF
    detail = f"{type(error).__name__}: {error}"
    if primary in _SQLITE_BUSY_CODES:
        return DbLockUnavailableError(
            f"DB の書き込みの lock を busy_timeout の間に取れなかった（権限の問題ではない）: "
            f"{db}: {detail}"
        )
    if primary in _SQLITE_PERMISSION_CODES:
        return _not_writable(db, detail)
    return StartupEnvironmentError(f"DB を開けない: {db}: {detail}")


def check_db_write_lock(store: SqliteStore, db: Path) -> None:
    """SQLite に実際に書き込みの lock を取らせる（`BEGIN IMMEDIATE` → `ROLLBACK`。行は書かない）。

    `os.access` は ACL・読み取り専用の mount・SELinux などを見落とす。**制御を取る前に**、
    decision trace と監査を書く経路が本当に書けるかを確かめる（決定記録 0080 §2.1）。
    待ちの上限は接続の `busy_timeout`（`tick_deadline_ms`）で、取れなければ
    `DbLockUnavailableError`（権限の失敗とは別の文言）。
    """
    connection = store.connection
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as error:
        raise classify_sqlite_open_error(db, error) from error
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error as error:
        raise classify_sqlite_open_error(db, error) from error


@dataclass(frozen=True, slots=True)
class Config:
    """CLI から組み立てるファイル位置と配線の選択。"""

    config_dir: Path = DEFAULT_CONFIG_DIR
    db: Path = DEFAULT_DB
    metrics: Path = DEFAULT_METRICS
    quality_rules: Path = DEFAULT_QUALITY_RULES
    t_sensor_metric: str | None = None
    record_trace: bool = True
    require_watchdog: bool = False
    """外部の deadman へ通知できないときに起動を拒むか（本番の service では真にする）。"""
    admin_config: Path | None = None
    """管理ソケットの設定（決定記録 0072 §2.8）。None は入口を開かない（`AUTO` のまま運転する）。"""
    authority_root: Path = DEFAULT_AUTHORITY_ROOT
    """`authority.json` のディレクトリ（0057 §2.1）。相対 path は起動時の作業場所が基準。"""
    learned_channel_config: Path | None = None
    """Learned worker との経路の設定（決定記録 0077 §2.7）。

    None は経路を開かない（いまの運転のまま）。
    """
    registry_root: Path | None = None
    """Model Registry の root（決定記録 0077 §2.6）。起動時に1回だけ読む。

    None は registry を読まない（いまの運転のまま。Gate は番兵、trace は `unbound()`）。
    読めない・壊れているときは起動を止めずに Learned を無効にする。
    """
    registry_limits: Path = DEFAULT_REGISTRY_LIMITS
    """`model-registry.yaml` のあるディレクトリ（registry を読むときの上限）。"""
    calibration: Path | None = None
    """取り込みと同じ較正ファイル（`config/calibration.json`）。**起動時に1回だけ読む**。

    反実仮想 Thermal Model artifact v2 の読み込み時の検査 L9 が使う runtime の較正
    （決定記録 0079 §2.4 / 0096 §2.4）。**既定の path を制御側に置かない**（0079 §2.4）ので、
    None は「読まなかった」として `RuntimeCalibration.unavailable` になり、較正の掛かる
    metric を使う artifact は L9 で拒まれる（0096 §5 #8）。起動は止めない。
    """
    hint_lockfile: Path | None = None
    """Workload Hint の証明書の部品 ``lockfile`` のロックファイル（決定記録 0152 §2.4 / §5 の 4）。

    root の所有の ``uv.lock`` を渡す。None・読めないときは ``lockfile_mismatch`` で B0（起動は
    止めない）。B1 / B2 を設定していなければ読まない。
    """


@dataclass(slots=True)
class ControlStats:
    """1回の実行で起きたこと。"""

    ticks: int = 0
    overruns: int = 0
    skipped_slots: int = 0
    """処理が周期を超えて飛ばした control tick の枠。追いつくために連続実行しない。"""
    recorded: int = 0
    trace_dropped: int = 0
    """保存できなかった decision trace の数。**落ちた記録を黙って捨てない。**"""
    emergency_max: bool = False

    def as_fields(self) -> dict[str, int | bool]:
        """構造化ログへそのまま載せる形。"""
        return {
            "ticks": self.ticks,
            "overruns": self.overruns,
            "skipped_slots": self.skipped_slots,
            "recorded": self.recorded,
            "trace_dropped": self.trace_dropped,
            "emergency_max": self.emergency_max,
        }


class StoreTelemetrySource:
    """読み取り専用のストアから、制御が読む metric の最新値を取り出す（決定記録 0060 §2.2）。

    **シリアルも NVML も触らない**（AGENTS.md ルール6 / 決定記録 0001 D-07）。取り込み
    デーモン（`air.*`）と Telemetry Collector（#65）が同じ SQLite へ書いた行を読むだけである。

    ストアは `quality.yaml` のしきい値で古い行を `stale` に落とすが、制御はそのうえで
    **自分の許容遅延**（`safety.yaml`）を重ねる。2つの判定は重なるほど保守側にしか動かない
    ので、制御が甘い側へ倒れることはない。
    """

    __slots__ = ("_metrics", "_store")

    def __init__(self, store: SqliteStore, metrics: frozenset[str]) -> None:
        self._store = store
        self._metrics = metrics

    def read(self) -> tuple[TelemetrySample, ...]:
        """契約にある metric の最新値だけを返す。**待たない。**"""
        latest = self._store.latest()
        return tuple(
            TelemetrySample(
                metric=metric,
                value=reading.value,
                quality=reading.quality,
                source_ts_ms=reading.ts_ms,
            )
            for metric, reading in sorted(latest.items())
            if metric in self._metrics
        )


BackendFactory = Callable[[FanHardwareConfig, ControlRuntimeBinding], FanHardwareBackend]

BACKEND_CHOICES = ("simulated", "hwmon")
"""`--backend` の選択肢。**既定は simulated**（決定記録 0118 §2.5）。"""

HWMON_HANDOFF_RECORD_PATH = safety_handoff.HANDOFF_RECORD_PATH
"""実機 backend が書く引き継ぎ記録。**引き継ぎ実行部が読む path と同じ定数**（0080 §2.7 の 6）。"""

HWMON_SYSFS_ROOT = safety_handoff.HWMON_ROOT
"""実機 backend が header を探す hwmon の class directory（引き継ぎ実行部と同じ）。"""


def simulated_backend(
    config: FanHardwareConfig, binding: ControlRuntimeBinding
) -> FanHardwareBackend:
    """実機へ書かない backend（`--backend simulated`。既定）。"""
    return SimulatedFanBackend(config=config, runtime_binding=binding)


def hwmon_backend_factory(record_path: Path, sysfs_root: Path) -> BackendFactory:
    """実機の hwmon へ書く backend（`--backend hwmon`。決定記録 0118 §2.5）を作る factory。

    path は合成の起点が渡す。backend（`coldaisle.control.hardware`）は上位の module を
    import しない（0080 §2.7 の 6）。
    """

    def factory(config: FanHardwareConfig, binding: ControlRuntimeBinding) -> FanHardwareBackend:
        return HwmonFanBackend(
            config=config,
            runtime_binding=binding,
            record_path=record_path,
            sysfs_root=sysfs_root,
        )

    return factory


def backend_factory_for(name: str) -> BackendFactory:
    """`--backend` の名前から factory を選ぶ。知らない名前は拒む（黙って simulated にしない）。"""
    if name == "simulated":
        return simulated_backend
    if name == "hwmon":
        return hwmon_backend_factory(HWMON_HANDOFF_RECORD_PATH, HWMON_SYSFS_ROOT)
    raise ValueError(f"未知の backend: {name!r}")


@dataclass(slots=True)
class ControlDaemon:
    """control tick を単調時計の締め切りで刻む常駐ループ。

    **遅れた tick を後から取り戻して連続実行しない**（0028 §2.6）。連続実行すると、
    遅れているときほど1 tick あたりの入力の新しさが揃わなくなる。
    """

    loop: ControlLoop
    monotonic: MonotonicClock
    store: SqliteStore | None = None
    admin: ControlAdminEntry | None = None
    """開いた管理ソケット。**loop が止まった後に**閉じる（`close()`）。"""
    learned: LearnedChannelEntry | None = None
    """開いた Learned の経路（決定記録 0077）。**loop が止まった後に**閉じる（`close()`）。"""
    authority: AuthorityRuntime | None = None
    """制御権の runtime。`close()` で書き残せていない降格を1回だけ書き直す（0057 §2.6）。"""
    write_fail_exit: HardwareWriteFailureExit | None = None
    """書き込みの失敗が続いたら終える判定（決定記録 0080 §2.6）。None は試験の足場だけ。"""
    hardware: FanHardwareBackend | None = None
    """組み立てた Hardware Backend。正常停止で制御を返すために持つ（決定記録 0080 §2.8）。"""
    workload_hint_reader: WorkloadHintReader | None = None
    """Workload Hint の読み手のスレッド（0133 §2.8）。`close()` で止め、run の終了を書かせる。"""
    hint_shadow_writer: HintShadowWriter | None = None
    """Workload Hint B1 の Shadow の記録の書き手（0162 §2.5 の PR-C）。

    Learned の経路の後に止める（受付スレッドが置いた行を書き終えてから）。
    """
    runtime_calibration: RuntimeCalibration | None = None
    """起動時に1回だけ読んだ runtime の較正（決定記録 0079 §2.4 / 0096 §5 #8）。

    反実仮想 artifact v2 の L9 に渡す値で、制御ループ（Gate / Guard / Safety）は使わない。
    再起動まで読み直さない（較正を変えたら取り込みより先に fand を再起動する。0096 §2.7）。
    """
    sleep: Callable[[float], None] = time.sleep
    stats: ControlStats = field(default_factory=ControlStats)
    _stop: bool = field(default=False, init=False, repr=False)

    def request_stop(self) -> None:
        """次の tick の前に止める。**tick の途中では止めない。**"""
        self._stop = True

    def hand_back_hardware(self) -> bool | None:
        """正常停止で元の制御へ返す（決定記録 0080 §2.8）。**loop が止まった後に呼ぶ。**

        返す手順を持たない backend（simulated）では何もせず None。例外・終了コード 7 の
        経路では呼ばない（記録を残し、`ExecStopPost` の Max に任せる）。
        """
        hardware: object = self.hardware
        self.hardware = None
        if isinstance(hardware, HandsBackOnStop):
            return hardware.hand_back()
        return None

    def close(self, *, drain: bool = True, persist_without_wait: bool = False) -> None:
        """管理ソケット、ストアの順に閉じる。**loop が止まった後に呼ぶ**（0072 §2.2）。

        ``drain=False`` は `run()` が例外で抜けたとき。管理ソケットのスレッドを待たずに閉じ、
        process の終了（引き継ぎで Max。0028 §2.7）を遅らせない。

        受付スレッドを止めたあとで authority の枠に残っていた降格は、`AuthorityRuntime` へ
        入れてから既存の1回だけの書き残しに回す（SIGTERM が置いた直後に来ても、受理した
        降格を捨てない。0072 §2.6）。

        ``persist_without_wait=True`` は ``drain=False`` と組み合わせる終了コード 7 の経路
        （決定記録 0080 §2.6 / 0083）。スレッドは待たないが、残った降格は journal へ
        **lock を待たずに1回だけ**書き残しを試す（取れなければ error に残す）。
        """
        leftover: AdminAuthorityCommand | None = None
        shutdown_wait_ms = 0
        if self.learned is not None:
            shutdown_wait_ms = self.learned.shutdown_wait_ms
            self.learned.stop(drain=drain)
            self.learned = None
        if self.hint_shadow_writer is not None:
            # 受付スレッドが止まった後に、置いた行を書き終えてから止める。待つ上限は受付スレッドと
            # 同じ（`tick_deadline_ms`）で、例外の経路では待たない
            self.hint_shadow_writer.stop(timeout_s=shutdown_wait_ms / 1_000 if drain else 0.0)
            self.hint_shadow_writer = None
        if self.admin is not None:
            leftover = self.admin.stop(drain=drain)
            self.admin = None
        if self.workload_hint_reader is not None:
            # 例外で抜けた経路では待たない（run の終了記録が無ければ、次の起動で境界ができる）
            self.workload_hint_reader.stop(drain=drain)
            self.workload_hint_reader = None
        if self.authority is not None:
            _settle_authority_on_stop(
                self.authority, leftover, drain=drain, persist_without_wait=persist_without_wait
            )
            self.authority = None
        elif leftover is not None:
            _log_lowering_lost(leftover, "authority runtime が無い")
        if self.store is not None:
            self.store.close()
            self.store = None

    def run(self, *, max_ticks: int | None = None) -> ControlStats:
        """止めるまで tick を回す。`max_ticks` は試験と Replay のための上限。

        書き込みの失敗が `hardware_write_fail_exit_ms` 続いたら `HardwareWriteFailureExitError`
        で抜ける（決定記録 0080 §2.6）。**捕まえて運転を続けない。**
        """
        period_ms = self.loop.tick_period_ms
        deadline_ms = self.monotonic.monotonic_ms()
        while not self._stop and (max_ticks is None or self.stats.ticks < max_ticks):
            now_ms = self.monotonic.monotonic_ms()
            if now_ms < deadline_ms:
                self.sleep((deadline_ms - now_ms) / 1_000)
                continue
            result = self.loop.tick()
            self._record(result)
            deadline_ms += period_ms
            after_ms = self.monotonic.monotonic_ms()
            if self.write_fail_exit is not None:
                self.write_fail_exit.observe(
                    _confirmed_writes(result.hardware),
                    tick_started_mono_ms=now_ms,
                    now_mono_ms=after_ms,
                )
            while deadline_ms <= after_ms:
                deadline_ms += period_ms
                self.stats.skipped_slots += 1
        return self.stats

    def _record(self, result: ControlTickResult) -> None:
        self.stats.ticks += 1
        if result.deadline_exceeded:
            self.stats.overruns += 1
        if result.recorded:
            self.stats.recorded += 1
        if result.trace_failed:
            self.stats.trace_dropped += 1
        state = result.tick.state
        LOGGER.info(
            "control tick",
            extra={
                logs.FIELDS_KEY: {
                    "tick_id": result.tick.tick_id,
                    "ts_ms": result.tick.ts_ms,
                    "duration_ms": result.duration_ms,
                    "deadline_exceeded": result.deadline_exceeded,
                    "operating_mode": state.operating_mode.value,
                    "safety_state": state.safety_state.value,
                    "authority_stage": state.authority_stage.value,
                    "active_controller": (
                        None if state.active_controller is None else state.active_controller.value
                    ),
                    "faults": [fault.code.value for fault in result.tick.faults],
                    "effective": {
                        zone.value: result.tick.zones.get(zone).demand.effective for zone in Zone
                    },
                }
            },
        )


def _confirmed_writes(
    hardware: PerZone[FanHardwareResult] | None,
) -> dict[Zone, bool] | None:
    """zone ごとの「書き込みと読み戻しが成功したか」（trace の `write_ok` / `readback_ok`）。

    None は Backend が例外で結果を返さなかった tick（全 zone の失敗として数える）。
    """
    if hardware is None:
        return None
    return {
        zone: hardware.get(zone).readback.write_ok and hardware.get(zone).readback.readback_ok
        for zone in Zone
    }


def _settle_authority_on_stop(
    authority: AuthorityRuntime,
    leftover: AdminAuthorityCommand | None,
    *,
    drain: bool,
    persist_without_wait: bool = False,
) -> None:
    """停止の前に、枠に残った降格を入れてから、書き残せていない降格を1回だけ書き直す。

    `ControlDaemon.close()` と、`build()` が管理ソケットを開いた後に組み立てに失敗した経路の
    両方が通る。どちらでも、クライアントに `pending` を返し監査に `accepted` がある降格を
    捨てると、再起動で高い stage に戻る（0072 §2.6）。
    """
    persists = drain or persist_without_wait
    if leftover is not None:
        _lower_left_in_mailbox(authority, leftover, persists=persists)
    _flush_authority(authority, drain=drain, persist_without_wait=persist_without_wait)


def _lower_left_in_mailbox(
    authority: AuthorityRuntime, command: AdminAuthorityCommand, *, persists: bool
) -> None:
    """どの tick にも取り出されなかった管理ソケットの降格を、停止の前に入れる（0072 §2.6）。

    tick の経路と同じく、いまの stage と比べずに**無条件で**上限として入れる。journal へは
    続く `_flush_authority` が書く。監査には `applied` を足さない（`applied` は適用した
    tick を持つ事象で、この降格はどの tick でも効いていない）。受付の行だけがある
    「受理済み・未確定」として残り、journal の人の event と構造化ログで追える。
    """
    try:
        changed = authority.apply_lowering(
            to_stage=command.to_stage, actor=command.actor, reason=command.journal_reason()
        )
    except Exception:
        LOGGER.exception(
            "停止時に control-admin の authority の降格を入れられなかった（再起動で戻る）",
            extra={logs.FIELDS_KEY: _lowering_fields(command)},
        )
        return
    LOGGER.warning(
        "停止時に、tick に取り出されなかった control-admin の authority の降格を入れた",
        extra={logs.FIELDS_KEY: {**_lowering_fields(command), "changed": changed}},
    )
    if not persists:
        # 例外での停止では journal へ書かない（下の `_flush_authority`）。何が残ったかを
        # 主体と理由つきで残す
        _log_lowering_lost(command, "例外での停止のため journal へ書かない")


def _flush_authority(
    authority: AuthorityRuntime, *, drain: bool, persist_without_wait: bool = False
) -> None:
    """書き残せていない降格を、停止の前に1回だけ書き直す（lock の待ち上限つき）。

    **再起動すると journal の stage で運転が再開する**ので、残った降格を黙って捨てない。
    ``drain=False``（例外での停止）では待たずに、残った降格を error に残すだけにする。
    ``persist_without_wait`` なら lock を待たずに1回だけ試す（終了コード 7。0083）。
    """
    try:
        if drain:
            authority.flush_pending_on_shutdown()
            return
        if persist_without_wait:
            authority.flush_pending_on_shutdown(wait=False)
            return
        pending = authority.pending_stages
    except Exception:
        LOGGER.exception("停止時に authority の降格を書き残せなかった")
        return
    if pending:
        LOGGER.error(
            "停止までに authority の降格を journal へ書き残せなかった（再起動で戻る）",
            extra={logs.FIELDS_KEY: {"to_stages": [stage.value for stage in pending]}},
        )


def _lowering_fields(command: AdminAuthorityCommand) -> dict[str, object]:
    return {
        "command_id": command.command_id,
        "op": command.op,
        "to_stage": command.to_stage.value,
        "actor": command.actor,
        "reason": command.reason[:500],
    }


def _log_lowering_lost(command: AdminAuthorityCommand, why: str) -> None:
    LOGGER.error(
        "停止までに control-admin の authority の降格を journal へ書き残せなかった（再起動で戻る）",
        extra={logs.FIELDS_KEY: {**_lowering_fields(command), "why": why}},
    )


def build(
    config: Config,
    *,
    backend_factory: BackendFactory = simulated_backend,
    watchdog: Watchdog | None = None,
) -> ControlDaemon:
    """検証済み設定から control loop 一式を組み立てる。

    **1つでも検証に失敗したら組み立てない。** 途中まで配線した状態で走らせると、どの層が
    設定を持っていないのかが運転中にしか分からなくなる。

    失敗は**種類ごとに違う例外**で返す。起動時の失敗を1つの `Exception` にまとめると、
    「DB が一時的に開けない」だけで 0028 §2.7 の「設定不正なら全 zone Max」が走る。
    """
    try:
        control = ControlConfig.from_directory(config.config_dir)
    except Exception as error:
        # ここが 0028 §2.7 の「hardware は正しく safety / policy が不正」に当たる。
        # `air-balance.yaml` の不在・不正も同じ扱い（決定記録 0073 §2.2）。
        raise ControlConfigInvalidError(str(error)) from error
    if not control.actuation_permitted:
        raise ActuationNotApprovedError(
            "fan-hardware.yaml の approval が confirmed ではないため制御を取らない"
        )
    wall = WallClock()
    clock: Clock = wall
    monotonic: MonotonicClock = SystemMonotonicClock()
    try:
        # frame v3 の `metric_catalog_sha256` は**読んだのと同じ bytes** の hash（0107 §2.6）
        catalog, metric_catalog_sha256 = MetricCatalog.from_yaml_with_sha256(config.metrics)
    except Exception as error:
        raise StartupEnvironmentError(f"{type(error).__name__}: {error}") from error
    try:
        # `thermal_inputs` の metric を Catalog で確かめられないのは `air-balance.yaml` の不正で
        # あり、起動環境の問題ではない（決定記録 0073 §2.4 / §2.2）。
        air_balance_input_metrics(control, catalog, t_sensor_metric=config.t_sensor_metric)
    except Exception as error:
        raise ControlConfigInvalidError(str(error)) from error
    try:
        contract = build_input_contract(control, catalog, t_sensor_metric=config.t_sensor_metric)
        rules = QualityRules.from_yaml(config.quality_rules)
    except Exception as error:
        raise StartupEnvironmentError(f"{type(error).__name__}: {error}") from error
    # **較正は起動時に1回だけ読む**（決定記録 0079 §2.4）。読めなくても起動は止めない
    # （0096 §5 #8。`unavailable` になり、較正の掛かる artifact が L9 で拒まれるだけ）。
    runtime_calibration, learned_calibration = read_startup_calibration(config.calibration)
    store = open_writable_store(config.db, rules=rules, clock=clock, control=control)
    binding = create_control_runtime_binding(control)
    # **registry は起動時に1回だけ読み、1つの snapshot から provenance・Gate の期待値・
    # `expected_rl_identity`・frame の `expected_artifacts` を作る**（決定記録 0077 §2.6）。
    # 読めなければ Learned を無効にして起動を続ける（例外を出さない）。
    # Workload Hint の B1 / B2 を設定したときだけ、同じ snapshot から証明書も読む（0152 §2.2）。
    # 設定が B0 以下なら照合しても実効は上がらない（min を取る。0152 §2.4）ので読まない
    hint_latch = (
        HintCertificationLatch()
        if workload_hint_stage_rank(control.policy.supervisor.workload_hint.stage)
        > workload_hint_stage_rank(WorkloadHintStage.OBSERVE)
        else None
    )
    registry = read_startup_registry(
        config.registry_root, limits_dir=config.registry_limits, hint_latch=hint_latch
    )
    # **Gate と authority runtime が照らす artifact は1つの変数から渡す**（決定記録 0089 §2.1）。
    # 束縛する `thermal_model` が無ければ None で、authority は journal が上がっていても Baseline
    # より上を有効にしない（0089 §2.2）。
    loaded_artifact_sha256 = registry.binding.expected_artifact_sha256
    try:
        authority = open_authority_runtime(
            config.authority_root,
            control,
            clock=clock,
            loaded_artifact_sha256=loaded_artifact_sha256,
        )
    except Exception as error:
        store.close()
        raise StartupEnvironmentError(f"{type(error).__name__}: {error}") from error
    # **deadman を必ず配線する。** ここを省くと hang しても heartbeat の欠落が起きず、
    # `watchdog_timeout_ms` が一度も効かない（0028 §2.6 / 決定記録 0060 §2.7）。
    try:
        deadman = (
            watchdog
            if watchdog is not None
            else create_watchdog(
                interval_ms=heartbeat_interval_ms(control.safety),
                timeout_ms=control.safety.watchdog_timeout_ms.value,
                monotonic=monotonic,
                require=config.require_watchdog,
            )
        )
    except BaseException:
        store.close()
        raise
    # **起動ごとの `run_id` は1つ**（決定記録 0077 §2.3）。管理ソケットの監査と
    # Learned の経路の封筒が同じ値を使う。
    run_id = new_run_id()
    admin = _open_admin(
        config, control, rules=rules, clock=clock, monotonic=monotonic, run_id=run_id
    )
    learned = _open_learned(
        config, control, monotonic=monotonic, run_id=run_id, registry_watch=registry.watch
    )
    # 証明書の照合は tick を始める前に1回だけ（0152 §2.4）。B1 / B2 を設定したときだけ
    hint_certification = _verify_workload_hint(
        config,
        control,
        certificate=registry.hint_certificate,
        hint_latch=hint_latch,
        calibration=learned_calibration,
    )
    learned_hint_certification = _learned_hint_certification(learned, hint_certification)
    # **Shadow の記録の受け口と書き手**（B1。0162 §2.5 の PR-C）。記録は hint_shadow_records に
    # 書くだけで、受け渡し口にも Gate にも入らない（0162 §2.1）
    hint_shadow = _open_hint_shadow(
        config,
        control,
        learned=learned,
        certification=hint_certification,
        learned_hint_certification=learned_hint_certification,
        registry_binding=registry.binding,
        rules=rules,
        wall=wall,
        run_id=run_id,
    )
    # **Workload Hint の読み手は loop の外のスレッド**（0133 §2.8）。読めなくても起動は続ける
    hint_tracker, hint_reader = _open_workload_hint(
        config,
        control,
        rules=rules,
        wall=wall,
        monotonic=monotonic,
        run_id=run_id,
        certification=hint_certification,
        hint_latch=hint_latch,
        certificate_ref=certificate_trace_ref(registry.hint_certificate, hint_certification),
        shadow_intake=None if hint_shadow is None else hint_shadow[0],
    )
    built_backends: list[FanHardwareBackend] = []

    def capturing_factory(
        fan_hardware: FanHardwareConfig, runtime_binding: ControlRuntimeBinding
    ) -> FanHardwareBackend:
        backend = backend_factory(fan_hardware, runtime_binding)
        built_backends.append(backend)
        return backend

    try:
        loop = _build_loop(
            config,
            control,
            catalog=catalog,
            contract=contract,
            binding=binding,
            authority=authority,
            registry_binding=registry.binding,
            loaded_artifact_sha256=loaded_artifact_sha256,
            deadman=deadman,
            store=store,
            clock=clock,
            monotonic=monotonic,
            backend_factory=capturing_factory,
            admin=admin,
            learned=learned,
            learned_calibration=learned_calibration,
            metric_catalog_sha256=metric_catalog_sha256,
            run_id=run_id,
            workload_hint=hint_tracker,
            learned_hint_certification=learned_hint_certification,
        )
    except BaseException:
        if hint_reader is not None:
            hint_reader.stop()
        if hint_shadow is not None:
            hint_shadow[1].stop(timeout_s=0.0)
        if isinstance(learned, LearnedChannelEntry):
            learned.stop()
        if admin is not None:
            # 開いてから組み立てに失敗するまでに受理した降格も書き残す（0072 §2.6）
            _settle_authority_on_stop(authority, admin.stop(), drain=True)
        raise
    return ControlDaemon(
        loop=loop,
        monotonic=monotonic,
        store=store,
        admin=admin,
        learned=learned if isinstance(learned, LearnedChannelEntry) else None,
        authority=authority,
        workload_hint_reader=hint_reader,
        hint_shadow_writer=None if hint_shadow is None else hint_shadow[1],
        hardware=built_backends[0] if built_backends else None,
        # **書けないまま制御を持ち続けない**（決定記録 0080 §2.6）。時間は safety.yaml が持つ
        write_fail_exit=HardwareWriteFailureExit(control.safety.hardware_write_fail_exit_ms.value),
        runtime_calibration=runtime_calibration,
    )


def open_writable_store(
    db: Path, *, rules: QualityRules, clock: Clock, control: ControlConfig
) -> SqliteStore:
    """制御を取る前に DB を開き、**書けることを確かめてから**返す（決定記録 0080 §2.1）。

    権限の失敗は `DbNotWritableError`（`db_not_writable`）、lock を取れないだけの失敗は
    `DbLockUnavailableError`、それ以外は `StartupEnvironmentError`。どれも終了コード 5 で
    制御を取らない（BIOS の制御のまま。人が直せば次の起動で戻れる）。
    """
    check_db_paths_writable(db)
    try:
        store = SqliteStore(
            db,
            rules=rules,
            clock=clock,
            # **decision trace の保存で待てる上限を tick の締め切りに収める。**
            # 既定の 5 秒待つと、保存が終わるまで次の tick が始まらず、heartbeat の
            # 間隔が deadman の時間切れを超える（決定記録 0060 §2.7）。待てなかった
            # 書き込みは失敗として記録に残る（制御は止めない）。
            busy_timeout_ms=control.safety.tick_deadline_ms.value,
        )
    except sqlite3.Error as error:
        raise classify_sqlite_open_error(db, error) from error
    except Exception as error:
        raise StartupEnvironmentError(f"{type(error).__name__}: {error}") from error
    try:
        check_db_write_lock(store, db)
    except BaseException:
        store.close()
        raise
    return store


def open_authority_runtime(
    root: Path,
    control: ControlConfig,
    *,
    clock: Clock,
    loaded_artifact_sha256: str | None,
) -> AuthorityRuntime:
    """`authority.json` を読む `AuthorityRuntime`（決定記録 0057 / 0072 §2.6）。

    **lock の待ち上限は `tick_deadline_ms`**（decision trace の保存の busy timeout と同じ。
    0060 §2.7）。書き残しは heartbeat の後に行うので、待ちは次の tick の開始を遅らせるだけで、
    Fan の書き込みと heartbeat は待たない。上限で諦めた降格は memory 上で下げたまま残る。

    journal が無ければ `SHADOW` から始まる。読めない・壊れているときは例外で止まる（0057 §2.1）。
    ``loaded_artifact_sha256`` は Gate の ``expected_artifact_sha256`` と同じ値
    （決定記録 0089 §2.1）。
    """
    store = AuthorityStore(
        root.absolute(), clock, lock_timeout_ms=control.safety.tick_deadline_ms.value
    )
    runtime = AuthorityRuntime(
        store,
        control.policy,
        loaded_artifact_sha256=loaded_artifact_sha256,
        # 照らす config は制御に使う ControlConfig そのものから渡す（決定記録 0090 §2.1）
        loaded_config_sources=control.sources,
    )
    LOGGER.info(
        "authority journal を読み込んだ",
        extra={
            logs.FIELDS_KEY: {
                "authority_root": str(root),
                "journal_stage": runtime.journal.stage.value,
                "journal_revision": runtime.journal.revision,
                "authority_config_ceiling": runtime.configured_ceiling.value,
                "authority_stage": runtime.current_stage().value,
                "authority_artifact_ceiling": runtime.artifact_ceiling.value,
                "loaded_artifact_sha256": loaded_artifact_sha256,
            }
        },
    )
    return runtime


def _open_admin(
    config: Config,
    control: ControlConfig,
    *,
    rules: QualityRules,
    clock: Clock,
    monotonic: MonotonicClock,
    run_id: str,
) -> ControlAdminEntry | None:
    """管理ソケットを開く。**開けなくても起動は続ける**（0072 §2.8）。"""
    if config.admin_config is None:
        LOGGER.error(
            "管理ソケットの設定が指定されていないため入口を開かない（AUTO のまま運転する）",
            extra={logs.FIELDS_KEY: {"reason": "admin_config_not_given"}},
        )
        return None
    db = config.db
    return open_control_admin(
        config.admin_config,
        tick_ms=control.safety.tick_ms.value,
        tick_deadline_ms=control.safety.tick_deadline_ms.value,
        authority_ceiling=control.policy.authority_stage,
        # 監査の表は**別の接続**で書く（0072 §2.7 / 0066 の前例）。接続は監査書き込みスレッドの
        # 中で開く。待ってよいのはこのスレッドだけなので、busy timeout は既定のままにする
        open_audit_sink=lambda: SqliteStore(db, rules=rules, clock=clock),
        clock=clock,
        monotonic=monotonic,
        run_id=run_id,
    )


def _open_learned(
    config: Config,
    control: ControlConfig,
    *,
    monotonic: MonotonicClock,
    run_id: str,
    registry_watch: RegistryWatch | None,
) -> LearnedChannelEntry | DisabledLearnedChannel | None:
    """Learned worker との経路を開く（決定記録 0077 §2.2 / §2.7）。**開けなくても起動は続ける。**

    設定が与えられていなければ None（いまと同じ運転。loop に経路を配線しない）。与えられたのに
    開けなければ `DisabledLearnedChannel`（loop は `channel_disabled` を理由に
    Fallback / RulePolicy）。registry を読めたら、受付スレッドが `safety.tick_ms` ごとに
    production の移動を確かめる（0077 §2.6 の `registry_superseded`）。
    """
    if config.learned_channel_config is None:
        LOGGER.info(
            "Learned の経路の設定が指定されていないため開かない（Fallback / RulePolicy で運転）",
            extra={logs.FIELDS_KEY: {"reason": "learned_channel_config_not_given"}},
        )
        return None
    entry = open_learned_channel(
        config.learned_channel_config,
        run_id=run_id,
        tick_deadline_ms=control.safety.tick_deadline_ms.value,
        monotonic=monotonic,
        registry_watch=registry_watch,
        # 新しい値を足さず、ループの周期に結び付ける（0077 §2.6）
        registry_check_interval_ms=control.safety.tick_ms.value,
    )
    return entry if entry is not None else DisabledLearnedChannel()


def _verify_workload_hint(
    config: Config,
    control: ControlConfig,
    *,
    certificate: HintCertificateSource | None,
    hint_latch: HintCertificationLatch | None,
    calibration: AvailableCalibration | UnavailableCalibration,
) -> HintCertificationResult | None:
    """起動時の証明書の照合（0152 §2.4。``coldaisle.hint_certification``）。

    B1 / B2 を設定したとき（``hint_latch`` がある）だけ照合し、閉じた語彙の1行をログに残す。
    それ以外は None。**照合が通らなくても起動は止めない**（ヒントは任意の機能。0133 §2.8）。
    """
    if hint_latch is None:
        return None
    hint = control.policy.supervisor.workload_hint
    result = verify_hint_certificate(
        source=certificate,
        supervisor=control.policy.supervisor,
        limits=control.safety.workload_hint,
        lockfile=config.hint_lockfile,
        calibration=calibration,
    )
    stage = effective_stage(hint.stage, certified=result.certified)
    # 0152 §2.4 / 0157 §2.3: 閉じた語彙の1行。path・ホスト名は載せない
    LOGGER.log(
        logging.INFO if stage is hint.stage else logging.WARNING,
        "workload hint の証明書を照合した",
        extra={
            logs.FIELDS_KEY: {
                "configured_stage": hint.stage.value,
                "effective_stage": stage.value,
                "certification": result.certification.value,
                "certificate_sha256": result.certificate_sha256,
                "launch_form": result.launch_form.value,
            }
        },
    )
    return result


def _open_workload_hint(
    config: Config,
    control: ControlConfig,
    *,
    rules: QualityRules,
    wall: WallClock,
    monotonic: MonotonicClock,
    run_id: str,
    certification: HintCertificationResult | None,
    hint_latch: HintCertificationLatch | None,
    certificate_ref: HintCertificateRef | None = None,
    shadow_intake: HintShadowIntake | None = None,
) -> tuple[WorkloadHintTracker | None, WorkloadHintReader | None]:
    """Workload Hint の読み手を起こし、loop が使う tracker を返す（決定記録 0133 §2.6 / §2.8）。

    ``stage: off`` なら何もしない（Stage A のまま。ヒントを読まない）。実効の段階 =
    min(設定, 実装の上限, 照合の結果)（0152 §2.4）。``certificate_ref`` / ``shadow_intake`` は
    trace の塊 v2 の ``certificate`` / ``shadow_counters`` の出どころ（0152 §2.7 / 0162 §2.3）。
    """
    hint = control.policy.supervisor.workload_hint
    certified = certification is not None and certification.certified
    stage = effective_stage(hint.stage, certified=certified)
    if stage is WorkloadHintStage.OFF:
        return None, None
    db = config.db
    mailbox = HintMailbox()
    reader = WorkloadHintReader(
        hint,
        # **events は読み取り専用の接続で読み**、自分の表へは別の接続で書く（0066 §2.2）。
        # どちらも読み手のスレッドの中で開く
        open_events=lambda: open_events_reader(db, rules=rules, clock=wall),
        open_state=lambda: SqliteStore(db, rules=rules, clock=wall),
        boot_clock=wall,
        clock=wall,
        monotonic=monotonic,
        run_id=run_id,
        mailbox=mailbox,
    )
    # **待たない**（Codex P1）。取り込みが終わるまでの tick は `hint_state_unreadable` になり、
    # 起動・heartbeat・Fan の制御はヒントの読み手を待たない
    reader.start()
    tracker = WorkloadHintTracker(
        hint,
        mailbox=mailbox,
        boot_clock=wall,
        monotonic=monotonic,
        certified=certified,
        revocation=hint_latch,
        certificate=certificate_ref if certified else None,
        shadow_counters=shadow_intake,
    )
    return tracker, reader


def _open_hint_shadow(
    config: Config,
    control: ControlConfig,
    *,
    learned: LearnedChannelEntry | DisabledLearnedChannel | None,
    certification: HintCertificationResult | None,
    learned_hint_certification: LearnedHintCertification | None,
    registry_binding: RegistryBinding,
    rules: QualityRules,
    wall: WallClock,
    run_id: str,
) -> tuple[HintShadowIntake, HintShadowWriter] | None:
    """Workload Hint B1 の Shadow の記録の受け口と書き手を開く（決定記録 0162 §2.5 の PR-C）。

    開くのは、Learned の経路を開けて ``hint_domain`` の設定があり、起動時の照合が通り
    （frame の ``hint_certification`` を作れた）、実効の段階が B1 以上になる起動だけ。
    それ以外は None で、受付は ``hint_shadow`` を ``unsupported_body`` として捨てる。
    **開けなくても起動は止めない**（ヒントは任意の機能。0133 §2.8）。
    """
    hint = control.policy.supervisor.workload_hint
    if (
        not isinstance(learned, LearnedChannelEntry)
        or learned_hint_certification is None
        or certification is None
        or certification.components is None
        or workload_hint_stage_rank(effective_stage(hint.stage, certified=certification.certified))
        < workload_hint_stage_rank(WorkloadHintStage.SHADOW_MPC)
    ):
        return None
    domain = learned.settings.hint_domain
    assert domain is not None  # learned_hint_certification を作れたなら hint_domain がある
    try:
        spec = derive_hint_gate_spec(hint, control.safety.workload_hint)
        metrics = control.policy.mpc.optimizer.cost_metrics
        tracker = HintDomainTracker(
            spec=spec,
            cpu_temperature_metric=metrics.cpu_temperature,
            gpu_temperature_metric=metrics.gpu_temperature,
            lookback_ms=domain.domain_lookback_ms.value,
            stale_after_ms=domain.domain_stale_after_ms.value,
            pending_ms=domain.pending_domain_result_ms.value,
            max_pending=domain.max_pending_domain_results.value,
            hint_keys=hint_keys_by_band(control.policy.supervisor),
        )
        db = config.db
        writer = HintShadowWriter(
            # 書き手のスレッドの中で自分の接続を開く（0133 §2.5a。trace の接続と共有しない）
            open_store=lambda: SqliteStore(db, rules=rules, clock=wall),
            max_queue=domain.max_pending_domain_results.value,
        )
        intake = HintShadowIntake(
            run_id=run_id,
            tracker=tracker,
            expectations=HintShadowExpectations(
                thermal_model=registry_binding.expected_artifacts.thermal_model,
                certificate_sha256=learned_hint_certification.certificate_sha256,
                conditions_sha256=certification.components.conditions,
                config=control.runtime_digest(),
                max_source_age_ms=control.policy.mpc.max_source_age_ms.value,
                eps=spec.eps,
                eps_c=spec.eps_c,
                cpu_temperature_metric=metrics.cpu_temperature,
                gpu_temperature_metric=metrics.gpu_temperature,
            ),
            wall=wall,
            sink=writer,
        )
        writer.start()
    except Exception:
        LOGGER.exception(
            "Shadow の記録の受け口を開けない（B1 の記録は受け取らない）",
            extra={logs.FIELDS_KEY: {"reason": "hint_shadow_unavailable"}},
        )
        return None
    learned.server.attach_hint_shadow(intake)
    return intake, writer


def _learned_hint_certification(
    learned: LearnedChannelEntry | DisabledLearnedChannel | None,
    certification: HintCertificationResult | None,
) -> LearnedHintCertification | None:
    """frame v4 の ``hint_certification``（決定記録 0152 §2.6 / 0162 §2.2）。作れなければ None。

    作るのは、Learned の経路を開けて ``config/learned-channel.yaml`` に ``hint_domain`` の塊が
    あり、起動時の証明書の照合が通ったときだけ。それ以外は None で、loop は frame に
    ヒントの欄を入れない（B1 の依頼が worker へ届かないだけで、基準の経路は変わらない）。
    実効の段階が B0 の間は、渡しても loop が埋めない（0133 §2.5）。
    """
    if not isinstance(learned, LearnedChannelEntry):
        return None
    domain = learned.settings.hint_domain
    if (
        domain is None
        or certification is None
        or not certification.certified
        or certification.certificate_sha256 is None
        or certification.components is None
    ):
        return None
    return LearnedHintCertification(
        certificate_sha256=certification.certificate_sha256,
        components=LearnedHintComponents.from_certificate(certification.components),
        domain_lookback_ms=domain.domain_lookback_ms.value,
        domain_stale_after_ms=domain.domain_stale_after_ms.value,
    )


def _build_loop(
    config: Config,
    control: ControlConfig,
    *,
    catalog: MetricCatalog,
    contract: ControlInputContract,
    binding: ControlRuntimeBinding,
    authority: AuthorityRuntime,
    registry_binding: RegistryBinding,
    loaded_artifact_sha256: str | None,
    deadman: Watchdog,
    store: SqliteStore,
    clock: Clock,
    monotonic: MonotonicClock,
    backend_factory: BackendFactory,
    admin: ControlAdminEntry | None,
    learned: LearnedChannelEntry | DisabledLearnedChannel | None,
    learned_calibration: AvailableCalibration | UnavailableCalibration,
    metric_catalog_sha256: str,
    run_id: str,
    workload_hint: WorkloadHintTracker | None,
    learned_hint_certification: LearnedHintCertification | None,
) -> ControlLoop:
    safety = CriticalSafety(
        control.safety,
        input_contract=contract,
        runtime_binding=binding,
        approved_t_sensor_metric=config.t_sensor_metric,
        metric_catalog=catalog if config.t_sensor_metric is not None else None,
    )
    loop = ControlLoop(
        config=control,
        estimator=ControlStateEstimator(contract, catalog),
        fallback=FallbackController(control.policy, catalog),
        gate=ControllerGate(
            control.policy,
            # 起動時の registry の `thermal_model` の production（無ければ番兵
            # `UNCONFIGURED_MODEL_VERSION`。どの提案も採らない。決定記録 0077 §2.6）。
            expected_model_version=registry_binding.expected_model_version,
            # 既定値を置かず必須の引数にしてあるのは、渡し忘れが「何にも照らさない
            # Gate」を作らないためである（#159 / 決定記録 0059 §2.1）。
            # authority runtime と同じ値（決定記録 0089 §2.1）。
            expected_artifact_sha256=loaded_artifact_sha256,
            authority=authority,
        ),
        guard=ReactiveGuard(control.policy.reactive_guard, catalog),
        safety=safety,
        composer=DemandComposer(control.safety),
        backend=backend_factory(control.fan_hardware, binding),
        telemetry=StoreTelemetrySource(store, frozenset(spec.metric for spec in contract.signals)),
        clock=clock,
        monotonic=monotonic,
        # **Gate の期待版と同じ snapshot から作った版を毎 tick 載せる**（決定記録 0071 §2.5 /
        # 0077 §2.6）。registry を読んでいない・読めない起動は `unbound()`。走行中に production が
        # 移っても書き換えない（役割を閉じるだけ）。frame の `expected_artifacts` も loop が
        # ここから作る
        registry=registry_binding.provenance,
        # **管理ソケットの監査・Learned の経路の封筒と同じ run_id を毎 tick の trace に載せる**
        # （v16。決定記録 0133 §2.9）。`--no-admin` でも載せる
        run_id=run_id,
        # **モードの出どころは1つ。** 管理ソケットを開けたら受け渡し口、開けなければ常に AUTO
        # （0072 §2.2。開かなかった入口は死んだとは扱わない）
        mode_source=None if admin is not None else StaticOperatingMode(),
        admin_mode=None if admin is None else admin.tracker,
        supervisor=SupervisorCoordinator(
            control.policy.supervisor,
            clock,
            # 起動時の registry の `supervisor_policy` の production（文字列から作らない。0074 §5）
            expected_rl_identity=registry_binding.expected_rl_identity,
        ),
        # 間隔の閾値は tick の比で決まる。`ControlLoop.tick_period_ms` と同じ検証済みの値を渡す
        # （出どころは 1 つ。決定記録 0193 §2.3）
        regime=WorkloadRegimeEstimator(
            control.policy.workload_regime,
            catalog,
            clock,
            tick_period_ms=control.safety.tick_ms.value,
        ),
        # **Learned の経路は提案の口・状態の口・送り出しの口を同じ object から渡す**（0077 §2.2）。
        # worker の提案が出せるのは requested まで。Guard と Critical Safety は迂回できない。
        learned_source=_learned_port(learned),
        learned_health=_learned_port(learned),
        learned_sink=_learned_port(learned),
        # RL Supervisor worker の出力の口（決定記録 0077 §2.8 / 段階 4）。出力は候補の
        # `SupervisorOutput` までで、Rule / RL の選択は Coordinator が決める。経路から来た出力は
        # `unverified` なので active slot を通らない（0061 §2.4）
        rl_supervisor_source=_rl_port(learned),
        # frame v3 の欄（決定記録 0101 §2.2 / 0107 §2.6）。起動時に読んだ値を毎 tick 同じに載せる
        learned_calibration=learned_calibration,
        metric_catalog_sha256=metric_catalog_sha256,
        # frame v4 の `hint_certification`（0152 §2.6 / 0162 §2.2）。B1 以上の tick だけ
        # `supervisor_hint` と組で入る。照合が通らない・経路の設定に値が無ければ None
        learned_hint_certification=learned_hint_certification,
        shadow=ShadowRecorder(control.policy.shadow),
        trace=ControlTraceLogger(store) if config.record_trace else None,
        authority=authority,
        watchdog=deadman,
        # **Workload Hint の受け渡し口**（B0。決定記録 0133 §2.6）。`stage: off` なら None。
        # 記録するだけで requested には効かない
        workload_hint=workload_hint,
    )
    _log_configuration(control, safety)
    return loop


def _learned_port(
    learned: LearnedChannelEntry | DisabledLearnedChannel | None,
) -> LearnedMailbox | DisabledLearnedChannel | None:
    if isinstance(learned, LearnedChannelEntry):
        return learned.mailbox
    return learned


def _rl_port(
    learned: LearnedChannelEntry | DisabledLearnedChannel | None,
) -> SupervisorOutputSource | None:
    """RL の枠の口。経路を配線しない起動（`--learned-channel-config` を省いた）は None。"""
    port = _learned_port(learned)
    return None if port is None else port.supervisor_source


class ActuationNotApprovedError(RuntimeError):
    """実機の制御を取る承認（0028 §2.9 の承認点 3）がまだ無い。"""


def run_config_invalid_max(
    config: Config,
    *,
    monotonic: MonotonicClock,
    backend_factory: BackendFactory = simulated_backend,
) -> ControlStats:
    """制御設定が無い・不正なときの、全 zone Max だけの経路（0028 §2.7 / 0073 §2.2）。

    対象は `safety.yaml` / `fan-policy.yaml` / `air-balance.yaml`。

    **不正な閾値を読まない。** 確認済みの hardware mapping だけを使い、`config_invalid` の
    `EMERGENCY` を1回書く。以後は正しい設定で再起動するまで解除しない。
    """
    runtime = create_emergency_control_runtime(config.config_dir / CONFIG_FILENAMES["fan_hardware"])
    if runtime.fan_hardware.approval.status != "confirmed":
        raise ActuationNotApprovedError(
            "fan-hardware.yaml の approval が confirmed ではないため制御を取らない"
        )
    backend = backend_factory(runtime.fan_hardware, runtime.binding)
    composer = DemandComposer.for_invalid_config(runtime.binding)
    backend.apply(composer.compose_invalid_config(tick_id=0, monotonic_ms=monotonic.monotonic_ms()))
    LOGGER.error(
        "設定が不正なため全 zone を Max に固定した（正しい設定で再起動するまで解除しない）",
        extra={logs.FIELDS_KEY: {"reason": "config_invalid"}},
    )
    return ControlStats(ticks=1, emergency_max=True)


def _log_configuration(control: ControlConfig, safety: CriticalSafety) -> None:
    """起動時に暫定値の位置を出す（0028 §2.8）。**値そのものは出さない。**

    Critical Safety の裁定の前提（設定で外した入力の理由と、暫定値を含むか）も同じ行に
    出す。decision trace（`ControlTick` v9 の `safety_provenance`）と同じ内容を、tick が
    1つも保存されないまま止まった起動でも追えるようにするため（#78）。
    """
    provisional = control.provisional_values()
    air_balance = control.air_balance
    LOGGER.info(
        "制御設定を読み込んだ",
        extra={
            logs.FIELDS_KEY: {
                **control.trace_metadata(),
                # **未校正で無効にした起動を黙って流さない**（決定記録 0073 §2.2）。
                # 毎 tick の trace にも `disabled: uncalibrated` が残る。
                "air_balance": {
                    "status": "enabled" if control.air_balance_enabled else "disabled",
                    "disabled_reason": None if control.air_balance_enabled else "uncalibrated",
                    "model_id": air_balance.model_id,
                    "source_status": air_balance.source.status,
                },
                "tick_ms": control.safety.tick_ms.value,
                "tick_deadline_ms": control.safety.tick_deadline_ms.value,
                "authority_stage_ceiling": control.policy.authority_stage.value,
                "provisional_values": [f"{item.source}:{item.path}" for item in provisional],
                "safety_config_is_provisional": safety.config_is_provisional,
                "safety_disabled_inputs": [
                    reason.model_dump(mode="json") for reason in safety.disabled_inputs
                ],
            }
        },
    )


def build_parser() -> argparse.ArgumentParser:
    """CLI を組み立てる。**閾値は受け取らない**（設定ファイルが持つ）。"""
    parser = argparse.ArgumentParser(
        prog="coldaisle-fand",
        description="3系統 Fan 制御デーモン（Supervisor + MPC + Guard + Critical Safety）",
    )
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--metrics", type=Path, default=DEFAULT_METRICS)
    parser.add_argument("--quality-rules", type=Path, default=DEFAULT_QUALITY_RULES)
    parser.add_argument(
        "--t-sensor-metric",
        default=None,
        help="承認済みの T_SENSOR metric（safety.yaml で有効にしたときだけ指定する）",
    )
    parser.add_argument(
        "--max-ticks",
        type=int,
        default=None,
        help="この tick 数で終了する（試験・Replay 用）",
    )
    parser.add_argument("--no-trace", action="store_true", help="decision trace を保存しない")
    parser.add_argument(
        "--require-watchdog",
        action="store_true",
        help=f"{NOTIFY_SOCKET_ENV} が無ければ起動しない（systemd の Type=notify で使う）",
    )
    parser.add_argument(
        "--admin-config",
        type=Path,
        default=DEFAULT_ADMIN_CONFIG,
        help="管理ソケットの設定（決定記録 0072 §2.8）。不正なら入口を開かず AUTO で運転する",
    )
    parser.add_argument(
        "--authority-root",
        type=Path,
        default=DEFAULT_AUTHORITY_ROOT,
        help="authority.json のディレクトリ（決定記録 0057）。読めなければ制御を取らない",
    )
    parser.add_argument(
        "--no-admin",
        action="store_true",
        help="管理ソケットを開かない（AUTO のまま運転する。試験・Replay 用）",
    )
    parser.add_argument(
        "--learned-channel-config",
        type=Path,
        default=None,
        help=(
            "Learned worker との経路の設定（決定記録 0077 §2.7。例: config/learned-channel.yaml）。"
            "省くと経路を開かない。不正なら経路を開かず Fallback / RulePolicy で運転する"
        ),
    )
    parser.add_argument(
        "--registry-root",
        type=Path,
        default=None,
        help=(
            "Model Registry の root（決定記録 0077 §2.6）。起動時に1回だけ読み、"
            "再起動まで読み直さない。"
            "省くと registry を読まない。読めなければ Learned を無効にして運転する"
        ),
    )
    parser.add_argument(
        "--registry-limits",
        type=Path,
        default=DEFAULT_REGISTRY_LIMITS,
        help="model-registry.yaml のあるディレクトリ",
    )
    parser.add_argument(
        "--calibration",
        type=Path,
        default=None,
        help=(
            "取り込みと同じ較正ファイル（例: config/calibration.json。決定記録 0079 §2.4）。"
            "起動時に1回だけ読む。省く・読めないときは、較正の掛かる metric を使う "
            "Thermal Model を使わない（起動は止めない）"
        ),
    )
    parser.add_argument(
        "--hint-lockfile",
        type=Path,
        default=None,
        help=(
            "Workload Hint の証明書の照合に使うロックファイル（root の所有の uv.lock。"
            "決定記録 0152 §2.4）。B1 / B2 を設定したときだけ読む。省く・読めないときは B0"
        ),
    )
    parser.add_argument(
        "--backend",
        choices=BACKEND_CHOICES,
        default="simulated",
        help=(
            "Fan Hardware Backend（決定記録 0118 §2.5）。既定は simulated（実機へ書かない）。"
            "hwmon は実機の pwmN / pwmN_enable へ書く（systemd の unit で使う）"
        ),
    )
    parser.add_argument("--log-level", default="INFO")
    return parser


def _enable_faulthandler() -> None:
    """watchdog の SIGABRT で全スレッドの traceback を journal へ残す（決定記録 0080 §2.5）。

    hang の原因（どのスレッドがどこで止まったか）を後から追うためのもので、制御には効かない。
    **有効にできなくても起動は止めない**（診断の欠落で冷却の制御を失わない）。既に有効
    （`PYTHONFAULTHANDLER` など）なら出力先を変えない。
    """
    if faulthandler.is_enabled():
        return
    try:
        faulthandler.enable(all_threads=True)
    except (RuntimeError, ValueError, OSError, AttributeError):
        LOGGER.exception("faulthandler を有効にできなかった（hang の traceback が残らない）")


def main(argv: Sequence[str] | None = None) -> int:
    """`coldaisle-fand` の入口。"""
    args = build_parser().parse_args(argv)
    logs.configure(args.log_level)
    _enable_faulthandler()
    config = Config(
        config_dir=args.config_dir,
        db=args.db,
        metrics=args.metrics,
        quality_rules=args.quality_rules,
        t_sensor_metric=args.t_sensor_metric,
        record_trace=not args.no_trace,
        require_watchdog=args.require_watchdog,
        admin_config=None if args.no_admin else args.admin_config,
        authority_root=args.authority_root,
        learned_channel_config=args.learned_channel_config,
        registry_root=args.registry_root,
        registry_limits=args.registry_limits,
        calibration=args.calibration,
        hint_lockfile=args.hint_lockfile,
    )
    monotonic: MonotonicClock = SystemMonotonicClock()
    backend_factory = backend_factory_for(args.backend)

    try:
        load_fan_hardware_document(config.config_dir / CONFIG_FILENAMES["fan_hardware"])
    except Exception:
        # 対象の header を特定できない設定で Max を書くと、対象外の header へ書き込む。
        LOGGER.exception("fan-hardware.yaml が不正なため制御を取らない（BIOS の制御のまま）")
        return EXIT_HARDWARE_CONFIG_INVALID

    try:
        daemon = build(config, backend_factory=backend_factory)
    except ActuationNotApprovedError:
        LOGGER.exception("実機の制御を取る承認が無いため起動しない（決定記録 0028 §2.9）")
        return EXIT_ACTUATION_NOT_APPROVED
    except WatchdogUnavailableError:
        LOGGER.exception("外部の deadman が使えないため起動しない（決定記録 0028 §2.6）")
        return EXIT_WATCHDOG_UNAVAILABLE
    except WatchdogNotifyIoError:
        LOGGER.exception(
            "systemd への通知の I/O に失敗したため制御を取らずに終える（再起動で再試行する。"
            "決定記録 0080 §2.4）"
        )
        return EXIT_NOTIFY_IO_FAILED
    except DbNotWritableError as error:
        LOGGER.error(
            "DB に書けないため制御を取らない（権限を直せば次の起動で戻る。決定記録 0080 §2.1）",
            exc_info=True,
            extra={logs.FIELDS_KEY: error.fields},
        )
        return EXIT_STARTUP_ENVIRONMENT
    except DbLockUnavailableError:
        LOGGER.exception("DB の書き込みの lock を取れないため制御を取らない（権限の問題ではない）")
        return EXIT_STARTUP_ENVIRONMENT
    except ControlConfigInvalidError:
        LOGGER.exception(
            "safety.yaml / fan-policy.yaml / air-balance.yaml が無い・不正なため"
            "全 zone を Max にする"
        )
        try:
            stats = run_config_invalid_max(
                config, monotonic=monotonic, backend_factory=backend_factory
            )
        except ActuationNotApprovedError:
            LOGGER.exception("実機の制御を取る承認が無いため Max も書かない")
            return EXIT_ACTUATION_NOT_APPROVED
        except HwmonHeaderNotIdentifiedError:
            LOGGER.exception("header を一意に特定できないため Max も書かない（決定記録 0028 §2.7）")
            return EXIT_HARDWARE_CONFIG_INVALID
        except HwmonStartupError:
            LOGGER.exception("実機の制御を取れないため Max も書かない（BIOS の制御のまま）")
            return EXIT_STARTUP_ENVIRONMENT
        LOGGER.error("config_invalid で停止", extra={logs.FIELDS_KEY: stats.as_fields()})
        return 1
    except HwmonHeaderNotIdentifiedError:
        # 特定できない header へ Max を書くこと自体が危険（0028 §2.7）。
        LOGGER.exception("header を一意に特定できないため制御を取らない（BIOS の制御のまま）")
        return EXIT_HARDWARE_CONFIG_INVALID
    except HwmonStartupError:
        # 確かめていない driver（0118 §2.3a）・属性を開けない・引き継ぎ記録を書けない
        # （0080 §2.7 の 3）。pwmN_enable には触っていない。
        LOGGER.exception("実機の制御を取れないため制御を取らない（BIOS の制御のまま）")
        return EXIT_STARTUP_ENVIRONMENT
    except Exception:
        # **制御設定の不正と同じ扱いにしない。** Metric Catalog・品質規則・ストアの失敗で
        # Max を書くと、0028 §2.7 が決めていない状況で制御を取ることになる。BIOS の
        # 制御（Safety-0）のまま終了し、原因をそのまま記録する。
        LOGGER.exception("制御設定以外の理由で起動できないため制御を取らない")
        return EXIT_STARTUP_ENVIRONMENT

    def _stop(signum: int, _frame: FrameType | None) -> None:
        LOGGER.info("シグナルを受けた", extra={logs.FIELDS_KEY: {"signal": signum}})
        daemon.request_stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        stats = daemon.run(max_ticks=args.max_ticks)
    except HardwareWriteFailureExitError as error:
        # **返却（0080 §2.8）をしない。引き継ぎ記録を消さない。** BIOS へ戻す書き込みも同じ理由で
        # 失敗しうる。ExecStopPost が root で Max・manual を書き、Restart=always で takeover から
        # やり直す（決定記録 0080 §2.6）。後片付けは例外の経路と同じくスレッドを待たないが、
        # 受理済みの降格は lock を待たずに1回だけ journal へ書き残しを試す（0083）。
        LOGGER.critical(
            "Fan の書き込みが続けて失敗したため終了する"
            "（引き継ぎ記録を残し、ExecStopPost の Max に任せる）",
            exc_info=True,
            extra={
                logs.FIELDS_KEY: {
                    "event": "hardware_write_fail_exit",
                    "zones": [zone.value for zone in error.zones],
                    "failing_ms": {zone.value: ms for zone, ms in error.failing_ms.items()},
                    "hardware_write_fail_exit_ms": error.limit_ms,
                    **daemon.stats.as_fields(),
                }
            },
        )
        daemon.close(drain=False, persist_without_wait=True)
        return EXIT_HARDWARE_WRITE_FAILED
    except BaseException:
        # 例外で抜けた経路では管理ソケットの後片付けを待たない（終了と引き継ぎを遅らせない）
        daemon.close(drain=False)
        raise
    # 正常停止だけが元の制御へ返す（決定記録 0080 §2.8）。返せなければ記録が残り、
    # ExecStopPost が Max を書く。
    daemon.hand_back_hardware()
    daemon.close()
    LOGGER.info("control daemon を終了する", extra={logs.FIELDS_KEY: stats.as_fields()})
    return 0


if __name__ == "__main__":  # pragma: no cover - `python -m coldaisle.control_daemon`
    raise SystemExit(main())
