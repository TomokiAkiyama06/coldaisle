# 決定記録 0191: OOD 判定の FP / FN を実データの offline dataset で評価する（正解の作り方・読み取り専用の CLI・合否を出さない）

- **種別**: Decision Record
- **Status**: FINAL（2026-12-08、リポジトリ所有者の承認。§5 の 1〜8 はすべて推奨の案）
- **Date**: 2026-12-01
- **Supersedes**: なし（0050 §2.7 の「正解ラベル付きの case」を実データでどう作るかを足す。どの記録の決定も置き換えない）
- **関連**: [0050](0050-model-confidence-ood-and-authority.md) §2.2 / §2.4 / §2.7 / §5 の 1・2 /
  [0079](0079-model-artifact-formats.md) 段 3 / [0084](0084-model-artifact-anchor-support.md) §2.1 /
  [0097](0097-artifact-profile-v2-settled-points.md) / [0150](0150-train-cli.md) /
  [0172](0172-thermal-offline-evaluation.md) §2.1〜§2.4 / §2.7 / [0181](0181-dataset-anchor-stride-and-training-limits.md) /
  [0182](0182-dataset-in-step-action-mean.md) / [0185](0185-routine-zone-excitation.md) /
  [0186](0186-zone-excitation-after-gate.md) / [0188](0188-opt-update-zone-excitation.md) /
  `docs/thermal-dataset.md` / `docs/thermal-model.md` / AGENTS.md「絶対に守るルール」1・2・4・8・9
- **対象 Issue**: #85（関連: #84）

## 1. Context

#85 の受入基準のうち「False positive / false negative を offline dataset で評価する」だけが残っている。

- `evaluate_ood_detection()` と `OodEvaluationReport`（`control/model/confidence.py`）はあるが、呼ぶのは試験だけで、
  case は合成の入力である。実データの Thermal Dataset v2 と学習した artifact から case を作る入口が無い
- `coldaisle-thermal-evaluate`（0172）は Profile v2 の support を「実際の action 列が support の中か」の層として使うだけで、
  OOD 判定の正誤は数えない。Profile の residual で割った誤差の分位は出すが、判定と突き合わせない
- 0050 §2.7 は「閾値の確定（§2.5）の根拠はこの評価の結果」とした。§5 の 1（`model_confidence` の値・`gate_min_confidence`）と
  §5 の 2（support 軸と bin の境界）は、この評価が無いと決められない
- **実データには「OOD かどうか」の正解が無い。** 合成の試験では評価者が `expected_ood` を付けたが、実データでは何を
  正解とするかから決める必要がある

実データの側の事情:

- これまでの試行の artifact は、Fan の 3 zone がそろって動く普段の運転で学習しており、support の cell は
  「全 zone 低い」「全 zone 高い」に偏っていた
- 揺らぎ（0185 / 0186）を 2026-12-04 まで apply で運転している（0188 §2.5）。その週を含む Dataset → 学習 → offline 評価
  （0172）が #84 の次の試行になる。1 つの zone だけが動く区間は、いまの artifact から見れば「未経験の action」である

## 2. Decision

### 2.1 正解（ground truth）の 3 種と FP / FN の定義

1 つの評価の中で、**正解の出どころを分けて** 3 種の表を出す。混ぜて 1 つの FP 率にしない（意味が違う）。

| 種 | positive（OOD であるべき）の定義 | negative | 何を測るか |
|---|---|---|---|
| **R: residual** | test の example で、**実際の action 列のもとでの予測**（0172 §2.3 と同じ `recorded_trajectory`）の誤差を Profile の `residual_scales` で割った値の最大（全出力）が `k` を超える | `k` 以下 | 「判定が、実際に外れた予測を止められたか」。主の表 |
| **H: held-out regime** | 評価の設定で述べた regime の述語に当たる test example（例: GPU の電力の窓の平均が帯の外・1 つの zone だけが他より `delta` 以上高い action 列）。その regime を**学習から外した** artifact で評価する | 述語に当たらない example | 「学習していない状態を OOD と言えたか」。実データの OOD の再現 |
| **S: synthetic** | 実際の test example の入力を決まった規則で壊したもの（feature の 1 つを学習範囲の外へ `range_margin` の倍数だけずらす・学習に無い欠測の組み合わせ・Fan の demand を support の外へ・model binding を替える） | 壊していない元の example | 構成要素ごとの検出の確認（回帰の試験に近い）。判定の閾値の根拠にはしない |

- **FP** = negative なのに `ood = true`（不要な Fallback。制御の機会を失う）
- **FN** = positive なのに `ood = false`（外れる予測に制御権を残す。危ない側）
- R の positive のうち、誤差が **underprediction**（観測が予測より高い。0172 §2.4 の `u`）の向きのものは別の行に
  FN を数える。Fan を下げる側へ誤らせる FN だけを見たいからである
- 判定は runtime と同じ経路で作る: anchor 推論（`predict`。`hold_effective`）と `CounterfactualConfidenceAssessor.assess`
  （held の列の support を含む。0084 §2.1）。**判定の入力と正解の予測を分ける**（判定は anchor 推論、R の正解は実際の
  action 列の予測）。runtime で判定が見るのは anchor 推論だけで、観測された未来は実際の action 列のもとで起きたからである
- **residual drift の構成要素は最初の版では評価しない。** 1 件ごとの判定では `residual = None` を渡す（OOD にはならず、
  confidence に上限が掛かるだけ。0050 §2.2）。R の正解は residual そのものなので、residual drift を同じ表に入れると
  正解と判定が循環する。時系列の再生で evidence を作る評価は §5 の 6
- R は `k` を 1 つに決めず、評価の設定の `k` の列（例: 2・3・5）ごとに表を出す

### 2.2 FP / FN と並べて出す数

- `ood` の混同行列に加えて、**Gate の判断**（`ood` または confidence が stage ごとの `gate_min_confidence` 未満なら Fallback）の
  混同行列を `limited` / `expanded` / `full` ごとに出す。§5 の 1 の `gate_min_confidence` はこちらで決まる
- `ood_by_component`（既存の型の欄）と、構成要素ごとの FP / FN（その構成要素だけで OOD になった件数）
- 層別は 0172 §2.4 と同じ軸（室温帯・CPU / GPU の電力の帯・`action_changed`）。下限に届かない層は `insufficient`
- §5 の 2 のために、support 軸の bin ごと・cell ごとの件数（train の Profile の件数と test の件数）と、cell ごとの FP / FN
- 誤判定した case は `example_id`・`action_ts_ms`・構成要素だけを載せる（既存の上限 `MAX_EVALUATION_MISSES`）。生の時系列は
  載せない

### 2.3 入口: 別の読み取り専用の CLI

- 合成の起点 `src/coldaisle/ood_evaluate.py`、console script `coldaisle-ood-evaluate`。**どこからも import しない**
  （0150 §2.1 / 0172 §2.1 と同じ import の約束と AST の走査。禁止の一覧に `coldaisle.thermal_evaluate` を足す）
- **書くのは `--out` の 1 ファイルだけ**（`O_CREAT | O_EXCL`）。Registry・設定・DB に書かない。本番の DB は開かない
- LLM に依らない・AI 層のツールと読み取り API に出さない・人が手で実行する（timer にしない）
- 入力（0172 §2.2 と同じ検査を、同じ関数で行う）:

| 引数 | 中身 |
|---|---|
| `--registry-root` と `--artifact <model_id>@<version>` | 評価する artifact。Registry に登録された bytes を `from_verified_artifact()` で読む。**状態は問わない**（試し用の Registry の candidate でよい）。Profile v2 は artifact に同梱のものを使い、別の Profile は受けない |
| `--dataset <dir>` | artifact を学習した dataset。digest を artifact の `training_data` と照合 |
| `--validation-start-ms` / `--test-start-ms` | split を作り直して `split_sha256` を照合。**使うのは test だけ** |
| `--control-config <dir>` | `fan-policy.yaml` の `model_confidence` を、fand と同じ loader で読む（判定の設定） |
| `--ood-evaluation-config <path>` | 評価の設定: R の `k` の列・H の regime の述語・S の壊し方と大きさ・試す `model_confidence` の候補（最大 8。各候補は `ModelConfidencePolicy` の検証を通す）・層の下限 |
| `--metrics-config` / `--calibration` | L9 と単位の照合（0172 と同じ） |
| `--out <path>` | 報告の JSON（canonical・壁時計の欄なし。入力の digest と `conditions_sha256` を持つ） |

- `model_confidence` の候補は、それぞれ同じ case に対して表を出す。**候補の値を設定へ写す経路は持たない**（§2.4）
- support 軸・bin の境界は Profile を作るときの spec（`ConfidenceProfileSpec`）なので、候補の比較は CLI の中で Profile を
  作り直さず、**spec を替えて学習した別の artifact（試し用の Registry）をそれぞれ評価して並べる**

### 2.4 合否を出さない（助言だけ）

- 報告に `outcome` / gate を持たせない。`coldaisle-hint-shadow`（0162 §2.4）・`coldaisle-air-balance-shadow`（0093）と同じ扱い
- 報告は Registry の ref にならない。`coldaisle-registry validate` は読まない。fand・learnd も読まない
- 正解の R は `k` に、H は述語に、S は壊し方に依る。正解そのものが仮の定義なので、合否にすると仮の値が昇格の条件になる

### 2.5 仮の値と、0050 §5 の 1・2 への渡し方

| 仮の値 | 置き場所 | 確定のしかた |
|---|---|---|
| R の `k` の列・H の述語・S の大きさ・層の下限 | 評価の設定（リポジトリには仮の値の `config/ood-evaluation.example.yaml` だけ） | 決めない。報告ごとに `conditions_sha256` で残る |
| `model_confidence` の値・`gate_min_confidence`（0050 §5 の 1） | `fan-policy.yaml`（いまは `provisional`） | 報告の表（候補ごとの FP / FN、Gate の判断の行列）を所有者に見せ、**別の決定記録**で値を選ぶ。選ぶ規則の推奨: R の underprediction の FN が最も少ない候補のうち、FP 率が許容の上限以下のもの |
| support 軸と bin の境界（0050 §5 の 2） | 学習の spec | spec を替えた artifact ごとの報告の cell の件数と FP / FN を並べ、別の決定記録で選ぶ |

- 値を `fan-policy.yaml` に書くのは人で、0050 の承認点（閾値の確定）を通る。CLI は書かない

### 2.6 揺らぎの週（〜2026-12-04）と #84 の次の試行との関係

- **揺らぎの運転を変えない。** 評価は Dataset の写しを読むだけで、fand・`fan-policy.yaml` に触れない。12-04 まで
  `model_confidence` も変えない
- 実装（§2.8 の段 1）は揺らぎの週の間に進め、**#84 の次の試行の artifact**（揺らぎの週を含む）の test で最初の R と S を回す。
  評価のための追加の運転・試験はしない
- H の最初の regime は**揺らぎの週そのもの**にする。揺らぎの前の期間だけで学習した artifact（これまでの試行と同じ形）を、
  揺らぎの週を test に含む split で評価し、述語「1 つの zone だけが他より `delta` 以上高い action 列」に当たる example を
  positive とする。support が全 zone そろった cell しか持たない artifact が、それを OOD と言えるかを見る
  - 述語は example の値（action 列）だけで決め、trace の `zone_excitation` の状態は使わない（本番の DB を開かない）
  - この artifact は試し用の Registry に置き、昇格しない
- 2 つ目の H（GPU の高い電力の帯を学習から外す）は、高い電力の区間が train と test の両方に十分あるときだけ行う
  （これまでの試行では高い電力の区間が短かった）

### 2.7 安全の境界

- `requested_demand`・PWM・hwmon・Authority Stage・制御設定・Registry へ届く経路を持たない（ルール 1・2）
- runtime の判定・Gate・Fallback・Critical Safety を変えない。評価の結果に関わらず、低信頼時の Fallback（ルール 4）は効く
- 報告は集計と識別子だけで、生の時系列を持たない。LLM に渡さない（ルール 8）

### 2.8 実装の段階

| 段 | 内容 |
|---|---|
| 0 | 本記録 |
| 1 | `ood_evaluate.py`・console script・R と S・Gate の判断の行列・候補の比較・example の設定・試験（合成の dataset。`tmp_path`。hardware の印なし）。AGENTS.md のコマンド一覧と `docs/thermal-model.md` に 1 行 |
| 2 | H（regime の述語）。揺らぎの週の試行の後 |
| 3 | 実データの報告を所有者に見せ、0050 §5 の 1・2 の値を別の記録で決める |

試験（段 1）: 0172 §2.9 と同じ入力の拒否（split のずれ・別の dataset・空の test）、S の各壊し方が対応する構成要素で
positive になること、R の `k` を跨ぐ合成の example の数え方、候補ごとに表が独立であること、同じ入力から報告の bytes が
一致すること、Registry・設定の bytes が変わらないこと、import の走査。

## 3. Consequences

### 良くなること

- #85 の最後の受入基準を、実データで繰り返し測れる。0050 §5 の 1・2 の値を、表を見て選べる
- 「判定が外れた予測を止められるか」（R）と「未経験を OOD と言えるか」（H）を分けて見られる
- 揺らぎの週が、追加の試験なしに H の自然な実験になる

### 悪くなること・その緩和

- **R の正解は `k` に依る。** → `k` を列で持ち、報告ごとに条件を digest で残す。合否にしない
- **R は「OOD でなくても外れる」予測（model の誤差）を positive に数える。** OOD 判定は model の誤差全体を捕まえる
  ものではないので、R の FN 率は高めに出る。→ 主に候補の間の比較に使い、絶対値で閾値を決めない。H と並べて読む
- **S は閾値の定義から結果がほぼ決まる。** → 根拠にしないと明記し、構成要素が配線されているかの確認だけに使う
- **residual drift の FP / FN が残る。** → §5 の 6
- **CLI が 1 つ増える。** → 入力の検査は 0172 と同じ関数を呼び、規則を二重に持たない

## 4. 却下した代替案

| 案 | 却下の理由 |
|---|---|
| `coldaisle-thermal-evaluate`（0172）の報告に OOD の節を足す | 報告の digest が Registry の validated の ref になる（0172 §2.7）。仮の正解の数字が昇格の根拠の bytes に混ざり、報告の schema の版が上がる。判定の設定（`fan-policy.yaml`）という別の入力も要る |
| `coldaisle-drift`（0056）に足す | drift は運転中の evidence を時系列で見るもので、test split の 1 件ごとの判定とは入力も単位も違う |
| 正解を Profile の support の外かどうかにする | 判定の規則そのものを正解にすることになり、FP / FN が常に 0 になる |
| 合否（gate）を付ける | 正解が仮の定義で、値が決まる前に昇格の条件を作ることになる。runtime の安全は Fallback と Critical Safety が担い、この評価に依らない |
| CLI の中で候補の spec から Profile を作り直す | Profile を作る関数は学習結果（封をする前の model）を要し、Registry の artifact からは作れない。学習の CLI と別の Profile の作り方を持つことになる |
| 揺らぎの週を待たずに専用の試験の運転をする | 揺らぎの運転を止めることになり、その週のデータ（#84）を損なう |

## 5. 判断点（2026-12-08 に所有者がすべて推奨の案を選んだ）

| # | 内容 | 選択肢（推奨を先に） |
|---|---|---|
| 1 | 正解の出どころ | **(推奨) R を主・H を実データの OOD の再現・S を配線の確認として 3 種を別の表に** / R だけ / H だけ / S だけ（いまの合成の試験と同じ） |
| 2 | R の正解の予測 | **(推奨) 実際の action 列のもとでの予測の誤差（0172 §2.3 と同じ）。判定は anchor 推論** / 判定と同じ anchor 推論の誤差（action が変わった区間で正解が濁る） |
| 3 | 入口 | **(推奨) 別の読み取り専用の CLI `coldaisle-ood-evaluate`（書くのは `--out` だけ）** / `coldaisle-thermal-evaluate` の報告に節を足す / `coldaisle-drift` に足す |
| 4 | 合否 | **(推奨) 出さない（助言だけ・Registry の ref にしない）** / 0172 と同じ辞書式の gate を付ける |
| 5 | H の最初の regime | **(推奨) 揺らぎの週（揺らぎの前だけで学習した artifact で、1 つの zone だけが動く action 列を positive に）** / GPU の高い電力の帯 / H は後回し |
| 6 | residual drift の FP / FN | **(推奨) 最初の版は評価しない（`residual = None`）。時系列の再生で evidence を作る評価は別の記録** / 最初の版で test を時刻順に再生し `counterfactual_residual_monitor` で evidence を作る |
| 7 | 0050 §5 の 1 の値を選ぶ規則 | **(推奨) R の underprediction の FN が最も少ない候補のうち、FP 率が上限以下のもの（上限は所有者が別の記録で）** / FP + FN の和が最小 / H の FN だけで選ぶ |
| 8 | 実装を始める時期 | **(推奨) いま始め、揺らぎの週の後の #84 の試行の artifact で最初に回す** / #84 の試行の結果を見てから |
