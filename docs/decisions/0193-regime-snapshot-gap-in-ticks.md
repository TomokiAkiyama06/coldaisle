# 決定記録 0193: Workload Regime の snapshot の間隔の判定を tick_ms に対する比にし、1 ms の揺れで初期化しない

- **種別**: Decision Record
- **Status**: FINAL（2026-12-08、リポジトリ所有者の承認。§5 の 1〜6 はすべて推奨の案）
- **Date**: 2026-12-08
- **Supersedes**: なし
- **関連**: [`0027-fan-control-architecture.md`](0027-fan-control-architecture.md)、
  [`0028-fan-control-contracts.md`](0028-fan-control-contracts.md)（State Estimator / Workload Regime の契約）、
  [`0036-transient-cpu-gpu-regime.md`](0036-transient-cpu-gpu-regime.md)（#87 の Regime の状態）、
  [`0060-control-loop-runtime.md`](0060-control-loop-runtime.md)（tick の周期の置き場所）、
  [`0090-authority-bound-to-loaded-config.md`](0090-authority-bound-to-loaded-config.md)（Control Config の hash の照合）、
  [`0119-safety-values-first-host.md`](0119-safety-values-first-host.md) §2（`workload_regime` は Baseline で効かない塊として `provisional`）、
  [`0185-routine-zone-excitation.md`](0185-routine-zone-excitation.md) §2.4（直前の `fan-policy.yaml` の版上げ）、
  `docs/control-config.md`（#87 の v4 で `workload_regime` を足した節）
- **対象 Issue**: #288（前提の修正。推定器は #87）

## 1. Context

### 1.1 起きていること

`control/supervisor/regime.py` の `WorkloadRegimeEstimator` は、前の snapshot との `monotonic_ms` の差が
`workload_regime.max_snapshot_gap_ms` より**大きい**（`>`）と、推定器の状態を初期状態へ戻す。戻した後は
`minimum_observation_ms` の間 `INSUFFICIENT_HISTORY`、続いて `minimum_transition_ms` の間は遷移の確認待ちで、
どちらも `UNKNOWN`（confidence 0）を返す。

導入先の設定は `fan-policy.yaml` の `max_snapshot_gap_ms` が 1000、`safety.yaml` の `tick_ms` も 1000 で、
**判定の上限と tick の周期が同じ値**になっている。fand の `ControlDaemon.run()` は整数 ms の締め切りまで sleep し、
時刻を `time.monotonic_ns() // 1_000_000` で切り捨てて読む。sleep から起きる時刻は締め切りより少し後になるので、
隣り合う tick の差は 999 / 1000 / 1001 ms に揺れる。tick の 15〜30 % で差が 1001 ms になり、そのたびに推定器が初期化される。

11 月の trace では tick の約 60 % が `UNKNOWN` で、その大半がこの初期化による（DB の写しで推定器を再生して確かめた）。
#288 の Workload Hint は Regime の推定を前提にしており、`UNKNOWN` がこれだけ多いと評価の材料にならない。

### 1.2 なぜ設定の値で逃げないか

`max_snapshot_gap_ms` を 1500 にすれば今の症状は消える。しかし値の意味が「tick の周期 + 揺れの余裕」で、
`tick_ms` を変えると黙って意味がずれる（たとえば `tick_ms` を 500 にすると、1500 は 2 tick の欠けを許す値になる）。
所有者の判断（2026-12-08）は、**設定の値で逃げずにコードで揺れに強くする**こと。判定の単位を tick にする。

### 1.3 崩してはいけないこと

ルール 4（学習不足・未知状態を通常状態として扱わない）。tick が本当に欠けた（fand の停止・長い overrun・
`skipped_slots` が出た）ときは、跨いだ平滑化窓・Schmitt latch・確定済み Regime を引き継がず、今どおり初期化する。
揺れを許す幅は 1 tick の欠けより狭くする。

いまの導入先で Regime は Fan に効かない（Gate は Baseline を選び、`workload_regime` は 0119 で `provisional`）。
この変更で Fan の demand は変わらない。

### 1.4 試験の穴

`tests/test_workload_regime.py` の snapshot はちょうど 1000 ms 間隔だけで、999 / 1001 ms の揺れを試していない。
そのため、上限と周期が同じ値という設定でも試験が通っていた。

## 2. Decision

### 2.1 判定は「tick_ms の何倍か」で書く

`workload_regime.max_snapshot_gap_ms` を廃し、`workload_regime.max_snapshot_gap_ticks`（`tick_ms` に対する比。
小数を許す正の数）に置き換える。推定器は次で初期化を決める。

```text
gap_ms        = snapshot.monotonic_ms - previous_mono_ms
threshold_ms  = floor(max_snapshot_gap_ticks * tick_ms)    # 構築時に 1 回だけ計算する整数
初期化する    ⇔ gap_ms > threshold_ms
```

- 比較は今と同じ `>`。整数の閾値を構築時に 1 回だけ作り、tick ごとに浮動小数の比較をしない（同じ設定で同じ結果）
- 導入先の値は §5 の 2 で決める（推奨 1.5）。1.5 なら閾値は 1500 ms で、1001 / 1499 ms は引き継ぎ、
  1501 / 1999 / 2001 ms（tick が 1 つ欠けた）は初期化する
- 欠測（Power が `None`）で初期化する規則は変えない

### 2.2 設定の形・検証・版

- `fan-policy.yaml` を schema version **14 → 15** にする。束ねた版 `CONTROL_CONFIG_VERSION` を **18 → 19** にする。
  ほかのファイルの版は変えない
- `WorkloadRegimeConfig` の中の検証: `max_snapshot_gap_ticks > 1`（1 以下だと揺れの無い tick でも初期化しうる）
- 今の `max_snapshot_gap_ms <= minimum_observation_ms` は、`tick_ms` が `safety.yaml` にあるので
  `ControlConfig` の束ねた検証へ移す: `floor(max_snapshot_gap_ticks * safety.tick_ms) <= minimum_observation_ms`
  （`mpc.max_source_age_ms` と `safety.tick_ms` の検証と同じ置き場所）
- 上限（1 tick の欠けを許さないための `< 2`）を強制するかは §5 の 3
- 誤りはどれも Control Config の不正（`config_invalid` の全 zone Max）。黙って既定値を使わない
- 値は設定に書き、コードに既定値を持たない（ルール 9）

**互換**: v14 を v15 として読まない（読み込み時に拒否する）。これまでの版上げ（0185 など）と同じ。
v14 の `max_snapshot_gap_ms` を比へ自動換算しない（§4）。移行の手順は `docs/control-config.md` に足す。

1. 運用の `fan-policy.yaml` の `workload_regime` から `max_snapshot_gap_ms` を消し、`max_snapshot_gap_ticks` を足し、
   `schema_version: 15` へ上げる
2. 新しいコードへ更新して再起動する（実装の PR とともに、0167 の区分に従う更新の記録を別に作る）

`fan-policy.yaml` の hash が変わるので、0090 の照合で承認のときの設定と違えば Baseline より上を有効にしない
（いまの導入先は `shadow` なので影響しない）。decision trace の形（ControlTick の版）は変えない。

### 2.3 tick_ms の渡し方（レイヤの向き）

- `WorkloadRegimeEstimator.__init__` にキーワード専用の引数 `tick_period_ms: int`（正の整数）を足す。
  推定器は `safety.yaml` の型（`SafetyConfig`）を import せず、整数だけを受け取る
- 値を渡すのは合成の起点 `control_daemon.py`（`control.safety.tick_ms.value`）。`ControlLoop.tick_period_ms` と同じ値で、
  出どころは 1 つ（検証済みの Control Config）
- `regime.py` が `control.config` を import する向きは今と同じ。新しい import は足さない
- 推定器は snapshot の時刻の差だけを見る。tick の番号・`skipped_slots` は使わない（Replay でも同じ判定にするため）

### 2.4 試験

`tests/test_workload_regime.py` に足す（比 1.5・`tick_ms` 1000 の設定で）。

| 間隔（ms） | 期待 |
|---|---|
| 999 と 1001 を交互・ランダムに混ぜた長い系列 | 一度も初期化しない。負荷が続けば SUSTAINED に達し、confidence が満ちる |
| 1001 が連続 | 同上（今の設定で初期化していた場合の回帰） |
| 1499 / 1500 | 引き継ぐ（境界の `>`） |
| 1501 / 1999 / 2000 / 2001 | 初期化する（tick が 1 つ欠けた） |
| 5000（数 tick の欠け） | 初期化し、latch を跨いで引き継がない（今の `test_latch_is_not_carried_across_...` を比の設定で） |

- 閾値の計算: `tick_ms` 500・比 1.5 → 750、`tick_ms` 1000・比 1.25 → 1250、端数の切り捨て（例: `tick_ms` 333・比 1.5 → 499）
- 設定の検証（`tests/test_control_config.py`）: 比が 1 以下・0・負・文字列は拒否。`floor(比 × tick_ms) > minimum_observation_ms` は拒否。
  v14 のファイル・`max_snapshot_gap_ms` が残った v15・`max_snapshot_gap_ticks` を欠く v15 は拒否
- `random_history` の「gap を超える」間隔は比から求める（3 tick の固定値をやめる）
- 実データの確認（試験ではない）: 11 月の DB の写しで推定器を再生し、`UNKNOWN` の割合と初期化の回数を変更の前後で比べて PR に書く

## 3. Consequences

### 良くなること

- 1 ms の揺れで推定器が初期化されなくなり、`UNKNOWN` は本当の欠測・欠けた tick・観測の不足だけになる
- `tick_ms` を変えても判定の意味（「何 tick 分まで待つか」）が保たれる
- 試験が揺れを扱うので、上限と周期が同じ値という種類の設定の誤りを試験で見つけられる

### 悪くなること

- `fan-policy.yaml` の版上げで、運用の設定を人が書き換える必要がある。
  緩和: 書き換えは 1 キーの置き換えで、v14 のまま・混ざったファイルは起動時に拒否される（黙って動かない）
- `fan-policy.yaml` の hash が変わり、0090 の承認の証拠は取り直しになる。緩和: いまは `shadow` で影響しない
- 比が 1.5 だと、1500 ms までの間隔（tick の半分の遅れ）を連続とみなす。緩和: tick の欠けは 2000 ms 前後で、
  判定の幅とは 500 ms 離れている。overrun の後は `run()` が締め切りを tick の境界へ進めるので、間隔は tick の整数倍の近くに寄る

## 4. 却下した代替案

- **`max_snapshot_gap_ms` の値だけを 1500 にする**: 所有者の判断で却下（§1.2）。`tick_ms` を変えると意味がずれる
- **欠けた tick の数で数える（`max_missed_ticks`、間隔を最も近い tick の数へ丸める）**: 人には読みやすいが、
  丸め（tick の半分）という幅がコードに隠れる。比で書けば幅そのものが設定に出る。§5 の 1 の (b) として残す
- **`max_snapshot_gap_ms` を残し `snapshot_gap_jitter_ms` を足す**: 2 つの値の和が実際の上限になり、`tick_ms` との関係は
  今と同じく人が合わせる必要がある。§1.2 の問題が残る
- **形を変えず、コードで `tick_ms / 2` を足す**: 版上げが要らないが、許す幅がコードに固定される（ルール 9）
- **v14 の `max_snapshot_gap_ms` を `ms / tick_ms` で比へ自動換算する**: 導入先の 1000 / 1000 は比 1.0 になり、
  §2.2 の `> 1` で拒否されるか、通すなら症状がそのまま残る。換算は未確認の値を作る（control-config.md の v4 の方針と同じ）
- **時刻を ms へ切り捨てずに ns のまま比べる**: 1001 ms の主因（sleep の起床の遅れ）は ns でも残る。
  また snapshot の `monotonic_ms` は trace の形で、変えると影響が広い
- **初期化しても latch・確定済み Regime だけは引き継ぐ**: 本当の欠けでも未知の状態を引き継ぐので、ルール 4 に反する

## 5. 所有者の判断（2026-12-08 にすべて推奨の案を選んだ）

各行の先頭が推奨。

| # | 論点 | 選択肢（先頭が推奨） |
|---|---|---|
| 1 | 判定の方式 | (a) 比 `max_snapshot_gap_ticks` × `tick_ms`（§2.1）／ (b) 欠けた tick の数 `max_missed_ticks`（丸めは tick の半分）／ (c) `max_snapshot_gap_ms` + `snapshot_gap_jitter_ms`／ (d) 形を変えずコードで `tick_ms / 2` を足す |
| 2 | 導入先の比の値 | (a) 1.5（揺れにも overrun の半分にも強く、1 tick の欠けは初期化）／ (b) 1.2（揺れだけを許す）／ (c) 1.9（欠けの直前まで許す） |
| 3 | 比の上限の検証 | (a) `1 < 比` と `floor(比 × tick_ms) <= minimum_observation_ms` だけ（今の不変条件を移す）／ (b) さらに `比 < 2` を強制し、1 tick の欠けで必ず初期化させる |
| 4 | v14 の扱い | (a) 拒否し、人が書き換える（これまでの版上げと同じ）／ (b) 読み込み時に比へ換算する（§4 で却下） |
| 5 | 他の時間の判定（`minimum_transition_ms` など）の揺れ | (a) この記録では扱わない（999 ms で確定が 1 tick 遅れるだけで、初期化は起きない）／ (b) 同じ PR で tick の単位にそろえる |
| 6 | 実装の PR | (a) 設定の版上げ・推定器・試験・`docs/control-config.md` を 1 つの PR（#288 のブランチの命名で）／ (b) 設定と推定器を分ける |

導入先への反映（`/opt` の更新と `fan-policy.yaml` の書き換え）は、実装のマージの後に別の記録で行う。
