# 決定記録 0194: Workload Regime の電力の帯と RulePolicy の本番値（#288 の前提）

- **種別**: Decision Record
- **Status**: FINAL（2026-12-08、リポジトリ所有者の承認。§5 の 1〜10 はすべて推奨の案）
- **Date**: 2026-12-08
- **Supersedes**: なし（[0119](0119-safety-values-first-host.md) §2.14 が「試験の値のまま `provisional`、
  Authority を上げる前に別の記録で決める」とした塊のうち、`workload_regime`（`max_snapshot_gap_ms` を除く）と
  `supervisor` の `output_bounds` / `rule_policy` を、本記録で決める。0119 の他の値は変えない）
- **関連**: [0119](0119-safety-values-first-host.md) §2.14 /
  [0036](0036-transient-cpu-gpu-regime.md) /
  [0064](0064-workload-hint-entry-and-supervisor-prior.md) §2.10（Stage B の前提 2） /
  [0066](0066-workload-hint-stage-b-conditions.md) §2.1 (a)（上書き先は strategy・weights が等しく band を上げない） /
  [0133](0133-workload-hint-stage-b-prior-rollout.md) §1 / §2.3 / §2.6（B1 の前提に RulePolicy の本番値） /
  [0151](0151-load-state-distribution-cli.md) §4（Regime を負荷の主軸にしない理由） /
  [0162](0162-hint-b1-shadow-solver-open-points.md) /
  [0193](0193-regime-snapshot-gap-in-ticks.md)（`max_snapshot_gap_ms` の判定を tick の揺れに強くする） /
  `docs/control-config.md`（`workload_regime` v4・`supervisor` v5）/ AGENTS.md「絶対に守るルール」4・5・9
- **対象 Issue**: #288

---

## 1. Context

### 1.1 何が足りないか

#288（Workload Hint Stage B）を B1 へ進めるには、0064 §2.10 の前提 2「RulePolicy の `output_bounds` と `contexts` が
本番値であること」が要る（0133 §2.6）。いまの導入先の RulePolicy は `rule-test-v1` で、`unknown` 以外の 8 つの
context がすべて同じ 1 つの context（strategy・weights・target band が同一）、`output_bounds.target_bands` も 1 つしかない。
このままでは `context_overrides` の上書き先の band が基準と等しくなり、B0 の `would_override` も B1 の二重解法も
意味のある差を測れない。

RulePolicy は Workload Regime の値で context を選ぶので、Regime の推定が壊れていれば本番値を決めても効かない。
その推定がいま壊れている。2026-12-08 のオフラインの調査（読むだけ。DB の写しで推定器を再生）の結論は次のとおり。

1. `max_snapshot_gap_ms: 1000` が `tick_ms: 1000` と同じ値で、tick の 15〜30 % で間隔が 1001 ms になるたびに推定器が
   初期化される。11-27 より前の約 60 % の `UNKNOWN` は大半がこれによる。**0193 が直す**（本記録の対象外）
2. 11-26 から CPU Package 電力のアイドルの基準が約 15 W から 41〜47 W に上がり、`cpu_power` の不感帯 30〜60 W の
   中に入った。初期化の直後に帯の中の値を見ると `AMBIGUOUS_POWER` の `UNKNOWN` が続く
3. 1 だけを直すと、11-27 以降は `SUSTAINED_CPU` が 99 % に張り付く（下の §1.3）

基準が上がった経緯は 2 段で、ローカルのディスプレイをつないでデスクトップにログインしたこと（約 +20 W。CPU 使用率は
変わらない）と、常駐の仮想マシンが起動し直したこと（CPU 使用率が約 4 %、さらに約 +20 W）である。**所有者の判断:
どちらも今後も続く前提で扱う。** したがって帯は、いまのアイドルと負荷の分布から作る。

### 1.2 いま Fan に効いているか

効いていない。Baseline（Fallback）は Supervisor の context を読まず（0133 §1 の 2）、Learned MPC は authority が
`shadow` で、Workload Hint は `stage: off` である。帯と RulePolicy が変えるのは、MPC の shadow の提案・B0 / B1 の記録・
trace の Regime（Dataset と評価の regime の層）だけである。ただし Authority を上げた後は MPC のコストを通じて Fan に
届くので、**値は安全に関わる。決定は所有者が行う。** 本記録は候補と材料を並べ、値は決めない（§5）。

### 1.3 帯の中の保持で張り付く問題（調査の報告の §3.3 の変種 B）

推定器（`control/supervisor/regime.py`）の各軸は Schmitt trigger で、平滑化した電力（`activity_window_ms` の平均）が
`active_above_w` 以上なら active、`idle_below_w` 以下なら inactive にし、**その間（帯の中）では直前の判定を保つ**。
アイドルの基準が帯の中にあると、

- 一度でも負荷で `active_above_w` を越えると、負荷が終わっても電力が `idle_below_w` まで下がらないので active のまま
  残り、`sustained_after_ms`（60 s）の後は `SUSTAINED_CPU` に張り付く（gap を直した前提の再生で 11-27 以降の 99.7 %）
- 初期化の直後（fand の再起動・電力の欠測の後）は判定が無いので、帯の中では `AMBIGUOUS_POWER` の `UNKNOWN` が続く

コードは帯の中の保持を意図して持つ（短い谷で active を落とさないため）。本記録の範囲では**コードを変えず、帯の値で
避ける**。避ける条件は「アイドルの平滑化した電力が、ほぼ常に `idle_below_w` 以下にある」ことである。

## 2. Decision（材料と候補。値は §5 で所有者が選ぶ）

### 2.1 分布の材料

DB の写し（2026-12-01 取得）を `mode=ro&immutable=1` で開き、時間の範囲で絞って集計した。スクリプトと出力は作業用の
フォルダ（リポジトリの外）に置き、`python3 -I` で実行した。DB・設定には書いていない。

- 期間 post: 2026-11-27 12:23 〜 写しの末尾（12-01 14:27。約 98 時間・141,230 サンプル）。いまのアイドルの基準
- 期間 pre: 2026-11-01 〜 11-26 12:00（約 604 時間・844,965 サンプル）。基準が上がる前。GPU の負荷の材料は主にこちら
- 取り込みは 1 回の収集で `power.cpu.package` / `cpu.utilization` / `power.gpu.0` / `gpu.0.utilization` を同じ `ts_ms` で書く
  （約 2.5 s ごと）ので、`ts_ms` の一致で突き合わせた。負荷の有無の目安は同じ時刻の使用率である

**CPU Package 電力（W）。post を CPU 使用率で分けたもの**

| CPU 使用率 | サンプル | p1 | p5 | p50 | p95 | p99 | p99.9 | 最大 | 中身（推定） |
|---|---|---|---|---|---|---|---|---|---|
| 全体 | 141,230 | 40 | 41 | 43 | 64 | 79 | 92 | 200 | |
| 2〜4 % | 112,958 | 40 | 40 | 43 | 47 | 49 | 52 | 59 | いまのアイドル（常駐の負荷で約 3.5〜3.9 %） |
| 4〜6 % | 16,586 | 40 | 41 | 47 | 60 | 67 | 76 | 85 | 軽い操作 |
| 6〜10 % | 6,998 | 50 | 52 | 59 | 76 | 79 | 88 | 99 | 軽い負荷 |
| 10〜25 % | 4,658 | 74 | 75 | 77 | 90 | 99 | 107 | 115 | 数コアの持続する負荷（最長で約 3.5 時間） |
| 50 % 以上 | 26 | 136 | 194 | 195 | 200 | 200 | 200 | 200 | 全スレッドの負荷 |

- post の電力（全サンプル）の時刻ごとの中央値は 42〜45 W の幅で動き（昼に高い）、1 % 点は 39〜41 W
- pre（基準が上がる前）のアイドル（使用率 2 % 未満）は p50 17 W・p99 36 W・p99.9 44 W。pre にも使用率 2〜4 %・44 W 前後の
  期間が約 7 % あり、仮想マシンが動いていた期間と考えられる
- アイドルが閾値以上にいる割合（post・使用率 4 % 未満）: 45 W で 24 %、50 W で 0.66 %、55 W で 0.02 %、60 W で 0

**GPU 電力（W）**

| 期間・GPU 使用率 | サンプル | p1 | p50 | p99 | p99.9 |
|---|---|---|---|---|---|
| post・1 % 未満 | 141,159 | 8.2 | 9.4 | 15.2 | 16.1 |
| pre・1 % 未満 | 832,878 | 5.9 | 7.4 | 9.2 | 10.1 |
| pre・50 % 以上 | 11,987 | 300 | 599 | 604 | 608 |
| post・50 % 以上 | 67 | 140 | 408 | 431 | 445 |

- GPU のアイドルは post で中央値が約 2 W 上がったが、`gpu_power` の帯 40〜100 W から遠い。40〜100 W の間にいるのは
  全体の 0.1 % 未満（負荷の立ち上がり・立ち下がり）
- post の GPU の負荷は 167 tick しか無く、GPU 側の判断は pre の材料に頼る

**MPC のコストの温度（°C。target band の材料）**

| 状態 | `cpu.package` p50 / p95 / 最大 | `gpu.0.core` p50 / p95 / 最大 |
|---|---|---|
| post・アイドル（CPU 4 % 未満・GPU 1 % 未満） | 43 / 48 / 63 | 23 / 27 / 34 |
| post・CPU 4〜10 % | 47 / 54 / 68 | 24 / 26 / 44 |
| post・CPU 10 % 以上 | 58 / 62 / 76 | 24 / 26 / 46 |
| pre・CPU 50 % 以上 | 73 / 81 / 86 | 26 / 78 / 79 |
| pre・GPU 50 % 以上 | 65 / 70 / 84 | 77 / 79 / 80 |

### 2.2 CPU の帯の候補と再生の見込み

推定器を写したスクリプトで、帯の候補ごとに再生した。

- **gap が直った前提**（0193 の後）で、tick を 1000 ms ごとに合成し、間隔による初期化をしない。電力は readings の as-of で
  当て、5000 ms より古ければ欠測（初期化）とする。fand は live の値を読むので近似である
- GPU の帯はいまの 40 / 100 W のまま。時間の定数は T0（いまの値: `activity_window_ms` 2000・`minimum_transition_ms` 1000）
- 「静か」= CPU 使用率 4 % 未満、「忙しい」= 10 % 以上（同じ時刻の使用率）。「CPU active」は `transient_cpu` /
  `transient_cpu_gpu` / `sustained_cpu` / `sustained_cpu_gpu` の合計

**post（約 98 時間）・T0**

| 帯 `idle_below_w` / `active_above_w` | idle | cooldown | transient（CPU を含む） | sustained（CPU を含む） | unknown | 遷移 / 時 | 静かな tick が CPU active | 忙しい tick が CPU active | 最長の sustained_cpu |
|---|---|---|---|---|---|---|---|---|---|
| いま 30 / 60 | 0.0 % | 0 % | 0.09 % | **99.7 %** | 0.18 % | 0.2 | **99.8 %** | 100 % | 約 92 時間（全期間） |
| 48 / 60 | 86.7 % | 4.6 % | 3.5 % | 5.2 % | 0.0 % | 21.2 | 0.48 % | 99.97 % | 約 3.5 時間 |
| 50 / 65 | 91.0 % | 2.2 % | 2.0 % | 4.7 % | 0.0 % | 9.3 | 0.12 % | 99.95 % | 約 3.5 時間 |
| 52 / 70 | 94.0 % | 1.0 % | 1.0 % | 4.0 % | 0.0 % | 4.2 | 0.04 % | 99.89 % | 約 3.5 時間 |
| 55 / 75 | 95.5 % | 0.4 % | 0.4 % | 3.7 % | 0.0 % | 1.6 | 0.01 % | 99.82 % | 約 3.5 時間 |

- 約 3.5 時間の `sustained_cpu` は、使用率 10〜25 %・約 77 W の持続する負荷で、張り付きではない
- GPU の負荷（使用率 50 % 以上の 167 tick）は、どの候補でも 98.2 % が GPU を含む active になる

**pre（約 604 時間）・T0。** unknown の約 2.8 % は Telemetry の欠測（`missing_signals`）で、帯に依らない

| 帯 | idle | cooldown | transient（CPU を含む） | sustained（CPU を含む） | sustained_gpu | 遷移 / 時 | 静かな tick が CPU active | 忙しい tick が CPU active | 最長の sustained_cpu |
|---|---|---|---|---|---|---|---|---|---|
| いま 30 / 60 | 88.4 % | 0.4 % | 0.3 % | 7.8 % | 0.3 % | 1.8 | 6.6 % | 97.3 % | 約 10.6 時間 |
| 48 / 60 | 93.6 % | 1.1 % | 0.6 % | 0.7 % | 1.1 % | 5.6 | 0.19 % | 94.8 % | 約 20 分 |
| 50 / 65 | 94.4 % | 0.6 % | 0.5 % | 0.5 % | 1.1 % | 3.1 | 0.09 % | 93.9 % | 約 19 分 |
| 52 / 70 | 94.7 % | 0.5 % | 0.4 % | 0.4 % | 1.2 % | 2.4 | 0.04 % | 92.5 % | 約 14 分 |
| 55 / 75 | 95.1 % | 0.3 % | 0.2 % | 0.3 % | 1.2 % | 1.7 | 0.01 % | 90.2 % | 約 11 分 |

- pre の「いま 30 / 60」でも、仮想マシンが動いていた期間に約 10.6 時間の張り付きがあった（静かな tick の 6.6 % が CPU active）
- pre の「忙しい」は基準が低いときの値（使用率 10〜25 % で p5 53 W）なので、帯を上げるほど取りこぼしが増える。
  post では基準の上に負荷が乗るので、取りこぼしは 0.2 % 未満

**候補ごとの見方**

| 帯 | アイドルの中央値（43 W）からの余裕 | アイドルの p99.9（52 W）との関係 | 負荷の側 |
|---|---|---|---|
| 48 / 60 | 5 W | 下（静かな tick の 0.48 % が active に残る。遷移が多い） | 6〜10 % の軽い負荷の中央値（59 W）近くで active |
| 50 / 65 | 7 W | 下 | 軽い負荷の上の方で active |
| 52 / 70 | 9 W | 同じ | 10〜25 % の負荷（p1 74 W）より下で active。軽い負荷はほぼ idle |
| 55 / 75 | 12 W | 上 | `active_above_w` が 10〜25 % の負荷の下端（p5 75 W）に重なる。立ち上がりの検出が遅れうる |

**§1.3 の張り付きを帯でどう避けるか。** 条件は「アイドルの平滑化した電力が `idle_below_w` 以下にある」で、上の表の
「静かな tick が CPU active」がその破れの量である。`idle_below_w` をアイドルの上の裾（p99.9 付近）より上に置けば、
負荷の後は数秒で inactive に戻り、初期化の直後も最初の 1 tick で判定が決まる。ただし**これはいまの基準での余裕で、
基準がさらに上がれば同じ問題が起きる**（11-26 に約 30 W 上がった）。基準の変化への備えは §5 の 5 で選ぶ。

### 2.3 時間の定数の候補

帯を直すと短い山（数秒）ごとに `transient_cpu` へ遷移する。平滑化と遷移の確認を長くした T1
（`activity_window_ms` 6000・`minimum_transition_ms` 5000）でも再生した。

| 帯 | post の遷移 / 時（T0 → T1） | post の idle（T0 → T1） | post の忙しい tick の検出（T0 → T1） | post の GPU の負荷の検出（T0 → T1） | pre の忙しい tick の検出（T0 → T1） |
|---|---|---|---|---|---|
| 48 / 60 | 21.2 → 5.0 | 86.7 → 91.1 % | 99.97 → 99.86 % | 98.2 → 90.4 % | 94.8 → 91.2 % |
| 50 / 65 | 9.3 → 3.0 | 91.0 → 93.6 % | 99.95 → 99.80 % | 98.2 → 89.8 % | 93.9 → 89.8 % |
| 52 / 70 | 4.2 → 0.9 | 94.0 → 95.5 % | 99.89 → 99.67 % | 98.2 → 90.4 % | 92.5 → 87.4 % |
| 55 / 75 | 1.6 → 0.5 | 95.5 → 95.9 % | 99.82 → 99.60 % | 98.2 → 90.4 % | 90.2 → 83.8 % |

T1 は遷移を減らす代わりに、短い GPU の負荷と基準の低い時期の CPU の負荷の検出が下がる。遷移が多いことの害は、
RulePolicy の context が Regime ごとに違うときにだけ出る（§2.5 の RP-A なら band が切り替わるだけ）。

ほかの時間の定数（`minimum_observation_ms` 2000・`sustained_after_ms` 60000・`cooldown_ms` 30000・
`confidence_full_window_ms` 60000・`history_window_ms` 120000）は、今回の材料に変える根拠が無い。
`max_snapshot_gap_ms` は 0193 で決める。`max_snapshot_gap_ms <= minimum_observation_ms` の検査
（`WorkloadRegimeConfig`）があるので、0193 が gap の値を 2000 ms より大きくするなら `minimum_observation_ms` も組で動く。

### 2.4 GPU の帯

いまの 40 / 100 W を候補とする。アイドル（p99.9 で 16 W）とも 300 W / 600 W の負荷とも離れていて、
再生でも GPU の負荷の 98〜99.8 % を検出する（T0）。変える材料は無い。

### 2.5 RulePolicy で決めること

コード（`control/supervisor/policy.py`・`control/config.py` の `SupervisorConfig` / `RulePolicyConfig` /
`SupervisorOutputBounds`）と設定の形から、本番値として決めるものは次のとおり。

| # | 項目 | いまの導入先（`rule-test-v1`） | 効く先・制約 |
|---|---|---|---|
| R1 | `rule_policy.version` | `rule-test-v1` | trace の `supervisor.active.output.version` と rollback の識別 |
| R2 | `output_bounds.strategies` | `balanced` / `conservative` | **MPC のコストは strategy を読まない**（weights と target band だけ）。trace のラベル・RL の action の候補・ヒントの上書きの等しさの検査（0066 §2.1 (a)）にだけ効く |
| R3 | `output_bounds.target_bands` | 1 つ（CPU 45〜75 °C・GPU 45〜78 °C） | Rule と RL が選べる band の一覧。ヒントの上書き先の band もここに要る。**1 つだけでは B0 / B1 が差を測れない** |
| R4 | `output_bounds.weights` の範囲 | 5 つとも 0〜1 | RL の探索の範囲。Rule の context もこの中 |
| R5 | 既知の 8 つの Regime の context（strategy・weights 5 つ・target band） | すべて同じ（`balanced`・GPU 0.8 / CPU 0.8 / balance 0.5 / acoustic 0.4 / change 0.3・上の band） | MPC のコスト。ヒントの上書きは「strategy と weights が等しく、band を上げない」組だけ許す（0066 §2.1 (a)）。**上書きを使いたい組（例: `transient_cpu` → `sustained_cpu`、`idle` → `sustained_*`）は weights をそろえる必要がある** |
| R6 | `unknown` の context | `conservative`・温度 1.0 / balance 0.7 / acoustic 0.1 / change 0.5・上の band | 未知の状態を通常に倒さない（ルール 4）。ヒントは効かない（0133 §2.3） |
| R7 | `supervisor.period_ms` / `valid_ms` | 1000 / 2000 | Supervisor の周期と RL の提案の鮮度。0119 §2.14 で同じ塊にある |

target band について、コードから分かる性質:

- **band はコストで、Safety ではない。** 絶対温度上限（90 °C。0119 §2.1）と Critical Safety は band と独立に効く
- band のコストは**下にはみ出しても数える**（`lower_c - value`。`mpc/cost.py` の `_band_cost`）。いまの `lower_c` 45 °C は
  アイドルの GPU（23 °C）・CPU（43 °C）より高いので、アイドルでは「冷やしすぎ」の罰として働き、acoustic と同じ向き
  （風量を下げる向き）に効く
- GPU の Fan は fand の外の決定論的な曲線が回す（0128）。筐体の Fan が GPU の温度に効くのは吸気を通じてだけ

### 2.6 RulePolicy の候補

| 案 | 中身 | B0 / B1 で測れること | 残る問題 |
|---|---|---|---|
| **RP-A** band だけを Regime で分ける | 既知の 8 つの Regime の strategy と weights を 1 つにそろえ、target band を 2 つ置く。通常の band（`idle` / `cooldown` / `transient_*`）と、上限を下げた予冷の band（`sustained_*`）。`unknown` は別の context | `transient_*` + 学習のヒント → `sustained_*` の band のような上書きが 0066 §2.1 (a) を通り、`would_override` と二重解法が意味のある差を測れる。`idle` からの上書き（0133 §2.3。既定の設定には置かない）も weights が同じなので書ける | 予冷の band の値に実測の根拠が薄い（下の例は分布からの目安） |
| RP-B いまの試験の値をそのまま本番にする | `rule-test-v1` の中身を版の名前だけ変えて本番とする | 何も測れない（上書き先の band が基準と同じ） | Stage B の価値を見るには、後で RP-A などへ変える記録がまた要る |
| RP-C weights も Regime で分ける | 例: `idle` は acoustic を重く、`sustained_*` は温度を重く | weights が違う組の間ではヒントの上書きが書けない（0066 §2.1 (a)）。同じ weights の組の中だけ | 自由度が多く、反実仮想の評価なしに値の良し悪しを測れない（0058 §3 と同じ理由）。RL の探索の起点としては意味がある |

RP-A の数値の例（**決めていない**。分布からの目安）:

- 通常の band: いまの CPU 45〜75 °C・GPU 45〜78 °C（変更点を減らす）
- 予冷の band: 上限を CPU 70 °C・GPU 74 °C 程度に下げる（`lower_c` は通常と同じ。上書きの検査は upper / lower とも基準以下を求める）。
  CPU は持続する負荷の p95（pre の全スレッドで 81 °C・post の数コアで 62 °C）の間、GPU は 600 W の負荷の中央値（77 °C）の少し下
- weights: いまの試験の値（GPU 0.8 / CPU 0.8 / balance 0.5 / acoustic 0.4 / change 0.3）を引き継ぐ
- `unknown`: いまの `conservative` を引き継ぐ

### 2.7 適用と確かめ方（決めた後）

- 導入先の `fan-policy.yaml` の `workload_regime` と `supervisor` を書き換え、fand を再起動する（設定は起動時にだけ読む）。
  schema の版は変わらない（値だけ）
- 確かめること: trace の `workload_regime` の分布が §2.2 の見込み（アイドルで `idle` が 9 割台・`unknown` が 1 % 未満・
  静かなときの `sustained_cpu` がほぼ 0）に近いこと、`supervisor.active.output.version` が新しい版になること、
  `requested_demand` が変わらないこと（authority が `shadow` の間は MPC の提案が Fan に届かない）
- 0193 の gap の修正の前に帯だけを入れても、間隔による初期化は残る（調査の再生の変種 D: 11-27 以降の `UNKNOWN` が
  97.5 % から約 75 % へ下がるだけ）。帯の効果を見るのは 0193 の後

## 3. Consequences

### 良くなること

- Regime がいまの基準で意味を持つ（再生の見込みで、11-27 以降の `sustained_cpu` 99.7 % → 数 %、静かなときの CPU active
  99.8 % → 0.5 % 未満）。RulePolicy の context・Dataset と評価の regime の層・B0 / B1 の記録が使えるようになる
- RulePolicy に 2 つ以上の band が入れば（RP-A）、Stage B が測る差が生まれる
- 0119 §2.14 の provisional の塊のうち、Regime と Supervisor の分が決まる

### 悪くなること・その緩和

- **帯はアイドルの基準に依る。** 機器や常駐の負荷が増えて基準がまた上がれば、張り付きが戻る（§1.3）。
  緩和: §5 の 5 で備えを選ぶ。trace に RegimeReason が残らないので、張り付きは trace の Regime と電力の突き合わせ
  （本記録と同じ再生）でしか見つからない
- 帯を上げると、基準が低かった時期（11 月の前半）の軽い CPU の負荷を `idle` と見るようになる（pre の忙しい tick の
  検出が 97 % → 90〜95 %）。11 月の Dataset の regime の層を作り直すかは本記録では決めない
- 材料は post の約 4 日で、GPU の負荷はほぼ無い（GPU 側は pre に頼る）。再生は readings の 2.5 s ごとの値の as-of で、
  fand の live の値ではない
- 予冷の band の値（RP-A）には実測の根拠が薄い。Authority が `shadow` の間は Fan に効かないので、shadow の提案と
  B1 の記録で見直す

## 4. 却下した代替案

| 案 | 却下の理由 |
|---|---|
| 帯を元の基準（約 15 W）に戻せるよう、ディスプレイと常駐の仮想マシンを止める | 所有者の判断で、どちらも今後も続く前提で扱う |
| CPU の軸の metric を電力から使用率（`cpu.utilization`）に変える | 推定器は軸の metric を W の電力に限っている（`_validate_metric_units`）のでコードの変更が要る。使用率は発熱を直接表さない（同じ使用率で 44 W と 17 W がある）。必要になったら別の記録で扱う（§5 の 5 (c)） |
| 帯の中に一定時間留まったら latch を解く（時間で切れる Schmitt） | コードの変更で、短い谷で active を落とさないという今の性質も変わる。帯の値で避けられる間は入れない。基準の変化への備えとして §5 の 5 (b) に残す |
| アイドルの基準を追う相対の閾値（直近の最小値 + 余裕など） | 長い負荷の間に基準を追うと負荷を基準と見てしまう。設定の閾値をコードの推定で置き換えることになり、ルール 9 の趣旨にも合わない |
| 本記録で値を決める | 安全に関わる（Authority を上げた後は MPC を通じて Fan に届く）。AGENTS.md「迷ったら」により所有者が決める |

## 5. 所有者の判断（2026-12-08 にすべて推奨の案を選んだ）

| # | 判断点 | 選択肢（先頭が推奨） | 推奨の理由 |
|---|---|---|---|
| 1 | CPU の帯 `idle_below_w` / `active_above_w` | **(a) 52 / 70** ／ (b) 50 / 65 ／ (c) 48 / 60 ／ (d) 55 / 75 ／ (e) 30 / 60 のまま（帯を変えず別の手段で直す） | アイドルの中央値から 9 W の余裕があり、静かな tick の CPU active が 0.04 %。10〜25 % の持続する負荷（p1 74 W）より下で active になる。(d) は負荷の下端に重なり、(b)(c) は余裕が小さく遷移が多い |
| 2 | GPU の帯 | **(a) 40 / 100 のまま** ／ (b) 見直す（材料を集めてから） | アイドル・負荷とも帯から遠く、再生でも検出は 98 % 以上 |
| 3 | `activity_window_ms` / `minimum_transition_ms` | **(a) いまの 2000 / 1000** ／ (b) 6000 / 5000（T1） | 変更点を減らす。遷移の害は context が Regime で大きく違うときだけで、RP-A なら band が切り替わるだけ。T1 は短い GPU の負荷の検出が 98 % → 90 % に下がる |
| 4 | ほかの時間の定数（`minimum_observation_ms`・`sustained_after_ms`・`cooldown_ms`・`confidence_full_window_ms`・`history_window_ms`） | **(a) いまの値を本番値にする**（0193 が `max_snapshot_gap_ms` を 2000 ms より大きくするなら `minimum_observation_ms` は 0193 と組で決める） ／ (b) provisional のまま残す | 変える材料が無く、provisional のまま残すと Authority を上げる前にまた記録が要る |
| 5 | 基準の変化（§1.3 の張り付きの再発）への備え | **(a) 帯の値だけで避け、機器・常駐の負荷を足したとき（基準が変わりうるとき）に本記録と同じ集計と再生をやり直し、必要なら新しい記録で帯を直す** ／ (b) (a) に加えて、帯の中に一定時間留まったら latch を解くコードの変更を別の記録で提案する ／ (c) CPU の軸の metric を変える（コードの変更。別の記録） | 今の余裕で足り、コードを変えずに済む。trace に RegimeReason を残すか（調査の報告の 4）は別に扱う |
| 6 | RulePolicy の形 | **(a) RP-A（band だけを Regime で分ける）** ／ (b) RP-B（試験の値をそのまま本番に） ／ (c) RP-C（weights も分ける） | ヒントの上書きの制約（0066 §2.1 (a)）の中で、B0 / B1 が意味のある差を測れる唯一の形。weights は試験の値のままでよい |
| 7 | RP-A の band の値 | **(a) 通常はいまの band（CPU 45〜75・GPU 45〜78 °C）、予冷は上限を CPU 70・GPU 74 °C、`lower_c` は 45 のまま** ／ (b) 予冷の上限をさらに下げる（例 CPU 65・GPU 70 °C） ／ (c) `lower_c` もアイドルの温度より下げる（例 20 °C。アイドルで band の項を 0 にし、風量を下げる向きは acoustic だけにする） | 変更点を減らしつつ、2 つの band の差を作る。`lower_c` を動かすとアイドルの MPC の振る舞いが変わるので、別に評価してから |
| 8 | `unknown` の context | **(a) いまの `conservative`（温度の重み 1.0・acoustic 0.1）と通常の band を引き継ぐ** ／ (b) 予冷の band にする | gap と帯を直した後の `unknown` は 1 % 未満の見込みで、いまの値で困っていない |
| 9 | 版の名前と `output_bounds` の残り（strategies・weights の範囲・`period_ms` / `valid_ms`） | **(a) 版を `rule-v1` にし、strategies（`balanced` / `conservative`）・weights の範囲（0〜1）・1000 / 2000 ms はいまのまま** ／ (b) RL の探索の範囲を狭める（weights の範囲を Rule の値の近くに） | RL の active は閉じており（0061 §2.4）、範囲を狭める根拠はまだ無い |
| 10 | 入れる時期 | **(a) 0193 の gap の修正と同じ fand の再起動で入れる** ／ (b) 帯と RulePolicy を先に入れる ／ (c) 0193 を先に入れ、張り付きを確かめてから入れる | 帯だけでは `UNKNOWN` が約 75 % 残り、gap だけでは `sustained_cpu` に張り付く。両方そろって初めて §2.2 の見込みになる |

本記録で決めないこと: `max_snapshot_gap_ms` と gap の判定（0193）、trace に RegimeReason と evidence を残すか、
11 月の Dataset の regime の層の扱い、Workload Hint の B0 の値（`context_overrides` ほか。0133 §5 の 2）。
