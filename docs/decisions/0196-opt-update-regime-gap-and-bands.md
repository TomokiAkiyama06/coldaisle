# 決定記録 0196: `/opt/coldaisle` を `e780796` から 0193（Regime の gap の比）の入った main へ更新し、0194 の帯と RulePolicy を同じ再起動で入れるときにやり直す確認（区分 S）

- **種別**: Decision Record
- **Status**: FINAL（2026-12-09、リポジトリ所有者の承認。§5 の 1〜5 はすべて推奨の案）
- **Date**: 2026-12-09
- **Supersedes**: なし（[`0167`](0167-opt-update-recheck-scope.md) §2.1 の区分 S が「更新の前に新しい決定記録で決める」とした、この 1 回の更新の確認を決める）
- **関連**: [`0090`](0090-authority-bound-to-loaded-config.md) / [`0121`](0121-hardware-test-procedure.md) §2.3 / [`0161`](0161-fand-enable-prerequisites.md) §2.4 /
  [`0167`](0167-opt-update-recheck-scope.md) / [`0185`](0185-routine-zone-excitation.md) / [`0188`](0188-opt-update-zone-excitation.md) /
  [`0189`](0189-slackbot-without-mention.md) / [`0193`](0193-regime-snapshot-gap-in-ticks.md) / [`0194`](0194-regime-power-bands-and-rule-policy-values.md) /
  `docs/control-config.md`「Control Config v19 と `fan-policy.yaml` v15」/ `docs/ubuntu-deploy.md` 2 節（uv の `.lock`）・4 節（コードを更新するとき）
- **対象 Issue**: #74 / #288

---

## 1. Context

導入先の `/opt/coldaisle` は `e780796`（0189・0190 で更新）。fand は `enabled` で常駐し、揺らぎ（0185 / 0186）は `mode: "apply"` で運転している。
その後の main（`<target>`。§5 の 2 で `1253f37` を推奨）に、0193 の実装（PR #451。Workload Regime の推定器が snapshot の間隔で初期化する判定を
`tick_ms` に対する比 `max_snapshot_gap_ticks` にした。Control Config v18 → **v19**、`fan-policy.yaml` v14 → **v15**）が入った。
0194 は CPU 電力の帯（52 / 70 W）と RulePolicy の本番値（`rule-v1`・RP-A）を決め、§5 の 10 で **0193 と同じ fand の再起動で入れる**とした
（帯だけでは `UNKNOWN` が約 75 % 残り、gap だけでは `SUSTAINED_CPU` に張り付くため）。

`git diff --name-only e780796 1253f37 -- src deploy config uv.lock pyproject.toml firmware` を 0167 §2.1 に当てた結果:

| 変わったもの | PR | 区分 | 中身 |
|---|---|---|---|
| `src/coldaisle/control_daemon.py` | #451 | **S**（Critical Safety を組み立てる配線のファイル） | `WorkloadRegimeEstimator` の構築に `tick_period_ms=control.safety.tick_ms.value` を渡す 1 か所だけ（§2.1 (a)） |
| `src/coldaisle/control/config.py` | #451 | **S**（`SafetyConfig` を定義するファイル） | `CONTROL_CONFIG_VERSION` 18 → 19、`FAN_POLICY_CONFIG_VERSION` 14 → 15、`WorkloadRegimeConfig` の `max_snapshot_gap_ms` を `max_snapshot_gap_ticks` に置き換え、閾値の関数 `regime_gap_threshold_ms` と `ControlConfig` の束ねた検証を 1 つ足した。`SafetyConfig` と `SAFETY_CONFIG_VERSION`（5）は変わらない |
| `src/coldaisle/control/supervisor/regime.py` | #451 | F（`control/`） | 推定器が構築時に整数の閾値を 1 回だけ作り、間隔の比較に使う |
| `src/coldaisle/slackbot/reply.py` | #446 | O | Slack の答えで日本語に接した太字の `*` の外側に空白を挟む（#443） |

- `1253f37` の fand の import の閉包（0167 §2.2。`git archive` で取り出した `1253f37` を `uv sync --no-dev` した venv で取った。119 path）に、
  上の 3 つの `control` の path が入り、`slackbot/reply.py` は入らない（2026-12-09 に確かめた）
- `control/loop.py`・`control/schema.py`（`ControlTick` は **18 のまま**）・`control/safety/`・`reactive/`・`fallback/`・`hardware/`・`zone_excitation.py`・
  `safety_handoff.py`・`daemon.py`・`ingest/`・`store/`（migration を含む）・`config/`・`deploy/`・`uv.lock`・`pyproject.toml`・`firmware/` に差分は無い
- I の path（`telemetry_daemon.py`・`internal_telemetry/`・`cpu_power_publisher.py`・それらの unit と設定）に差分は無いので、I1 は当たらない

全体の区分は **S** になる（0167 §2.1）。migration は無いので、0167 §2.3 の DB の backup の規定は当たらない。

もう 1 つ、**導入先の `fan-policy.yaml` を v15 に書き換える必要がある**。新しいコードは v14 を拒否し、古いコードは v15 を拒否する
（どちらも `config_invalid` の全 zone Max）。0188 と同じく、コードと設定は同じ止めている間に組で変える。0194 の値（`workload_regime` の CPU の帯と
`supervisor` の `output_bounds` / `rule_policy`）は schema の版を変えない値の書き換えなので、同じ書き換えに含める。

## 2. Decision

### 2.1 S の部分の確認

**(a) 配線の変わり方を差分で確かめた**（本記録の作業。2026-12-09）

- `control_daemon.py` の `e780796..1253f37` の差分は `_build_loop` の中の `regime=WorkloadRegimeEstimator(...)` の 1 か所で、検証済みの
  `control.safety.tick_ms.value`（`ControlLoop.tick_period_ms` と同じ値）を整数として渡すだけ。Critical Safety・Guard・Fallback・hardware backend・
  watchdog・引き継ぎの組み立てと順序、起動の手順は変わっていない
- `config.py` の差分は `fan-policy.yaml` の `workload_regime` の 1 欄と版、閾値の関数、`ControlConfig` の検証 1 つ
  （`floor(max_snapshot_gap_ticks × safety.tick_ms) <= minimum_observation_ms`）。**足したのは拒否の経路だけ**で、拒否は今までどおり
  `config_invalid` の全 zone Max（安全側）。`SafetyConfig` の型・読み方・検証・既定値と `safety.yaml` の版は変わらない
- Workload Regime は `control/safety/`・`reactive/`・`fallback/`・`hardware/`・`zone_excitation.py`・`air_balance_coordination.py`・`safety_handoff.py` の
  どこからも読まれない（2026-12-09 に参照を確かめた）。読むのは Supervisor（RulePolicy の context を選ぶ）だけで、その出力は MPC のコスト
  （Learned worker は置いておらず、authority は `shadow`）と trace に入る。Gate は Baseline を選び、Baseline は Supervisor の context を読まない
  （0133 §1 の 2）。**この更新で Fan の demand は変わらない**
- `control/loop.py` の `_run_supervisor` は、推定器の例外を捕まえてログに出し、Supervisor の出力なしで tick を続ける（変わっていない）

**(b) T は行わない。** 0188 は `control/loop.py` と trace の版が変わったので T3 で fault の tick を 1 回通したが、今回は loop・`ControlTick`・
Critical Safety の経路が変わっていない（§5 の 1）。

**(c) 較正**: 較正の値と経路に差分は無いので、確認しない。

### 2.2 F の部分の確認: R3 だけ

0161 §2.4 の **R3**（正式の unit で 2 時間。普段の使い方に加えて、CPU の全スレッド 10 分と GPU 600 W 10 分を別々に 1 回ずつ。0121 §2.3 の表と
同じ合格の条件）を行う。trace の `schema_version` は **18**、`runtime.config.control_config_version` は **19**、`policy_schema_version` は **15**、
`supervisor.active.output.version` は `rule-v1`。0188 の判定のスクリプトは版を固定で見るので、直してから使う。R3 に合格するまで fand を
`enable` に戻さない（0167 §2.3）。

R1（0080 段階 5・現地）と R2（OS の再起動を含む `READY=1` までの時間）は行わない（§5 の 1）。R1・R2 が見るのは unit・`ExecStart=` の `-I -m`・
引き継ぎ・起動の時間で、どれも変わっていない（unit と `safety_handoff.py` に差分が無く、起動で増えるのは整数の閾値の計算 1 回だけ）。
R3 は残す。推定器が 1 ms の揺れで初期化されなくなると、平滑化窓と履歴（`history_window_ms` 120 s）を保ったまま tick を重ねる時間が長くなり、
負荷の下で Regime が `transient_*` / `sustained_*` へ遷移して RulePolicy の別の context（予冷の band）を選ぶ。この経路を負荷の下で tick の時間と
周期とともに 1 回通す。R3 の報告には、負荷の区間ごとの Regime の分布も添える（判定には入れない）。

**揺らぎは R3 の間も `apply` のまま**とする（§5 の 4。所有者の判断で apply を続ける）。揺らぎは上げるだけで Guard と Safety の前に掛かり
（0186 §2.1）、CPU 80・GPU 77 ℃ の条件で負荷の区間では掛からない。apply の振る舞いは 0188 §2.5 の 1 時間の確認と、その後の運転で見ている。

### 2.3 `fan-policy.yaml` の書き換え

書き換えるのは次だけ。ほかの行（揺らぎの塊を含む）は変えない。

| 塊 | いま（v14） | 書き換えた後（v15） | 根拠 |
|---|---|---|---|
| `schema_version` | 14 | 15 | 0193 §2.2 |
| `workload_regime.max_snapshot_gap_ms` | 1000 | 消して `max_snapshot_gap_ticks: 1.5`（閾値 1500 ms） | 0193 §5 の 2 |
| `workload_regime.cpu_power` | `idle_below_w: 30.0`・`active_above_w: 60.0` | 52.0・70.0 | 0194 §5 の 1 |
| `workload_regime` のほか（GPU の帯 40 / 100 W・時間の定数 7 つ） | — | 変えない（いまの値を本番値とする） | 0194 §5 の 2〜4 |
| `supervisor.output_bounds.target_bands` | 1 つ（CPU 45〜75・GPU 45〜78 ℃） | 通常（同じ値）と予冷（CPU 45〜70・GPU 45〜74 ℃）の 2 つ | 0194 §5 の 6・7 |
| `supervisor.rule_policy.version` | `rule-test-v1` | `rule-v1` | 0194 §5 の 9 |
| `supervisor.rule_policy.contexts` | 既知の 8 つが同じ context | `sustained_cpu` / `sustained_gpu` / `sustained_cpu_gpu` だけ予冷の band。strategy（`balanced`）と weights（GPU 0.8 / CPU 0.8 / balance 0.5 / acoustic 0.4 / change 0.3）は 8 つで同じ。`unknown` は今のまま（`conservative`・通常の band） | 0194 §5 の 6・8 |
| `output_bounds` の strategies・weights の範囲・`period_ms` / `valid_ms` | — | 変えない | 0194 §5 の 9 |

手順:

- 書き換えた候補を**作業用のフォルダ（リポジトリの外）で先に作り**、いまのファイルとの diff を所有者が見る。候補は、いまのファイルの文字列の
  3 つの塊を置き換えて作り、YAML として読み直した結果が「意図した変更だけを当てたもの」と一致することを確かめる。候補を作ったときの元の
  ファイルの sha256 を残し、置くときに一致しなければ止める（候補を作った後に `/etc` が変わっていれば作り直す）
- 候補は `<target>` のコード（`git archive` で取り出して venv を作ったもの）で 4 ファイルとして読めることを、止める前に確かめる（§2.4 の手順 2）。
  2026-12-09 の時点の導入先の設定で、読めること・閾値 1500 ms・9 つの Regime の context と band の対応を確かめた。simulated backend で 5 tick 動かし、
  trace が `ControlTick` v18・Control Config v19・`fan-policy.yaml` v15・`rule-v1` になることも見た
- 置くのは書き手と fand を止めた後（手順 3）。元のファイルを同じ場所の `fan-policy.yaml.pre0196`（root だけが読める）へ写してから、同じディレクトリの
  一時ファイルから rename で置き換える。所有者・mode・ACL が前と同じであることを確かめる（authority の承認者のグループが読む ACL を落とさない）
- 置いた後、`<target>` の venv で 4 ファイルを読み、値（§2.3 の表）を確かめてから書き手を起動する
- 戻すときは `.pre0196` で置き換える（古いコードは v15 を拒否するので、`/opt` を戻すときは必ず組で戻す）

### 2.4 順序

1. 本記録の承認。`<target>` を決める（§5 の 2）
2. **止める前に読むだけの確認**（sudo は要らない）: 開発の checkout で `e780796..<target>` の差分の path が §1 の 4 つであること・fand の import の閉包・
   候補の作り直しと diff・`<target>` のコードで候補を読めること・導入先の `/opt` の HEAD と `git status`（` M config/rules.yaml` だけ）・fand が
   `enabled` / `active`・揺らぎが `apply`・Workload Hint が `off`・authority の journal。GPU のジョブと docker も確かめる
3. 0167 §2.3 の手順で fand を止めて `disabled` にし（R3 が合格するまで。止まっている間は BIOS の制御）、書き手とタイマーを止める。
   `/opt/coldaisle` を `git fetch` の後 **`git merge --ff-only <target>`** で更新する（`git pull`・`git stash`・`git checkout -- .`・`git reset --hard` は使わない）。
   `config/rules.yaml` のローカルの変更が残ることを見る。root で venv を同期し（`uv sync --no-dev`）、**`docs/ubuntu-deploy.md` 2 節の `.lock` の
   `chmod 0644` と `find`（何も出ないこと）をやり直す**（#447）。版（Control Config 19・`ControlTick` 18・`fan-policy.yaml` 15・`safety.yaml` 5）を確かめ、
   §2.3 の書き換えと読み込みの確認。書き手とタイマーを起動し直し、新しい sample が DB に届くことを確かめる
4. R3（§2.2。2 時間）
5. 合格したら fand を `enable --now` して C1〜C4（§2.5）
6. 最初の 1 時間を見る（§2.5）
7. 結果を #74 と #288 にコメントで残す（前後の commit・区分・各確認の結果・Regime の分布。更新の時刻は Dataset と評価の regime の層の境目になるので
   書いておく。実機のホスト名・path は書かない）

### 2.5 更新の後の確認

**C1〜C4**（0167 §2.3。手順 5）

| # | 合格 |
|---|---|
| C1 | `active`・`NRestarts` 0、起動ログの `safety_config_is_provisional` が false・`control_config_version` 19。最初の trace が `ControlTick` v18・`runtime.config` の `control_config_version` 19・`policy_schema_version` 15・`policy_sha256` が置いた候補の sha256、`supervisor.active.output.version` が `rule-v1`、`zone_excitation.mode` が `apply`、`authority` が `journal_stage: shadow`・`config_ceiling: shadow`。起動ログに `authority_config_matched` があり `authority_config_mismatch` が無い（§2.7） |
| C2 | `config/rules.yaml` の `fand_trace_silent.enabled` が true のまま |
| C3 | 導入先の `internal-telemetry.yaml` と repo の差は今までどおり（repo の側は変わっていない） |
| C4 | 10 分の trace で、起動の直後を除き `safety_state` が `normal`・`faults` が空。全 tick が v19・`rule-v1`・揺らぎ `apply`・hint `off`。10 分の間に再起動しない |

**最初の 1 時間**（手順 6。`enable` から 1 時間の trace を読むだけで集計する）

| 確認 | 合格の条件 | 目安（表示だけ） |
|---|---|---|
| Regime の分布 | `UNKNOWN` の割合が 1 % 未満（起動の直後の 10 tick を除く。初期化の後は `minimum_observation_ms` 2 s と `minimum_transition_ms` 1 s の間 `UNKNOWN` になるため） | 静かな tick（同じ時刻の CPU 使用率 4 % 未満・GPU 使用率 1 % 未満）のうち `idle` が 90 % 以上・CPU を含む active が 1 % 以下（0194 §2.2 の見込みは 94 % と 0.04 %）。遷移の回数 / 時。更新の前の 1 時間の分布を並べる |
| RulePolicy | 全 tick の `supervisor.active.output.version` が `rule-v1`。strategy と band が Regime と合う（`sustained_*` は予冷の band、`unknown` は `conservative`・通常の band、ほかは `balanced`・通常の band） | — |
| 揺らぎが apply のまま動く | 0188 §2.5 の表のとおり（区間が入る・1 区間 1 zone・`after - before` が 0.10・上げるだけ・打ち切りの理由が tick の状態と合う） | — |
| 安全の経路 | `safety_state` が `normal`（起動の直後を除く）・`faults` が空・0148 の `fand_*` のアラートが出ない。fand が再起動しない | — |

Regime の確認（上の 2 行）は Fan に効かないので、不合格でも**戻さない**（§2.6・§5 の 3）。所有者に示し、原因（Telemetry の欠測・帯の外れ・
初期化の残り）を本記録と同じ再生で調べ、必要なら新しい記録で扱う。

### 2.6 戻す手順

**戻す条件**（§5 の 5）: R3・C1〜C4・最初の 1 時間の「揺らぎ」「安全の経路」のどれかが条件を満たさないとき。

書き手とタイマーと fand を止める → `/opt/coldaisle` を `git reset --keep e780796` で戻し、venv を同期し直して `.lock` の `chmod` と `find` をやり直す →
`fan-policy.yaml` を `.pre0196` で置き換え（所有者・mode・ACL が前と同じこと）、`e780796` のコードで 4 ファイルが v18 / v14 として読めることを確かめる →
書き手とタイマーを起動し、新しい sample を見てから fand を `enable --now` → C1（Control Config 18・`fan-policy.yaml` 14・`ControlTick` 18）からやり直す。

- migration が無いので DB は戻さない。更新の間に書いた trace の行は `ControlTick` v18 のままで、古いコードの取り込みの rules と画面はそのまま読める
- 揺らぎは `.pre0196` の中身のとおり `apply` に戻る（更新の前の状態）
- 揺らぎだけを止めたいときは、0188 §2.5 の 4 の手順（`mode` を `"off"` にして restart）が v15 のファイルでもそのまま使える（揺らぎの塊は変えていない）

### 2.7 authority の照合（0090）

- `fan-policy.yaml` の hash が変わるので、0090 の照合では、承認のときの設定と違うことになる。ただし導入先の authority の journal には昇格の event が
  1 つも無く（`journal_stage: shadow`・revision 0）、`fan-policy.yaml` の `authority_stage` も `shadow` なので、config の上限は掛からない
  （0090 §2.2「journal の stage が Baseline なら上限を掛けない」）。**この更新で authority の扱いは変わらない**
- 今後 Authority を上げるときの承認の証拠（`coldaisle-authority raise` が書く 4 つの hash）は、v15 の設定の hash で作ることになる。v14 の設定で
  作った承認・報告（いまは無い）は使えない
- RulePolicy の版が `rule-test-v1` から `rule-v1` に変わるので、Supervisor の Shadow 集計（`coldaisle-supervisor-shadow`）の `rule_policy_version` も
  更新の前後で分かれる。RL Supervisor の artifact は Registry に無く（production は空）、いま影響は無い

## 3. Consequences

### 良くなること

- 0193 と 0194 が導入先で効き、Regime がいまの基準で意味を持つ（0194 §2.2 の見込みで、`UNKNOWN` が 1 % 未満・静かなときの CPU active が 0.1 % 未満）。
  #288 の B0 / B1 の前提（RulePolicy の本番値・2 つの band）がそろう
- S の更新を、差分の確認と R3 で入れられる。T・R1・R2 をやり直さない
- 候補を作業用のフォルダで作って diff を見てから置くので、`/etc` の書き換えの誤りを止める前に見つけられる
- migration が無いので、戻すのは `/opt` と `fan-policy.yaml` の組だけで、DB の行を失わない

### 悪くなること・その緩和

| 悪くなること | 緩和 |
|---|---|
| R1・R2・T を実機でやり直さない | その経路のコード（unit・`safety_handoff.py`・`safety/`・`hardware/`・`loop.py`）は変わっていない（§2.1 (a)）。`control_daemon.py` の差分は推定器の引数 1 つ |
| fand を止めてから R3 が合格するまで約 2.5 時間、fand が常駐しない（R3 の間は動くが `enable` ではない） | 止まっている間は BIOS の制御（0167 §2.3）。R3 は常駐の運転とつなげてよい |
| 揺らぎの区間が更新と R3 の始めと終わりで途切れる（Dataset の揺らぎの時間が数時間減る） | R3 の 2 時間は apply のまま動く。途切れる時刻は #288 のコメントに残す |
| Regime の分布と Supervisor の出力が更新の時刻で変わり、Dataset・評価・Shadow 集計の regime の層の前後が同じ意味でなくなる | 更新の時刻を記録する（§2.4 の手順 7）。11 月の Dataset の regime の層の扱いは 0194 §3 のとおり本記録では決めない |
| `/etc` の `fan-policy.yaml` を書き換えるので、戻すときにコードと組で戻し忘れると全 zone Max で止まる | 戻す手順を組で書いた（§2.6）。`.pre0196` を残す |
| Regime の確認が不合格でも戻さない | Regime は Fan に効かない（§2.1 (a)）。戻すと 0193 / 0194 の効果も消え、原因の調べが遅れる |
| 約 3 時間（更新 15 分・R3 2 時間・C1〜C4 15 分）と、最初の 1 時間の見張り（人の作業は始めと終わりだけ） | R1 が無いので所有者の現地の立ち会いは要らない（R3 の負荷は普段の場所から始められる） |

## 4. 却下した代替案

| 案 | 却下の理由 |
|---|---|
| 0167 の F のとおり R1〜R3 をすべて行う | R1・R2 が見る経路（unit・起動の形・引き継ぎ）は変わっていない（§2.2）。§5 の 1 の (b) として残す |
| R も行わず、C1〜C4 と最初の 1 時間だけで済ませる | Regime が初期化されずに遷移する経路と RulePolicy の別の context を、負荷の下で一度も通さずに常駐へ戻すことになる。§5 の 1 の (c) として残す |
| 0193 を先に入れ、0194 の値は後で入れる | 0194 §5 の 10 で所有者が同じ再起動を選んだ。gap だけでは `SUSTAINED_CPU` に張り付く |
| R3 の間だけ揺らぎを `off` にする | 0188 は更新の確認と揺らぎの影響を分けるために off で始めたが、揺らぎの apply は既に運転で見ている。`/etc` の書き換えと再起動が 1 回ずつ増える。§5 の 4 の (b) として残す |
| `fan-policy.yaml` を YAML の読み書き（load → dump）で作り直す | コメントと anchor の形が変わり、diff が読めなくなる。文字列の塊の置き換えと、YAML として読み直した結果の照合を組み合わせる |
| DB の backup を取る | migration が無く、古いコードも更新の間の行を読める（§2.6）。0188 §4 と同じ |

## 5. 判断点（2026-12-09 に所有者がすべて推奨の案を選んだ）

| # | 判断 | 選択肢 | いつまでに | 状態 |
|---|---|---|---|---|
| 1 | やり直す確認 | **(推奨) S は差分の確認（§2.1）で足り、T は行わない。F として R3 だけ行い、R1・R2 は省く（§2.2）** / (b) 0167 の F のとおり R1〜R3（R1 は現地・R2 は OS の再起動） / (c) R も行わず、C1〜C4 と最初の 1 時間だけ | 更新の前 | 未決 |
| 2 | `<target>` | **(推奨) `1253f37` に固定する（閉包と候補の読み込みを確かめた版。本記録のマージなど文書だけの commit は入れなくても同じ）** / (b) 承認のときの main の HEAD（コードの差分が増えていれば区分と候補の確認をやり直す） | 更新の前 | 未決 |
| 3 | 最初の 1 時間の Regime の合格の条件 | **(推奨) `UNKNOWN` が 1 % 未満と、RulePolicy の版・band の対応を合格の条件にし、静かな tick の `idle` 90 % 以上・CPU active 1 % 以下は目安として示す（§2.5）** / (b) 目安も合格の条件にする / (c) 分布を示すだけで条件を置かない | 更新の前 | 未決 |
| 4 | R3 の間の揺らぎ | **(推奨) `apply` のまま（所有者の判断で apply を続ける。§2.2）** / (b) R3 の間だけ `off` にし、合格の後に `apply` へ戻す | 更新の前 | 未決 |
| 5 | 戻す条件 | **(推奨) R3・C1〜C4・最初の 1 時間の「揺らぎ」「安全の経路」のどれかが不合格なら、コードと `fan-policy.yaml` を組で戻す。Regime の確認だけの不合格では戻さない（§2.6）** / (b) Regime の確認の不合格でも戻す | 更新の前 | 未決 |
