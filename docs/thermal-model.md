# Learned Thermal Model v1

Issue #84のうち、実機datasetなしで検証できるartifact・学習・読み取り専用推論の契約を
実装する。設計判断は[決定記録0048](decisions/0048-thermal-model-artifact-and-inference.md)に
記録している。決定記録は`FINAL`（2026-09-19、PR #143のマージ）だが、実データ評価とproduction利用は未承認である。

## 対応範囲

- Thermal Dataset v1のwindowを、metric / 時刻 / value / missing / stale / suspectの固定順で入力する。
  値の無いsuspect（`inf`等）はmissingとして入力し、`suspect_mask`は値のあるsuspectだけに立てる
- Front / Rear / Topの実際の`effective_demand`をFan action featureにする
- horizon × target metricの全組み合わせを同時に返す
- trainだけで欠測補完・標準化・ridge fitを行い、validation / testの未来情報を使わない
- model / feature / target schema、dataset・split・source run provenance、numeric payloadを
  strictなcanonical JSON artifactに保存する
- artifact全体のexact bytes checksumとmetadataを#104 Model Registryへ渡せる
- 保存済みDataset exampleを同じartifactへ流すReplay推論を行う

window幅、sample period、horizon、metric集合、ridge lambdaに本番既定値はない。Dataset specと
`RidgeTrainingSpec`で必ず指定する。artifact / schema / trainerにはresource枯渇を防ぐ構造上限が
あるが、これはpure-Python v1の安全境界であり本番parameterの推奨値ではない。
trainerはtrainだけでなくdataset / split全体の件数、feature / target cell数、source reference、
action / fault metadataを事前検査し、output数を含むridge演算量も行列構築前に制限する。
labelを使う行の集合が同じoutputはGram行列を共有し、対称の上三角だけを計算する。
`math.fsum`は正確に丸めるので、共有してもartifactのbytesは変わらない。演算量は行の集合ごとのGramと
outputごとのrhs・掃き出しの和で数え、行の集合を決めた後・Gramを作る前に検査する（決定記録0187）。
artifact payload、source run、runtime window / mappingの各containerもschema上限と入口の事前検査を
持つ。metric名と、共有参照がserialization時に反復される場合を含む総text byte数も制限する。

## 学習境界

```python
from coldaisle.control.model import (
    RidgeTrainingSpec,
    train_ridge_baseline,
    verify_training_dataset_artifact,
)

source = verify_training_dataset_artifact(
    dataset,
    published_manifest_path,
    published_examples_path,
)

artifact = train_ridge_baseline(
    source,
    purged_chronological_split,
    RidgeTrainingSpec(
        model_id="rack-thermal",
        model_version="0.1.0",
        created_at="2026-09-18T10:00:00+09:00",
        ridge_lambda=explicitly_selected_value,
        code_commit="0123456789abcdef",
    ),
)
```

`training_dataset_version`はcallerが文字列で指定せず、検証した#83 artifact directoryの
`dataset-<32 hex>`名から導出する。manifest canonical bytesとexamples JSONL checksumを実体fileに
照合した`VerifiedTrainingDatasetArtifact`だけをtrainerが受け取るため、別datasetのaliasを誤って
記録できない。

trainerはsplitが元dataset全件を重複なく分類し、train → validation → testの完全な観測期間が
重ならないことを再検証する。normalizationと係数はtrainだけから作る。targetがmissing / stale /
suspectなら、そのhorizon / metric headの学習からだけ除く。有効labelが0件のheadはfail closedに
する。

## artifactとRegistry

`canonical_artifact_bytes()`が作るUTF-8 JSON bytesだけを保存する。pickle / joblib、Python class
path、任意import、実行可能codeはartifactに含めない。係数・切片・正規化値はすべて有限値で、
列数・output順・内部checksumをload時に再検証する。

`registry_metadata()`は#104の`ArtifactMetadata`へ次を1対1で移せる値を返す。両branch統合後は
`ArtifactMetadata.model_validate_json(registry_metadata_json_bytes(metadata))`というstrict JSON
bridgeを使う。strict Python mappingではEnum文字列を暗黙変換しない。

- `kind=thermal_model`, `artifact_format=json`
- model ID / semantic version / timezone付き作成時刻
- Dataset artifact alias / source run alias
- `thermal-features-v1` / `thermal-targets-v1`
- exact artifact bytesのSHA-256、model family、ridge lambda、code commit
- `authority_compatibility=(SHADOW,)`

Runtime loaderは#104がchecksum検証して返した`VerifiedArtifact`と、呼出側が実際に要求した
authority stageを直接要求する。metadataとpayloadのどちらかだけを差し替えてもloadせず、LIMITED
以上をSHADOWへ読み替えない。`RidgeThermalModel`はこの経路からしか構築できない。
in-memory artifactを使う評価は別型`OfflineRidgeThermalModel`になり、predictionにも
`offline_unverified`を明示する。#85 / #86のdeployment consumerは`RegistryThermalModel`だけを受ける
（**更新（決定記録 0079 段 4）**: #86 の MPC は v1 を受けず、反実仮想 artifact v2 の封をした型だけを
`MpcModelBinding.from_verified_artifact` で束縛する。後述の「Learned MPC への束縛」）。
offline / shadow evaluation referenceとpromotion / rollbackは#104が管理し、payloadへ埋め込まない。

**更新（#86 / 決定記録 0052 §2.1）**: #104に`ArtifactAttestation`を追加し、`VerifiedArtifact`は
これを必須項目として持つようになった。`ArtifactAttestation`はpublic constructorを持たず
`ModelRegistry`の検証経路だけが発行するため、`VerifiedArtifact`はRegistryの外では組み立てられない。
上記のsealed / opaqueな発行境界はこれで満たす。ただし暗号的な保証ではなく、同一プロセス内の
悪意ある偽造は防げない（決定記録 0050 §3）。狙いは、検証していないartifactを取り違えて制御経路へ
渡す配線の誤りを型で止めることである。artifact読み込みの8 MiB上限をallocation前に適用することは
引き続きblockerとして残る。

**更新（#86 / 決定記録 0052 §2.1）**: `ThermalRegistryMetadata` に `capability` を足し、manifestの
capabilityをそのまま#104へ申告する（Registry schema version 2）。#86 はRegistryが発行した
attestationのcapabilityだけを見て内部モデルの可否を決める。v1 artifactのcapabilityは
`observational_replay`固定なので、**登録されるcapabilityも必ずそれになり、#86 は常に拒否する**。
反実仮想artifactを定義するときに満たすべき条件は決定記録 0052 §2.1 に列挙した。

（元の記述）現行#104の`VerifiedArtifact`はpublic constructorを持つため、`registry_verified`は
「そのnominal typeとchecksum / metadata / payloadの整合を#84が再検証した」ことだけを表す。
Registry lifecycle、promotion、production authorizationの証明には使わない。

## 読み取り専用推論

`ThermalModel.predict()`は`ObservedThermalInput`を受け、未来温度の`ThermalPrediction`だけを
返す。Demand、PWM、ControllerProposalは返さず、Fan HardwareやSafety pipelineへの参照も持たない。
uncertaintyはv1 ridge baselineでは`None`であり、Confidenceを捏造しない。

同じartifact bytesと同じ観測入力の結果は決定的である。入力のwindow幅、period、stale閾値、
metric集合、source時刻、mask、schemaがartifactと一致しなければ予測せず失敗する。nested dictの
構築後変更や`model_copy`によるvalidator迂回も、predict入口の再検証で拒否する。#85 / #86が
この失敗をFallbackへ接続する。

`replay_predictions()`は全結果を返す前にexample × feature × outputの演算量と、feature / output
総cell数を検査し、shape不一致もpredict呼出前に拒否する。これは本番batch sizeではなく
eager Replay APIのresource安全境界である。

## 重要な制約と残作業

Dataset v1はanchor ControlTickのactionしか持たず、各targetまでの後続Fan action trajectoryを
持たない。従ってv1 artifactのcapabilityは`observational_replay`、authorityはSHADOWだけである。
actionを候補値へ変えたcounterfactual予測や#86 MPC optimizerの内部modelとして使ってはならない。
これには、将来のeffective action trajectoryまたはaction holdを証明するDataset schemaの追加が要る。

また、#84の最低予測対象にある`d.case_delta`は`config/metrics.yaml`に派生値（`air.rear_exhaust` −
`air.front_intake`）として登録されたが、Dataset v1は保存済みmetricから派生targetを作らない。`air.rear_exhaust`と`air.front_intake`の品質・時刻を保った
versioned derived-target契約が必要である。

実機到着後に最低限、次を完了するまでIssue #84をcloseしない。

- GPU core / CPU package / GPU Intake / case ΔTを含む実datasetの収集とtarget接続
- untrained persistence baselineとの統計的比較
- MAE / RMSEに加えworst-case / underpredictionの評価
- workload regime別・室温帯別評価
- window / horizon / feature・target / ridge lambdaとmodel familyの比較
- action trajectoryを含むcounterfactual契約、Confidence / OOD、MPC、Registry shadow評価

## 反実仮想 artifact v2（決定記録 0079 段 2 / 0084）

Thermal Dataset v2（#83 / 決定記録 0087）の action 列を使い、候補の Fan action 列に対する予測を
申告する artifact v2（`coldaisle.thermal_model` v2、capability `counterfactual_action`）を足した。
v1 artifact は変えず、v1 を v2 として読み替えない。

- **形式**: feature schema `thermal-features-v2`（v1 の列 + 計画 action の列 `plan[k].<zone>`）・
  target schema `thermal-targets-v1`（`dataset_schema_version` 2）・action schema `thermal-actions-v1`
  （`step_ms`・step 数・zone の順・単位・`action_source = effective_demand`）。manifest は学習データの
  時間窓・action の変化の件数・`metric_binding`（単位と派生値の定義。表示名は含めない）・
  `calibration_binding`・`anchor_action_rule = hold_effective`・`payload_sha256`・
  `confidence_profile_sha256` を持つ
- **trainer**（`train_counterfactual_ridge`）: train だけから、記録した action 列で当てはめる。
  horizon `h` の head は `k × step_ms < h` の step の列だけで当てはめ、それ以外の係数を厳密に 0 にする
  （因果の mask）。window・horizon・格子・ridge lambda・authority の互換・較正の digest に既定値は無い
- **Profile v2 の同梱**: trainer の結果（`CounterfactualTrainedModel`）は Profile v2 を含まない。
  `assemble_counterfactual_artifact(trained, profile)` が両者を1つの artifact に封じ、読み込み時と同じ
  検査を作成時にも行う。Profile v2 を train / validation から作る処理は段 3（#85。次の節）
- **読み込み**（`RegistryCounterfactualThermalModel.from_verified_artifact`）: Registry が発行した
  `VerifiedArtifact` だけを受け取り、L1〜L12 を順に検査する。外れたら
  `CounterfactualArtifactRejectedError`（`check` に番号）。runtime の `MetricCatalog` と較正の digest は
  呼び出し側が明示する
- **anchor 推論**（`predict`）: 計画 action の列は `hold_effective`（いま掛かっている effective demand を
  全 step で保つ）。`predict_trajectory` は action schema の格子と完全に一致する列だけを予測する

- **学習の CLI**（`coldaisle-train`。決定記録 [0150](decisions/0150-train-cli.md)）: Dataset v2 の公開物の1回の読み →
  元の入力と本番の DB との照合と作り直し → 較正の記録との照合 → split → 学習と同梱 Profile → 読み込み側の検査、を
  1回の実行で行い、`--out` に `artifact.json`・`metadata.json`・`training-report.json` と完成の印 `COMPLETE.json` を
  置く。**既定では Registry を書かない**。`--apply` のときだけ candidate を登録する（production は動かない）。
  `authority_compatibility` は `(shadow,)` 固定。学習の選択は `--training-spec` の YAML（例は
  `config/training.example.yaml`。仮の値）。例:

  ```bash
  uv run coldaisle-train --dataset var/datasets/dataset-<32 hex> --replay-path ~/server_sensor_logs \
      --calibration-history-db var/coldaisle.db --declared-changes var/declared-changes.yaml \
      --quality-config config/quality.yaml --calibration config/calibration.json \
      --metrics-config config/metrics.yaml --training-spec var/training.yaml \
      --model-id rack-thermal --model-version 0.1.0 --created-at 2026-10-20T09:00:00+09:00 \
      --out var/training/rack-thermal-0.1.0
  ```

  `--out` の親（と祖先）は既にあり、実行した uid（か root）の所有で他人が書けないこと。symlink を含まない実の path を
  渡す（macOS は `/private/tmp/...`。macOS では祖先に ACL が無いことを運用の前提とする。0150 §5 の 15）。失敗した段
  （`stage`）と回復は 0150 §2.4 の表。手動の登録は `coldaisle-registry register --training-output <--out>`

  **メモリの上限を付けて走らせる**（決定記録 [0181](decisions/0181-dataset-anchor-stride-and-training-limits.md) §2.2）。
  学習の入口の上限（`examples.jsonl` 1 GiB・cells 5 × 10⁷・ridge の演算量 2 × 10¹⁰）は資源の安全弁で、上限の近くでは
  1 回の学習が数分〜10 分かかり数 GB を使う。導入先の常駐サービス（fand ほか）と同じ機械で走りうるので、
  user の scope にメモリの上限を付け、swap を使わせない（上限を超えたら学習だけが止まる）。Dataset の生成
  （`coldaisle-dataset`）も同じ形で走らせる。値（`8G` など）は機械の空きに合わせて人が選ぶ:

  ```bash
  systemd-run --user --scope -p MemoryMax=8G -p MemorySwapMax=0 \
      uv run coldaisle-train --dataset var/datasets/dataset-<32 hex> ...
  ```
- **offline 評価の CLI**（`coldaisle-thermal-evaluate`。決定記録 [0172](decisions/0172-thermal-offline-evaluation.md)）: Registry の candidate を、それを学習した dataset の **test だけ**（`split_sha256` で束縛）で、実際に適用された action 列のもとで予測し、未学習の baseline `persistence` と対で比べた報告（MAE・RMSE・bias・underprediction の分位と worst-case・時間ブロックの符号検定・室温帯 / workload / action の変化の層・辞書式の gate `evidence → underprediction → skill`）を `--out` に書く。**Registry・設定・DB に書かない**。gate は助言で、値は `config/thermal-evaluation.example.yaml`（仮の値）を写した設定から読む。test を何度も見て学習の選択を調整しない（`ridge_lambda` などの選択は validation で行う）。validated にするのは `coldaisle-registry validate --thermal-evaluation <報告> --evaluation-config <設定>`（報告と設定を照合し gate を作り直す。自由記述の `--offline-evaluation-ref` は拒否。`docs/model-registry.md`・0172 §2.7）
- **OOD 判定の offline 評価の CLI**（`coldaisle-ood-evaluate`。決定記録 [0191](decisions/0191-ood-offline-fp-fn-evaluation.md) の段 1）: 同じ入力（Registry の artifact・それを学習した dataset の **test だけ**・split の境界。検査は `coldaisle-thermal-evaluate` と同じ関数）で、runtime と同じ経路（anchor 推論と同梱 Profile の判定器。`residual = None`）の判定の FP / FN を、正解の出どころごとに別の表で `--out` に書く。R は実際の action 列のもとでの予測の誤差を `residual_scales` で割った最大が `k` を超えるもの（`k` の列ごと。underprediction の FN は別の行）、S は入力を決まった規則で壊したもの（構成要素の配線の確認で、閾値の根拠にしない）。Gate の判断（`limited` / `expanded` / `full`）の行列・構成要素ごと・層・support の bin と cell ごとの件数も出す。`fan-policy.yaml` の `model_confidence` に加えて、評価の設定の候補（最大 8。`config/ood-evaluation.example.yaml` は仮の値）を候補ごとに独立に評価する。**合否を出さない**・Registry の ref にならない・**候補の値を設定へ写さない**（値は報告を見て別の決定記録で選び、人が `fan-policy.yaml` に書く）。H（held-out regime）は段 2

MPC への束縛（`MpcModelBinding`・`PlanPrediction`・§2.5 の探索範囲の写し）は段 4（#86。次の次の節）、
runtime contract の例と `docs/model-registry.md` は段 5（#104）で v2 に合わせた。

## Confidence Profile v2 と判定器（決定記録 0079 段 3 / 0084）

`control/model/counterfactual_confidence.py`。制御経路（Gate / Guard / Safety）・`ControlTick`・
Registry の schema・`fan-policy.yaml` は変えない。新しいしきい値・設定値は足していない。

- **生成**（`fit_confidence_profile_v2(trained, source, split, spec)`）: 段 2 の学習結果と、その学習に
  使った Dataset v2・split（checksum と train の件数を照合）から作る。範囲・欠測・support cell・
  action 列の範囲は train だけ（anchor action は `prior_action`、action 列は記録した列）。action 列の
  範囲は step ごと（demand の範囲と全 zone の cell (a)）・anchor → step 0（変化量と cell の組 (b)）・
  step の組 `(k, k + 1)` ごと（変化量と cell の組 (c)）に持つ。cell は `spec` の `fan.<zone>` 軸の境界で
  分け、全 zone の軸が無ければ作らない。cell の数の上限（0050 §3）は集合ごとに当て、超えれば作らない
- **residual の基準**: validation の各 example の anchor 推論（`hold_effective`）から作る。held の列が
  step ごとの support の外にある example は基準から除き、件数を `residual_excluded_example_count` に
  残す。ある出力で残りが0件なら Profile を作らない（artifact も作れない）
- **同梱**: `seal_counterfactual_artifact(trained, source, split, spec)` が生成と
  `assemble_counterfactual_artifact` をまとめて行う
- **step ごとの support の照合**（`StepSupportChecker`）: action 列を、観測した値・cell・組の外を通さず
  照らす（margin も件数の下限も掛けない）。外れた最初の点を `StepSupportViolation`（step の番号・
  zone・cell）で返す。held の列の照合・residual の基準の除外・段 4 の候補 plan の照合が同じ関数を使う
- **判定器**（`CounterfactualConfidenceAssessor.for_model(model, policy)`）: 封をした型
  `RegistryCounterfactualThermalModel` の同梱 Profile からだけ作る（別の Profile を渡す引数は無い）。
  判定の規則は v1 と同じ実装を共有し、予測の model ID・版・`artifact_sha256` を封をした型の束縛と
  照らす。anchor 推論の held の列が step ごとの support の外なら `support` を OOD（confidence 0）に
  する。OOD の判定を受けた提案は既存の Gate が Fallback にする
- **residual の照合**（`counterfactual_residual_monitor(model, policy)`）: 同梱 Profile の基準で数える。
  判定器と同じ Profile の証拠だけが受け付けられる
- **offline 評価**: `evaluate_ood_detection` は v2 の封をした型と判定器も受け取る（予測は anchor 推論）

候補 plan の照合（`plan_out_of_learned_range`）は段 4（#86。次の節）、episode での
step の OOD の記録は段 6（#105）で行う。

## Learned MPC への束縛（決定記録 0079 段 4 / 0084 / 0087 §2.5）

`control/mpc/`。Gate / Guard / Safety・`ControlTick`・`fan-policy.yaml` の版は変えない。新しいしきい値・
設定値は足していない。この節は worker の外で試験できる境界を書く。MPC worker のプロセス（決定記録 0077 段階 3）は
PR #260 で `coldaisle-learnd --role mpc`（`src/coldaisle/learned_worker/`。決定記録 0107 / 0113）として入った。

- **束縛**（`MpcModelBinding.from_verified_artifact(verified, metric_catalog=, calibration=,
  authority_stage=, expected_model_version=)`）: Registry が発行した `VerifiedArtifact` を1つ受け取り、
  L1〜L12 を通った封をした型だけを束縛する（model と同梱 Profile は同じ bytes から）。外れたら
  `MpcModelUnusableError`（理由に検査の番号）。production pointer・authority の互換・版の照合は従来どおり。
  別に組み立てた model / Profile を受け取る `for_control` は廃した
- **候補 plan の予測**（`predict_plan`）: plan の格子（`step_ms`・step 数）が action schema と完全に一致
  するときだけ予測し、`PlanPrediction`（plan の識別子と anchor 推論に束ねる）を返す。`ActionPlan.steps[k]`
  は Dataset v2 / artifact v2 の step `k` と同じ区間（0087 §2.5）。`mpc.optimizer` の格子が合わない設定は
  optimizer の生成時に拒む
- **探索範囲の写し**（`plan_support_violation`）: 候補 plan を同梱 Profile v2 の `StepSupportChecker` で
  照らし、外れた候補は評価しない（評価回数にも数えない。margin なし）。出発点（制約へ収めた Fallback の
  requested）が外れれば、optimizer は `error`（`plan_out_of_learned_range`、detail に外れた step・zone・
  cell）を返し、Gate は `optimizer_error` として Fallback を選ぶ。範囲内へ丸めて探索を続けない
- **判定器**: `LearnedMpcController` は判定器を受け取らず、束縛した封をした型と runtime の
  `model_confidence` から `CounterfactualConfidenceAssessor` を作る
- **読み込みの失敗**（`LearnedMpcRuntime.load`）: 検査・較正・格子・authority・版のどれで外れても
  起動を止めず、以後の提案を `MODEL_LOAD_FAILURE`（`failure_reason` 付き）にする。Gate は Fallback を選ぶ
- **runtime の較正**: `coldaisle-fand --calibration <path>` が起動時に1回だけ読み、`RuntimeCalibration`
  （読めなければ `unavailable` と構造化ログ）を作る。既定の path は置かない。worker の loader へは
  `LearnedFrame` の `calibration` で運ぶ（worker は較正ファイルを読まない。決定記録 0101）
