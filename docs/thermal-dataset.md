# Thermal Dataset v1

Learned Thermal Model / MPC向けのdatasetは、保存済みTelemetryとControlTick decision trace
から生成する。実機へ接続せず、SQLiteを読み取ってartifactを作るだけである。

契約の正本は[決定記録0031](decisions/0031-thermal-dataset-contract.md)、型は
`coldaisle.control.model.dataset`、生成処理は`coldaisle.dataset`にある。

## artifact

出力ディレクトリには次の2ファイルを置く。

- `manifest.json`: schema version、生成条件、source run alias、raw source / 正規化済み
  Telemetry / ControlTick / `examples.jsonl`のSHA-256
- `examples.jsonl`: 1行1 actionのwindow / action / multi-horizon target

全例は`source_run_id`を持つ。windowのセルは元観測時刻、quality、missing / stale maskを
持ち、targetも期待時刻と実観測時刻を区別する。Fan actionにはControlTickの
`effective_demand`を使い、`requested_demand`と介入理由も残す。

## 生成

以下の数値とmetricは説明用の短い例であり、本番確定値ではない。実データで選んだ値を
すべて明示して実行する。CLIにはwindow / horizon等の既定値が無い。
作る版も `--dataset-version 1|2` で明示する（既定値は無い。決定記録 0109 §5 #6）。v2 は下の
「Thermal Dataset v2」の節を参照。
現在のCLIは、実機なしで入力bytesのhashを開始前に固定できるReplayだけを受け付ける。
Serial / Mock / Importのprovenance bindは、各収集経路を接続する残作業である。

```bash
uv run coldaisle-dataset \
  --dataset-version 1 \
  --db var/replay.db \
  --quality-config config/quality.yaml \
  --output-root data/thermal \
  --artifact-name dataset-00000000000000000000000000000001 \
  --run-alias run-00000000000000000000000000000001 \
  --source-kind replay \
  --source-alias source-00000000000000000000000000000001 \
  --replay-path server_sensor_logs \
  --start-ms 1000000 \
  --end-ms 2000000 \
  --window-ms 10000 \
  --sample-period-ms 1000 \
  --horizon-ms 5000 \
  --horizon-ms 10000 \
  --target-tolerance-ms 250 \
  --stale-after-ms 3000 \
  --feature-metric air.room \
  --feature-metric air.gpu_intake \
  --target-metric air.gpu_exhaust
```

ReplayではCLIがCSV集合の正規化されたSHA-256を計算する。これは絶対パスを含めず、
Replayが読む順序でbasename・境界・内容をhashする。ただしbasename自体はmanifestへ
保存しない。run / source / artifactには、hostname・IP address・ROM code等を含まない
公開用の不透明alias（32桁のhex）を別途払い出す。Pythonから使う場合は
`replay_fingerprint(path)`で同じdigestを得られる。

## Replayからの再生成

Telemetry CSVは既存経路で同じ時刻のままSQLiteへ投入できる。DBはrunごとに新規作成し、
別runへ再利用しない。builderはrun期間外のreading / ControlTick、または一意に一致しない
`sys.ingest_source`を検出すると拒否する。Replay入力のrun alias・source kind・SHA-256は
取り込み開始前に上書き不能な`dataset_source_run`へbindされ、manifestへ渡すSourceRunとの
完全一致も検証される。bind済みDBへの再投入は、同じ開始時刻・同じCSVでも拒否される。
dataset用Replayはconstructorで入力を定数memoryのchunkごとにunlink済み一時fileへcopyし、
copyと同時にhashする。先頭時刻と全sampleは同じsnapshot bytesから読み、元pathを再openしない。
CSVが何本あってもsnapshotは1つの一時fileに連結し、保持するfile descriptorは1つにする。
`--dataset-run-alias`付きのReplayは`--bulk`でも待ち行列が溢れたsampleを捨てず、空くまで待つ（backpressure）。`--max-samples`での途中停止も拒否する。DBがCSVの一部だけになると、provenanceの全体hashと食い違うためである。
入力をEOFまで取り込め、かつ下表の取りこぼしが1件も無いときだけ、上書き不能な完了の印（`dataset_source_run_complete`）をDBへ記録する。SIGTERM / SIGINTなどで途中停止したrun、または取りこぼしのあったrunには印を付けず、`coldaisle-daemon`は終了コード1を返す（取り込みループ自体は1件の失敗で落ちずに最後まで進む）。builderは完了の印が無いDBを拒否する。そのDBは破棄し、新しいDBで取り込み直す。完了の印はその時点のreadingsの件数とSHA-256（主キー順の全行）を封印として持つ。完了後はtriggerがreadingsへのINSERT / UPDATE / DELETEを拒否するため、`coldaisle-telemetry`の追記は失敗する。`coldaisle-rollup`はbind済みのdataset DBではロールアップと保持期間の適用自体を拒否する（削除0件でもControlTickは消え得るため）。builderは封印したdigestを再計算して照合し、triggerを外したDBなどで完了後にreadingsが変わっていれば拒否する。bind済みのDBでは、完了の印より前（取り込み中）でも、bindしたReplay取り込みのStore以外はreadingsを書けない（別プロセス・別接続は拒否する）。`coldaisle-telemetry`はbind済みのDBでは起動しない。ControlTickは取り込み完了後に記録するため封印せず、manifestの`control_trace_sha256`で追跡する。
通常Replayはこのcopy / eager hashをしない。後のdataset生成時に元CSVが変わっていれば、CLIの
再hashがDBのsnapshot hashと一致せず生成を拒否する。

source → normalizer → storeの各段で、CSVにあったのにDBへ届かないものは次のとおり。
取り込みは止めずに数え、dataset用Replayではどれか1件でもあれば未完了とする。
時刻の逆行とUTF-8として読めないbytesはsourceが例外で止まるため、完了の印は付かない。

| 段 | 取りこぼし | 完了判定 |
|---|---|---|
| Replay | 時刻が空・読めない行（`dropped_rows`） | 数える |
| Replay | 列数がheaderと合わない行（`malformed_rows`。余りは捨て、不足は欠測） | 数える |
| Replay | 空欄でないのに数値として読めないcell（`unparsed_cells`） | 数える |
| Replay | 同じ列へ正規化される見出し（例: `room`と`room_temp`。後の列だけが残る）と、複数の時刻列（例: `timestamp,ts`。先の1列だけを使う）。`header_collisions` | 数える |
| daemon | 待ち行列の溢れ（`queue_drops`。dataset modeはbackpressureで起きない） | 数える |
| daemon | 正規化・保存の例外で捨てたsample（`discarded`） | 数える |
| normalizer | 対応表に無いchannel（`unknown_channels`） | 数える |
| normalizer | seqの飛び（`dropped_samples`。Replayは連番を合成する） | 数える |
| store | 既にある`(metric, ts_ms)`として書かなかった行（`duplicates`） | 数える |

次は取りこぼしではないため数えない。どれも入力hashに含まれ、同じbytesからは同じDBになる。

- header行: 列名でありsampleではない
- 空行: `csv.DictReader`が飛ばす。値を持たない
- 空欄のcell: 欠測（`quality=missing`）として保存される
- 対応表に無い列（例: `vrm_temp`）: dataset契約の外。Replayは既知channelだけを読む
  （決定記録 0010）
- 非有限値: `nan`は欠測（`quality=missing`）、`inf`は値を保存せず`quality=suspect`として残る
  （決定記録 0003 §2.8）。datasetでは`value=null`・`missing_mask=true`のsuspect cellになる
- 対応表に無い列同士の見出し重複: その列は読まないため失う値が無い
- manifest と照合した CSV で、同じ時刻の文字列がちょうど 2 行続く組（取り込みの再起動の境。
  決定記録 [0195](decisions/0195-replay-same-second-rows.md)）: 2 行とも書かずにその秒を欠測にする。
  `same_second_dropped`（行の数）と秒の一覧を取り込みの終わりの集計とログに出す。3 行以上の組と
  manifest の無い CSV の同じ秒の行は今どおり `duplicates` に数える

```bash
uv run coldaisle-daemon \
  --source replay \
  --csv server_sensor_logs \
  --bulk \
  --dataset-run-alias run-00000000000000000000000000000001 \
  --db var/replay.db
```

そのDBに同じrunのControlTick traceがあれば、上のdatasetコマンドで決定的に再生成できる。
旧センサーCSVはFan actionを記録していないため、CSVだけからactionを推測してはならない。
Replay中にControl Engineが出したtrace、または保存済みtraceが必要になる。

## artifactの公開

生成物はoutput root内のstaging directoryへ先に書き、checksumを含む2ファイルをfsync後、
固定parent lockでwriterを直列化し、同じparent内の`os.rename`でartifact directoryとして
原子的に公開する。path componentのsymlink / FIFOは追従しない。既存artifactは種別や内容を
問わず常に拒否し、上書き機能は提供しない。output rootは実行user所有・非group/world writable
とし、この権限境界内の全writerが固定lockを使う。実装はmacOS / Ubuntu共通である。

## time leakageのないsplit

`split_temporally()`へvalidation / testの開始時刻を渡す。各例が使う
`history_start_ms`から`label_end_ms`までが境界を跨ぐ場合、その例は`purged`へ入り、学習・
評価には使われない。ランダムsplitは隣接windowが観測を共有するため使用しない。

## Thermal Dataset v2（action 列。決定記録 0079 段 1 / 0087）

v2 は v1 と別の型（`schema_version` 2）で、v1 を v2 として読み替えない。型は
`coldaisle.control.model.dataset` の `DatasetSpecV2` / `DatasetExampleV2` / `ThermalDatasetV2`、
生成は `coldaisle.dataset.ThermalDatasetV2Builder` にあり、CLI は `coldaisle-dataset --dataset-version 2` で作る（下の「v2 の CLI」）。

v1 との違い（規則の正本は [0087](decisions/0087-dataset-v2-action-grid.md)）:

- **action 列**: anchor の tick の時刻 `t_a` から、格子 `[t_a, t_a + action_steps × action_step_ms)` の
  step ごとに、区間の開始時刻以前で直近の ControlTick の `effective` を持つ（as-of。丸め・補間をしない）。
  元にした tick の時刻と `tick_id` を step ごとに残す。step 0 は anchor の tick 自身である。
  step `k` は `ActionPlan.steps[k]`（`offset_ms` は区間の終端）と同じ区間である
- **step の action の値 `step_demand`**（決定記録 [0182](decisions/0182-dataset-in-step-action-mean.md) §2.1）: 区間の中の
  `effective` の時間平均。tick と tick の間は直前の tick の値が掛かっていたとみなす（区分的に一定）。区間の中で値が
  変わらなければ `effective_demand`（開始の as-of の値）と同じ値になる。学習の action 列・信頼度の範囲・評価の
  action の変化はこの値を読む。fand の auto は ramp で Demand を毎 tick 動かすので、開始の 1 点だけでは区間を表さない
- **区間の中の幅 `in_step_range`**（0182 §2.3）: example ごとに、zone ごとの「全 step を通した区間の中の `effective` の
  幅（最大 − 最小）の最大」。評価の報告だけの層 `in_step_range`（`none` / `varied`）に使う
- **`prior_action`**: anchor の tick より厳密に前で直近の tick の `effective`。v2 の anchor action はこれで、
  `ObservedThermalInput.from_example_v2` はこの値を action に使う。v1 と同じ `action`（anchor の tick 自身）は
  分析用に残す
- **spec の必須の欄**: `action_step_ms` / `action_steps` / `action_stale_after_ms` / `anchor_stride_ms` /
  `action_max_in_step_range`。**既定値は無い**（値は実データの後に選ぶ。0087 §2.2 / 0181 §2.1 / 0182 §2.2）。各 horizon は `action_step_ms` の整数倍、`action_steps × action_step_ms` は最大の horizon と等しい
- **anchor の間隔**（`anchor_stride_ms`。決定記録 [0181](decisions/0181-dataset-anchor-stride-and-training-limits.md) §2.1）:
  run の開始 `start_ms` から `anchor_stride_ms` ごとの格子の時刻 `g` のそれぞれについて、`g` 以上で最初の ControlTick を
  anchor の候補にする（同じ tick が複数の格子に当たれば 1 回だけ）。候補に下の判定（window・target・鮮度・除外の理由）を
  そのまま当てる。候補にならなかった tick は `excluded` に数えない。`prior_action`・action の格子・as-of は**全 tick** から
  引く（間引くのは anchor だけ）。1 s の tick をすべて anchor にすると隣り合う example が window のほとんどを共有し、
  1 日で約 86,000 件・1 GB を超えるためである。`1` を渡すとすべての tick が候補になる（間隔を足す前と同じ bytes）。
  manifest の `spec` に載るので、間隔の違う dataset は別の spec として区別される
- **target**: `[期待時刻 − 許容誤差, 期待時刻]` の観測のうち最も遅いものだけを採る（後ろの観測は、近くても採らない）。
  `label_end_ms` は `t_a + 最大の horizon`
- **作らない example と件数**: 次のどれかに当たる anchor の example は作らず、manifest の `excluded` に理由ごとの
  件数を残す（複数に当たるときは、この順で最初の理由だけに数える）
  1. `stale`: `prior_action` の元の tick、または格子の時刻の as-of の tick が `action_stale_after_ms` 以上古い。
     anchor より前に tick が無い
  2. `discontinuity`: `prior_action` の元の tick から最大の horizon までの隣り合う tick の差、または最後の tick から
     最大の horizon までの差が `action_stale_after_ms` 以上。最大の horizon より後に tick が無い（run の末尾）
  3. `in_step_change`: step の区間の中の `effective` の幅が、どれか1つの zone・step で `action_max_in_step_range` を
     超える（0182 §2.2。`0` を渡すと 0087 §2.3 と同じく、区間の中で 1 つでも値が違えば作らない）
  4. `restart`: 検査の範囲（`prior_action` の元の tick から、最大の horizon より後の最初の tick まで）で、
     `seq` の順に隣り合う tick の `tick_id` が減る、または同じ
  5. `tick_id_gap`: 同じ範囲で `tick_id` が 2 以上増える（trace の保存に失敗した tick がある）
- **生成全体を拒否する run**: `seq` の順に並べた ControlTick の `ts_ms` が狭義単調増加でない run と、移行前の行
  （`seq ≤ legacy_through_seq`）を含む run。`legacy_through_seq` は migration `0010` が `control_trace_prune` に
  足した列で、行が無い DB では 0、0007 を適用済みの DB では `ts_ms ≤ legacy_until_ms` の行の `MAX(seq)` である
- **較正の変更**: 呼び出し側は宣言された変更（`DeclaredChange`。0056 §2.5）を必ず渡す（無ければ空の tuple）。
  `calibration_changed` は記録の行と同じく区間 `[floor(ts_ms), ts_ms]` とし、全 example の期間
  `[history_start_ms の最小, label_end_ms の最大]` と交われば生成を拒否する（決定記録 0109 §2.4）。他の種別は
  生成に効かない（0087 §2.6）。CLI は期間の中にあれば警告をログに出す
- **較正の変更の記録**（決定記録 [0099](decisions/0099-calibration-change-log.md) §2.6）: 呼び出し側は本番の DB から
  `read_calibration_history(path)`（読み取り専用。migration を当てない）で読んだ `CalibrationHistory` を
  `calibration_history` に必ず渡す（既定値は無い。専用 DB には記録が無い）。example が1件以上あれば、
  期間の先頭以前に記録の行が無いとき（被覆が無い）と、記録の行が期間の中にあるときに生成を拒否する。各行は
  CSV の秒の切り捨ての区間 `[floor(ts_ms), ts_ms]`（幅は `csv_export.TIMESTAMP_FORMAT` から導く）の両端を
  変更の時刻とし、宣言との和集合で検査する。example が0件の dataset では被覆と変更の検査をしない（記録の
  読み込みの検証は省かない）。表が無い（migration 0011 の前）・空・検証に外れる記録は「変更なし」と読み替えない
- **再生の timezone**: 照合される（決定記録 [0100](decisions/0100-replay-export-binding.md)）。日次 CSV の横の
  export manifest（`sensors_YYYY-MM-DD.export.json`）の timezone で再生し、全行の絶対時刻の秒の列を export と
  照合する。`--timezone` を manifest と違う値で明示すると再生を拒否する。DST の曖昧な時刻・存在しない時刻を含む
  CSV も拒否する。manifest の無い CSV の再生は「照合していない」run になり、v2 には使えない（v1 には使える）
- **再生する CSV**: 照合される（決定記録 0100 §2.6）。v2 の生成は、`--replay-path` の manifest を
  `--calibration-history-db` の `csv_exports`（`coldaisle-rollup --export-day` が書いた行）と全欄で照合し、
  専用 DB の `dataset_source_run` に再生が記録した timezone と `export_binding_sha256` との一致も確かめる。
  別の DB から export した CSV、書き換えた CSV、manifest の無い CSV、照合していない run は拒否する。
  `csv_exports` の照合に失敗したら、較正の記録の被覆と変更の検査へ進まない
- **`replay_bindings`**（v2 の manifest。決定記録 0100 §2.8）: source run ごとに、再生の timezone・
  `export_binding_sha256`・export ごとの `export_id` / `export_record_sha256` / 日の区間 / `csv_sha256` /
  `row_seconds_sha256` を持つ。CSV の basename は書かない。v1 の manifest と `SourceRun` は変わらない。
  再生が書かなかった同じ秒の 2 行の組の秒（UTC の Unix 秒の昇順）を `same_second_dropped` に持つ
  （決定記録 0195 §2.2）。builder は `--replay-path` の CSV から計算し直し、専用 DB にその秒の readings が
  無いことを確かめてから書く。**一覧が空なら欄を書かない**（同じ秒の行の無い入力の digest は変わらない）
- **学習の入口**（`training_entry.verify_training_dataset_v2`。決定記録 [0112](decisions/0112-training-replay-path-required.md)）:
  dataset・本番の DB・**元の再生の入力（`--replay-path`。日次 CSV と manifest）**・dataset を作ったときと同じ宣言・
  品質の設定を必須で受け取り、次を確かめる。1つでも外れれば学習しない
  1. `replay_bindings` があり、source run が1つ。元の入力の fingerprint が `SourceRun.source_sha256` と、manifest
     から計算した `(timezone, export_binding_sha256)` が `ReplayBindingV2` と一致する。CSV から計算し直した
     同じ秒の 2 行の組の秒が `ReplayBindingV2.same_second_dropped` と一致する（決定記録 0195 §2.2）
  2. 本番の DB を読み取り専用で開き、較正の記録・`csv_exports` の行・run の期間の ControlTick の trace を同じ read
     transaction で読む（`store.export_binding.read_training_production`）。manifest を行と全欄で照合し、
     `calibration_log.verify_training_export_binding` で `export_record_sha256` / `export_binding_sha256` / 写した欄 /
     example の期間を確かめる。trace が保持期間で消えた期間（`pruned_before_ms` が run の開始より後）と移行前の行を
     含む期間は拒否する
  3. 元の入力を一時の専用 DB（OS の一時ディレクトリ。検査の後に消す）へ dataset 用の再生で取り込み、本番の trace を
     `seq` ごと写し（`SqliteStore.copy_control_traces`）、同じ spec と宣言で builder を走らせ、作り直した公開物の bytes
     （manifest と `examples.jsonl`）が渡された dataset と完全に一致することを求める
  **学習には元の日次 CSV と manifest が要る**。`control_trace_sha256` は `seq` を含むので、学習に使う dataset の専用 DB の
  ControlTick も、本番の trace を `seq` ごと写したものにする（`coldaisle-dataset` の v2 が写す。決定記録
  [0116](decisions/0116-dataset-cli-copies-production-traces.md)）。学習の CLI `coldaisle-train`（決定記録
  [0150](decisions/0150-train-cli.md)）がこの検査と、返した記録での較正ファイルとの照合（`verify_training_calibration`）を
  必須の引数で続けて行う
- `control_trace_sha256` は run の全 ControlTick を `seq` 付きで hash する（v2 は anchor 以外の tick も使うため）
- **内部 Telemetry の feature / target**（決定記録 [0184](decisions/0184-dataset-internal-telemetry-from-production.md)）:
  日次 CSV の列（0008 §2.8 の 7 列。`channels.py` の表）に無い metric（`power.gpu.0`・`power.cpu.package` ほか）は、
  `--feature-metric` / `--target-metric` に書けば**本番の DB（`--calibration-history-db`）から**読む。どちらから読むかは
  metric の名前だけで決まる。較正の記録・`csv_exports`・trace と同じ read transaction で run の期間の raw を読み、
  専用 DB へは写さない（再生の後の readings の封印を変えない）。cell の作り方（as-of・鮮度・品質の mask）は `air.*` と
  同じ。manifest の `production_metrics` に本番の DB から読んだ metric（名前の昇順。無ければ空の列）を書き、
  `telemetry_sha256` はどちらの出どころの系列も含む。学習の入口も同じ read transaction で読み直すので、系列が 1 点でも
  違えば作り直した bytes が合わず拒否される。**期間の先頭より前の raw が本番の DB に 1 行も無い metric は拒否する**
  （raw の保持期間 `raw_days`・既定 30 日で消えた期間。作り直せないため）。運転では、fand の入力の契約に無い feature の
  metric を持つ artifact を、Learned MPC worker が読み込みで止める（`feature_metric_not_in_snapshot`。0184 §2.4）

### v2 の CLI（決定記録 0109）

v1 の引数に加えて、次を**すべて必須**で渡す（既定値は無い。v1 で渡すと拒否する）。

- `--anchor-stride-ms` / `--action-max-in-step-range` / `--action-step-ms` / `--action-steps` / `--action-stale-after-ms`:
  `DatasetSpecV2` の欄（`--anchor-stride-ms` は決定記録 0181 §2.1、`--action-max-in-step-range` は 0182 §2.2。最初の
  試行の値は 0.10。0182 §5 の 1）
- `--declared-changes <path>`: 宣言された変更の YAML。宣言が無いときも `changes: []` と書いたファイルを渡す
- `--calibration-history-db <path>`: 較正の変更の記録（`calibration_activations`）を持つ本番の DB。読み取り専用で
  開き、migration を当てない。専用 DB（`--db`）と同じ実体（symlink・hard link の別名を含む）は拒否する。
  較正の記録・`csv_exports` の行と同じ read transaction で、source run の期間 `[--start-ms, --end-ms)` の
  ControlTick の trace も読み、**専用 DB へ `seq` ごと写してから作る**（決定記録 0116）。trace は持たずに、
  その read transaction の中で 1 行ずつ写す（#416。数日分で数 GB になるため）。写す transaction は検査が
  すべて通ってから commit するので、拒否したときは専用 DB に何も残らない。専用 DB に既に trace が
  あれば、本番の trace と完全に一致するときだけそのまま作り、違えば作らない（新しい専用 DB で再生し直す）。
  本番の trace が保持期間で消えた期間・移行前の行を含む期間からは作らない。これで作った dataset はそのまま
  学習の入口（`training_entry.verify_training_dataset_v2`）を通る
- `--start-ms` / `--end-ms`: 専用 DB の readings と trace は、**すべて** source run の期間 `[--start-ms, --end-ms)` に
  入っていなければならない（入っていない行が 1 行でもあれば「dataset生成DBはsource run期間だけを持つ専用DBで
  なければならない」で拒否する）。日次 CSV は 1 日分を丸ごと再生するので、期間の両端は**再生した CSV の日の境目**
  （export manifest の timezone の 0 時）に合わせる。たとえば 11-14 の CSV を再生したのに `--end-ms` を 11-14 18:00 に
  すると拒否される。日の途中で区切りたいときは、期間ではなく学習の spec の `validation_start_ms` / `test_start_ms`
  で区切る

```yaml
# var/declared-changes.yaml（数値は説明用の仮の値）
schema_version: 1
changes:
  - kind: calibration_changed     # fan_replaced / sensor_replaced / hardware_config_changed も書ける
    ts_ms: 1790000000000          # 整数の Unix ms（UTC）だけ。日時の文字列は受け付けない
    detail: "プローブを差し替えて再較正した"
```

```bash
uv run coldaisle-dataset \
  --dataset-version 2 \
  --declared-changes var/declared-changes.yaml \
  --calibration-history-db var/coldaisle.db \
  --anchor-stride-ms 30000 \
  --action-max-in-step-range 0.10 \
  --action-step-ms 1000 \
  --action-steps 10 \
  --action-stale-after-ms 3000 \
  ...                          # v1 と同じ引数（--db / --replay-path / --horizon-ms ほか）
```

生成は example を全部メモリに持つので、導入先の常駐サービスと同じ機械で走らせるときは、学習と同じく
`systemd-run --user --scope -p MemoryMax=… -p MemorySwapMax=0` で上限を付ける（`docs/thermal-model.md` の学習の CLI・
決定記録 0181 §2.2）。

- 宣言のファイルは DB を開く前に検証し、外れれば終了コード 1 で何も書かない。拒否するもの: 空のファイル・`null`・
  `changes` の鍵の欠け・未知の種別・`bool` / 浮動小数 / 文字列の `ts_ms`・負の `ts_ms`・知らない鍵・重複した鍵・
  symlink や regular file でないもの・重複をまとめた後に `MAX_DECLARED_CHANGES` を超える件数。1件の形は
  `coldaisle-drift` の証拠 YAML の `changes:` と同じで、写し方の関数も共有する（`coldaisle.declared_changes`）
- 宣言は manifest に書かない（生成の可否にだけ効き、dataset の bytes は変わらない）。構造化ログに、ファイルの
  SHA-256・件数・種別ごとの件数・期間の中の件数を出す。拒否したときは、宣言と記録のどちらで拒否したかを理由に出す
- `detail` に実機の個体識別子（ROM・ホスト名・絶対パス）を書かない
- `--replay-path` の CSV は manifest と一緒に置く（CSV だけを複写すると v2 には使えない）。fingerprint は manifest の
  bytes も含み（決定記録 0100 §2.8。形は PR #256 で固定）、manifest と CSV は同じ1回の読み出しで照合する

## 実データ収集後に残る作業

- baseline / characterization / GPU・CPU・同時負荷 / 通常運用runを収集する
- window、sampling period、horizon、target tolerance、metric集合を比較して確定する
- workload regime producerとControl Engineを接続した実contextを収集する
- 欠測率、run間差、各splitの件数を確認して学習可能性を判定する
