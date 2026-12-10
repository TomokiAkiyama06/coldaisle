"""取り込みデーモン（合成の起点）。#8 / #18

`Source → Normalizer → Store → Rules` を1つに組み立てて回す。
**シリアルポートを開く唯一のプロセス**（AGENTS.md ルール6、spec-review C-03）。
元の仕様ではモニタとダッシュボードがそれぞれポートを開くため同時起動できなかった。
所有者を1つに集約する。

**`ingest/`（L0）の中に置かない。** ここは L0・L1・L2 を束ねる場所であり、
L0 の部品ではない。中に置くと取り込み層がルールエンジン（L2）を import することに
なり、レイヤの依存が逆向きになる（AGENTS.md「レイヤ間の依存は一方向」）。
`clock` / `channels` / `metrics` と同じく、層をまたぐものはパッケージ直下に置く。

**1サンプルの失敗でプロセスを落とさない。** ここだけは例外を捕まえて継続する
（AGENTS.md コード規約の唯一の例外）。ただし握りつぶさず、件数とスタックを残す。
"""

from __future__ import annotations

import argparse
import json
import logging
import queue
import signal
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from zoneinfo import ZoneInfo

from coldaisle import logs
from coldaisle.ai import AiSettings, Explainer, ToolRegistry, provider_from_env
from coldaisle.alert_graph import AlertGraphWorker, load_graph_config
from coldaisle.calibration_log import (
    CalibrationActivationRefused,
    IngestCalibrationGate,
    calibration_file_sha256,
)
from coldaisle.channels import OBSERVED_PROBES_KEY, QUEUE_DROPS_METRIC
from coldaisle.clock import Clock, WallClock
from coldaisle.ingest import (
    Calibration,
    CalibrationPolicy,
    MockSource,
    Normalizer,
    ReplaySource,
    SerialSource,
    load_scenarios,
)
from coldaisle.ingest.protocol import RawHello, RawMessage, RawSample, Source
from coldaisle.ingest.serial_source import DEFAULT_BAUD
from coldaisle.llm_exclusions import LlmExclusions, LlmExclusionsError
from coldaisle.metrics import MetricCatalog, compute_derived
from coldaisle.notify import DisplayNames, Notification, NotifyConfig, Router, notifiers_from_env
from coldaisle.notify.notifiers import Notifier
from coldaisle.notify.slack_bot import SlackBotNotifier
from coldaisle.rules import Engine, RuleSet, Transition, probe_mismatch
from coldaisle.store import (
    AlertSeverity,
    DeviceRecord,
    Quality,
    QualityRules,
    Reading,
    Sample,
    SensorRecord,
    SqliteStore,
)

LOGGER = logging.getLogger("coldaisle.ingest")

MAX_LOGGED_DUPLICATES = 10
"""重複を個別に記録する上限。総数は終了時にまとめて出す。"""

MAX_LOGGED_BEFORE_CALIBRATION_RECORD = 10
"""較正の記録より前の時刻で捨てた sample を個別に記録する上限。総数は終了時にまとめて出す。"""

QUEUE_SIZE = 256
"""読み取りスレッドとの待ち行列。**有界にする**（常駐メモリ。NFR-05）。"""

INGEST_SOURCE_KEY = "sys.ingest_source"
"""`system_state` のキー。API の `/health` がソース種別として返す（FR-305）。"""

DEFAULT_DB = Path("var/coldaisle.db")
SERIAL_BAUD = DEFAULT_BAUD
DEFAULT_SCENARIOS = Path("config/scenarios.yaml")
DEFAULT_QUALITY_RULES = Path("config/quality.yaml")
DEFAULT_CALIBRATION = Path("config/calibration.json")
DEFAULT_CALIBRATION_POLICY = Path("config/calibration.yaml")
DEFAULT_RULES = Path("config/rules.yaml")
DEFAULT_NOTIFY = Path("config/notify.yaml")
DEFAULT_NOTIFY_GRAPH = Path("config/notify-graph.yaml")
DEFAULT_AI = Path("config/ai.yaml")
DEFAULT_METRICS = Path("config/metrics.yaml")
DEFAULT_REPORT_CONFIG = Path("config/report.yaml")
DEFAULT_REPLAY_TIMEZONE = "Asia/Tokyo"
"""manifest の無い CSV を再生するときの既定の timezone（従来の `--timezone` の既定。0010 §2.7）。

manifest のある入力には使わない（決定記録 0100 §2.3。manifest の timezone を使う）。
"""


@dataclass
class Stats:
    """1回の実行で起きたこと。終了時にまとめてログへ出す。"""

    samples: int = 0
    readings: int = 0
    hellos: int = 0
    """処理した起動バナーの数。直前と同じ中身のものは数えない（決定記録 0129 §2.2）。"""
    hellos_repeated: int = 0
    """直前と同じ中身で、記録し直さなかった起動バナーの数（0129 §2.2。60 s ごとに届く）。"""
    discarded: int = 0
    """正規化・保存に失敗して捨てたサンプル数。**0 でない日は原因を追う。**"""
    dropped_samples: int = 0
    """`seq` の飛びの合計（FR-105）。"""
    restarts: int = 0
    """`up` の巻き戻りの回数（FR-106）。"""
    alerts_fired: int = 0
    """発火したアラートの数（FR-401〜409）。"""
    duplicates: int = 0
    """既にある `(metric, ts_ms)` として無視された行数（決定記録 0012 §2.4）。"""
    queue_drops: int = 0
    """待ち行列が溢れて捨てたメッセージ数（決定記録 0012 §2.3）。"""
    same_second_dropped: int = 0
    """manifest と照合した CSV の再生で、同じ秒の 2 行の組として書かなかった行の数（0195）。
    取りこぼしではないので dataset の完了の判定に入れない。再生以外は 0。"""
    notifications: int = 0
    """送った通知の数（#20）。抑制されたぶんは含まない。"""
    explanations: int = 0
    """後追いで送った Evidence 形式の説明の数（#38）。"""
    before_calibration_record: int = 0
    """較正の記録の最後の行の時刻より前の時刻で届き、保存せずに捨てた sample 数
    （運転中に壁時計が戻った。決定記録 0099 §2.2 / §5 #11）。"""
    unknown_channels: set[str] = field(default_factory=set)
    dataset_incomplete: bool = False
    """dataset用Replayが入力の最後まで届かずに止まった、または途中のsampleを捨てた（#83）。
    完了の印は付けない。"""

    def as_fields(self) -> dict[str, object]:
        return {
            "samples": self.samples,
            "readings": self.readings,
            "hellos": self.hellos,
            "hellos_repeated": self.hellos_repeated,
            "discarded": self.discarded,
            "dropped_samples": self.dropped_samples,
            "restarts": self.restarts,
            "alerts_fired": self.alerts_fired,
            "duplicates": self.duplicates,
            "queue_drops": self.queue_drops,
            "same_second_dropped": self.same_second_dropped,
            "notifications": self.notifications,
            "explanations": self.explanations,
            "before_calibration_record": self.before_calibration_record,
            "unknown_channels": sorted(self.unknown_channels),
            "dataset_incomplete": self.dataset_incomplete,
        }


class Daemon:
    """取り込みループ。`run()` は `stream()` が尽きるか停止要求まで戻らない。"""

    def __init__(
        self,
        *,
        source: Source,
        store: SqliteStore,
        normalizer: Normalizer,
        source_name: str = "unknown",
        dataset_run_alias: str | None = None,
        engine: Engine | None = None,
        notifier: Router | None = None,
        explainer_factory: Callable[[], Explainer] | None = None,
        llm_exclusions: LlmExclusions | None = None,
        tick_s: float = 1.0,
        calibration_gate: IngestCalibrationGate | None = None,
        alert_graph: AlertGraphWorker | None = None,
    ) -> None:
        self._source = source
        self._store = store
        self._normalizer = normalizer
        self._source_name = source_name
        self._dataset_run_alias = dataset_run_alias
        self._engine = engine
        self._notifier = notifier
        # 通知の本文の名前と「現在値:」の選び方（決定記録 0142）。ルールとメトリクスの設定は
        # エンジンが、常に付けるメトリクスは通知の設定が持っている
        self._names = (
            DisplayNames()
            if engine is None or notifier is None
            else DisplayNames.build(
                rules=engine.rules,
                catalog=engine.catalog,
                context_always=notifier.config.context_always,
            )
        )
        # **一覧が無ければ説明を求めない**（決定記録 0131 §2.4a。どの発火を LLM へ渡して
        # よいか分からないため）。素のアラートは今までどおり届く
        self._explainer_factory = explainer_factory if llm_exclusions is not None else None
        self._llm_exclusions = llm_exclusions
        self._explain_queue: queue.Queue[int | None] = queue.Queue(maxsize=32)
        self._explain_thread: threading.Thread | None = None
        self._tick_s = tick_s
        self._calibration_gate = calibration_gate
        self._alert_graph = alert_graph
        """Slack の発火の通知に添えるグラフ（決定記録 0147）。取り込みのスレッドは触れない。"""
        self._calibration_floor_ms: int | None = None
        """較正の記録の最後の行の時刻。これより前の sample は保存しない（0099 §2.2）。"""
        self._latest_values: dict[str, float | None] = {}
        self._stop = False
        self._source_exhausted = False
        self._device_id: str | None = None
        self._last_hello: RawHello | None = None
        """直前に処理した起動バナー。同じ中身なら記録し直さない（0129 §2.2）。"""
        self._last_err: frozenset[str] = frozenset()
        """直前のサンプルの `err`。変わったときだけログに残す（0129 §2.3）。"""
        self._reported_drops = 0
        self.stats = Stats()

    @property
    def source(self) -> Source:
        return self._source

    @property
    def store(self) -> SqliteStore:
        return self._store

    @property
    def normalizer(self) -> Normalizer:
        return self._normalizer

    def request_stop(self) -> None:
        """次のメッセージの手前で止める。SIGTERM から呼ぶ。

        **今処理しているサンプルは書き切る。** 途中で落とすと、
        1サンプルの一部だけが保存された時刻ができる（決定記録 0002 §2.3）。
        ソースが待機中の場合、実際に止まるのは次のサンプルが来たときになる。
        """
        self._stop = True

    def run(self, *, max_samples: int | None = None) -> Stats:
        """取り込みループ。

        較正を当てる取り込み（serial / mock）は、**ソースを読む前に**DB ごとの書き手の lock を取り、
        較正の変更を記録する（決定記録 0099 §2.2）。lock が取れない・記録できない・時計が戻った
        ときは :class:`CalibrationActivationRefused` で起動しない。lock は取り込みが終わるまで持つ。
        """
        if self._calibration_gate is None:
            return self._run(max_samples=max_samples)
        self._calibration_floor_ms = self._calibration_gate.open(
            self._store, self._normalizer.clock
        )
        try:
            return self._run(max_samples=max_samples)
        finally:
            self._calibration_gate.close()

    def _run(self, *, max_samples: int | None) -> Stats:
        """取り込みループの本体。

        ソースは**別スレッド**で読む。同じスレッドで読むと `stream()` の待機中は
        何もできず、**サンプルが来ないこと自体を検出できない**（FR-401 の無音は
        30秒サンプルが無いことで判定する）。待ち受けに時間切れを設け、
        空振りのたびに時刻ベースのルールを評価する。

        DB を触るのはこのスレッドだけ。読み取りスレッドはソースを回すだけにする
        （接続はスレッド間で共有しない。決定記録 0004 §2.8）。
        """
        LOGGER.info(
            "取り込みを開始する",
            extra={logs.FIELDS_KEY: {"max_samples": max_samples, "source": self._source_name}},
        )
        # Dataset用Replayは、readingを1行も書く前に専用DBへ1回だけbindする。
        # 既存runへの再投入は、同じ時刻の主キーがINSERT OR IGNOREされて混在するため拒否する。
        bound_dataset_run = self._store.dataset_source_run()
        if self._dataset_run_alias is None and bound_dataset_run is not None:
            raise ValueError("dataset専用DBへrun alias無しで追加入力できない")
        if self._dataset_run_alias is not None:
            if max_samples is not None:
                # 途中で止めるとDBはCSVの一部だけになり、全体のhashと食い違う
                raise ValueError("dataset run bindではmax_samplesで途中停止できない")
            source_sha256 = getattr(self._source, "source_sha256", None)
            if not isinstance(source_sha256, str):
                raise ValueError("dataset run bindにはSHA-256を提供するsourceが必要")
            if not isinstance(getattr(self._source, "losses", None), dict):
                # 取りこぼしを報告できないsourceでは、完了を判定できない
                raise ValueError("dataset run bindには取りこぼし件数を報告するsourceが必要")
            # 再生が export の manifest と照合した timezone と束縛の digest（決定記録 0100 §2.8）。
            # 照合していない入力（manifest の無い CSV）は両方 None で bind する
            local_timezone = getattr(self._source, "local_timezone", None)
            export_binding = getattr(self._source, "export_binding_sha256", None)
            self._store.bind_dataset_source_run(
                run_alias=self._dataset_run_alias,
                source_kind=self._source_name,
                source_sha256=source_sha256,
                at_ms=self._normalizer.clock.now_ms(),
                local_timezone=local_timezone if isinstance(local_timezone, str) else None,
                export_binding_sha256=export_binding if isinstance(export_binding, str) else None,
            )

        # API がソース種別を答えられるようにする（FR-305）。状態は変化時だけ書く
        self._store.set_system_state(
            INGEST_SOURCE_KEY, self._source_name, at_ms=self._normalizer.clock.now_ms()
        )

        # 受信時刻を**受け取った瞬間に**確定して一緒に運ぶ（決定 D-05）。
        # 処理時刻で付けると、追いつくまでの間に進んだぶんだけずれる
        if self._engine is not None:
            # **いつから見ているか**を基準にする。起動時からデバイスが無い場合、
            # これが無いと `SENSOR_FAULT` が永久に鳴らない
            self._engine.begin(self._normalizer.clock.now_ms())
        if self._alert_graph is not None:
            self._alert_graph.start()
        if self._notifier is not None:
            self._notifier.start()
        if self._explainer_factory is not None and self._explain_thread is None:
            self._explain_thread = threading.Thread(target=self._explain_loop, daemon=True)
            self._explain_thread.start()

        inbox: queue.Queue[tuple[int, RawMessage] | BaseException | None] = queue.Queue(
            maxsize=QUEUE_SIZE
        )
        reader = threading.Thread(target=self._read_into, args=(inbox,), daemon=True)
        reader.start()
        reached_eof = False
        while True:
            if self._stop:
                LOGGER.info("停止要求を受けた")
                break
            try:
                received = inbox.get(timeout=self._tick_s)
            except queue.Empty:
                self._tick()
                continue
            if received is None:
                # 読み取りスレッドは停止要求で抜けたときも None を送る。尽きたのかを区別する
                reached_eof = self._source_exhausted
                break
            if isinstance(received, BaseException):
                # **ソースが落ちたことを正常終了と区別する。** 同じに扱うと、
                # 途中で死んだ監視をサービス管理（systemd）が再起動できない。
                # 1サンプルの失敗で落とさないこと（AGENTS.md）とは別の話
                LOGGER.error("ソースが落ちた", exc_info=received)
                raise received
            self._handle(*received)
            if max_samples is not None and self.stats.samples >= max_samples:
                break
        same_second_dropped = getattr(self._source, "same_second_dropped", 0)
        if isinstance(same_second_dropped, int):
            self.stats.same_second_dropped = same_second_dropped
        if self._dataset_run_alias is not None:
            self._finish_dataset_run(reached_eof=reached_eof)
        if self._explain_thread is not None:
            self._explain_queue.put(None)
            self._explain_thread.join(timeout=5.0)
            self._explain_thread = None
        if self._notifier is not None:
            # **送り切ってから止める。** 最後の critical を落とさない
            self._notifier.stop()
        if self._alert_graph is not None:
            # グラフは送り切らない。描きかけを短く待って捨てる（決定記録 0147 §2.2）
            self._alert_graph.stop()
        LOGGER.info("取り込みを終了する", extra={logs.FIELDS_KEY: self.stats.as_fields()})
        return self.stats

    def _read_into(self, inbox: queue.Queue[tuple[int, RawMessage] | BaseException | None]) -> None:
        """ソースを回して詰めるだけのスレッド。**DB には触らない。**

        ソースが落ちたら例外そのものを渡す。正常終了と同じ印にすると、
        **途中で死んだ監視を完走と区別できない**（サービス管理が再起動できない）。
        """
        try:
            for message in self._source.stream():
                if self._stop:
                    break
                received = (self._source.clock.now_ms(), message)
                if self._dataset_run_alias is not None:
                    # **dataset用Replayは捨てずに待つ（backpressure）。** provenanceは
                    # CSV全体のhashなので、取りこぼすとDBとhashが別物になる。
                    # 実時間の監視ではないため、直近優先で古い側を捨てる理由も無い
                    if not self._put_blocking(inbox, received):
                        break
                    continue
                try:
                    inbox.put_nowait(received)
                except queue.Full:
                    # **捨てるのは古い側**（決定記録 0004 §2.6 と同じ理由。
                    # 監視で欠けてはならないのは直近）。黙って捨てない
                    with suppress(queue.Empty):
                        inbox.get_nowait()
                    self.stats.queue_drops += 1
                    inbox.put(received)
            else:
                # break せずに抜けた＝ソースを最後まで読んだ。None より先に立てる
                self._source_exhausted = True
        except Exception as error:
            inbox.put(error)
        else:
            inbox.put(None)

    def _finish_dataset_run(self, *, reached_eof: bool) -> None:
        """dataset用Replayを、EOFまで取り込めたときだけ完了として記録する。

        bindは入力全体のhashを先に固定する。停止要求で途中終了したDBに完了の印を
        付けると、先頭だけのdatasetが全体のprovenanceで公開されてしまう。
        EOFまで届いても、正規化・保存に失敗して捨てたsampleがあればDBは入力の一部に
        なるため同じく未完了とする（取り込みループ自体は1件の失敗で落とさない）。
        """
        losses = self._dataset_losses()
        if reached_eof and not any(losses.values()):
            self._store.complete_dataset_source_run(at_ms=self._normalizer.clock.now_ms())
            return
        self.stats.dataset_incomplete = True
        LOGGER.error(
            "dataset用Replayが入力を欠けなく取り込めなかった。このDBからdatasetは作れない",
            extra={logs.FIELDS_KEY: {"reached_eof": reached_eof, **losses}},
        )

    def _dataset_losses(self) -> dict[str, int]:
        """source → normalizer → store の各段で、入力にあったのにDBへ届かなかった件数。

        どの段も取り込みは止めずに数えるだけにしている。dataset用Replayでは
        1件でもあればDBは入力全体のhashと食い違うため、完了の判定で弾く。
        数えない段とその理由は`docs/thermal-dataset.md`にまとめる。
        """
        source_losses = getattr(self._source, "losses", None)
        if not isinstance(source_losses, dict):
            # 損失を報告できないsourceは、欠けが無いことを示せない
            raise ValueError("dataset用sourceは取りこぼし件数（losses）を報告しなければならない")
        return {
            **{f"source_{name}": int(count) for name, count in source_losses.items()},
            # 正規化・保存で例外になり捨てたsample（hello含む）
            "discarded": self.stats.discarded,
            # 待ち行列の溢れ（dataset modeはbackpressureで0のはず。保険として数える）
            "queue_drops": self.stats.queue_drops,
            # 同じ(metric, ts_ms)が既にありINSERT OR IGNOREで書かなかった行
            "duplicates": self.stats.duplicates,
            # seqの飛び。Replayは連番を合成するので0のはず
            "dropped_samples": self.stats.dropped_samples,
            # 対応表に無くnormalizerが捨てたchannel
            "unknown_channels": len(self.stats.unknown_channels),
        }

    def _put_blocking(
        self,
        inbox: queue.Queue[tuple[int, RawMessage] | BaseException | None],
        received: tuple[int, RawMessage],
    ) -> bool:
        """空きが出るまで待って詰める。停止要求で諦めたら `False`。

        待ち続けると停止要求に応じられないため、刻みで `_stop` を見直す。
        """
        while not self._stop:
            try:
                inbox.put(received, timeout=self._tick_s)
            except queue.Full:
                continue
            return True
        return False

    def _with_queue_drops(self, sample: Sample) -> Sample:
        """待ち行列の取りこぼしを、次のサンプルに乗せて記録する。

        捨てるのは読み取りスレッドだが、**DB を触るのは取り込みスレッドだけ**
        （決定記録 0004 §2.8）。API は別プロセスなので、`/api/v1/health` から
        見えるようにするには残すしかない（決定記録 0012 §2.3）。
        """
        pending = self.stats.queue_drops - self._reported_drops
        if pending <= 0:
            return sample
        self._reported_drops = self.stats.queue_drops
        LOGGER.warning("待ち行列が溢れた", extra={logs.FIELDS_KEY: {"dropped": pending}})
        return sample.model_copy(
            update={
                "readings": (
                    *sample.readings,
                    Reading(metric=QUEUE_DROPS_METRIC, value=float(pending), quality=Quality.OK),
                )
            }
        )

    def _request_explanation(self, transition: Transition) -> None:
        """説明の生成を予約する。**通知経路をブロックしない**（#38）。

        LLM は最長120秒かかりうる。取り込みループで待つと、その間の
        サンプルを取りこぼす。発火の通知は既に送ってあり、説明は後から続く。
        """
        if self._explain_thread is None or self._store is None:
            return
        alert = self._store.active_alert(transition.rule_id, transition.metric)
        if alert is None:
            return
        try:
            self._explain_queue.put_nowait(alert.id)
        except queue.Full:  # pragma: no cover - 生成が長時間詰まったとき
            LOGGER.warning("説明の待ち行列が溢れた（素のアラートは届いている）")

    def _explain_loop(self) -> None:  # pragma: no cover - スレッドの本体
        """説明を作って後追いで送る。**このスレッドが自分の接続を開く。**

        接続はスレッド間で共有しない（決定記録 0004 §2.8）。
        """
        explainer: Explainer | None = None
        while True:
            alert_id = self._explain_queue.get()
            if alert_id is None:
                return
            try:
                if explainer is None and self._explainer_factory is not None:
                    explainer = self._explainer_factory()
                if explainer is None:
                    continue
                self._send_explanation(explainer, alert_id)
            except Exception:
                LOGGER.warning("説明の生成に失敗した", exc_info=True)

    def _send_explanation(self, explainer: Explainer, alert_id: int) -> None:
        alert = explainer.tools.store.alert(alert_id)
        if alert is None or self._notifier is None:
            return
        explanation = explainer.explain(alert)
        if explanation is None:
            return  # 素のアラートだけが届く（#38 のデグレード）
        self._notifier.notify(
            Notification(
                rule_id=alert.rule_id,
                severity=alert.severity,
                state=alert.state.value,
                metric=alert.metric,
                value=alert.trigger_value,
                detail=None,
                dashboard_url=self._notifier.config.dashboard_url,
                kind="explanation",
                body=explanation.as_text(),
                names=self._names,
            )
        )
        self.stats.explanations += 1

    def _tick(self) -> None:
        """サンプルが来ないときの評価。無音の検出（FR-401）はここで動く。"""
        if self._engine is None:
            return
        try:
            self._record(self._engine.on_tick())
        except Exception:
            LOGGER.warning("ルールの評価に失敗した", exc_info=True)

    def _record(self, transitions: list[Transition]) -> None:
        """遷移を数え、人へ届ける。

        **`pending` は送らない。** 継続時間に届く前の揺らぎまで通知すると、
        本物の発火が埋もれる（決定記録 0012 §2.4 と同じ理由）。
        """
        self.stats.alerts_fired += sum(1 for t in transitions if t.state == "firing")
        if self._notifier is None:
            return
        for transition in transitions:
            if transition.state not in ("firing", "resolved"):
                continue
            sent = self._notifier.notify(
                Notification(
                    rule_id=transition.rule_id,
                    severity=AlertSeverity(transition.severity),
                    state=transition.state,
                    metric=transition.metric,
                    value=transition.value,
                    detail=transition.detail,
                    dashboard_url=self._notifier.config.dashboard_url,
                    context=dict(self._latest_values),
                    names=self._names,
                    reference=transition.reference,
                )
            )
            if not sent:
                continue
            self.stats.notifications += 1
            if transition.state == "firing" and self._may_explain(transition):
                self._request_explanation(transition)

    def _may_explain(self, transition: Transition) -> bool:
        """LLM に説明を求めてよい発火か（決定記録 0131 §2.4a）。

        除外の一覧の rule_id（とそのメトリクスを指すアラート）は**通知だけを送る**。
        説明を求めると、rule_id・閾値・detail・直近の統計が LLM に渡る。
        """
        exclusions = self._llm_exclusions
        if exclusions is None or self._engine is None:
            return False
        return not exclusions.excludes_alert(
            transition.rule_id, transition.metric, self._engine.catalog
        )

    def _handle(self, received_ms: int, message: RawMessage) -> None:
        try:
            if isinstance(message, RawHello):
                self._on_hello(message, received_ms)
            else:
                self._on_sample(message, received_ms)
        except Exception:
            self.stats.discarded += 1
            LOGGER.warning(
                "サンプルを破棄して継続する",
                exc_info=True,
                extra={logs.FIELDS_KEY: {"discarded": self.stats.discarded}},
            )

    def _on_hello(self, hello: RawHello, received_ms: int) -> None:
        if hello == self._last_hello:
            # **同じ中身なら何もしない**（決定記録 0129 §2.2）。デバイスは 60 s ごとに
            # 出し直すので、毎回書くと記録とログが1日に千回以上書き換わる。
            # 中身が同じなら、記録も ROM の照合も同じ結果になる
            self.stats.hellos_repeated += 1
            return
        # **受け取った瞬間の時刻を使う。** 待ち行列に積まれている間に時計は進む
        at_ms = received_ms
        self._device_id = hello.dev
        recorded = {sensor.channel: sensor.rom for sensor in self._store.sensors_for(hello.dev)}
        observed = {channel: sensor.rom for channel, sensor in hello.sensors.items()}
        # **記録側を基準に数える**（`probe_mismatch` を参照）。hello に出てこない
        # チャネルも食い違いに含める。含めないと、次の行で記録ごと消してしまい、
        # あとで別のプローブを挿したときに比べる相手が無くなる
        mismatched = probe_mismatch(observed, recorded)
        sensors = [
            SensorRecord(
                channel=channel,
                kind=sensor.kind,
                gpio=sensor.gpio,
                rom=sensor.rom,
                resolution=sensor.res,
            )
            for channel, sensor in hello.sensors.items()
        ]
        # **不一致のあいだは記録側を上書きしない。** 記録された ROM は「較正が
        # 対応している構成」であり、人が較正をやり直すまでの基準になる
        # （FR-403 / 決定記録 0012 §2.6）
        self._store.record_hello(
            DeviceRecord(
                device_id=hello.dev,
                fw=hello.fw,
                schema_v=hello.v,
                interval_ms=hello.interval_ms,
            ),
            sensors,
            at_ms=at_ms,
            replace_sensors=not mismatched,
        )
        # **差し替えたあとの現物を残す。** 記録の側は人が直すまで動かないので、
        # ここに残さないと「何に差し替わったのか」を知る手段が無い（#14）
        self._store.set_system_state(
            OBSERVED_PROBES_KEY,
            json.dumps(observed, ensure_ascii=False, sort_keys=True) if mismatched else "",
            at_ms=at_ms,
        )
        self.stats.hellos += 1
        LOGGER.info(
            "起動バナーを受け取った",
            extra={
                logs.FIELDS_KEY: {
                    "device": hello.dev,
                    "fw": hello.fw,
                    "interval_ms": hello.interval_ms,
                    "ts_ms": at_ms,
                }
            },
        )
        if mismatched:
            LOGGER.warning(
                "プローブの ROM が記録と違う（較正のやり直しが要る）",
                extra={logs.FIELDS_KEY: {"device": hello.dev, "channels": mismatched}},
            )
        if self._engine is not None:
            self._record(self._engine.on_hello(observed, recorded, at_ms=at_ms))
        # **処理し終えてから覚える。** 途中で例外になったら、次の同じ hello で処理し直す
        self._last_hello = hello

    def _log_err_change(self, raw: RawSample) -> None:
        """`err` の集合が直前のサンプルと変わったときだけ1行残す（決定記録 0129 §2.3）。

        欠測の原因（`-127` の抜線・`85` の電源投入値・`absent` の未接続）は DB に残らない。
        シリアルを開けるのは取り込みだけなので（AGENTS.md ルール 6）、ここで残さないと
        後から追えない。
        """
        err = frozenset(raw.err)
        if err == self._last_err:
            return
        LOGGER.warning(
            "サンプルの err が変わった",
            extra={
                logs.FIELDS_KEY: {
                    "seq": raw.seq,
                    "err": sorted(err),
                    "added": sorted(err - self._last_err),
                    "cleared": sorted(self._last_err - err),
                }
            },
        )
        self._last_err = err

    def _on_sample(self, raw: RawSample, received_ms: int) -> None:
        self._log_err_change(raw)
        if self._calibration_floor_ms is not None and received_ms < self._calibration_floor_ms:
            # 運転中に壁時計が戻った。保存すると新しい較正の値が記録より前の時刻に入り、
            # 古い較正の値に見える。取り込みは止めず、時計が追いつけば保存を再開する（0099 §2.2）
            self.stats.before_calibration_record += 1
            if self.stats.before_calibration_record <= MAX_LOGGED_BEFORE_CALIBRATION_RECORD:
                LOGGER.warning(
                    "較正の記録より前の時刻の sample を保存せずに捨てた（時計が戻った）",
                    extra={
                        logs.FIELDS_KEY: {
                            "ts_ms": received_ms,
                            "calibration_record_ts_ms": self._calibration_floor_ms,
                            "discarded": self.stats.before_calibration_record,
                        }
                    },
                )
            return
        normalized = self._normalizer.normalize(raw, ts_ms=received_ms)
        stored_sample = self._with_queue_drops(normalized.sample)
        expected = len(stored_sample.readings)
        written = self._store.insert_sample(stored_sample)
        self.stats.samples += 1
        self.stats.readings += written
        if written < expected:
            # 同じ `(metric, ts_ms)` は無視される（決定記録 0012 §2.4）。
            # **黙って捨てない。** 同じ CSV の二重再生などで起こる
            self.stats.duplicates += expected - written
            if self.stats.duplicates <= MAX_LOGGED_DUPLICATES:
                LOGGER.warning(
                    "既にある時刻の行を書かなかった",
                    extra={
                        logs.FIELDS_KEY: {
                            "ts_ms": normalized.sample.ts_ms,
                            "ignored": expected - written,
                        }
                    },
                )

        if normalized.dropped_samples:
            self.stats.dropped_samples += normalized.dropped_samples
            LOGGER.warning(
                "サンプルの取りこぼしを検出した",
                extra={
                    logs.FIELDS_KEY: {
                        "dropped": normalized.dropped_samples,
                        "seq": raw.seq,
                        "ts_ms": normalized.sample.ts_ms,
                    }
                },
            )
        if normalized.device_restarted:
            self.stats.restarts += 1
            LOGGER.warning(
                "デバイスの再起動を検出した",
                extra={logs.FIELDS_KEY: {"seq": raw.seq, "up": raw.up}},
            )
        if normalized.out_of_order:
            LOGGER.warning("seq が進んでいない", extra={logs.FIELDS_KEY: {"seq": raw.seq}})
        # 通知の本文に載せる現在値。**何が起きているかを本文だけで判断できるように**。
        # どれを載せるかは通知ごとに選ぶ（決定記録 0142 §2.2a）。派生値もここで計算しておく
        readings = [r for r in normalized.sample.readings if r.metric.startswith("air.")]
        self._latest_values = {reading.metric: reading.value for reading in readings}
        if self._engine is not None:
            self._latest_values.update(
                compute_derived({r.metric: r for r in readings}, self._engine.catalog)
            )
        if self._engine is not None:
            self._record(self._engine.on_sample(normalized.sample))
        if normalized.unknown_channels:
            new = set(normalized.unknown_channels) - self.stats.unknown_channels
            self.stats.unknown_channels |= set(normalized.unknown_channels)
            if new:
                # 未知フィールドは捨てて継続する（決定記録 0003 §2.7）。初出だけ記録する
                LOGGER.info(
                    "未知のチャネルを無視した", extra={logs.FIELDS_KEY: {"channels": sorted(new)}}
                )


@dataclass(frozen=True)
class Config:
    """デーモン1回ぶんの設定。CLI 引数から作る。"""

    source: str = "mock"
    scenario: str = "idle"
    speed: float = 1.0
    db: Path = DEFAULT_DB
    scenarios: Path = DEFAULT_SCENARIOS
    quality_rules: Path = DEFAULT_QUALITY_RULES
    calibration: Path = DEFAULT_CALIBRATION
    calibration_policy: Path = DEFAULT_CALIBRATION_POLICY
    """較正の方針（#13 / 決定記録 0024 §2.7）。記録とは別のファイル。"""
    csv: Path | None = None
    """`--source replay` の入力。ファイルかディレクトリ。"""
    dataset_run_alias: str | None = None
    """dataset専用DBへReplay入力を上書き不能でbindする公開run alias。"""
    port: str | None = None
    """`--source serial` のポート。`None` なら自動検出（#12）。"""
    baud: int = SERIAL_BAUD
    bulk: bool = False
    """一括投入。待たずに流す（`--speed` は無視される）。"""
    timezone: str | None = None
    """CSV の時刻の解釈に使う。ファイルにオフセットが無いため（決定記録 0008 §2.8）。

    ``None`` は「指定しない」。manifest のある入力では manifest の timezone を使い、
    manifest の無い CSV には :data:`DEFAULT_REPLAY_TIMEZONE` を当てる（決定記録 0100 §2.3）。
    明示した値が manifest と違えば再生を拒否する。
    """
    rules: Path = DEFAULT_RULES
    notify: Path = DEFAULT_NOTIFY
    notify_graph: Path = DEFAULT_NOTIFY_GRAPH
    """Slack の通知に添えるグラフの設定（決定記録 0147 §2.7）。壊れていてもグラフだけを止める。"""
    ai: Path = DEFAULT_AI
    metrics: Path = DEFAULT_METRICS
    report_config: Path = DEFAULT_REPORT_CONFIG
    """LLM へ渡さない一覧（`llm_excluded_*`）を読む設定。

    日次レポートと同じ1か所（決定記録 0131 §2.4a）。
    """
    tick_s: float = 1.0
    """サンプルが来ないときに時刻ベースのルールを評価する間隔。"""


def build(config: Config) -> Daemon:
    """**合成の起点。** 時計を1つ選び、取り込みと保存へ同じものを配る（#42）。

    ここが唯一の組み立て場所であることが、`Clock` を型で縛れないぶんの担保になる。
    別々に作ると、取り込みはシナリオ時間・保存は実時計という組み合わせが成立する。
    """
    if config.dataset_run_alias is not None and config.source != "replay":
        raise SystemExit("--dataset-run-alias は --source replay だけで使える")
    source = _build_source(config)
    rules = QualityRules.from_yaml(config.quality_rules)
    calibration, calibration_sha256 = _calibration_for(config)
    exclusions = _llm_exclusions(config.report_config)
    config.db.parent.mkdir(parents=True, exist_ok=True)
    clock: Clock = source.clock
    store = SqliteStore(config.db, rules=rules, clock=clock)
    # 較正を当てる取り込み（serial / mock）だけが較正の変更を記録する（決定記録 0099 §2.2）。
    # replay は較正を当てないので記録を読みも書きもしない（0010 §2.9）
    calibration_gate = (
        None
        if calibration_sha256 is None
        else IngestCalibrationGate(
            db_path=config.db,
            source_kind=config.source,
            calibration=calibration,
            calibration_file_sha256=calibration_sha256,
        )
    )
    rule_set = RuleSet.from_yaml(config.rules)
    catalog = MetricCatalog.from_yaml(config.metrics)
    notify_config = NotifyConfig.from_yaml(config.notify)
    notifiers = notifiers_from_env()
    alert_graph = _alert_graph(config, notifiers, rules, clock, rule_set, catalog, notify_config)
    return Daemon(
        source=source,
        store=store,
        normalizer=Normalizer(rules=rules, calibration=calibration, clock=clock),
        source_name=config.source,
        dataset_run_alias=config.dataset_run_alias,
        # ルールエンジンは**取り込みと同じプロセス・同じ時計**で動かす。
        # 継続時間の判定が実時間に依存すると、圧縮再生で検証できない
        # （決定記録 0007 §2.11 / §5 未決3）
        engine=Engine(
            rules=rule_set,
            catalog=catalog,
            store=store,
            clock=clock,
            # fand の decision trace は壁時計で書かれる。実時間の取り込みでだけ読む
            # （決定記録 0148 §2.1）
            read_control_traces=config.source != "replay" and config.speed == 1.0,
        ),
        explainer_factory=_explainer_factory(config, rules, clock, exclusions),
        llm_exclusions=exclusions,
        notifier=Router(config=notify_config, notifiers=notifiers, clock=clock),
        tick_s=config.tick_s,
        calibration_gate=calibration_gate,
        alert_graph=alert_graph,
    )


def _alert_graph(
    config: Config,
    notifiers: dict[str, Notifier],
    quality_rules: QualityRules,
    clock: Clock,
    rule_set: RuleSet,
    catalog: MetricCatalog,
    notify_config: NotifyConfig,
) -> AlertGraphWorker | None:
    """Slack の Bot があり、グラフの設定が有効なときだけグラフを添える（決定記録 0147）。

    Webhook だけのときは作らない（スレッドの `ts` が無い）。DB の接続はグラフのスレッドが
    自分で開く（決定記録 0004 §2.8）。描くメトリクスは本文の「現在値:」と同じ選び方
    （決定記録 0142 §2.2a の `DisplayNames`。`context_always` を含む）。
    """
    slack = notifiers.get("slack")
    if not isinstance(slack, SlackBotNotifier):
        return None
    graph_config = load_graph_config(config.notify_graph)
    if graph_config is None:
        return None
    worker = AlertGraphWorker(
        uploader=slack.api,
        open_reader=lambda: SqliteStore(config.db, rules=quality_rules, clock=clock),
        rules=rule_set,
        catalog=catalog,
        names=DisplayNames.build(
            rules=rule_set, catalog=catalog, context_always=notify_config.context_always
        ),
        config=graph_config,
        clock=clock,
        repeat_after_s=notify_config.repeat_after_s,
    )
    slack.attach(worker.offer)
    return worker


def _llm_exclusions(path: Path) -> LlmExclusions | None:
    """LLM へ渡さない一覧。**読めなければアラートの説明を求めない**（決定記録 0131 §2.4a）。"""
    try:
        return LlmExclusions.from_yaml(path)
    except LlmExclusionsError as error:
        LOGGER.error(
            "LLM へ渡さない一覧が不正なので、アラートの説明を求めない（素のアラートだけを送る）",
            extra={logs.FIELDS_KEY: {"config": str(path), "reason": str(error)}},
        )
        return None


def _explainer_factory(
    config: Config, quality_rules: QualityRules, clock: Clock, exclusions: LlmExclusions | None
) -> Callable[[], Explainer] | None:
    """説明器を作る関数を返す。**呼ばれるのは説明スレッドの中。**

    `SqliteStore` はスレッド間で共有しない（決定記録 0004 §2.8）ので、
    接続を開くのは使う側のスレッドに任せる。
    """
    settings = AiSettings.from_yaml(config.ai)
    if not settings.explain_alerts or exclusions is None:
        return None
    catalog = MetricCatalog.from_yaml(config.metrics)
    rule_set = RuleSet.from_yaml(config.rules)

    # Provider は1つだけ作り、説明器を作り直しても共有する
    # （1 日の呼び出しの上限を数え直さない。0143 §2.5）
    provider = provider_from_env(settings)

    def build() -> Explainer:
        store = SqliteStore(config.db, rules=quality_rules, clock=clock)
        return Explainer(
            provider=provider,
            context=settings.explain_context,
            # 説明の Evidence（get_latest / get_stats）もツールを通る。除外を当てる（0131 §2.4a）
            tools=ToolRegistry(
                store=store, catalog=catalog, rules=rule_set, clock=clock, exclusions=exclusions
            ),
        )

    return build


def _calibration_for(config: Config) -> tuple[Calibration, str | None]:
    """較正と、読んだ較正ファイルの bytes の SHA-256 を返す。再生では較正を当てない（0010 §2.9）。

    hash は較正の変更の記録（決定記録 0099 §2.4）に残す説明用の値で、再生では ``None``。

    CSV に入っているのは**保存済みの値**である（日次CSV は `readings` の値を
    書き出す。決定記録 0008 §2.8）。そこへ較正オフセットを当てると**二重になり、
    再生した温度が全部ずれる。** 較正は取り込み時点の変換であって、
    記録済みの値へ後から重ねるものではない。
    """
    if config.source == "replay":
        return Calibration(note="再生では較正を当てない（決定記録 0010 §2.9）"), None
    # 同じ bytes から較正を作り hash を取る（読み直すと、間に書き換えられた別の版を指しうる）
    data = config.calibration.read_bytes()
    calibration = Calibration.from_json_bytes(data, origin=str(config.calibration))
    policy = CalibrationPolicy.from_yaml(config.calibration_policy)
    now_ms = WallClock().now_ms()
    if calibration.is_expired(now_ms, after_days=policy.revalidate_after_days):
        age = calibration.age_days(now_ms)
        # **黙って古い較正を使い続けない**（#13）。ずれたオフセットは、
        # 測っていないより悪い（補正済みのつもりで誤った値を見ることになる）
        LOGGER.warning(
            "較正をやり直す時期（または未較正）",
            extra={
                logs.FIELDS_KEY: {
                    "calibrated_at": calibration.calibrated_at,
                    "age_days": None if age is None else round(age, 1),
                    "revalidate_after_days": policy.revalidate_after_days,
                }
            },
        )
    return calibration, calibration_file_sha256(data)


def _build_source(config: Config) -> Source:
    if config.source == "replay":
        if config.csv is None:
            raise SystemExit("--source replay には --csv が要る（ファイルかディレクトリ）")
        try:
            return ReplaySource(
                config.csv,
                tz=ZoneInfo(config.timezone or DEFAULT_REPLAY_TIMEZONE),
                timezone_explicit=config.timezone is not None,
                speed=config.speed,
                bulk=config.bulk,
                dataset_provenance=config.dataset_run_alias is not None,
            )
        except ValueError as error:
            raise SystemExit(str(error)) from error
    if config.source == "serial":
        return SerialSource(port=config.port, baud=config.baud)
    if config.source != "mock":
        raise SystemExit(f"--source {config.source} は未実装")
    scenarios = load_scenarios(config.scenarios)
    if config.scenario not in scenarios:
        raise SystemExit(
            f"シナリオが無い: {config.scenario}（候補: {', '.join(sorted(scenarios))}）"
        )
    return MockSource(scenarios[config.scenario], speed=config.speed)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="coldaisle-daemon", description="センサー取り込みデーモン"
    )
    parser.add_argument("--source", choices=["mock", "replay", "serial"], default="mock")
    parser.add_argument("--port", help="シリアルのポート。省略すると自動検出（#12）")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    parser.add_argument("--scenario", default="idle", help="mock のシナリオ名")
    parser.add_argument("--speed", type=float, default=1.0, help="時間圧縮。60 なら1分を1秒で流す")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--scenarios", type=Path, default=DEFAULT_SCENARIOS)
    parser.add_argument("--quality-rules", type=Path, default=DEFAULT_QUALITY_RULES)
    parser.add_argument("--calibration", type=Path, default=DEFAULT_CALIBRATION)
    parser.add_argument("--calibration-policy", type=Path, default=DEFAULT_CALIBRATION_POLICY)
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES)
    parser.add_argument("--notify", type=Path, default=DEFAULT_NOTIFY)
    parser.add_argument(
        "--notify-graph",
        type=Path,
        default=DEFAULT_NOTIFY_GRAPH,
        help="Slack の通知に添えるグラフの設定（決定記録 0147。壊れていてもグラフだけを止める）",
    )
    parser.add_argument("--ai", type=Path, default=DEFAULT_AI)
    parser.add_argument("--metrics", type=Path, default=DEFAULT_METRICS)
    parser.add_argument(
        "--report-config",
        type=Path,
        default=DEFAULT_REPORT_CONFIG,
        help="LLM へ渡さない一覧（llm_excluded_*）を読む設定（決定記録 0131）",
    )
    parser.add_argument(
        "--csv", type=Path, default=None, help="replay の入力（ファイル/ディレクトリ）"
    )
    parser.add_argument(
        "--dataset-run-alias",
        default=None,
        help="dataset専用Replay DBへbindする run-<32 hex> alias",
    )
    parser.add_argument("--bulk", action="store_true", help="replay を待たずに流す（一括投入）")
    parser.add_argument(
        "--timezone",
        default=None,
        help=(
            "manifest の無い CSV の時刻の解釈（省略時は "
            f"{DEFAULT_REPLAY_TIMEZONE}）。manifest のある入力では manifest と違えば拒否する"
        ),
    )
    parser.add_argument("--max-samples", type=int, default=None, help="試験用。件数で止める")
    parser.add_argument("--log-level", default="INFO")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logs.configure(args.log_level)
    daemon = build(
        Config(
            source=args.source,
            scenario=args.scenario,
            speed=args.speed,
            db=args.db,
            scenarios=args.scenarios,
            quality_rules=args.quality_rules,
            calibration=args.calibration,
            calibration_policy=args.calibration_policy,
            rules=args.rules,
            notify=args.notify,
            notify_graph=args.notify_graph,
            ai=args.ai,
            metrics=args.metrics,
            report_config=args.report_config,
            csv=args.csv,
            dataset_run_alias=args.dataset_run_alias,
            bulk=args.bulk,
            timezone=args.timezone,
            port=args.port,
            baud=args.baud,
        )
    )
    if args.source == "replay":
        LOGGER.info("再生では較正を当てない（決定記録 0010 §2.9）")
    if args.speed != 1.0 or args.bulk:
        # 決定記録 0007 §2.11: 圧縮再生はこのプロセスの中だけで意味を持つ
        LOGGER.warning(
            "時間圧縮中はホスト時刻がシナリオ時間で進む。"
            "別プロセスの API / ダッシュボードを同時に使わないこと（決定記録 0007 §2.11）",
            extra={logs.FIELDS_KEY: {"speed": args.speed}},
        )

    def _stop(signum: int, _frame: FrameType | None) -> None:
        LOGGER.info("シグナルを受けた", extra={logs.FIELDS_KEY: {"signal": signum}})
        daemon.request_stop()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        stats = daemon.run(max_samples=args.max_samples)
    except CalibrationActivationRefused as error:
        # 記録を残さずに新しい較正の値を保存し始めると、後から見分けられない。
        # 理由を構造化ログに出して終了し、再起動はサービス管理に任せる（決定記録 0099 §5 #3）
        LOGGER.error(
            "取り込みを起動しない（較正の記録）",
            extra={logs.FIELDS_KEY: {"reason": str(error), "db": str(args.db)}},
        )
        return 1
    finally:
        daemon.store.close()
    # 途中停止したdataset Replayを成功として終えると、後段が完了済みと誤認する
    return 1 if stats.dataset_incomplete else 0


if __name__ == "__main__":  # pragma: no cover - `python -m coldaisle.daemon`
    raise SystemExit(main())
