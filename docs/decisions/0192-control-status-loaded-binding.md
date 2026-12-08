# 決定記録 0192: `coldaisle-control status` に、fand が起動時に束縛した artifact と Control Config と照合の上限を出す

- **種別**: Decision Record
- **Status**: FINAL（2026-12-08、リポジトリ所有者の承認。§5 の 1〜6 はすべて推奨の (a)）
- **Date**: 2026-12-01
- **Supersedes**: なし（[0072](0072-control-admin-entry.md) §2.7 の `status` が返す欄に欄を足すだけ。既存の欄・要求の形・
  プロトコルの版は変えない。0089 / 0090 の照合の規則も変えない）
- **関連**: [0072](0072-control-admin-entry.md) §2.3 / §2.5 / §2.7 /
  [0089](0089-authority-bound-to-loaded-artifact.md) §2.1 / §2.5 / §4 / §5 の 3 /
  [0090](0090-authority-bound-to-loaded-config.md) §2.1 / §2.5 / §4 / §5 の 5 /
  [0057](0057-authority-rollout-stage-changes.md) §2.7（trace に model version を含めない） /
  [0104](0104-authority-raise-least-privilege.md) §2.6（`--config-dir` の取り違えは fand 側の照合に任せる） /
  [0134](0134-authority-raise-host-verification.md) /
  `docs/authority-rollout.md`「上げた後に、効いていることを確かめる」 / `docs/ubuntu-deploy.md` 6.7 /
  AGENTS.md「絶対に守るルール」1・2・5
- **対象 Issue**: #92（0089 §5 の 3・0090 §5 の 5 の後続）

---

## 1. Context

0089 / 0090 で、fand は journal の昇格の証拠（`approval.evidence` の `artifact_sha256` と4つの設定の hash）を、
自分が起動時に束縛した artifact（`loaded_artifact_sha256`）と Control Config（`loaded_config_sources`）に照らし、
食い違えば実効 stage の上限を Baseline にする。安全側には閉じているが、**人が `raise` の前に食い違いに気づく手段が無い**。

- いまは `raise` した**後**に `coldaisle-control status` の `authority_stage` と `authority_journal_stage` を比べ、
  低ければ fand の構造化ログ（`authority_artifact_mismatch` / `authority_config_mismatch` ほか）を時刻で絞って探す
  （`docs/authority-rollout.md`）。`status` には照合の上限（`AuthorityRecord` v2 の `artifact_ceiling` /
  `config_binding_ceiling`）も出ていない
- 承認の証拠は Shadow の運転と評価で時間を掛けて集めるので、`raise` してから「fand は別の artifact / 設定で動いていた」
  と分かると、証拠の集め直しになる

0089 §5 の 3 と 0090 §5 の 5 は「`coldaisle-control status` に loaded artifact / loaded config の hash を出す等」を
「運用の後」としていた。2026-12-01、所有者は運用を待たずにいま進めると決めた。

既存の FINAL の記録が決めているのは次までで、**欄の形は決まっていない**。

| 論点 | 既存の記録 | 決まっているか |
|---|---|---|
| `status` が返す欄 | 0072 §2.7 が列挙（モード・`command_id`・残り期限・実効 stage・journal の stage・設定の上限・`persist_failure`・入口の状態・監査の失敗数）。loaded artifact / config は無い | 足す欄は未定 |
| 出す値の出どころ | 0089 §2.1 / 0090 §2.1（照合は Gate と同じ変数・制御に使う `ControlConfig` から） | 照合については決まっている。`status` については未定 |
| trace に載せない | 0057 §2.7 / 0089 §2.5（trace には上限だけ・hash は載せない） | trace については決まっている。`status` は trace ではない |
| CLI が fand に問い合わせて止める | 0089 §4 / 0090 §4 / 0104 §2.6 で却下 | 決まっている（本記録も変えない） |
| 見える人 | 0072 §2.5（管理ソケットのグループ）・§2.7（読み取り API に出さない） | 決まっている（本記録も変えない） |

## 2. Decision

推奨案を書く。所有者の判断が要る点は §5 に選択肢と並べる。

### 2.1 足す欄（`status` の応答だけ）

`{"v": 1, "op": "status"}` の応答に次の4つを足す。既存の欄は名前も意味も変えない。

```json
{
  "ok": true,
  "...": "（0072 §2.7 の既存の欄）",
  "authority_artifact_ceiling": null,
  "authority_config_binding_ceiling": "shadow",
  "loaded_artifact": {
    "kind": "thermal_model",
    "model_id": "rack-thermal",
    "version": "0.1.0",
    "artifact_sha256": "<64 桁の hex>"
  },
  "loaded_config": {
    "fan_hardware": {"name": "fan-hardware.yaml", "schema_version": 3, "sha256": "<64 桁の hex>"},
    "safety":       {"name": "safety.yaml",       "schema_version": 5, "sha256": "<64 桁の hex>"},
    "policy":       {"name": "fan-policy.yaml",   "schema_version": 14, "sha256": "<64 桁の hex>"},
    "air_balance":  {"name": "air-balance.yaml",  "schema_version": 2, "sha256": "<64 桁の hex>"}
  }
}
```

（上の値は形の例。版の数字も仮の値）

| 欄 | 中身 | 無いとき |
|---|---|---|
| `authority_artifact_ceiling` | 最後に loop が置いた `AuthorityRecord` の `artifact_ceiling`（0089 の上限。`shadow` など） | 上限が掛かっていない（`FULL`）・まだ tick が無い・journal を持たない構成は `null`（`AuthorityRecord` v2 と同じ表し方） |
| `authority_config_binding_ceiling` | 同じく `config_binding_ceiling`（0090 の上限） | 同上 |
| `loaded_artifact` | `AuthorityRuntime` が照らしている `thermal_model` の production の3つ組（`model_id` / `version` / `artifact_sha256`）と `kind` | 束縛する `thermal_model` が無い（registry を読まない・読めない・production が無い）ときは `null`。このとき 0089 §2.2 により journal が上がっていても実効は Baseline |
| `loaded_config` | 起動時に読んで制御に使っている `ControlConfig.sources`（4ファイルそれぞれの名前・schema の版・bytes の SHA-256）。trace の `sources` と同じ形 | 管理ソケットは制御設定を読めた起動でしか開かない（`config_invalid` の経路では開かない）ので、応答するときは必ず値がある |

- **照らす鍵は `artifact_sha256` と4つの `sha256`。** `model_id` / `version` は人が読むための添え物で、
  照合には使わない（0059 §2.1 と同じ。取り違えは sha256 で止める）
- path・ホスト名・registry の root は出さない（0090 §2.1 の `ConfigSource` と同じ。AGENTS.md ルール 10）
- 照合の結果（一致・不一致）そのものは欄にしない。上限（`authority_*_ceiling`）が結果を表す

### 2.2 値の出どころ：照合に使っている値そのもの

- `loaded_artifact` / `loaded_config` は、fand の組み立て（`control_daemon.py`）で **`AuthorityRuntime` に渡すのと同じ変数**から
  管理ソケットの入口へ1回だけ渡す。`loaded_artifact` の3つ組は `RegistryBinding.expected_artifacts.thermal_model`
  （Gate の `expected_artifact_sha256` の出どころ。0089 §2.1）から作り、組み立ての時点で
  `artifact_sha256 == AuthorityRuntime.loaded_artifact_sha256` を確かめる。違えば `loaded_artifact` を `null` にして
  構造化ログ（error）を1行出す（表示と照合が別の値を見る状態を作らない。表示の不具合で fand を止めない。§5 の 6）
- どちらも再起動まで変わらない（registry も設定も読み直さない。0077 §2.6 / 0028 §2.8）ので、毎 tick の写し
  （`ModeStatus`）には入れない。上限の2つは journal の読み直しで変わるので、既にある `ModeStatus.authority`
  （`AuthorityRecord` v2）から読む
- 受付スレッドは registry・設定ファイル・journal を読まない（0072 §2.2 の「受付スレッドは loop の状態に触れない」のまま）

### 2.3 プロトコルの版は上げない

- 要求の形（`{"v": 1, "op": "status"}`）は変えない。応答の欄を足すだけなので `PROTOCOL_VERSION` は 1 のまま
- `coldaisle-control` は応答の JSON をそのまま出力しているので、クライアントの変更は要らない
- `control_admin/messages.py` は変えない見込み（変えることになった場合だけ、同じ PR で `RESERVED_MODES` の
  docstring を 0180 §2.1 に合わせて直す）

### 2.4 見える人・出す場所は変えない

- 管理ソケットに接続できる人（本番は `coldaisle-admin` グループ。0072 §2.5）だけが見る。**読み取り API・decision trace・
  LLM のツールには出さない**（0072 §2.7。trace の欄は 0057 §2.7 / 0089 §2.5 のまま、上限だけ）
- artifact の hash と設定の hash は秘密ではないが、fand の内部状態を新しい経路へ出す理由が無い

### 2.5 `raise` を止めない（情報だけ）

- `coldaisle-authority raise` は fand に問い合わせない・`status` を読まない（0089 §4 / 0090 §4 / 0104 §2.6 のまま）。
  問い合わせた後に fand が再起動すれば同じ穴が開くので、閉じるのは引き続き fand 側の照合である
- 人は `raise` の前に `status` の `loaded_artifact.artifact_sha256` と `loaded_config.*.sha256` を、承認に使う評価報告の
  証拠（`artifact_sha256` / `fan_hardware_config_sha256` / `safety_config_sha256` / `fan_policy_config_sha256` /
  `air_balance_config_sha256`）と見比べる。対応は次の表のとおりで、`docs/authority-rollout.md` に手順として書く

| `status` の欄 | 証拠の欄 |
|---|---|
| `loaded_artifact.artifact_sha256` | `artifact_sha256` |
| `loaded_config.fan_hardware.sha256` | `fan_hardware_config_sha256` |
| `loaded_config.safety.sha256` | `safety_config_sha256` |
| `loaded_config.policy.sha256` | `fan_policy_config_sha256` |
| `loaded_config.air_balance.sha256` | `air_balance_config_sha256` |

- `raise` の後の確かめ（`docs/authority-rollout.md`）は、ログを探す前に `status` の `authority_artifact_ceiling` /
  `authority_config_binding_ceiling` を見る手順にする（ログの手順は理由の詳細として残す）

### 2.6 実装の段階

| 段階 | 内容 | 前提 |
|---|---|---|
| 1 | `control_admin/server.py` の `_status_body()` に §2.1 の4欄、`open_control_admin()` に loaded の値を受ける引数（既定値なし）、`control_daemon.py` で §2.2 の組み立てと一致の確認。試験: 束縛あり・`thermal_model` なし（`null`）・上限あり / なし・tick 前・組み立ての不一致で `null` とログ・出力に path が無いこと | 本記録の承認 |
| 2 | `docs/authority-rollout.md` の `raise` の前後の手順・`docs/ubuntu-deploy.md` 6.7 の手順 6 の文言を §2.5 に合わせる | 段階 1 と同じ PR でよい |

## 3. Consequences

良くなること。

- `raise` の前に、承認しようとしている artifact・設定が fand の使っているものと同じかを人が確かめられる（0089 §5 の 3・
  0090 §5 の 5 を閉じる）
- `raise` の後に実効 stage が低い理由のうち、artifact と config の照合は `status` だけで言える。時刻で絞ったログの検索が
  要らなくなる

悪くなること。

- 承認者（`coldaisle-authority` グループ）が管理ソケットのグループ（`coldaisle-admin`）に入っていなければ、承認者は
  自分では `status` を読めない。緩和: 権限の形は変えず（0104 / 0134）、`status` は `coldaisle-admin` の人が読んで
  承認者へ渡す手順にする。両方のグループに入る運用は導入先の判断（§5 の 4）
- 人が見比べるのを忘れれば今までどおりで、安全側の照合（0089 / 0090）が受け止める。見比べは義務ではなく手戻りを減らす手段
- `status` の応答が長くなる（hash が5つ）。`coldaisle-control` は JSON をそのまま出すので、読むときは `jq` などで絞る

## 4. 却下した代替案

- **`raise` が fand の `status` を読んで、食い違えば拒む**: 0089 §4 / 0090 §4 / 0104 §2.6 と同じ理由（問い合わせの後に
  fand が再起動すれば同じ穴が開く。CLI から fand への経路が増える。承認者が管理ソケットのグループに要る）。本記録は情報を
  出すだけにする
- **4つの設定をまとめた1つの hash を出す**: 証拠はファイルごとの hash を持つので、まとめると見比べられず、どのファイルが
  違うかも言えない（0090 §4 と同じ）
- **プロトコルの版を 2 に上げる**: 要求は変わらず、応答の欄を足すだけ。版を上げると既存のクライアントがすべて
  `unsupported_version` になる
- **読み取り API・decision trace に出す**: 0072 §2.7（`status` は読み取り API に出さない）と 0057 §2.7 / 0089 §2.5
  （trace は stage と model を独立に残し、上限だけを載せる）に反する。trace には既に `registry` と `sources` がある
- **`supervisor_policy` の artifact も出す**: authority を渡す経路がまだ無く（0089 §5 の 2）、照合していない値を
  「authority の照合の対象」に見える形で並べると誤読を招く（§5 の 1）

## 5. 所有者の判断（2026-12-08。すべて (a) を選んだ）

| # | 論点 | 選択肢 | 推奨 |
|---|---|---|---|
| 1 | `loaded_artifact` に何を出すか | (a) `thermal_model` の `kind` / `model_id` / `version` / `artifact_sha256`。(b) sha256 だけ。(c) (a) に加えて `supervisor_policy` と registry の `revision` も | **(a)**。照合の鍵は sha256 だが、人が読む名前が無いと 64 桁を見比べるだけになる。`supervisor_policy` は照合していないので出さない（RL を active にする記録で足す） |
| 2 | `loaded_config` の形 | (a) `ControlConfig.sources` をそのまま（4ファイルの `name` / `schema_version` / `sha256`。trace の `sources` と同じ）。(b) 証拠と同じ名前の平らな欄（`fan_policy_config_sha256` など4つ）。(c) まとめた1つの hash | **(a)**。trace と同じ形で、`schema_version` も見える。証拠との対応は §2.5 の表を文書に置く |
| 3 | 照合の上限（`artifact_ceiling` / `config_binding_ceiling`）も `status` に出すか | (a) 出す（`authority_artifact_ceiling` / `authority_config_binding_ceiling`）。(b) 出さない（hash だけ） | **(a)**。既に `AuthorityRecord` v2 にあり、受け渡しも既存の `ModeStatus.authority` で足りる。`raise` の後の確かめからログ検索を外せる |
| 4 | 見える人 | (a) 変えない（管理ソケットのグループだけ。承認者は `coldaisle-admin` の人から受け取る）。(b) 承認者のグループにも `status` を許す（0072 §2.5 の認可を変える） | **(a)**。管理ソケットは Fan を動かせる入口で、認可を広げる理由にならない |
| 5 | プロトコルの版 | (a) 1 のまま・応答の欄を足すだけ。(b) 2 に上げる | **(a)** |
| 6 | 表示と照合の値が食い違ったとき（同じ変数から渡すので通常は起きない） | (a) `loaded_artifact` を `null` にして error のログを出し、運転は続ける。(b) 起動の不具合として例外で止める。(c) 照らさず同じ変数から渡すだけ | **(a)**。表示と照合が別の値を見る状態は作らないが、表示のためだけの食い違いで fand（冷却）を止めない。`null` は「照らす artifact が無い」と同じ見え方で、人は `raise` を控える側に倒れる |
