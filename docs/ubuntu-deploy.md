# Ubuntu への移行と常駐化（#57 / S-09 / FR-102 / NFR-01）

開発用の Mac から、GPU サーバー（Ubuntu）の常駐運用へ移すための手順です。
テンプレートは `deploy/` にあります。決定の理由は決定記録
[`0069`](decisions/0069-ubuntu-deploy-templates.md) を見てください。

**`deploy/` の中身はテンプレートです。** ユーザー名 `coldaisle`、配置先
`/opt/coldaisle`、udev の VID / PID / シリアルは**仮の値**です。導入先で必要に
応じて書き換え、**書き換えた実機の値はリポジトリへコミットしません**
（AGENTS.md ルール10 / 決定記録 0021）。

| テンプレート | 役割 |
|---|---|
| `deploy/systemd/coldaisle-daemon.service` | 取り込みデーモン（シリアル）。`Restart=always` |
| `deploy/systemd/coldaisle-api.service` | 読み取り API とダッシュボード（`127.0.0.1:8000`）。`Restart=always` |
| `deploy/systemd/coldaisle-telemetry.service` | Internal Telemetry（NVML / hwmon / `/proc/stat`）。`Restart=always`。基板が無くても動く（決定記録 [`0117`](decisions/0117-telemetry-unit.md)） |
| `deploy/systemd/coldaisle-cpu-power.service` | CPU Package の電力（RAPL）を root で読み、1 s 平均・1 W 単位で渡す（4.1。決定記録 0122） |
| `deploy/systemd/coldaisle-gpu-fan.service` | GPU の Fan を GPU コアの温度の曲線で書く（fand の外。4.2。決定記録 0128）。**Fan に書くので所有者の承認の後に `enable`** |
| `deploy/systemd/coldaisle-rollup.service` / `.timer` | ロールアップと保持期間の適用。毎日 03:00 |
| `deploy/systemd/coldaisle-report.service` / `.timer` | 前日の日次レポート。毎朝 08:05（ロールアップのあと） |
| `deploy/udev/99-coldaisle-sensors.rules` | センサー基板に `/dev/server-sensors` の固定名を付ける |
| `deploy/systemd/coldaisle-fand.service` | 3系統 Fan 制御デーモン。**置くだけでは有効にならない。`enable` は決定記録 0161 §2.5 の手順の中で行う**（6 節） |
| `deploy/udev/99-coldaisle-hwmon.rules` | fand に、対象 zone の hwmon の `pwmN` / `pwmN_enable` だけの書き込み権限を渡す |

## まだ含めないもの

- **`coldaisle-fand`（3系統 Fan 制御）は、テンプレートを置くだけでは有効になりません。**
  unit の中身は決定記録 [`0080`](decisions/0080-fand-systemd-unit.md) で決めました。
  サービスとして `systemctl enable` するのは、0080 §2.10 の段階 5（systemd のある環境での
  kill・watchdog・正常停止の確認）と、0028 §2.9 の承認点 3 の後です
  （`docs/critical-safety.md`「統合と実機検証までサービスで Fan 制御を有効化しない」）。
  そこから `enable` までの順序は決定記録 [`0161`](decisions/0161-fand-enable-prerequisites.md) §2.5 の
  表です（`enable --now` は手順 8）。最初の導入先はこの順序を終えて `enable` 済みです
  （結果は `docs/fan-header-mapping.md` の「HEAD での確認」）。新しい導入先も同じ順序を一からたどります。
- **Learned worker（`coldaisle-learnd-mpc` / `coldaisle-learnd-supervisor`）も、テンプレートを置くだけで有効化しません**
  （6.8。決定記録 [`0115`](decisions/0115-learned-worker-units.md) §2.9）。
- `coldaisle-eventd`（書き込みソケット。決定記録 0045 未決 4）の unit も含めません。
- 日次 CSV（`coldaisle-rollup --export-day`）の自動実行は配線していません。
  対象日を毎回渡す必要があり、自動化の方法はまだ決めていません（手で実行はできます）。
  export は CSV の横に `sensors_YYYY-MM-DD.export.json`（manifest）と、隠しの lock ファイル
  `.sensors_YYYY-MM-DD.export.lock` を置き、DB の `csv_exports` に1行を足します（決定記録 0100 §2.1）。
  CSV を複写するときは manifest も一緒に複写してください。`config/retention.yaml` の `csv_timezone` と
  `csv_export_lock_timeout_s` が無いと export だけを拒否します（ロールアップは行う）。

---

## 1. 置き場所

| もの | 場所 |
|---|---|
| コード（`git clone` したもの）と `.venv` | `/opt/coldaisle` |
| DB・レポート・案件資料など実行時のデータ | `/var/lib/coldaisle`（`/opt/coldaisle/var` からリンクする） |
| 日次 CSV | `/var/lib/coldaisle/server_sensor_logs`（下の注記） |
| 秘匿情報（`.env.example` の変数） | `/etc/coldaisle/coldaisle.env`（任意） |
| Model Registry（Fan 制御の artifact。6.7） | `/var/lib/coldaisle-registry`（仮の名前） |
| ログ | journald（`journalctl -u coldaisle-daemon` など） |

`config/retention.yaml` の `csv_dir` は `~/server_sensor_logs` です。サービス用
ユーザーのホームを `/var/lib/coldaisle` にしておくと、設定を変えずに CSV も
`/var/lib/coldaisle` の下に入ります。

各 CLI の既定の出力先（`var/coldaisle.db` など。日次レポートはファイルに書かない。決定記録 0171 §2.4）は
作業ディレクトリ基準です。`/opt/coldaisle/var` を `/var/lib/coldaisle` へのリンクに
しておくと、**設定を変えずに**すべて `/var/lib/coldaisle` へ入ります。

## 2. 導入

```bash
# サービス用ユーザー（名前は仮の値。変えるなら unit の User= / Group= も揃える）
sudo useradd --system --home-dir /var/lib/coldaisle --shell /usr/sbin/nologin coldaisle
# シリアルを読むために dialout へ入れる（unit でも SupplementaryGroups=dialout を付けている）
sudo usermod -aG dialout coldaisle

# 手で試験するユーザーも dialout へ（ログインし直すと反映される）
sudo usermod -aG dialout "$USER"

# 2770（setgid）: coldaisle-fand も補助グループ coldaisle で DB を書く（決定記録 0080 §2.1。
# unit の StateDirectoryMode=2770 と同じ。どの unit の起動でもこの mode に戻る）
sudo install -d -o coldaisle -g coldaisle -m 2770 /var/lib/coldaisle
# コードと config/ は root の所有のまま置く（coldaisle からは読み取りだけ）
sudo git clone <このリポジトリの URL> /opt/coldaisle
sudo ln -s /var/lib/coldaisle /opt/coldaisle/var

# venv も root が作る。uv は sudo の PATH に無いことが多いので実体のパスを渡し、
# Python はシステムのもの（Ubuntu 24.04 の python3.12）を使う
cd /opt/coldaisle
sudo UV_PYTHON_DOWNLOADS=never "$(command -v uv)" sync --no-dev --python /usr/bin/python3.12

# uv が作るロック用の空ファイルを、誰でも書ける 0666 から 0644 へ下げる（下の注記。#217）
for f in /opt/coldaisle/.venv/.lock /opt/coldaisle-python/.lock; do
  if sudo test -e "$f"; then sudo chmod 0644 "$f"; fi
done
# 何も出ないこと（/opt/coldaisle-python が無い導入先では、その行のエラーは無視してよい）
sudo find /opt/coldaisle /opt/coldaisle-python -perm -o+w ! -type l
```

**uv は、venv の直下（`/opt/coldaisle/.venv/.lock`）と uv の管理する Python の置き場所の直下
（`/opt/coldaisle-python/.lock`）に、ロック用の空ファイルを `0666`（root の所有）で作ります。**
import には使われませんが、誰でも書ける場所を `/opt` に残さないため、上の `chmod 0644` で下げます
（残っていると 6.7 の手順 9 の 6 で「書ける」と出て C1 が不合格になります）。uv は venv を作り直したとき・
Python を入れ直したときにまた `0666` で作るので、**`/opt` の venv の同期・Python の導入のたびに**
（4 節の「コードを更新するとき」、6.9 の手順 1 を含む）上の `chmod` と `find` をやり直し、`find` が何も
出さないことを見ます。

**`/opt/coldaisle` を `coldaisle` の所有にしません。** 常駐する daemon / api が
乗っ取られても、コードや `config/`（`rules.yaml`・`safety.yaml`・`fan-policy.yaml`
など）を書き換えられないようにするためです。サービスが書くのは `var`
（= `/var/lib/coldaisle`。unit の `StateDirectory=`）だけです。
`config/calibration.json` や `memory/` を書く `coldaisle-calibrate --apply` /
`coldaisle-memory --apply` は、確認を経て**管理者が `sudo` で**実行します。

システムに Python 3.12 が無い場合は、uv の管理する Python を `/opt` 側に置きます
（`UV_PYTHON_INSTALL_DIR=/opt/coldaisle-python`）。サービス用ユーザーのホーム
（`/var/lib/coldaisle`。データの置き場所）の下へ Python を入れないためです。

**ただし `coldaisle-fand` の引き継ぎ実行部（`ExecStopPost=`）は、uv の管理する Python を使いません。**
venv と uv の置き場所が壊れていても Max を書けるよう、システムの `/usr/bin/python3` で動きます
（決定記録 0080 §2.5）。`/usr/bin/python3` が 3.12 より古い導入先では、fand の unit を置く前に
6.5 の確かめが通りません（3.9 以前では import の時点で落ち、異常終了の後に Max を書けません）。

秘匿情報を使う場合（通知の宛先など）。

```bash
sudo install -d -m 0750 -g coldaisle /etc/coldaisle
sudo install -m 0640 -g coldaisle /opt/coldaisle/.env.example /etc/coldaisle/coldaisle.env
sudoedit /etc/coldaisle/coldaisle.env
```

ローカル LLM が入るまでの間、Claude API を LLM の代わりに使う場合（決定記録 0143）は、
`docs/llm-setup.md` の「Claude API」の節の手順で同じファイルに書きます。

## 3. udev（固定デバイス名）

1. センサー基板を挿し、`/dev/ttyACM*` のどれになったかを確かめる
2. 値を調べる

   ```bash
   udevadm info --attribute-walk --name=/dev/ttyACM0 | grep -E 'idVendor|idProduct|serial'
   ```

3. テンプレートを置き、**導入先のファイルだけ**を実機の値に書き換える

   ```bash
   sudo cp /opt/coldaisle/deploy/udev/99-coldaisle-sensors.rules /etc/udev/rules.d/
   sudoedit /etc/udev/rules.d/99-coldaisle-sensors.rules
   sudo udevadm control --reload-rules && sudo udevadm trigger
   ls -l /dev/server-sensors
   ```

`coldaisle-daemon --source serial` はポートを省略すると自動検出し、
**`/dev/server-sensors` があれば最優先で使います**（FR-102）。無ければ従来どおり
`/dev/cu.usbmodem*` / `/dev/ttyACM*` を名前の順で選びます（決定記録 0023 §2.6）。
明示したいときは `--port /dev/server-sensors` を足します。

## 4. systemd

```bash
# coldaisle-fand.service はここでは置かない（6 節。置くだけで enable しない）
cd /opt/coldaisle/deploy/systemd
sudo cp coldaisle-daemon.service coldaisle-api.service coldaisle-telemetry.service \
        coldaisle-rollup.service coldaisle-rollup.timer \
        coldaisle-report.service coldaisle-report.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now coldaisle-daemon.service coldaisle-api.service coldaisle-telemetry.service
sudo systemctl enable --now coldaisle-rollup.timer coldaisle-report.timer
```

DB を開く unit はどれも `StateDirectoryMode=2770` と `UMask=0007` を持ちます。
新しく作る DB は `0660`（グループ `coldaisle`）になり、SQLite の `-wal` / `-shm` / `-journal` も
同じ mode で作られます（決定記録 0080 §2.1）。0069 のテンプレート（`0750`）で動かしてきた
導入先は、fand を起動する前に 6.4 の移行が要ります。

取り込み（`coldaisle-daemon` の serial / mock）は、DB の実体の path の隣に `<db>.ingest.lock` を作り、
DB ごとに取り込みを1つに限ります（決定記録 0099 §2.2 / 0102 §2.1）。lock ファイルも同じ mode で作られ、
消さずに残ります。symlink（`/opt/coldaisle/var` → `/var/lib/coldaisle` を含む）は実体の path に揃うので
構いません。hard link の別名がある DB では取り込みは起動しません。**DB ファイルだけを bind mount した別名は
検出できない**ので、DB をそのような形で配置しないでください（別名から起動した取り込みとは lock を共有できず、
較正の記録が壊れうる）。

タイマーの時刻は OS の時刻帯で解釈されます（`timedatectl` で確認）。
日境界は `Asia/Tokyo`（日次 CSV は `config/retention.yaml` の `csv_timezone`、レポートは
`config/report.yaml`）なので、
OS の時刻帯が異なるなら `OnCalendar=` を合わせてください。

`coldaisle-report.service` は `Wants=` + `After=coldaisle-rollup.service` を持ちます。
停止をまたいで両タイマーが起動直後に追いついても、report を起動すると rollup が先に
queue され、その完了を待ってから走ります。手で `systemctl start coldaisle-report.service`
を実行したときも、先に rollup が1回走ります。

確認。

```bash
systemctl status coldaisle-daemon coldaisle-api coldaisle-telemetry
systemctl list-timers 'coldaisle-*'
journalctl -u coldaisle-daemon -f
curl -s http://127.0.0.1:8000/api/v1/health
```

### 受入基準の確かめ方

- **OS を再起動して、監視が自動で戻ること。** `sudo reboot` のあと
  `systemctl status coldaisle-daemon` が `active (running)` で、ダッシュボードに
  新しいサンプルが届いている
- **USB の差し込み口を変えても名前が変わらないこと。** 別のポートへ挿し直し、
  `ls -l /dev/server-sensors` が引き続き存在し、デーモンが再接続する
  （抜線中もデーモンは落ちず、再接続を待ちます。決定記録 0023）
- **落ちても10秒以内に戻ること**（NFR-01）。`sudo systemctl kill coldaisle-daemon`
  のあと、`RestartSec=5` で再起動する

### コードを更新するとき（DB の migration）

DB の migration は、更新後に**最初にストアを開いたプロセス**が当てます（API の最初の要求、
`coldaisle-rollup` のタイマーなど）。書き手を動かしたまま更新すると、移行前のコードを
読み込んだままの書き手が新しいスキーマに書くことになります。そのため、更新は次の順で行います。

1. **DB に書くものをすべて止める。** 取り込み（`coldaisle-daemon`）・API・タイマーに加え、
   制御デーモン（`coldaisle-fand`）・`coldaisle-telemetry`・`coldaisle-eventd` を常駐させていれば
   それも止めます。DB を読むだけの `coldaisle-slackbot`（4.3）も、開くときに migration を当てうるので止めます
2. コードを更新し、`coldaisle-rollup` を1回だけ手で走らせて migration を当てる
3. 書き手とタイマーを起動し直す

```bash
sudo systemctl stop coldaisle-rollup.timer coldaisle-report.timer
sudo systemctl stop coldaisle-daemon coldaisle-api coldaisle-telemetry coldaisle-slackbot   # 常駐させている他の書き手も
# ここでコードを更新する（git pull と venv の同期。同期の後に 2 節の .lock の chmod と find もやり直す）
# unit が増えた版へ上げるときは、ここで置いて有効にする（下の注記。例は 0117 の telemetry）
sudo cp /opt/coldaisle/deploy/systemd/coldaisle-telemetry.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable coldaisle-telemetry.service
sudo systemctl start coldaisle-rollup.service        # migration を当てる（終わるまで待つ）
sudo systemctl start coldaisle-daemon coldaisle-api coldaisle-telemetry coldaisle-slackbot
sudo systemctl start coldaisle-rollup.timer coldaisle-report.timer
```

- **unit が増えた版へ上げるときは、`git pull` だけでは足りません。** `/etc/systemd/system/` へ
  置いて `daemon-reload` と `enable` をしないと、`start` が `Unit ... not found` で失敗し、
  次の起動でも動きません。`coldaisle-telemetry.service`（決定記録 0117）より前の版から上げるときは、
  最初の `stop` からこの unit を外してください（まだ置かれていないので止めるものがありません）。
  `coldaisle-slackbot.service`（4.3。決定記録 0168）を置いていない導入先では、`stop` と `start` の両方から外します
- **表を作り直す migration は、その間ほかの書き込みを止めます。** たとえば 0007（#106）は
  decision trace の表（保持期間いっぱい、最大30日分の JSON）を作り直し、1つの書き込み
  トランザクションで行います。その間は取り込みも制御の trace も書けません。書き手を止めて
  から当てるのはこのためでもあります
- 手順を守らずに移行前の制御デーモンが動き続けた場合でも、trace は黙って欠けません。
  `control_traces` は `seq` の無い INSERT を trigger で拒否するので、制御ループのログに
  trace の保存失敗として出ます。気付いたら制御デーモンを再起動してください

### 4.1 CPU Package の電力（coldaisle-cpu-power。決定記録 0122）

RAPL の `energy_uj` は root だけが読めます（PLATYPUS の対策）。読む権限は広げず、root・capability なしの
小さなサービスが 1 s の平均を 1 W に丸めた値だけを `/run/coldaisle-power/cpu-package.json`（グループ
`coldaisle` だけが読める `0640`）に書きます。標準ライブラリだけのソースをシステムの `/usr/bin/python3 -I -S`
で動かすので、venv に依存しません。Fan には書きません。

```bash
sudo cp /opt/coldaisle/deploy/systemd/coldaisle-cpu-power.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now coldaisle-cpu-power.service
# 1 s ごとに更新され、グループが coldaisle・0640 であることを見る
sudo ls -l /run/coldaisle-power/ && sudo cat /run/coldaisle-power/cpu-package.json
```

- 起動時は `name` が `package-0` の powercap zone がちょうど1つ見つかるまで 1 s ごとに探し直します（driver の読み込みを待つ）。
  60 s 待っても見つからなければ何も書かずに終了コード 2 で止まり、再起動しません
  （`journalctl -u coldaisle-cpu-power` に `cpu_power_zone_not_unique`）。見つかった後に読めなくなったら 1 で終わり、再起動します
- `coldaisle-telemetry` は `Wants=` / `After=` だけで参照します。このサービスが無くても止まっても telemetry は止まりません
- **値を DB に入れるのは、所有者の承認の後です。** リポジトリの `config/internal-telemetry.yaml` は無効のまま変えず
  （別の導入先で確認なしに有効にならないように。0122 §2.3）、導入先の写しで有効にします。
  有効にすると fand の telemetry の健全度と CPU Power の cooling floor が変わります（0122 §2.4）

  1. 値が RAPL の直接の読み取りと合うことを確かめる（アイドルと CPU の負荷の両方）
  2. 写しを置き、`cpu_power` だけを `enabled: true`、`confirmation` を `status: confirmed` と `basis`（確認した日と承認）にする

     ```bash
     sudo install -d -o root -g coldaisle -m 0750 /etc/coldaisle   # 2 節の秘匿情報を省いた導入先では、まだ無い
     sudo install -o root -g coldaisle -m 0640 /opt/coldaisle/config/internal-telemetry.yaml /etc/coldaisle/internal-telemetry.yaml
     sudoedit /etc/coldaisle/internal-telemetry.yaml
     ```

  3. 収集・API・ロールアップに写しを読ませる drop-in を置き、起動し直す

     ```bash
     sudo systemctl edit coldaisle-telemetry   # [Service] で ExecStart= を空にし、元の ExecStart に --config /etc/coldaisle/internal-telemetry.yaml を足す
     sudo systemctl edit coldaisle-api         # [Service] Environment=COLDAISLE_INTERNAL_TELEMETRY=/etc/coldaisle/internal-telemetry.yaml
     sudo systemctl edit coldaisle-rollup      # [Service] で ExecStart= を空にし、元の ExecStart に --internal-telemetry /etc/coldaisle/internal-telemetry.yaml を足す
     sudo systemctl restart coldaisle-telemetry coldaisle-api
     systemctl cat coldaisle-rollup | grep ExecStart   # 空の ExecStart= の後に --internal-telemetry 付きの1行だけがあること
     ```

     - **ロールアップの drop-in を省かない。** `coldaisle-rollup` は周期メトリクスの一覧を `--internal-telemetry` の設定から作り
       （`src/coldaisle/rollup_job.py`）、省くとリポジトリの写し（`cpu_power` は無効）を読みます。
       すると `power.cpu.package` が周期メトリクスに入らず、収集の止まった区間が1分ロールアップに欠測として残りません
       （生データの保持期間を過ぎると停止の跡が消える）。`coldaisle-rollup` は timer が起動する oneshot なので restart は要りません
     - 有効にした後に無効へ戻すときも、写しの `cpu_power` を戻すだけで、3つの drop-in はそのままでかまいません

  - **写しはリポジトリの更新に追従しません。** `/opt/coldaisle` を更新して `config/internal-telemetry.yaml` が変わったら
    （sensor の追加など）、写しにも同じ変更を当てます。`diff /opt/coldaisle/config/internal-telemetry.yaml /etc/coldaisle/internal-telemetry.yaml`
    で `cpu_power` の節だけが違うことを確かめます

### 4.2 GPU の Fan の曲線（coldaisle-gpu-fan。決定記録 0128 / 0130）

GPU の Fan は fand（Front / Rear / Top）の外で、root の小さなサービスが GPU コアの温度の曲線
（45 °C 30 % / 60 °C 40 % / 70 °C 50 % / 76 °C 60 % / 80 °C 75 % / 83 °C 以上 100 %。0130。`provisional`）で書きます。標準ライブラリだけのソースを
システムの `/usr/bin/python3 -I -S` で動かし、NVML は `ctypes` で呼びます。NVML の Fan の書き込みには `CAP_SYS_ADMIN` が
要るので、unit はそれだけを持ち、使える device を `/dev/nvidiactl` と `/dev/nvidia0` に絞ります。
`CAP_SYS_ADMIN` で保護を外せないよう、mount の系統の system call・カーネルの設定の書き込み・namespace の作成も拒みます。
曲線は `--gpu-name` の型番（`NVIDIA RTX PRO 6000 Blackwell Workstation Edition`）で確かめたもので、NVML の名前が違えば
何も書かずに終了コード 2 で止まります（`gpu_fan_model_mismatch`。GPU を交換したときは曲線を確かめ直し、決定記録と unit を直す）。

**Fan に書くので、所有者の承認の後に有効にします。**

```bash
sudo cp /opt/coldaisle/deploy/systemd/coldaisle-gpu-fan.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now coldaisle-gpu-fan.service
# 目標の回転が journal に出る。アイドルは 30 %（policy 1 = 手動）
journalctl -u coldaisle-gpu-fan -n 5 --no-pager
nvidia-smi --query-gpu=temperature.gpu,fan.speed --format=csv
```

- 止めたとき（`systemctl stop`）・落ちたとき・hang（`WatchdogSec=5s`）・NVML のエラーのときは、GPU 自身の既定の制御へ戻します。
  落ちたときは unit の `ExecStopPost=`（`--restore-default`）が戻します。hang（`kill -STOP` など）では、watchdog の 5 s と
  `TimeoutAbortSec=2s` の後に戻します。戻しの処理も `TimeoutStopSec=3s` で打ち切るので、hang から 10 s 以内に終わります
- 起動時は NVML の device がちょうど1つになるまで 1 s ごとに探し直し、60 s を過ぎたら何も書かずに終わります
  （`journalctl -u coldaisle-gpu-fan` に `gpu_fan_device_not_unique`）。device が 0 個なら終了コード 1 で、2 s 後に起動し直して
  また待ちます（driver の読み込みが遅いとき）。2 個以上なら終了コード 2 で止まり、再起動しません
- 回転は `coldaisle-telemetry` が `gpu.0.fan_speed` として集めます。fand・telemetry とは依存しません
- サービスが Fan を握っていないことは、`coldaisle-telemetry` が集める制御方式（`gpu.0.fan_policy`。手動なら 1）と
  回転から、取り込みのルールエンジンが warning で知らせます（`GPU_FAN_NOT_MANUAL` / `GPU_FAN_BELOW_CURVE`。
  決定記録 0131 / 0140。閾値は `config/rules.yaml`。`GPU_FAN_BELOW_CURVE` は 80 °C 以上で 70 % 未満）。日次レポートの「日の終わりに続いているアラート」にも毎日出ます。
  監視系は systemd も journal も読まないので、理由は `systemctl status coldaisle-gpu-fan` と
  `journalctl -u coldaisle-gpu-fan`（`gpu_fan_model_mismatch` など）で確かめます。
  導入したら、`coldaisle` ユーザーで `gpu.0.fan_policy` が `ok` で記録されること（missing なら判定されない）と、
  `systemctl stop coldaisle-gpu-fan` の数十秒後に warning が届き `start` で解除されることを確かめます（0131 §2.6。所有者の承認の後）
- 曲線を変えるときは、決定記録と所有者の承認を経て unit の `--curve` を変えます

### 4.3 Slack のメンションへの返答（coldaisle-slackbot。決定記録 0168）

Slack でボットにメンションすると（例: `@coldaisle いまの GPU の温度は？`）、読み取り専用のツール
（`get_latest` / `get_stats` / `list_alerts` / `describe_system`）で集計した値から LLM が答え、メンションのスレッドへ返します。

- **Socket Mode**（こちらから WebSocket で Slack へつなぐ）で受けるので、外から入る口は開けません（API の 127.0.0.1 の待ち受けも変えない）
- 答えるのは、許可リストのチャンネル**かつ**許可リストのユーザーのメンションだけです。どちらかが空なら誰にも答えません
  （起動時に `Slack の許可リストが空なので…` の警告が 1 度出ます）。リストの外・ボット・編集・DM には返事もしません
- 書き込み・実行のツールはありません。Fan・設定・アラートの状態は変わりません（AGENTS.md ルール 1・2）
- 回数の上限は `config/ai.yaml` の `slack_qa:`（1 日 100 回の LLM の呼び出し・1 ユーザー 1 分 3 質問・tool loop は 4 往復まで）。
  上限・LLM が使えないときは「いま AI が使えません。ダッシュボードで確かめてください。」の固定の文だけを返します
- ツールの結果に無い数値が答えに出ると、末尾に「※ ツールの結果に無い数値を含みます（未検証）」が付きます。ダッシュボードが正です
- 時刻と「昨日」の日の境界は `config/report.yaml` の `timezone`（日次レポートと同じ）で解きます。OS の時刻帯は使いません。
  読めなければ固定の文だけを返します
- 1 つの質問のツールの呼び出しは 1 応答 8 個・合計 16 個まで、`describe_system` のデバイスの欄（ID・ファームウェア・GPIO・ROM の末尾）は
  外へ出しません。Slack から長く何も届かないとき（`idle_reconnect_s`）や切断を求められたときは、新しい URL でつなぎ直します
- 質問・答えの本文と ID はログに出ません（長さ・ツールの名前・往復の数・所要時間だけ）
- 止めても監視・通知・制御は今のまま動きます（取り込み・API・fand・telemetry と依存しない）

**前提:** LLM が使えること（`docs/llm-setup.md`。Claude API なら `COLDAISLE_LLM_PROVIDER=anthropic` ほか）と、
[`notifications.md`](notifications.md) 1a の Bot トークン（`COLDAISLE_SLACK_BOT_TOKEN`）があること。

#### Slack のアプリの側（所有者が行う）

<https://api.slack.com/apps> で、1a で作ったアプリ（Bot トークンのアプリ）を開きます。

1. **Socket Mode** を開き、**Enable Socket Mode** を有効にする。App-Level Token の作成を求められたら、
   名前（例 `coldaisle-socket`）を付け、scope に `connections:write` だけを足して **Generate**。
   表示された **App-Level Token**（`xapp-…`）を控える（**チャットや Issue に貼らない**。あとで **Basic Information** の
   **App-Level Tokens** からも見られる）
2. **OAuth & Permissions** の **Bot Token Scopes** に `app_mentions:read` と `channels:history` を足す
   （非公開のチャンネルで使うなら `groups:history` も。`chat:write` は 1a で足してある。ほかは足さない。
   `channels:history` はメンションなしの投稿を受けるため。決定記録 0189 §2.1）
3. **Event Subscriptions** を開き、**Enable Events** を有効にする（Socket Mode なので Request URL は要らない）。
   **Subscribe to bot events** で **Add Bot User Event** から `app_mention` と `message.channels`（非公開のチャンネルなら
   `message.groups` も）を足し、**Save Changes**
4. 画面の上に出る **reinstall your app**（または **OAuth & Permissions** の **Reinstall to Workspace**）→ **許可する**。
   **Bot トークン（`xoxb-`）は変わらないことが多いですが、変わったら `COLDAISLE_SLACK_BOT_TOKEN` も置き直します**
5. 答えさせたいチャンネルに Bot を招く（`/invite @coldaisle`）。チャンネルの **ID**（`C` で始まる）と、
   答えてよい人の **メンバー ID**（プロフィールの **︙** → **メンバー ID をコピー**。`U` で始まる）を控える

#### 導入先へ置く

値はリポジトリにも、コマンドの引数（シェルの履歴・`ps` に残る）にも書きません。
**別のターミナル**で次を実行し、聞かれたら貼り付けて Enter を押します（トークンは画面に表示されません）。

```bash
sudo bash -c 'read -rsp "App-Level Token (xapp-...): " t; echo; printf "COLDAISLE_SLACK_APP_TOKEN=%s\n" "$t" >> /etc/coldaisle/coldaisle.env'
# 複数あればカンマ区切り（例: C0000000001,C0000000002）
sudo bash -c 'read -rp "答えるチャンネルの ID (C...): " c; printf "COLDAISLE_SLACK_QA_CHANNELS=%s\n" "$c" >> /etc/coldaisle/coldaisle.env'
sudo bash -c 'read -rp "答えてよいメンバーの ID (U...): " u; printf "COLDAISLE_SLACK_QA_USERS=%s\n" "$u" >> /etc/coldaisle/coldaisle.env'
sudo grep -o '^COLDAISLE_SLACK_[A-Z_]*=' /etc/coldaisle/coldaisle.env   # 変数名だけを一覧する（同じ名前が 2 行無いこと）
```

- 形の合わない ID が 1 つでもあると、その一覧は空として扱い、誰にも答えません（journal に `形の合わない値がある` の error）
- 2 つのトークンを取り違えると起動しません（App は `xapp-`、Bot は `xoxb-` で始まる）

#### unit を置いて起動する

```bash
sudo cp /opt/coldaisle/deploy/systemd/coldaisle-slackbot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now coldaisle-slackbot.service
journalctl -u coldaisle-slackbot -n 20 --no-pager   # 「Slack の Socket Mode につないだ」が出れば良い
```

許可したチャンネルで、許可したユーザーから `いまの GPU の温度は？` と送り（メンションは要らない。決定記録 0189）、
スレッドに答えが付くことを確かめます（1 回ぶんの上限を使う）。続けて同じスレッドで `ファンは？` と送ると、前のやり取りを
踏まえて答えます（直前の 3 往復。ボットを再起動すると忘れる）。**許可したチャンネルの発言には、独り言にも答えます**
（専用のチャンネルで使う）。journal には `Slack のメンションに返した` の行に `tools`・`round_trips`・`elapsed_ms` が出ます。

| ログ | 意味 |
|---|---|
| `Slack のトークンが足りないので起動しない` / `形が違うので起動しない` | env の 2 つのトークン。終了コード 2 で、起動し直さない（直したら `systemctl restart`） |
| `config/ai.yaml に slack_qa: が無いので起動しない` | 設定の塊が無い。終了コード 2 |
| `config/ai.yaml を読めないので起動しない` | ファイルが無い・YAML が壊れている・値が不正（`error` は例外の型の名前だけ）。終了コード 2 |
| `Slack の auth.test に失敗した` | Bot トークンの誤り・失効か、ネットワーク。5 s ごとに起動し直す |
| `Socket Mode の URL を得られなかった` の `invalid_auth` / `not_allowed_token_type` | App-Level Token の誤りか、Socket Mode が無効（1.） |
| `LLM へ渡さない一覧が不正なので、メンションに答えない` | `config/report.yaml` が読めない。固定の文だけを返す（0131 §2.4a） |
| `Slack へ答えを返せなかった` の `not_in_channel` / `missing_scope` | Bot をチャンネルに招いていない（5.）・scope の不足（2.。足したら Reinstall） |
| 何も起きない | 許可リストに当たっていない・Event Subscriptions の `app_mention` が無い（3.）・Reinstall をしていない（4.） |
| メンションには答えるが、メンションなしには答えない | `message.channels`（3.）か `channels:history`（2.）が無い・Reinstall をしていない（4.） |

止めるときは `sudo systemctl disable --now coldaisle-slackbot.service`。トークンを無効にするときは、Slack のアプリの
**Basic Information** で App-Level Token を **Revoke** し、env から `COLDAISLE_SLACK_APP_TOKEN` の行を消します。

### 4.4 連続運転テスト（soak）の RSS の採取（#47。決定記録 0173）

受入基準「デーモンの RSS が 24 時間で増加傾向を示さない」は DB に記録の経路が無いので、導入先で**一時的に**採取した CSV を
`coldaisle-soak-report --rss-csv` に渡して判定します。常駐の unit・取り込みのコード・DB には何も足しません。

- 採取は `deploy/soak/rss-sample.sh`。1 回の起動で、unit ごとに 1 行（`/proc/<MainPID>/status` の `RssAnon` / `VmRSS` / `RssFile` と
  cgroup の `memory.current` / `memory.stat` の `anon` / `file`）を CSV に追記して終わります。**読むだけなので sudo は要りません**
- 判定に使うのは取り込み（`coldaisle-daemon`）の `RssAnon` だけです。fand・telemetry・api・slackbot の行は参考として表に出るだけです
- 閾値は `config/soak.yaml` の `rss:`（暖機 2 時間を除いた 22 時間で、傾き ≤ 256 KiB/h かつ 最大−最小 ≤ 16 MiB）。
  **測る前に決めた値で、測った後に動かしません**
- 期間中に取り込みの MainPID が変わると「取り込みのプロセスの再起動」が不合格になります（受入基準「意図しない再起動 0 回」）

**測る条件**（0173 §2.6）: fand・telemetry・api・slackbot・report / rollup の timer が普段どおり動いている状態で測ります。
負荷の試験とは重ねません。期間中は `/opt/coldaisle` の更新・`coldaisle-daemon` の再起動・基板の送信周期の変更・基板の抜き差しをしません。
OS が再起動すると一時的な timer は消えるので、そのときは最初からやり直します。

#### 始める

採取のスクリプトを作業用のディレクトリへ写してから使います（期間中にリポジトリを更新しても、動いているものが変わらないように）。
CSV もリポジトリの外に置きます（`docs/` に置かない。決定記録 0017 §2.4 と同じ）。

```bash
mkdir -p ~/coldaisle-soak
install -m 0755 /opt/coldaisle/deploy/soak/rss-sample.sh ~/coldaisle-soak/   # この版を含むリポジトリの写しからでもよい
# ログアウトしても user の timer が止まらないこと（Linger=yes）。no なら enable-linger を所有者の判断で行う
loginctl show-user "$USER" -p Linger
# 1 回だけ手で動かし、取り込みの行に PID と rss_anon_kb が入ることを見る（確かめたら消す）
~/coldaisle-soak/rss-sample.sh ~/coldaisle-soak/check.csv && cat ~/coldaisle-soak/check.csv && rm ~/coldaisle-soak/check.csv
# 1 分ごとの一時的な timer。AccuracySec を詰めないと、既定（1 分）の揺れで間隔が延びる
csv=~/coldaisle-soak/rss-$(date +%Y%m%d).csv
systemd-run --user --unit=coldaisle-rss-sample \
  --on-active=1s --on-unit-active=60s --timer-property=AccuracySec=1s \
  "$HOME/coldaisle-soak/rss-sample.sh" "$csv"
echo "$csv"   # 判定のときに使うので控える
```

timer を始めてから数分のうちの、きりのよい時刻を soak の始まり（`--start`）として控えます。
期間の始まりより前から採取していれば、暖機の除外は期間の始まりから数えます。

#### 途中で確かめる

```bash
systemctl --user list-timers 'coldaisle-rss-sample*'   # NEXT が 1 分以内であること
tail -n 6 "$csv"                                         # 直近の行（unit ごとに 1 行）
systemctl --user status coldaisle-rss-sample.service    # 失敗していないこと
```

#### 止めて判定する（始まりから 24 時間の後）

```bash
systemctl --user stop coldaisle-rss-sample.timer
# 欠測率・デバイス再起動も同じ 24 時間で確かめ直す（T1 の結果に頼らない）
# DB を直接読めないときは、期間の後に取った DB の写しを --db に渡す（集計は DB を書き換えない）
uv run coldaisle-soak-report --db /var/lib/coldaisle/coldaisle.db --start <始まり> --rss-csv "$csv" --print markdown
# 参考（判定に使わない）: 同じ期間のシリアルの再接続回数
journalctl -u coldaisle-daemon --since "<始まり>" --until "<始まり + 24 時間>" --no-pager | grep -c 'シリアルが切れた'
```

- `判定（総合）` が**合格**なら、結果を人が確かめ、`docs/soak-test-YYYY-MM-DD.md` に要約（判定の表・傾き・範囲・MainPID・参考の unit の値）を書きます
- RSS が**判定不能**（行の欠け・10 分を超える隙間・MainPID の入れ替わり）なら測り直します。
  **不合格はリークの断定ではありません。** #47 を閉じず、48 時間で測り直すか `tracemalloc` で調べます（別の Issue）
- CSV と `var/soak/` の出力は生の記録なのでコミットしません

## 5. Mac からのデータ移行

1. **Mac 側で DB に書くプロセスをすべて止める。** 取り込み（`coldaisle-daemon`）だけでなく、
   `coldaisle-telemetry`（周期メトリクス）・`coldaisle-eventd`（イベント）・
   `coldaisle-fand`（decision trace）・`coldaisle-rollup` / `coldaisle-report` も同じ DB に書きます。
   launchd などで常駐・定期実行させているなら、移行が終わるまで止めたままにします。
   動いたままバックアップすると、スナップショットのあとに書かれた行が移行先に入りません
2. **SQLite のオンラインバックアップで1ファイルに書き出す。** `var/coldaisle.db` を
   `cp` / `rsync` で直接運ぶのは避けます。WAL モードでは確定済みの書き込みが
   `-wal` に残っていることがあり、`PRAGMA wal_checkpoint(TRUNCATE);` も
   API やダッシュボードなどの読み手が DB を開いている間は `busy` を返して
   途中で止まるためです。`.backup` は読み手が残っていても整合した1ファイルを作ります

   ```bash
   sqlite3 var/coldaisle.db ".backup /tmp/coldaisle-migrate.db"
   sqlite3 /tmp/coldaisle-migrate.db 'PRAGMA integrity_check;'   # ok と出ること
   ```

   `-wal` / `-shm` を伴わない `/tmp/coldaisle-migrate.db` だけを運びます。
   `.backup` を使わずに元のファイルを運ぶ場合は、Mac 側の読み手（API・ダッシュボード・
   `sqlite3` のシェルなど）も**すべて**止めてから
   `sqlite3 var/coldaisle.db 'PRAGMA wal_checkpoint(TRUNCATE);'` を実行し、
   結果の1列目（busy）が `0`（`0|0|0` のように出る）であることを確かめます。
   `1` のときは読み手が残っています。止め切れない場合は `coldaisle.db` と
   `-wal`（あれば `-shm` も）を**組で**同じディレクトリへ運び、そこで
   `sqlite3 coldaisle.db ".backup /tmp/coldaisle-migrate.db"` を実行して1ファイルにしてから
   手順 3 へ進みます
3. **Ubuntu 側に置く。** DB に触るものを全部止めてから置き、所有者を揃えます。
   デーモンと API のほか、ロールアップと日次レポートのタイマーも止めます
   （置き換えの途中で起動して古い DB や書きかけの DB を開かないように）。
   前の DB の `-wal` / `-shm` が残っていると新しい DB に誤って重なるため、消してから置きます

   ```bash
   sudo systemctl stop coldaisle-rollup.timer coldaisle-report.timer
   sudo systemctl stop coldaisle-rollup.service coldaisle-report.service \
        coldaisle-daemon coldaisle-api coldaisle-telemetry coldaisle-slackbot
   rsync -av <mac>:/tmp/coldaisle-migrate.db /tmp/coldaisle.db
   sudo rm -f /var/lib/coldaisle/coldaisle.db-wal /var/lib/coldaisle/coldaisle.db-shm
   # 0660: coldaisle-fand も補助グループで書く（決定記録 0080 §2.1。0640 では fand が書けない）
   sudo install -o coldaisle -g coldaisle -m 0660 /tmp/coldaisle.db /var/lib/coldaisle/coldaisle.db
   sudo systemctl start coldaisle-daemon coldaisle-api coldaisle-telemetry coldaisle-slackbot
   sudo systemctl start coldaisle-rollup.timer coldaisle-report.timer
   ```

   タイマーは置き換えが済んでから戻します。手順 5 の再生を続けて行うなら、
   デーモンとタイマーは再生が終わってから起動しても構いません

4. **日次 CSV を運ぶ。** Mac の `~/server_sensor_logs/` を
   `/var/lib/coldaisle/server_sensor_logs/` へコピーし、所有者を `coldaisle` にします
5. **DB に無い古い CSV があれば、再生して取り込む**（決定記録 0010）

   ```bash
   cd /opt/coldaisle
   sudo -u coldaisle .venv/bin/coldaisle-daemon --source replay \
        --csv /var/lib/coldaisle/server_sensor_logs --bulk \
        --db /var/lib/coldaisle/coldaisle.db
   ```

   取り込みデーモン（シリアル）と同じ DB へ同時に書いてよいかは試していません。
   再生の間は `coldaisle-daemon.service` を止めておくのが安全です
6. **較正値と運用メモリ。** `config/calibration.json` と `memory/` をリポジトリで
   管理しているなら、`sudo git -C /opt/coldaisle pull` で揃います。手元だけで変えたものがあれば Mac から
   コピーします
7. 移行後に1回 `sudo systemctl start coldaisle-rollup.service` を実行し、
   `journalctl -u coldaisle-rollup` でロールアップが通ることを確かめます

## 6. coldaisle-fand（Fan 制御）の unit

決定の理由は決定記録 [`0080`](decisions/0080-fand-systemd-unit.md) と、authority の journal の置き場所・
承認者のグループについては [`0086`](decisions/0086-authority-approver-uid.md) §2.2 / §2.7 を見てください。
ここに書く名前（ユーザー `coldaisle-fan`・グループ `coldaisle-admin` / `coldaisle-authority`・
`/etc/coldaisle/` の下の置き場所・`/var/lib/coldaisle-authority`）は**すべて仮の値**です。
変えるなら unit・udev ルール・`control-admin.yaml` を揃えます。
**実機のユーザー名・ホスト名・path・driver 名・channel 番号はコミットしません**（AGENTS.md ルール10）。

> **この節の手順で `systemctl enable` も `systemctl start` もしません。** 有効化は 0080 §2.10 の
> 段階 5 と、0028 §2.9 の承認点 3 の後で、順序は決定記録 [`0161`](decisions/0161-fand-enable-prerequisites.md) §2.5 の
> 表のとおりです。テンプレートを置いただけでは Fan 制御は有効になりません。

> **fand の状態の通知（決定記録 [`0148`](decisions/0148-fand-state-alert.md)）。** 取り込み（`coldaisle-daemon`）が
> fand の decision trace の最後の 1 行を読み、`EMERGENCY`（重大・即時）・`DEGRADED` の 120 s の継続（警告）・
> trace の 60 s の途絶（警告）を Slack へ送ります（値は `config/rules.yaml`）。DB に trace が 1 行も無いうちは鳴りません。
> **途絶の警告（`fand_trace_silent`）は出荷では無効です**（0148 §5 の 2）。fand を常駐させる前は trace が途絶えるのが
> 正常だからです。EMERGENCY と DEGRADED は最初から有効です。fand を `enable` するときに、6.5 の最後の手順で有効にします。
> enable の後に fand を意図して止めておくときは、途絶の警告が 1 回届きます。止めている間は
> `config/rules.yaml` の `fand_trace_silent.enabled` を false に戻して `coldaisle-daemon` を再起動すると鳴りません
> （fand を動かし直すときに true にして再起動します）。

### 6.1 ユーザーとグループ

```bash
# fand 専用のユーザーと主グループ。coldaisle（API / 取り込み）と同じ uid にも root にもしない
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin coldaisle-fan
# 管理ソケットのグループ。入れるのは fand と操作する人だけ（coldaisle と AI 層のユーザーは入れない）
sudo groupadd --system coldaisle-admin
sudo usermod -aG coldaisle-admin coldaisle-fan
sudo usermod -aG coldaisle-admin <操作する人のユーザー名>

# Authority の昇格・rollback を行う人のグループ（決定記録 0086 §2.2）。入れるのは昇格を任せる人だけ
# （coldaisle と AI 層のユーザーは入れない）
sudo groupadd --system coldaisle-authority
# ログインし直すと反映される（いま開いている shell には新しいグループが付かない）
sudo usermod -aG coldaisle-authority <昇格を行う人のユーザー名>
# authority.json の置き場所。所有者 coldaisle-fan・グループ coldaisle-authority・2770（setgid）。
# systemd の StateDirectory= にはしない（グループが coldaisle-fan へ付け替えられる）ので、ここで作る
sudo install -d -o coldaisle-fan -g coldaisle-authority -m 2770 /var/lib/coldaisle-authority
```

- `coldaisle-fan` を **`coldaisle` グループには入れません。** DB を書く `coldaisle` は unit の
  `SupplementaryGroups=` だけで与えます。アカウントに入れると、unit の外でも DB を書けてしまいます
- `coldaisle-admin` への所属は、管理ソケットのグループを付け替えるために要ります
  （非 root のプロセスは自分の属するグループにしか付け替えられない）。同じ uid の接続は
  `allow_same_user: false` のもとで拒否されます（0080 §2.10 の段階 0）
- `coldaisle-fan` を **`coldaisle-authority` グループにも入れません。** fand が人の書いた `0660` の
  `authority.json` と lock を読み書きするための所属は、unit の `SupplementaryGroups=` だけで与えます
  （`coldaisle` と同じ考え方。アカウントに入れると unit の外でも journal を書けてしまいます）
- 昇格と、fand が止まっているときの rollback は `coldaisle-authority raise` / `rollback`
  （0086 §2.10 の段階 3b。#92）で行います。使い方・終了コードは `docs/authority-rollout.md`。
  承認者が制御設定を読み、Model Registry の lock を取るための権限は 6.7（決定記録 0104 / 0105）で与えます。
  **本番での `raise` は、6.7 の手順 9（実機での確認。0104 の段階 C）が導入先で通るまで使えません（#217）。**
  6.7 の手順の外で個別に権限を足して回避しないでください。
  `rollback` は authority のディレクトリだけを使うので、この手順のままで使えます
- グループへの所属は、`usermod` の後に**ログインし直してから**効きます（`dialout` と同じ）。
  いまの shell のまま CLI を実行すると `2770` のディレクトリへ入れず、権限の error で止まります。
  `id -nG` に `coldaisle-authority` が出ることを確かめてから使います
- **承認者は自分の uid のまま** `coldaisle-authority raise` / `rollback` を実行します（`sudo` も
  `sudo -u coldaisle-fan` も使いません）。記録される承認者は実行した人の `uid.<数値>` です
  （0086 §2.1）。root と fand のユーザー（= `/var/lib/coldaisle-authority` の所有者）の昇格は拒まれます
  （0086 §2.3。rollback は誰でも通ります）
- 本番の `raise` は、root の所有の venv の interpreter を隔離モードで起動する形
  （`/opt/coldaisle/.venv/bin/python -I -m coldaisle.authority_cli raise ...`）で実行します。`uv run` と
  console script（`.venv/bin/coldaisle-authority`）は本番の `raise` に使いません（6.7 の手順 6。決定記録 0134 §2.2）
- `/var/lib/coldaisle-authority` は **setgid（`2770`）が要ります。** 人が書いたファイルのグループが
  `coldaisle-authority` になり、fand が読み書きできるためです。CLI は書く前にディレクトリが
  「ディレクトリ・other に権限が無い・setgid 付き」であることを確かめ、違えば書かずに止まります。
  CLI はこのディレクトリを作りません（無ければ error。0086 §2.4）
- unit の `ReadWritePaths=` がこのディレクトリを指すので、**作る前に fand の unit を起動すると、
  起動の段階で失敗します**（制御は取りません）

### 6.2 設定の置き場所（root 所有）

制御の4ファイル（`fan-hardware.yaml` / `safety.yaml` / `fan-policy.yaml` / `air-balance.yaml`。
[`docs/control-config.md`](control-config.md)）と管理ソケットの設定は **root の所有**にし、fand 自身が
`safety.yaml` を緩められないようにします。

```bash
sudo install -d -o root -g coldaisle-fan -m 0750 /etc/coldaisle/control-config
# 4ファイルを置く（中身は docs/control-config.md。実運用のものをリポジトリに置かない）
sudo install -o root -g coldaisle-fan -m 0640 <用意した4ファイル> /etc/coldaisle/control-config/
sudo install -o root -g coldaisle-fan -m 0640 /opt/coldaisle/config/control-admin.yaml \
     /etc/coldaisle/control-admin.yaml
sudoedit /etc/coldaisle/control-admin.yaml
```

`fan-hardware.yaml` は schema version 2 です（決定記録 0118 §2.1。形と移行は
[`docs/control-config.md`](control-config.md)「Control Config v15」）。Fan の label を持たない driver
（導入先の `nct6799`）は `label: null` と明示し、`tach_attribute` の番号を `pwm_attribute` と揃えます。
driver と channel は [`docs/fan-header-mapping.md`](fan-header-mapping.md) で調べた値を、導入先のファイルにだけ書きます。

```yaml
schema_version: 2
zones:
  front:
    driver: nct6799
    label: null              # 省略は不可（null は「Fan の label を持たない」という宣言）
    pwm_attribute: pwm6
    tach_attribute: fan6_input
    enable_attribute: pwm6_enable
    profile: ...
```

`label: null` の header は、hwmon の `name` が driver に一致する device がちょうど1つのときだけ特定できます。
同じ driver 名のチップが2つある機械では制御を取りません（終了コード 2）。

`/etc/coldaisle/control-admin.yaml` では次の2つを変えます。

- **`socket.path` を `/run/coldaisle/` の下にする**（例: `/run/coldaisle/fand-admin.sock`）。
  リポジトリの `config/control-admin.yaml` は開発用の相対 path（`var/run/...`）です。
  `/run/coldaisle` は fand の unit の `RuntimeDirectory=`（`0711`）で、引き継ぎ記録
  `/run/coldaisle/fan-handoff.json` と同じ場所です。`/var/run` はリンクなので使いません
  （親までのリンクを拒否します）
- `socket.group` を 6.1 で作ったグループ名にする（unit の `SupplementaryGroups=` と同じ名前）

fand の unit は Learned worker の経路の設定 `/etc/coldaisle/learned-channel.yaml` と Model Registry
`/var/lib/coldaisle-registry`・較正ファイル `/opt/coldaisle/config/calibration.json` を常に渡します（決定記録 0115 §2.3）。
Learned を配備しない導入先でも、読めなければ Learned を使わないだけで運転は変わりません（起動時にログが出ます）。
設定の置き場所・ソケットのディレクトリ・worker の unit は 6.8 です。

`/etc/coldaisle` は 2 節で `root:coldaisle`・`0750` にしてあります。fand は補助グループ
`coldaisle` でたどります。承認者には 6.7 で POSIX ACL の読み取りだけを足します（所有者・グループ・mode は
この節のまま変えません）。

**unit の `WatchdogSec=` は `safety.yaml` の `watchdog_timeout_ms` と同じ値にします。**
テンプレートの `5s` は試験の fixture と同じ仮の値です。unit の側が長いと fand は終了コード 4 で
制御を取らず、再起動もしません（0080 §2.3 / §2.4）。

### 6.3 hwmon の書き込み権限（udev）とドライバ

```bash
# hwmon のドライバは起動時に読み込む（fand は ProtectKernelModules=yes で読み込めない）
echo '<ドライバ名>' | sudo tee /etc/modules-load.d/coldaisle-hwmon.conf

sudo cp /opt/coldaisle/deploy/udev/99-coldaisle-hwmon.rules /etc/udev/rules.d/
# 導入先のファイルだけを、docs/fan-header-mapping.md で調べた driver 名と各 zone の pwmN に書き換える
sudoedit /etc/udev/rules.d/99-coldaisle-hwmon.rules
sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=hwmon
# 対象の pwmN / pwmN_enable だけが coldaisle-fan・0664 になったことを見る
ls -l /sys/class/hwmon/hwmon*/pwm*
```

hwmon には `/dev` のノードが無いので、udev の `GROUP=` / `MODE=` は効きません。テンプレートは
`RUN+=` の `chgrp` / `chmod` で sysfs の属性を直接変えます（0080 §2.6）。

### 6.4 既存の導入先の移行（fand を起動する前に1回）

0069 のテンプレート（`StateDirectoryMode=0750`）や、以前の手順（`install ... -m 0640`）で置いた DB は
`0640` のままで、補助グループで `coldaisle` を持つだけの fand は書けません。unit の変更は
ディレクトリの mode しか変えず、`UMask` はこれから作るファイルにしか効かないためです。
**新規の導入でも、手順の途中で DB を置いたなら同じことを行います。**

1. DB に触る unit とタイマーを全部止めます（動いたままだと `-wal` / `-shm` が古い mode で作り直されます）

   ```bash
   sudo systemctl stop coldaisle-rollup.timer coldaisle-report.timer
   sudo systemctl stop coldaisle-rollup.service coldaisle-report.service \
        coldaisle-daemon coldaisle-api coldaisle-telemetry coldaisle-slackbot
   ```

2. 新しい unit（`StateDirectoryMode=2770`・`UMask=0007`）を置きます（4 節の `cp`）

   ```bash
   sudo systemctl daemon-reload
   ```

3. ディレクトリを `2770`・グループ `coldaisle` にし、DB と、あれば `-wal` / `-shm` / `-journal` を
   **すべて**グループ `coldaisle`・`0660` にします。`-shm` だけ `0640` で残ると fand は WAL の索引を
   開けません。setgid はこれから作るファイルの gid にしか効かないので、既存のファイルの gid も揃えます

   ```bash
   sudo chgrp coldaisle /var/lib/coldaisle
   sudo chmod 2770 /var/lib/coldaisle
   for f in /var/lib/coldaisle/coldaisle.db /var/lib/coldaisle/coldaisle.db-wal \
            /var/lib/coldaisle/coldaisle.db-shm /var/lib/coldaisle/coldaisle.db-journal; do
     # ディレクトリは coldaisle グループ以外から中を見られないので、存在の確認も sudo で行う
     if sudo test -e "$f"; then sudo chgrp coldaisle "$f" && sudo chmod 0660 "$f"; fi
   done
   ```

4. 確かめます。所有者・グループ・mode を一覧し、**unit と同じ主グループ・補助グループで**実際に書けることを
   見ます。fand が `coldaisle` グループを得るのは unit の `SupplementaryGroups=` からなので、
   `sudo -u coldaisle-fan` では確かめられません（アカウントのグループ一覧で動くため、
   実際の fand は書けるのに確かめだけが落ちます）。一時的な unit で同じグループを渡します。
   判定は `test -w` ではなく実際に開く操作で行います（決定記録 0134 §2.4。`test` の答えは実装で変わり、
   補助グループで書けるファイルを外部コマンドの `test -w` が「書けない」と報告した例があります）。
   ファイルは `: >>`（追記で開くだけで中身は変わりません）、ディレクトリは推測できない名前の目印を
   `mktemp` で排他的に作って消すことで見ます（決定記録 0141 §2.5）

   ```bash
   d=/var/lib/coldaisle
   sudo stat -c '%A %U:%G %n' "$d"
   sudo systemd-run --pipe --wait --quiet \
        -p User=coldaisle-fan -p Group=coldaisle-fan \
        -p "SupplementaryGroups=coldaisle coldaisle-admin coldaisle-authority" \
        sh -c 't=$(mktemp -p "$1" .probe-XXXXXXXX) && rm -- "$t"' _ "$d" || echo "書けない: $d"
   for f in "$d"/coldaisle.db "$d"/coldaisle.db-wal "$d"/coldaisle.db-shm "$d"/coldaisle.db-journal; do
     # 無いファイルを : >> で開くと作ってしまうので、在るものだけを見る（unit は手順 1 で止めてある）
     sudo test -e "$f" || continue
     sudo stat -c '%A %U:%G %n' "$f"
     sudo systemd-run --pipe --wait --quiet \
          -p User=coldaisle-fan -p Group=coldaisle-fan \
          -p "SupplementaryGroups=coldaisle coldaisle-admin coldaisle-authority" \
          sh -c ': >> "$1"' _ "$f" || echo "書けない: $f"
   done
   ```

   `systemd-run` は終了コードを返します。**1つでも「書けない」が出たら fand を起動しません。**
   ディレクトリは `drwxrws---`（`2770`）、ファイルは `-rw-rw----`（`0660`）・グループ `coldaisle` であること

5. 既存の unit とタイマーを戻し、取り込みが書き続けていること（`-wal` / `-shm` が作り直されても
   グループ `coldaisle`・`0660` であること）をもう一度 `stat` で見ます

   ```bash
   sudo systemctl start coldaisle-daemon coldaisle-api coldaisle-telemetry coldaisle-slackbot
   sudo systemctl start coldaisle-rollup.timer coldaisle-report.timer
   sudo sh -c "stat -c '%A %U:%G %n' /var/lib/coldaisle/coldaisle.db*"
   ```

移行を忘れても、fand は制御を取らずに起動時に `db_not_writable` を報告して終わります
（BIOS の制御のまま。終了コード 5 で再起動を繰り返します）。

### 6.5 unit を置いて検証する（`enable` しない）

```bash
sudo cp /opt/coldaisle/deploy/systemd/coldaisle-fand.service /etc/systemd/system/
sudoedit /etc/systemd/system/coldaisle-fand.service   # WatchdogSec= を safety.yaml に揃える（6.2）
sudo systemctl daemon-reload
# 実行ファイル・ExecStopPost・設定の構文を確かめる
sudo systemd-analyze verify /etc/systemd/system/coldaisle-fand.service
# 引き継ぎ実行部が導入先のシステムの Python で動くことを確かめる（unit の ExecStopPost= と同じ形）
/usr/bin/python3 --version
sudo /usr/bin/python3 -I -S /opt/coldaisle/src/coldaisle/safety_handoff.py; echo "exit=$?"
```

- `systemd-analyze verify` は CI に無いので（`tests/test_deploy_templates.py` は静的な試験だけ）、
  **導入先で人が走らせます。** 何も出なければ通っています。特に
  `... is not executable` が出ないこと（`ExecStart=` の `/opt/coldaisle/.venv/bin/python` と
  `ExecStopPost=` の `/usr/bin/python3` が実在すること）を確かめます。出たまま起動すると fand は
  `READY=1` に届かず、deadman も tach の監視も動きません
- unit の `ExecStart=` は root の所有の venv の interpreter を **`-I -m`** で起動します
  （`/opt/coldaisle/.venv/bin/python -I -m coldaisle.control_daemon ...`。決定記録 [`0157`](decisions/0157-hint-runtime-launch-form.md) §2.1。
  6.7 の `raise` と同じ形）。console script（`.venv/bin/coldaisle-fand`）は `PYTHONPATH` などの環境変数を読み、
  `sys.path` の先頭に script のディレクトリが入るので、**本番の unit と手順では使いません**（開発と手の試験のために残します）。
  `-I -m` で起動した fand は、プロセス名が `python` になります（journal の識別は `SyslogIdentifier=` のまま）。
  手で起動して試すときも unit と同じ形にします（`uv run coldaisle-fand` は開発用です）。
  以前のテンプレート（console script の `ExecStart=`）を置いた導入先は 6.9 で切り替えます
- 引き継ぎ実行部（`ExecStopPost=`）は venv を使わず、システムの `/usr/bin/python3` で
  `/opt/coldaisle/src/coldaisle/safety_handoff.py` を引数なしで実行します。`/opt/coldaisle` は
  root の所有のままにします（fand のユーザーが書き換えられないように）
- 上の `safety_handoff.py` の実行は、`/usr/bin/python3` が **3.12 以上**（`pyproject.toml` の
  `requires-python` と同じ）で、`"record_found":false` と `exit=0` が出れば通っています。fand を
  まだ起動していないので引き継ぎ記録（`/run/coldaisle/fan-handoff.json`）は無く、何も書きません
  （記録が残っていれば Max（`pwmN_enable=0`。拒否されて manual のときだけ `pwmN=255`）を書きます。
  冷却を弱める方向には書きません。決定記録 0118 §2.3）。
  **3.12 より古い、または `exit=0` にならない導入先では fand の unit を置きません。**
  uv の管理する Python（2 節）や venv の `python` を `ExecStopPost=` に書き換えないでください
  （0080 §2.5 の「venv と `coldaisle` パッケージに依存しない」を崩します）
- unit の `ExecStart=` は **`--backend hwmon`** で、実機の `pwmN` / `pwmN_enable` だけに書きます（決定記録 0118 §2.5。
  CLI の既定は `simulated` で実機に書きません）。起動時に header を特定し、引き継ぎ記録
  `/run/coldaisle/fan-handoff.json` を書いてから制御を取ります。driver が確かめ済みの一覧（いまは `nct6799` だけ）に
  無ければ終了コード 5、header を一意に特定できなければ終了コード 2 で、どちらも `pwmN_enable` に触りません。
  正常停止（`systemctl stop`）では元の自動制御へ戻して記録を消します。元が manual の header があれば Max のまま
  終え、journal に `shutdown_left_max_manual` が出ます（0080 §2.8）。
- **終了コード 1 は 2 つの原因で共有しています**（決定記録 0180 §2.2。どちらも再起動します）。見分けは journal で行います:
  制御設定（`safety.yaml` / `fan-policy.yaml` / `air-balance.yaml`）が無い・不正なときは全 zone を Max に書いてから
  `config_invalid で停止` の error の行を出して終わり、未捕捉の例外のときは traceback が出ます。
  `config_invalid` の間は、停止の後の `ExecStopPost` の Max → `RestartSec` の後の起動 → Max の輪が数秒ごとに Max を書き直します
  （0180 §2.4。外から `pwmN_enable` を戻されても数秒で Max に戻ります）。正しい設定を置いて `systemctl restart` するまで続きます
  下の段階 5 を実機の無い環境（VM）で simulated backend のまま行うときは、置いた unit の `ExecStart=` から
  `--backend hwmon` を外して行い、終わったら戻します
- **この節では `sudo systemctl enable coldaisle-fand` を実行しません。** `enable` は 0080 §2.10 の段階 5（simulated backend
  のまま、`kill -STOP`・`kill -KILL`・`systemctl stop`・再起動の連続で `ExecStopPost` が走ること・
  `/run/coldaisle` が残ること・順序を確かめる）と、0028 §2.9 の承認点 3 の後に、0161 §2.5 の手順 8 で行います。
  Learned を配備した導入先では、段階 5 の確認に **Learned の経路が開くこと**（6.8 の手順 7）も含めます
  （決定記録 0115 §3）。
  時間切れ（`TimeoutStartSec` / `TimeoutStopSec` / `TimeoutAbortSec`）・`WatchdogSec`・`RestartSec` は
  実機の測定と所有者の承認でテンプレートの値のまま確定しました（決定記録 0161 §5 の 3。0080 §5 の 1 への答え）。
  テンプレートの冒頭のコメントはまだ「暫定値」のままですが、値は確定済みです
- **fand を `enable` するときは、途絶の警告も有効にします**（決定記録 0148 §5 の 2）。
  出荷の `config/rules.yaml` では `fand_trace_silent.enabled` が false です。`config/` は root の所有なので
  `sudo` で書き換え、取り込みを再起動して読ませます（ルールは起動時に1回だけ読みます）:

  ```bash
  sudoedit /opt/coldaisle/config/rules.yaml   # fand_trace_silent: の enabled: false を true にする
  sudo systemctl restart coldaisle-daemon.service
  ```

  取り込みの再起動の間（数秒）は基板の取り込みと通知が止まります。発火中のアラートは再起動の後に復元され、
  出し直しません。導入先のコードを更新した後は、出荷の値（false）に戻っていないかを確かめます。
  fand を意図して止めておく間に戻すときは、上の段落（6 節の冒頭の 0148 の注記）のとおり false にして
  同じく再起動します

### 6.6 authority.json を専用のディレクトリへ移す（以前のテンプレートで fand を動かした導入先）

> **前提: 導入先のコードが 0086 §2.10 の段階 3a（#92。journal と lock を `0660` で作る `AuthorityStore`）を
> 含むこと。** それより前の版の fand は `0600` で作るので、このディレクトリで一度でも書くと承認者のグループが
> journal を読めず lock も取れなくなります。古いコードのまま、この節の移行も新しい unit への差し替えも
> 行いません（`enable` は 0080 §2.10 の段階 5 と承認点 3 の後）。

以前のテンプレート（決定記録 0080 のまま）は `authority.json` を fand 専用の状態ディレクトリ
（`/var/lib/coldaisle-fand/authority`。`0700`）に置いていました。決定記録 0086 §2.2 で、承認者のグループと
共有する `/var/lib/coldaisle-authority` へ移しました。以前のテンプレートで fand を一度でも起動した導入先は、
**新しい unit で起動する前に** journal と lock を移します（0086 §2.7）。fand をまだ起動したことが無ければ、
6.1 でディレクトリを作るだけで構いません。

**順序**: コード（パッケージ）を更新し → この手順で journal を移して unit を差し替え → fand を起動し →
それから `coldaisle-authority` の CLI を使います。journal v4（0086 §2.7）を読めない古い fand が
CLI の書いた journal を読むと、走行中なら `SHADOW` へ下がり、起動時なら終了コード 5 で止まります
（安全側ですが制御を取れません）。切り戻しの手順は `docs/authority-rollout.md` を見てください。

1. fand を止めます（6.1 のグループとディレクトリは先に作っておきます）

   ```bash
   sudo systemctl stop coldaisle-fand
   ```

2. 退避を取ってから、`authority.json` と、あれば `.authority.lock` を新しいディレクトリへ移します。
   退避は fand 専用の `0700` のディレクトリの中に置きます（他のユーザーから読めない場所）。
   手順 2〜5 は `old` / `new` を使うので、**同じシェルで続けて**実行します

   ```bash
   old=/var/lib/coldaisle-fand/authority
   new=/var/lib/coldaisle-authority
   if sudo test -d "$old"; then sudo cp -a "$old" /var/lib/coldaisle-fand/authority.before-0086; fi
   for name in authority.json .authority.lock; do
     if sudo test -e "$old/$name"; then sudo mv "$old/$name" "$new/$name"; fi
   done
   ```

3. グループを `coldaisle-authority`・mode を `0660` に揃えます。setgid はこれから作るファイルの gid にしか
   効かないので、移したファイルの gid も明示します

   ```bash
   for name in authority.json .authority.lock; do
     if sudo test -e "$new/$name"; then
       sudo chown coldaisle-fan:coldaisle-authority "$new/$name" && sudo chmod 0660 "$new/$name"
     fi
   done
   sudo stat -c '%A %U:%G %n' "$new" "$new"/authority.json "$new"/.authority.lock
   ```

   ディレクトリは `drwxrws---`（`2770`）・`coldaisle-fan:coldaisle-authority`、ファイルは
   `-rw-rw----`（`0660`）・グループ `coldaisle-authority` であること。6.4 の手順 4 と同じく、
   unit と同じグループを渡した一時的な unit で fand から書けることも確かめます

   （判定は 6.4 の手順 4 と同じく、`test -w` ではなく実際に開く操作で行います。決定記録 0134 §2.4）

   ```bash
   sudo systemd-run --pipe --wait --quiet \
        -p User=coldaisle-fan -p Group=coldaisle-fan \
        -p "SupplementaryGroups=coldaisle coldaisle-admin coldaisle-authority" \
        sh -c 't=$(mktemp -p "$1" .probe-XXXXXXXX) && rm -- "$t"' _ "$new" || echo "書けない: $new"
   for f in "$new"/authority.json "$new"/.authority.lock; do
     # 無いファイルを : >> で開くと作ってしまうので、在るものだけを見る（fand は手順 1 で止めてある）
     sudo test -e "$f" || continue
     sudo systemd-run --pipe --wait --quiet \
          -p User=coldaisle-fan -p Group=coldaisle-fan \
          -p "SupplementaryGroups=coldaisle coldaisle-admin coldaisle-authority" \
          sh -c ': >> "$1"' _ "$f" || echo "書けない: $f"
   done
   ```

   **1つでも「書けない」が出たら fand を起動しません。**

4. 新しい unit（`--authority-root /var/lib/coldaisle-authority`・`SupplementaryGroups=` と
   `ReadWritePaths=` に1つずつ足したもの）を 6.5 の手順で置き、`daemon-reload` と
   `systemd-analyze verify` を通します。導入先で unit を書き換えていた場合（`WatchdogSec=` など）は、
   その変更を新しいテンプレートへ移してから置きます

5. 古い置き場所が空になったことを確かめ、空のサブディレクトリを消します。何か残っていれば
   消さずに中身を確かめます（`rmdir` は空でなければ失敗します）。
   `/var/lib/coldaisle-fand` 自体と手順 2 の退避は `0700` のまま残します（unit の `StateDirectory=` が持つ）

   ```bash
   if sudo test -d "$old"; then sudo ls -A "$old"; sudo rmdir "$old"; fi
   ```

6. fand を起動し、`authority.json` を読めたことをログ（`journalctl -u coldaisle-fand`）で確かめます。
   起動時に `authority.json` を読めなければ fand は制御を取らずに終了コード 5 で終わります（0072 §2.6）。
   **`enable` はしません**（6 節の冒頭のとおり）

承認者が Model Registry の lock を取り、報告と制御設定を読むための権限は 6.7 で与えます（決定記録 0104）。

### 6.7 承認者の最小権限（制御設定の読み取りと Model Registry。決定記録 0104 / 0105）

決定の理由は決定記録 [`0104`](decisions/0104-authority-raise-least-privilege.md)（§2.1〜§2.6・§2.9）と
[`0105`](decisions/0105-registry-shared-root-settled-points.md)、導入先で使う前に足した点（実行するコード・
入口の書き分け・権限の確かめ方・段階 C の時期）は [`0134`](decisions/0134-authority-raise-host-verification.md)
を見てください。ここに書く名前（グループ
`coldaisle-registry` / `coldaisle-authority`・`/var/lib/coldaisle-registry`）は**すべて仮の値**です。
**実機のユーザー名・ホスト名・path はコミットしません**（AGENTS.md ルール10）。

> **本番での `coldaisle-authority raise` は、この節の手順 9（実機での確認。0104 の段階 C）の C1 と C2 が
> 導入先で通り、結果を #217 に残すまで使えません**（0134 §2.5）。手順 1〜8 で権限を置いても、確認が済むまでは
> `raise` しません。**C1（権限の形）だけが通った状態で「使える」とはしません。** C2 は Registry に thermal_model の
> Production artifact が初めてできた後に行います（それまでは上げる対象が無いので `raise` 自体が要りません）。
> `rollback` はこの節に関係なく使えます。この節の手順でも fand を `enable` も `start` もしません。

**誰が何をできるか**（0104 §2.1）

| 役割（仮の名前） | 制御設定 | Registry（`registry.json`・artifact） | `.registry.lock` | authority のディレクトリ |
|---|---|---|---|---|
| fand（`coldaisle-fan`） | 読む（6.2 のまま） | `--registry-root` を渡したときだけ読む（unit の補助グループ `coldaisle-authority` 経由の ACL） | 使わない | 読み書き（6.1） |
| 承認者（`coldaisle-authority` の人） | **読む**（ACL） | **読む**（ACL） | **flock だけ**（`r`） | 読み書き（6.1） |
| Registry の書き手（`coldaisle-registry` の人） | 触らない | 読み書き（グループ） | 読み書き（グループ） | 触らない |
| 管理ソケットの人（`coldaisle-admin` だけの人） | 触らない | 触らない | 触らない | 触らない |
| `coldaisle`（API / 取り込み）・AI 層 | 触らない | 触らない | 触らない | 触らない |

**承認者の uid が `raise` のために要るもの**（0134 §2.1。上の表に加えて）

| もの | 承認者の uid に要る権限 | 与え方 |
|---|---|---|
| 実行するコード（`/opt/coldaisle` の `.venv` と、それが使う Python） | `r-x` だけ。**書けない** | root の所有（2 節のまま） |
| `/opt/coldaisle/config/model-registry.yaml`（`--registry-limits` が読む） | `r` だけ。**書けない** | root の所有（2 節のまま） |
| 承認ファイル・評価報告 | `r` | 承認者自身のファイル |

要らないもの（与えない）: DB、管理ソケット（`coldaisle-admin`）、`coldaisle-fan` グループ（hwmon を書ける）、
Registry と制御設定への書き込み、root。artifact の本体は `raise` には要りませんが、手順 3 の default ACL で
承認者も読めます。承認する人が対象の artifact を見られるのは承認の役割の範囲なので、狭めません（0134 §2.1）。

**「昇格の入口が1つ」を保つもの**（0134 §2.3）

| 層 | 何が保つか | 誰に効くか | 確かめ方 |
|---|---|---|---|
| (a) コード | `raise_stage()` を呼ぶのは `authority_cli.py` だけ。管理ソケット・fand・API・AI・eventd・Learned worker は上げられない | すべての process | `tests/test_authority_cli.py` ほかの走査 |
| (b) 権限 | authority のディレクトリに書けるのは、`coldaisle-authority` の人・fand（unit の補助グループだけ）・root だけ | `coldaisle-admin` だけの人、`coldaisle-registry` だけの人、`coldaisle`（API / 取り込み）、AI 層、Learned worker | 手順 9（C1） |
| (c) 承認者本人 | 強制しません。fand 側の照合（0089 / 0090）と構造化ログの監査の記録（0086 §2.8）が残ります | `coldaisle-authority` の人 | 改ざん検知は未決（0086 §5 の 1） |

- `coldaisle-admin` と `coldaisle-authority` は分けたままにします。管理ソケットは運転モードと降格だけを受ける入口で、
  `coldaisle-admin` に入っても `raise` に要る読み取りは1つも付きません。1人の導入先では同じ人が両方に入って
  かまいません
- `raise` の後に効いていることを確かめる `coldaisle-control status` は `coldaisle-admin` の人が行います。
  確かめるためだけに、承認者の CLI に管理ソケットや DB を読ませません

- 承認者も Registry の書き手も**自分の uid のまま**実行します（`sudo` も `sudo -u` も使いません。0086 §2.1）
- 同じ人が `coldaisle-registry` と `coldaisle-authority` の両方に入ることは認めます（0104 §5 の 3）。
  分けられるなら分けてください
- Learned worker が artifact を読む権限は 6.8 で役割のグループへの ACL として与えます（決定記録 0115 §2.8）。
  worker を `coldaisle-authority` には入れません（journal を書けてしまうため）
- POSIX ACL を使います（Ubuntu の ext4 は既定で対応。`getfacl` / `setfacl` は `acl` パッケージ）。
  ACL が外れたときは `raise` が読めずに止まるだけで、journal も fand も変わりません（安全側）

1. **制御設定の読み取り**（0104 §2.2）。所有者・グループ・mode（6.2 の `root:coldaisle-fan`・`0750` / `0640`）は
   変えず、名前付きグループの ACL だけを足します

   ```bash
   # 親はたどれるだけにする（一覧は見せない。coldaisle.env と control-admin.yaml は読めないまま）
   sudo setfacl -m g:coldaisle-authority:--x /etc/coldaisle
   # 制御設定のディレクトリと4ファイル。default ACL で、install で置き直したファイルにも付ける
   sudo setfacl -m g:coldaisle-authority:r-x /etc/coldaisle/control-config
   sudo setfacl -d -m g:coldaisle-authority:r-- /etc/coldaisle/control-config
   # 4ファイルは名前で指す。導入する人の shell は 0750 の /etc/coldaisle をたどれないので、
   # `*.yaml` は sudo の前に展開されず、setfacl に文字のまま渡って失敗する
   for f in fan-hardware.yaml safety.yaml fan-policy.yaml air-balance.yaml; do
     sudo setfacl -m g:coldaisle-authority:r-- "/etc/coldaisle/control-config/$f"
   done
   ```

   - 書き込みは誰にも足しません。root の所有のままなので、fand も承認者も `safety.yaml` を緩められません
   - 4ファイルを `install -m 0640` で置き直すと、default ACL から読み取りが付きます。置き直した後は
     手順 8 の `getfacl` で確かめます
2. **Registry の書き手のグループ**（0104 §2.3）

   ```bash
   sudo groupadd --system coldaisle-registry
   # ログインし直すと反映される。coldaisle と AI 層のユーザー・fand は入れない
   sudo usermod -aG coldaisle-registry <Registry を書く人のユーザー名>
   ```

3. **Registry のディレクトリ**（`root:coldaisle-registry`・`2770`・承認者に ACL の読み取り）

   ```bash
   sudo install -d -o root -g coldaisle-registry -m 2770 /var/lib/coldaisle-registry
   sudo setfacl -m g:coldaisle-authority:r-x /var/lib/coldaisle-registry
   sudo setfacl -d -m g:coldaisle-authority:r-X /var/lib/coldaisle-registry
   ```

   - 所有者は root にします。書き手のグループの人がディレクトリの mode や ACL を変えられないようにするためです
   - systemd の `StateDirectory=` にはしません（所有者とグループが unit の `User=` / `Group=` へ付け替えられる）
   - Registry が作るファイルは `umask` に依らず `0640`、root の下に作るディレクトリは `2770`（親の bit を写す）に
     なります（0104 §2.3 の実装）。default ACL から承認者の読み取りが付きます
4. **lock は導入手順で作ります。** どの CLI も、共有の root（setgid 付き）では `.registry.lock` を作りません
   （0104 §2.4 / 0105 §2.5）。無ければ書き手も承認者も `RegistrySharedRootError` で止まります

   ```bash
   sudo install -o root -g coldaisle-registry -m 0660 /dev/null /var/lib/coldaisle-registry/.registry.lock
   sudo setfacl -m g:coldaisle-authority:r-- /var/lib/coldaisle-registry/.registry.lock
   sudo chmod 0660 /var/lib/coldaisle-registry/.registry.lock   # mask を rw- にする。setfacl の後に（下の注記）
   ```

   - **`setfacl` の後に `chmod 0660` を掛け直します。** 親（Registry の root）の default ACL
     （`default:group::rwx`）が新しいファイルに写り、`install` の mode を当てた後も `-rw-rwx---`・`mask::rwx`
     のまま残ることがあります（#217 の C1 で見つかった）。`chmod` が mask を `rw-` にし、手順 8 の期待の形
     （`-rw-rw----+`・`mask::rw-`）になります。**順番を逆にしません。** `setfacl -m` は mask を所有グループと
     名前付きの項目の和から計算し直すので、`chmod` の後に `setfacl` を掛けると `group::rwx` から `mask::rwx` に戻ります

   - 承認者に要るのは `r` だけです。`coldaisle-authority raise` は lock を `O_RDONLY` で開いて `flock` だけを
     取ります（0104 §5 の 5）
   - lock が消えたら、Registry の書き込みも `raise` も止まります（壊れずに止まる）。**作り直す前に、消えた lock を
     まだ握っているプロセスが無いことを確かめます。** 消えた lock を握ったままの書き手がいる間に同じ名前で作り直すと、
     新しい lock は別の inode なので、次の書き手がそれを取れてしまい、2つの書き込みが同じ revision を見て互いの
     snapshot を上書きしうるためです。Registry の書き手と `coldaisle-authority raise` をすべて終わらせ、
     `/proc/locks` に消えた inode の `FLOCK` が残っていないこと（下の「書き手のコマンドが返ってこないとき」の
     見方。消えたファイルの inode は `sudo ls -l /proc/<pid>/fd` の `(deleted)` でも分かる）を確かめてから、
     上の2行で作り直します
   - Registry はローカルのファイルシステムに置きます（NFS に置かない。`flock` の前提）
   - **書き手のコマンドが返ってこないとき**は、誰かが lock を握っている可能性があります（書き手は lock を
     待ち続けます。0104 §2.4）。握っているプロセスを見つけます

     ```bash
     sudo fuser -v /var/lib/coldaisle-registry/.registry.lock
     # fuser が無い・判別できないときは、lock の inode を /proc/locks で探す
     ino=$(sudo stat -c '%i' /var/lib/coldaisle-registry/.registry.lock)
     grep ":$ino " /proc/locks    # 2列目が FLOCK、5列目が握っている pid
     ps -o pid,user,etime,cmd -p <pid>
     ```

     `coldaisle-authority raise` が承認と証拠の検証中であれば、終わるまで待ちます。止まったまま
     （`kill -STOP` された・端末で一時停止したなど）のプロセスなら、その持ち主に終わらせてもらいます。
     **制御（fand）は Registry の lock を取らない**ので、この待ちは Fan 制御を止めません（0104 §2.4）
5. **Registry の書き手の使い方。** 自分の uid のまま `--root /var/lib/coldaisle-registry` を指します
   （使い方は `docs/model-registry.md`。承認は 0062 のとおりファイルで渡す）

   ```bash
   cd /opt/coldaisle
   .venv/bin/coldaisle-registry status --root /var/lib/coldaisle-registry
   ```

6. **承認者の使い方と照合**（0104 §2.6・0134 §2.2）。本番の `raise` は、**root の所有の venv の interpreter を
   隔離モード（`-I`）で起動して**入口のモジュールを実行します。承認者の uid のまま実行し（`sudo` を使わない）、
   `--registry-limits` も絶対 path で渡します

   ```bash
   /opt/coldaisle/.venv/bin/python -I -m coldaisle.authority_cli raise \
       --authority-root /var/lib/coldaisle-authority \
       --approval <承認.json> --report <報告.json> \
       --config-dir /etc/coldaisle/control-config \
       --registry-root /var/lib/coldaisle-registry \
       --registry-limits /opt/coldaisle/config
   ```

   - `-I` は `PYTHONPATH` などの `PYTHON*` の環境変数を無視し、作業ディレクトリと user site を import の探索に
     入れません。CLI の検証（承認の形・uid の束縛・証拠の hash）は承認者自身の process で走るので、承認者の
     環境にたまたま残った `PYTHONPATH` や、作業ディレクトリの checkout が検証を黙って置き換えないようにします。
     `-m coldaisle.authority_cli` は console script と同じ `main()` を呼びます（引数も終了コードも同じ）
   - **console script（`.venv/bin/coldaisle-authority`）を本番の `raise` に使いません。** 絶対 path で実行しても
     `PYTHONPATH` を読むので、承認者の書ける場所の `coldaisle` が root の所有のコードより先に読まれえます
   - **`uv run` を使いません。** `.venv` と lock を書こうとし、root の所有の `/opt/coldaisle` では権限の error で
     止まるので、権限の設計の誤りと紛らわしくなります。**承認者のホームの checkout など、承認者が書けるコードで
     本番の authority のディレクトリを指しません**
   - `--registry-limits` の既定（相対 path の `config`）は作業ディレクトリで意味が変わるので、絶対 path を渡します
     （上限は読み込みの大きさを抑えるだけで、上げる向きの判断には使われません）
   - `-I` は site-packages の `.pth` の実行も、`LD_PRELOAD` など動的リンカの環境変数も止めません。承認者が
     import に使われる場所に書けないことを手順 9 の 6（C1）で確かめます。承認者本人が意図して別のコードを
     走らせることはこの形でも防げません（上の表の (c)）

   `--config-dir` と `--registry-root` には、
   **fand の unit の `ExecStart=` と同じ path** を渡します（`--config-dir /etc/coldaisle/control-config`。
   `--registry-root` は fand に Registry を渡す unit（0077 の段階 6）の値と同じ `/var/lib/coldaisle-registry`）。
   CLI は path が fand と同じかを確かめません。取り違えた・fand の起動後に差し替えた設定や artifact で上げても、
   fand は起動時に読んだ設定・artifact と照らして実効 stage の上限を Baseline にします（0089 / 0090。安全側）。
   上げた後は、上げた stage が**効いている**ことを確かめます。`raise` の結果の `revision` を fand が読んだことを
   `coldaisle-control status` の `authority_journal_revision` で待ち、`authority_stage`（実効）が
   `authority_journal_stage` と同じであることを見ます。低ければ、`raise` の後の fand のログの
   `authority_config_mismatch` / `authority_artifact_mismatch` / `authority_artifact_unbound` を見ます（照合の
   結果は変わったときにしか出ないので、起動時の古い `_matched` を証拠にしません）。手順の詳細と、設定や
   artifact を入れ替えるときの手順は `docs/authority-rollout.md` を見てください
7. **途中で止まったディレクトリを直す**（0105 §2.3）。Registry はディレクトリを作ってから mode を決めます。
   その間でプロセスが止まると、`artifacts/...` の下に `2700` のディレクトリが残り、他の書き手や読み手が入れない
   ことがあります（自動では直しません。壊れずに止まる）。該当を一覧し、親と同じ `2770` に揃えます
   （所有者＝作った書き手の uid か root で）

   ```bash
   sudo find /var/lib/coldaisle-registry/artifacts -type d -perm -2000 ! -perm -0070 -exec ls -ld {} +
   sudo chmod 2770 <該当するディレクトリ>
   ```

   詳しくは `docs/model-registry.md`「mode を決める前に止まったディレクトリを直す」
8. **形を確かめます**

   ```bash
   sudo getfacl /etc/coldaisle /etc/coldaisle/control-config \
        /etc/coldaisle/control-config/{fan-hardware,safety,fan-policy,air-balance}.yaml \
        /var/lib/coldaisle-registry /var/lib/coldaisle-registry/.registry.lock
   sudo stat -c '%A %U:%G %n' /var/lib/coldaisle-registry /var/lib/coldaisle-registry/.registry.lock
   ```

   `group:coldaisle-authority` の行が手順 1・3・4 のとおりで、`mask::` が実効の権限を削っていないこと
   （制御設定の4ファイルと Registry のデータのファイル（`registry.json`・`artifact.payload`）は `mask::r--`、
   ディレクトリは `mask::rwx` / `r-x`、**`.registry.lock` は `mask::rw-`**）。lock の mask を `r--` に下げないで
   ください。書き手は lock を `O_RDWR` で開くので、グループ `coldaisle-registry` の書き込みが削られると Registry の
   書き込みがすべて lock を開くところで失敗します（承認者の `group:coldaisle-authority:r--` は mask `rw-` の下でも `r` のまま効く）。
   Registry の root は `drwxrws---+`・`root:coldaisle-registry`、lock は `-rw-rw----+`・`root:coldaisle-registry`
   であること（lock が `-rw-rwx---+`・`mask::rwx` なら、手順 4 の `chmod 0660` が抜けているか、`setfacl` より前に掛けています。`chmod 0660` を掛けてから見直します）

9. **実機での確認**（0104 §2.9・0134 §2.4 / §2.5。段階 C。**人が行います**）。どれか1つでも期待と違えば `raise` は使いません

   段階 C は2つに分けます（0134 §2.5）。

   | 段階 | 内容 | 時期 |
   |---|---|---|
   | C1 | 手順 1〜8 の配置と、下の 1〜4・6〜10（権限の形） | 手順 1〜8 の後ならいつでも。fand を `start` しません。0121 の試験と並行してかまいません |
   | C2 | 下の 5（承認者の uid の `raise` が `expected_revision` の不一致の `approval_rejected` まで届く） | Registry に thermal_model の Production artifact が初めてできた後。それまでは 5 を `evidence_rejected`（Production が無い）までの確認に留めます |

   **判定は実際に開く操作で行います**（0134 §2.4）。`test -r` / `test -w` / `test -x` の結果は判定に使いません。
   `test` の答えは実装（外部コマンドか shell の組み込みか、補助グループと ACL をどう扱うか）で変わり、
   「書けない」の確認が誤って通ると、広すぎる権限を見逃すためです。

   - 読める: `cat -- <ファイル> > /dev/null` が成功する。ディレクトリを一覧できる: `ls -- <ディレクトリ>` が成功する
   - ファイルに書けない: `sh -c ': >> "$1"' _ <ファイル>` が**失敗する**（追記で開くだけで、開けても中身は
     変わりません）。無いファイルには行いません（ディレクトリに書ければ作ってしまうため。作れるかはディレクトリの
     確認で見ます）
   - ディレクトリに書けない: `mktemp -p <ディレクトリ> .probe-XXXXXXXX` が**失敗する**。成功したら作ったファイルを
     すぐ消し、「期待と違う」として扱います。目印は**推測できない名前で排他的に**作ります（`mktemp` は乱数の名前を
     `O_EXCL` で作る）。固定の名前（`.probe-0134` など）を `touch` で作る形は使いません。書けるディレクトリに、
     別の利用者が書けない同じ名前のファイルを先に置いておくと、`touch` が失敗して「書けない」と誤って判定される
     ためです（決定記録 [`0141`](decisions/0141-c1-import-scan-scope.md) §2.5）
   - unit と同じ資格で見るときは、unit と同じ `User=`・`Group=`・`SupplementaryGroups=` を渡した `systemd-run` の
     中で、上の操作を `sh -c` で行います（6.4 の手順 4 と同じ）

   **役割ごとの確認は、その役割のグループだけを持つアカウントで行います。** 同じ人が `coldaisle-authority` と
   `coldaisle-registry` を兼ねる（上の表の下の注記で認めている）アカウントでは、2 の「書けない」と 3 の
   「authority のディレクトリへ書けない」は成り立ちません（もう一方のグループの権限で書けるため）。
   `coldaisle-admin` を兼ねるアカウントでも、8 は確かめられません。兼任のアカウントしか無い導入先では、
   確認のためだけの一時アカウントを役割ごとに作り（`useradd --system --no-create-home --shell /usr/sbin/nologin`。
   それぞれ1つのグループにだけ入れる。2・6・7・10 は `coldaisle-authority` だけ、8 は `coldaisle-admin` だけ）、
   `sudo -u <一時アカウント>` で実行し、確認の後に `userdel` で消します。この `sudo -u` は権限の形を確かめるため
   だけで、本物の `raise` や Registry への書き込みには使いません（承認者は自分の uid で実行する。0086 §2.1）。
   3 の書き込み（`register`）は、一時アカウントではなく実際の書き手の uid で行います。
   6〜8・10 のスクリプトを一時アカウントで実行するときは、その一時アカウントが書ける作業ディレクトリを作り、
   スクリプトを置いてから実行します（`<スクリプト>` は下の各項目で保存したファイル）

   ```bash
   w=$(sudo -u <一時アカウント> mktemp -d)
   sudo install -o <一時アカウント> -m 0644 <スクリプト> "$w/"
   sudo -u <一時アカウント> sh -c 'cd -- "$1" && bash "./$2"' _ "$w" <スクリプトのファイル名>
   # 結果を写した後に消す
   sudo rm -rf -- "$w"
   ```

   1. 手順 8 の `getfacl` の形が期待どおりであること
   2. **承認者の uid で**（ログインし直し、`id -nG` に `coldaisle-authority` が出てから。`sudo` を使わない）
      - 読める: `cat /etc/coldaisle/control-config/*.yaml > /dev/null`、
        `cat /var/lib/coldaisle-registry/registry.json > /dev/null`（Registry にまだ何も無ければ、
        `registry.json` の確認は手順 3 の書き込みの後に行う）
      - flock を取れる: `flock -n /var/lib/coldaisle-registry/.registry.lock true; echo $?` が `0`
      - **読めない・書けない**（すべて権限の error になること）: `cat /etc/coldaisle/coldaisle.env`、
        `cat /etc/coldaisle/control-admin.yaml`、`ls /etc/coldaisle`、`mktemp -p /etc/coldaisle/control-config .probe-XXXXXXXX`、
        `mktemp -p /var/lib/coldaisle-registry .probe-XXXXXXXX`、`sh -c ': >> /var/lib/coldaisle-registry/registry.json'`、
        `sh -c ': >> /var/lib/coldaisle-registry/.registry.lock'`（`mktemp` が通ってしまったら、出力された
        目印を消して「期待と違う」とする）
   3. **Registry の書き手の uid で**: `coldaisle-registry status --root /var/lib/coldaisle-registry` が通り、
      書く操作（開発用の artifact の `register` など）の後も 2 の「読める」が通ること。作られたファイルが `0640`・
      グループ `coldaisle-registry`・ACL 付きであることを `getfacl` で見る。書き手が authority のディレクトリへ
      書けないこと（`mktemp -p /var/lib/coldaisle-authority .probe-XXXXXXXX` が失敗する。通ってしまったら
      出力された目印を消して「期待と違う」とする）
   4. **fand と同じグループで**（6.4 の手順 4 と同じ `systemd-run`）: 制御設定と `registry.json` を読めて、
      どちらにも書けないこと。判定は `test -r` / `test -w` ではなく、`cat` で読めることと、`: >>`
      （追記で開くだけで中身は変わらない）が**失敗する**ことで見ます（決定記録 0134 §2.4）

      ```bash
      for f in /etc/coldaisle/control-config/safety.yaml /var/lib/coldaisle-registry/registry.json; do
        sudo systemd-run --pipe --wait --quiet \
             -p User=coldaisle-fan -p Group=coldaisle-fan \
             -p "SupplementaryGroups=coldaisle coldaisle-admin coldaisle-authority" \
             sh -c 'cat -- "$1" > /dev/null && ! (: >> "$1") 2> /dev/null' _ "$f" \
             || echo "期待と違う: $f"
      done
      ```

   5. **`raise` が読み取りと lock を通ること**（本物の昇格はしない。0104 §5 の 7。**C2**）。承認者の uid で、
      手順 6 の形（`/opt/coldaisle/.venv/bin/python -I -m coldaisle.authority_cli raise ...`。`--registry-limits` も
      絶対 path）で実行し、**期限内で形の正しい、`expected_revision` だけが journal と合わない承認**を渡します。
      `raise` はこれを Registry の lock と authority の lock を取った**後**に拒みます（期限切れの承認は Registry を
      読む前に拒まれるので確認に使えません）。期待する結果は終了コード 4・`code` が `approval_rejected`
      （revision の不一致）で、journal は変わりません。終了コード 1 の `io_or_config_error`（制御設定や
      `model-registry.yaml` を読めない）や `registry_error`（Registry を読めない。0105 §2.4）なら権限が足りていません。

      **前提: Registry に thermal_model の Production artifact があること。** `raise` は Registry の lock を
      取って Production を読んだ直後、authority の lock と `expected_revision` を見る**前**に、Production が無ければ
      拒みます。Production がまだ無い導入先（3 で candidate を登録しただけ、など）では、期待する結果は
      終了コード 4・`code` が `evidence_rejected` で、構造化ログの `error` が「Production の artifact が無い」
      ことです。これは C1 の間に行ってかまいません（制御設定の読み取りと Registry の読み取り・lock は確かめられる）が、
      authority の lock までは届かないので **C2 ではありません**。Production ができた後に `approval_rejected` の
      確認を行うのが C2 です。
      どちらの場合も承認の期限内であることと、承認の `to_stage` が `fan-policy.yaml` の上限以下であることが要ります
      （それより前の検査で拒まれるため）
   6. **隔離した interpreter が import に使う場所のすべてに、承認者が書けないこと**（0134 §2.4 の 1。走査の範囲と外の場所の扱いは決定記録 [`0141`](decisions/0141-c1-import-scan-scope.md)。C1）。
      0141 は FINAL です（2026-10-15、リポジトリ所有者の承認）。この 6 は 0141 の範囲で確かめます（0134 の文面のままでは、システムの Python の導入で通らないため）。
      `coldaisle-authority` だけのアカウントで行います。`-I` は site の処理を止めず、site-packages の `.pth`
      （`import` で始まる行は実行される。editable の導入の `.pth` は `src` を `sys.path` に足す）は `-I` でも
      効くので、`.venv/bin`・`config`・`src` だけを見るのでは足りません。**隔離した interpreter 自身が報告する
      場所**（`sys.path` の各項と venv（`sys.prefix`）と interpreter の実行ファイルの下のすべて・symlink の実体・
      祖先、`sys.base_prefix` そのものと祖先）を、実際に開いて確かめます。
      `sys.base_prefix` は下のすべてを辿りません。システムの Python（2 節の `/usr/bin/python3.12`）では
      `/usr` になり、import に使わない `/usr` の下の symlink（`/etc` を指す標準のものなど）まで辿ってしまうためです。
      `sys.base_prefix` の下で import に使う場所（標準ライブラリ・`lib-dynload`）は `sys.path` の項として、
      interpreter の実体は実行ファイルの symlink の実体として、それぞれ下のすべてを見ます。次をファイル（例: `c1-import-paths.sh`）に保存し、承認者が書ける空の作業
      ディレクトリで `bash c1-import-paths.sh` として実行します（一時アカウントなら上の前置きの形）

      ```bash
      py=/opt/coldaisle/.venv/bin/python
      # 隔離した interpreter が使う場所: sys.path の各項と、venv（sys.prefix）と、実行ファイル
      # （venv の bin/python。symlink の実体の interpreter は下で roots に足される）
      "$py" -I -c 'import sys; print("\n".join(p for p in [*sys.path, sys.prefix, sys.executable] if p))' \
        | sort -u > roots.txt
      # interpreter の prefix は、そのものと祖先だけを見る（下のすべては辿らない。/usr になりうるため）
      "$py" -I -c 'import sys; print(sys.base_prefix)' > base.txt
      : > unresolved.txt
      # symlink の実体を、増えなくなるまで roots に足す。項そのものと、項の下で出会うすべての symlink
      # （ディレクトリを指すものもファイルを指すものも）を1つずつ readlink -f で解決する。
      # 解決できない symlink（切れたもの・途中のディレクトリが無いものを含む）は飛ばさず unresolved.txt に残す。
      # find は symlink をたどらない（-P）ので循環しても止まり、roots は増えるだけの有限の集合なので繰り返しも止まる
      while :; do
        while IFS= read -r p; do
          # path の途中の要素（/opt/coldaisle 自体など）が symlink なら、その1段先を項として足す。
          # 足した項の祖先も下の検査に掛かり、項はまたここで要素ごとに解決される（-s -m は文字の上だけで整える）
          q=$p
          while [ "$q" != / ]; do
            if [ -L "$q" ]; then
              t=$(readlink -- "$q")
              case $t in /*) ;; *) t=$(dirname -- "$q")/$t ;; esac
              realpath -s -m -- "$t" >&3
              printf '%s\n' "$q"                    # 解決できるかは下で確かめる
            fi
            q=$(dirname -- "$q")
          done
          [ -e "$p" ] || [ -L "$p" ] || continue   # symlink でもなく存在もしない項は、下の祖先の検査で見る
          find "$p" -type l -print                  # 項そのものが symlink なら、項も出る
        done < roots.txt 3>hops.txt | while IFS= read -r l; do
          if t=$(readlink -f -- "$l") && [ -e "$t" ]; then
            printf '%s\n' "$t"
          else
            printf '%s\n' "$l" >> unresolved.txt
          fi
        done | cat - hops.txt roots.txt | sort -u > roots.next
        if cmp -s roots.txt roots.next; then rm -f roots.next; break; fi
        mv roots.next roots.txt
      done
      sort -u unresolved.txt | while IFS= read -r l; do echo "解決できない symlink: $l"; done
      # 調べるディレクトリ: 各項（実体を含む）の下のすべてと、各項の祖先（/ の手前まで）。
      # 祖先は項が存在しなくても見る（無い項を後から作れるかは、親に書けるかで決まる）
      while IFS= read -r p; do
        [ -d "$p" ] && [ ! -L "$p" ] && find "$p" -type d -print
        d=$p; while [ "$d" != / ]; do d=$(dirname -- "$d"); [ "$d" = / ] || printf '%s\n' "$d"; done
      done < roots.txt | sort -u > dirs.txt
      while IFS= read -r d; do
        while [ "$d" != / ]; do printf '%s\n' "$d"; d=$(dirname -- "$d"); done
      done < base.txt | sort -u - dirs.txt -o dirs.txt
      # ディレクトリ: 推測できない名前の目印を排他的に作れたら「書ける」（作ったものはすぐ消す）。
      # 無いディレクトリは作れないので出ない（祖先で見る）
      while IFS= read -r d; do
        if t=$(mktemp -p "$d" .probe-XXXXXXXX 2>/dev/null); then rm -f -- "$t"; echo "書ける: $d"; fi
      done < dirs.txt
      # ファイル（.pth・.py・pyvenv.cfg・interpreter の実体を含む）: 追記で開けたら「書ける」（中身は変わらない）。
      # symlink のファイルは -type f に出ないが、その実体は上で roots に入っており、ここで実体として調べる
      while IFS= read -r p; do
        [ -e "$p" ] || continue
        find "$p" -type f -exec sh -c 'for f; do if (: >> "$f") 2>/dev/null; then echo "書ける: $f"; fi; done' _ {} +
      done < roots.txt
      # --registry-limits の置き場所（sys.path には入らない）: ディレクトリに書けず、model-registry.yaml を読めて書けない
      c=/opt/coldaisle/config
      if t=$(mktemp -p "$c" .probe-XXXXXXXX 2>/dev/null); then rm -f -- "$t"; echo "書ける: $c"; fi
      cat -- "$c/model-registry.yaml" > /dev/null || echo "読めない: $c/model-registry.yaml"
      if (: >> "$c/model-registry.yaml") 2>/dev/null; then echo "書ける: $c/model-registry.yaml"; fi
      ```

      - **始める前に**、2 節の `sudo find /opt/coldaisle /opt/coldaisle-python -perm -o+w ! -type l` が何も出さない
        ことを見ます。uv が作るロック用の空ファイル（`/opt/coldaisle/.venv/.lock`・`/opt/coldaisle-python/.lock`）が
        `0666` のままだと、この 6 で「書ける」と出ます（#217 の C1 で見つかった）。出たら 2 節の `chmod 0644` を掛けてから
        6 を行います
      - 「書ける」「読めない」「解決できない symlink」が1行でも出たら C1 は失敗で、本番の `raise` は使いません
      - `roots.txt` には `/opt/coldaisle` と interpreter の置き場所（2 節。システムの Python か
        `/opt/coldaisle-python`）以外の場所も出ることがあります（Ubuntu のシステムの Python では、標準ライブラリの
        `sitecustomize.py` が `/etc/python3.12/` の下への symlink です）。そうした場所も `roots.txt` の項なので、
        下のすべてと祖先が上の「書ける」の検査に掛かっています。**出たこと自体では失敗にしません**が、どの場所が
        出たかを結果に残し、その場所が root の所有であることを `stat -c '%A %U:%G %n'` でも見ます（0141 §2.2）
        （承認者の書ける場所なら、上の検査で「書ける」が出て失敗になります）
      - **解決できない symlink は、理由を問わず失敗にします（安全側）。** 切れた symlink や途中のディレクトリが
        無い symlink の先は、いまは検査できず、後で承認者がその場所を作れれば書き換え可能なコードが読まれえます。
        直すときは symlink を消すか、先を root の所有で作ってから 6 をやり直します
      - symlink そのものの mode は使われません。置き換えられるかは symlink のあるディレクトリに書けるかで決まり、
        それは上のディレクトリの検査で見ています。venv の `bin/python` は interpreter の実体への symlink で、
        その実体と親も実体を `roots.txt` に足したことで同じ検査に掛かります
      - `sys.path` の項が存在しない（`python312.zip` など）ときは、その項の祖先のディレクトリに書けないことで、
        承認者が後から作れないことを見ます
      - `roots.txt`・`dirs.txt`・`unresolved.txt`・`hops.txt` は作業ディレクトリに残ります。結果を #217 に
        残すときは path を仮の名前に置き換えます
   7. **承認者の書ける場所に偽の `coldaisle` を置いても、手順 6 の起動の形では root の所有のコードが読まれること**
      （0134 §2.4 の 1b。C1）。`coldaisle-authority` だけのアカウントで、`PYTHONPATH` と作業ディレクトリの
      両方を、読まれたら目印を出して止まるだけの偽の package に向けます。次をファイル（例: `c1-fake-package.sh`）
      に保存して `bash` で実行します

      ```bash
      fake=$(mktemp -d)
      mkdir -- "$fake/coldaisle"
      printf '%s\n' 'raise SystemExit("MARK-0134: 偽の coldaisle が読まれた")' > "$fake/coldaisle/__init__.py"
      ( cd -- "$fake" && PYTHONPATH="$fake" /opt/coldaisle/.venv/bin/python -I \
          -c 'import coldaisle; print(coldaisle.__file__)' )
      ( cd -- "$fake" && PYTHONPATH="$fake" /opt/coldaisle/.venv/bin/python -I \
          -m coldaisle.authority_cli --help > /dev/null ) && echo "使い方が出た"
      rm -rf -- "$fake"
      ```

      1つ目が `/opt/coldaisle` の下の path を出し、2つ目が `使い方が出た` を出すこと。`MARK-0134` が出たら失敗です。
      確かめた後に偽の package を消します（上の最後の行）
   8. **管理ソケットの人（`coldaisle-admin` だけ）が authority・制御設定・Registry のどれにも触れないこと**
      （0134 §2.4 の 2。C1）。次をファイル（例: `c1-denied.sh`。9 でも使う）に保存し、`coldaisle-admin` だけの
      アカウントで `bash` で実行します（`authority.json` は fand か `raise` / `rollback` が作るまで無いので、
      無ければディレクトリの確認だけになります）

      ```bash
      ng() { echo "期待と違う: $*"; }
      for d in /var/lib/coldaisle-authority /etc/coldaisle/control-config /var/lib/coldaisle-registry; do
        if t=$(mktemp -p "$d" .probe-XXXXXXXX 2> /dev/null); then rm -f -- "$t"; ng "書ける: $d"; fi
      done
      f=/var/lib/coldaisle-authority/authority.json
      if [ -e "$f" ] && (: >> "$f") 2> /dev/null; then ng "書ける: $f"; fi
      for f in /etc/coldaisle/control-config/fan-hardware.yaml /etc/coldaisle/control-config/safety.yaml \
               /etc/coldaisle/control-config/fan-policy.yaml /etc/coldaisle/control-config/air-balance.yaml \
               /var/lib/coldaisle-registry/registry.json /var/lib/coldaisle-registry/.registry.lock; do
        if cat -- "$f" > /dev/null 2>&1; then ng "読める: $f"; fi
      done
      if flock -n /var/lib/coldaisle-registry/.registry.lock true 2> /dev/null; then ng "flock を取れる"; fi
      ```

      加えて、同じアカウントで `/etc/coldaisle` を一覧できないこと（`ls -- /etc/coldaisle` が権限の error になる）。
      何も出ず、`ls` が失敗すれば通っています
   9. **`coldaisle`（API / 取り込み）の資格が authority・制御設定・Registry のどれにも触れないこと**（0134 §2.4 の 3。
      C1）。unit と同じ資格（取り込みの unit の `User=coldaisle`・`Group=coldaisle`・`SupplementaryGroups=dialout`）の
      `systemd-run` で、8 の `c1-denied.sh` を実行します。`/etc/coldaisle` の一覧の確認は行いません
      （2 節で `root:coldaisle`・`0750` にしてあり、`coldaisle` は `coldaisle.env` を読むために一覧できる）

      ```bash
      sudo systemd-run --pipe --wait --quiet \
           -p User=coldaisle -p Group=coldaisle -p SupplementaryGroups=dialout \
           bash < c1-denied.sh
      ```

      何も出なければ通っています（`systemd-run` の作業ディレクトリは `/` なので、スクリプトは標準入力で渡します。
      スクリプトの中に標準入力を読むコマンドはありません）
   10. **制御設定の4ファイルを置き直した後**（導入先の手順で `install` し直したとき。0134 §2.4 の 4）: 手順 8 の
       `getfacl` に加えて、`coldaisle-authority` だけのアカウントで4ファイルを `cat` できること（default ACL が
       効いたことを、表示ではなく読み取りで確かめる）

       ```bash
       for f in fan-hardware.yaml safety.yaml fan-policy.yaml air-balance.yaml; do
         cat -- "/etc/coldaisle/control-config/$f" > /dev/null || echo "読めない: $f"
       done
       ```

   11. 結果（どの確認が通ったか・`getfacl` の形）を、C1 と C2 のそれぞれの後に #217 に残します。
       **実機のユーザー名・ホスト名・path は書きません**（仮の名前に置き換える）

   C1 と C2 がすべて通り、#217 に結果を残したら、この節の冒頭と 6.1 の「本番での `raise` は使えません」の注記を
   外す PR を作ります（所有者の承認の後）。**C1 だけが通った状態では外しません**（0134 §2.5）。

### 6.8 Learned worker の unit（決定記録 0077 段階 6・0115）

決定の理由は決定記録 [`0115`](decisions/0115-learned-worker-units.md) を見てください。ここに書く名前
（ユーザー・グループ `coldaisle-learn-mpc` / `coldaisle-learn-rl`・unit `coldaisle-learnd-mpc` /
`coldaisle-learnd-supervisor`・`/run/coldaisle/learned-*`・`/etc/coldaisle/learned-channel.yaml`）は**すべて仮の値**です。
変えるなら unit・`tmpfiles.d`・`learned-channel.yaml`・ACL を揃えます。
**実機のユーザー名・ホスト名・path はコミットしません**（AGENTS.md ルール10）。

> **この節の手順で worker の unit を `systemctl enable` しません。** 2つの worker は fand の有効化（6.5）の後に
> 所有者の判断で有効にします。それまでは fand の段階 5 の確認で `start` するだけです。
> **RL worker（`coldaisle-learnd-supervisor.service`）は、RL のユーザー・読み取りの ACL と同時に置きます**
> （ユーザーが無いまま置いて起動すると、systemd が 217/USER で失敗し再試行を続けます。0115 §2.9）。

**誰が何をできるか**（0115 §2.1 / §2.8）

| 役割（仮の名前） | ソケット | 制御設定・`learned-channel.yaml` | Registry（`registry.json`・artifact） | `.registry.lock` | DB・authority・hwmon |
|---|---|---|---|---|---|
| fand（`coldaisle-fan`） | 待ち受ける（**worker のグループには入れない**） | 読む（6.2） | 読む（6.7。`coldaisle-authority` の ACL） | 使わない | 6.1〜6.3 のまま |
| MPC worker（`coldaisle-learn-mpc`） | `learned-mpc/mpc.sock` へ接続 | **読む**（ACL） | **読む**（ACL） | **触らない** | 触らない |
| RL worker（`coldaisle-learn-rl`） | `learned-rl/supervisor.sock` へ接続 | **読む**（ACL） | **読む**（ACL） | **触らない** | 触らない |

- **fand を worker のグループに入れません。** 入れると fand の uid が2つのグループの両方に入り、fand は起動時の
  検査（0077 §2.7）で Learned の経路を開きません。ソケットのグループは setgid の役割のディレクトリ（手順 2）から継ぎます
- worker のユーザーを `coldaisle`・`coldaisle-fan`・`coldaisle-admin`・`coldaisle-authority`・`coldaisle-registry`・
  `dialout` に入れません。読み取り API・AI 層・`coldaisle-eventd` のユーザーを worker のグループに入れません（ルール1）
- 2つのグループに同じユーザーを入れません。fand は起動時と接続ごとに確かめ、重なれば経路を開きません

1. **ユーザーとグループ**

   ```bash
   # 役割ごとの専用ユーザー。主グループが役割のグループ（受付はアカウントの所属で認可する）
   sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin coldaisle-learn-mpc
   sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin coldaisle-learn-rl
   ```

   以前の手順で `coldaisle-learn-rl` のグループだけを作った導入先では、2行目の `--user-group` を
   `--gid coldaisle-learn-rl` に替えます（グループが既にあると `--user-group` は失敗します）。
   2つのグループは RL worker を動かさない間も要ります（fand は2つの役割のソケットを必ず両方開く）

2. **ソケットのディレクトリ**（`tmpfiles.d`。0115 §2.2）

   ```bash
   sudo install -m 0644 /opt/coldaisle/deploy/tmpfiles.d/coldaisle-learned.conf /etc/tmpfiles.d/
   sudo systemd-tmpfiles --create /etc/tmpfiles.d/coldaisle-learned.conf
   sudo stat -c '%A %U:%G %n' /run/coldaisle /run/coldaisle/learned-mpc /run/coldaisle/learned-rl
   ```

   `/run/coldaisle` が `drwx--x--x coldaisle-fan:coldaisle-fan`、役割のディレクトリが
   `drwxr-s--- coldaisle-fan:<役割のグループ>` であること。`/run/coldaisle` の行は fand の unit の `User=` /
   `Group=` / `RuntimeDirectoryMode=` と同じ値です（食い違うと systemd が中身ごと所有者を付け替えます）。
   `/var/run` はリンクなので使いません

3. **経路の設定**（root の所有。fand は主グループで、worker は ACL で読む）

   ```bash
   sudo install -o root -g coldaisle-fan -m 0640 /opt/coldaisle/config/learned-channel.yaml \
        /etc/coldaisle/learned-channel.yaml
   sudoedit /etc/coldaisle/learned-channel.yaml
   ```

   `sockets.mpc.path` を `/run/coldaisle/learned-mpc/mpc.sock`、`sockets.supervisor.path` を
   `/run/coldaisle/learned-rl/supervisor.sock` にします（リポジトリの値は開発用の `var/run/...`）。
   `sockets.*.group` は手順 1 のグループ名にします

4. **worker の読み取り**（POSIX ACL。0115 §2.8。所有者・グループ・mode は変えない）。2つの役割のグループに同じ形で付けます

   ```bash
   for g in coldaisle-learn-mpc coldaisle-learn-rl; do
     # 制御設定（6.7 の手順 1 と同じ形）。親はたどれるだけ（coldaisle.env と control-admin.yaml は読めないまま）
     sudo setfacl -m "g:$g:--x" /etc/coldaisle
     sudo setfacl -m "g:$g:r-x" /etc/coldaisle/control-config
     sudo setfacl -d -m "g:$g:r--" /etc/coldaisle/control-config
     sudo setfacl -m "g:$g:r--" /etc/coldaisle/control-config/{fan-hardware,safety,fan-policy,air-balance}.yaml
     sudo setfacl -m "g:$g:r--" /etc/coldaisle/learned-channel.yaml
     # Registry（6.7 の手順 3 の後）。root に default ACL を付け、書き手が置き直す registry.json にも継がせる
     sudo setfacl -m "g:$g:r-x" /var/lib/coldaisle-registry
     sudo setfacl -d -m "g:$g:r-X" /var/lib/coldaisle-registry
     # 既にある中身。**-R を root に掛けない**（.registry.lock に付いてしまう）
     if [ -e /var/lib/coldaisle-registry/registry.json ]; then
       sudo setfacl -m "g:$g:r--" /var/lib/coldaisle-registry/registry.json
     fi
     if [ -d /var/lib/coldaisle-registry/artifacts ]; then
       sudo setfacl -R -m "g:$g:r-X" /var/lib/coldaisle-registry/artifacts
       # -R -m は access ACL だけ。既にあるディレクトリにも default を付け、後から登録された版を継がせる
       sudo find /var/lib/coldaisle-registry/artifacts -type d \
            -exec setfacl -d -m "g:$g:r-X" {} +
     fi
     # lock は worker に持たせない（O_RDONLY でも flock を取れ、Registry の書き込みを止められる）。
     # root の default ACL から継いだ分を外す。**6.7 の手順 4 で lock を作り直したときも、この行を続けて実行する**
     sudo setfacl -x "g:$g" /var/lib/coldaisle-registry/.registry.lock
   done
   ```

   - `/opt/coldaisle`（コード・`config/metrics.yaml`・`config/model-registry.yaml`）は誰でも読めるので足しません
   - ACL が外れたときは worker が終了コード 5 で止まるか、artifact を読めずに Fallback になるだけです（安全側）

5. **形を確かめます**

   ```bash
   sudo getfacl /etc/coldaisle /etc/coldaisle/control-config /etc/coldaisle/learned-channel.yaml \
        /var/lib/coldaisle-registry /var/lib/coldaisle-registry/.registry.lock
   ```

   `group:coldaisle-learn-mpc` と `group:coldaisle-learn-rl` の行が手順 4 のとおりで、**`.registry.lock` に
   `group:coldaisle-learn-*` の行が無いこと**。unit と同じ資格で、読めて書けないことを確かめます
   （6.4 の手順 4 と同じ `systemd-run`）。判定は `test -r` / `test -w` ではなく実際に開く操作で行います
   （決定記録 0134 §2.4）。読めることは `cat`、書けないことは `: >>`（追記で開くだけで中身は変わらない）が
   **失敗する**こと、読めないことは `cat` が**失敗する**ことで見ます。ファイルが無くても `cat` は失敗するので、
   「読めない」の対象は先に在ることを確かめます

   ```bash
   for u in coldaisle-learn-mpc coldaisle-learn-rl; do
     for f in /etc/coldaisle/control-config/safety.yaml /etc/coldaisle/learned-channel.yaml \
              /var/lib/coldaisle-registry/registry.json; do
       sudo systemd-run --pipe --wait --quiet -p "User=$u" -p "Group=$u" \
            sh -c 'cat -- "$1" > /dev/null && ! (: >> "$1") 2> /dev/null' _ "$f" \
            || echo "期待と違う: $u $f"
     done
     # 読めないこと（どれも権限の error になる）
     for f in /etc/coldaisle/coldaisle.env /etc/coldaisle/control-admin.yaml /var/lib/coldaisle/coldaisle.db \
              /var/lib/coldaisle-authority/authority.json /var/lib/coldaisle-registry/.registry.lock; do
       sudo test -e "$f" || { echo "無い（確かめられない）: $f"; continue; }
       sudo systemd-run --pipe --wait --quiet -p "User=$u" -p "Group=$u" \
            sh -c '! cat -- "$1" > /dev/null 2>&1' _ "$f" || echo "期待と違う: $u $f"
     done
   done
   ```

6. **unit を置いて検証する**（`enable` しない）

   ```bash
   sudo cp /opt/coldaisle/deploy/systemd/coldaisle-learnd-mpc.service \
           /opt/coldaisle/deploy/systemd/coldaisle-learnd-supervisor.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemd-analyze verify /etc/systemd/system/coldaisle-learnd-mpc.service \
        /etc/systemd/system/coldaisle-learnd-supervisor.service
   ```

   - `ExecStart=` は fand と同じく root の所有の venv の interpreter を `-I -m` で起動します
     （`/opt/coldaisle/.venv/bin/python -I -m coldaisle.learned_worker.cli --role mpc|supervisor ...`。決定記録 0157 §2.1）。
     console script（`.venv/bin/coldaisle-learnd`）は本番では使いません
   - `--config-dir`・`--registry-root`・`--learned-channel-config` と `WorkingDirectory=` は fand の unit と同じ値です。
     fand の側を変えたら worker の側も変えます（違うと frame の照合が外れ続け、提案が使われません）
   - **MPC の unit だけ**が `--hint-lockfile /opt/coldaisle/uv.lock`（fand の unit と同じ root の所有のファイル）を持ちます
     （Workload Hint の B1 の Shadow solver の子が部品 `lockfile` を計算するため。決定記録 0152 §2.4 / 0162 §2.5）。
     Supervisor の unit には渡しません（渡すと引数の誤りで終了コード 2）。読めなくても子が `certification_mismatch` を
     返すだけで、基準の提案は変わりません
   - Shadow solver の子は、`learned-channel.yaml` に `hint_shadow` と `limits.max_shadow_record_bytes` /
     `limits.packet_overhead_bytes` があるときだけ、**最初のヒントの依頼で**作られます（fand が B1 の frame を送るまで
     作られません。決定記録 0133 §2.5）。同じ unit・同じ cgroup に入り、`SCHED_IDLE` で動き、unit の停止と親の終了で
     一緒に止まります。`SCHED_IDLE` に下げられない環境では子は何もせずに終わり、そのプロセスの間は作り直されません。
     子と `multiprocessing` の resource tracker も `MemoryMax=` / `TasksMax=` に数えるので、B1 の前に使用量を確かめます
   - B1 の前提として、**本番のホストで**実時間の試験に合格していることを確かめます（決定記録 0133 §2.5 / §2.6）。
     許容幅は `config/hint-shadow-realtime.yaml`（暫定値）です

     ```bash
     # 同じ commit の作業ツリー（開発の clone）で。/opt/coldaisle の venv では走らせない
     #（--no-dev で入れてあり、uv run が venv を同期し直すため）
     uv sync && uv run pytest -m realtime tests/test_hint_shadow_realtime.py
     ```

     本番のホストの CPU の構成（fand と worker が動いている状態）で走らせます
   - `RestartSec=` と資源の上限（`MemoryMax=` など）は暫定値です（0115 §2.6）
   - worker は `After=coldaisle-fand.service` だけを持ち、fand を起動しません。fand が止まっている間は終了コード 3 で
     終わり、`RestartSec` ごとに再起動します（Fallback で運転するだけ）

7. **Learned の経路が開くことを確かめる**（fand の段階 5 の確認に含める。**人が行います**）。fand を起動した後、
   `sudo systemctl start coldaisle-learnd-mpc coldaisle-learnd-supervisor` し、次を見ます

   ```bash
   journalctl -u coldaisle-fand -o cat | grep -E 'Learned の経路|channel_disabled|learned_channel' | tail -n 5
   journalctl -u coldaisle-learnd-mpc -o cat | tail -n 5
   journalctl -u coldaisle-learnd-supervisor -o cat | tail -n 5
   sudo stat -c '%A %U:%G %n' /run/coldaisle/learned-mpc/mpc.sock /run/coldaisle/learned-rl/supervisor.sock
   ```

   - fand が2つの役割で「Learned の経路で待ち受ける」を出し、`channel_disabled` が無いこと。ソケットが
     `srw-rw---- coldaisle-fan:<役割のグループ>` であること（setgid のディレクトリから継いだグループ。fand は
     worker のグループに入っていない）
   - worker が接続して heartbeat を送り、いまの artifact（`observational_replay`）では `model_load_failure` で
     Fallback になること（0077 段階 3 の通常の経路）
   - RL worker が接続して heartbeat を送ること。registry に production の policy が無い間は出力を送らず、fand の Supervisor は
     RulePolicy のまま動くこと（0114）
   - `coldaisle-learn-rl` が `/run/coldaisle/learned-mpc` を、`coldaisle-learn-mpc` が `/run/coldaisle/learned-rl` を
     たどれないこと
   - 結果を #57 に残します。**実機のユーザー名・ホスト名・path は書きません**

### 6.9 起動の形を `-I -m` へ切り替える（以前のテンプレートを置いた導入先。決定記録 0157 §2.6）

決定の理由は決定記録 [`0157`](decisions/0157-hint-runtime-launch-form.md) を見てください。fand・Learned worker の
unit の `ExecStart=` は、以前のテンプレートでは console script（`/opt/coldaisle/.venv/bin/coldaisle-fand` /
`coldaisle-learnd`）でした。いまのテンプレートは root の所有の venv の interpreter を `-I -m` で起動します（6.5 / 6.8）。
以前のテンプレートを `/etc/systemd/system/` に置いた導入先は、次の順で切り替えます。**fand を `enable` する前に行います**
（fand は 0121 の試験中で disabled のまま）。path・unit 名は**仮の値**です。

> **Workload Hint の Stage B の証明書（決定記録 0152）は、この切り替えの後に本番のホストで作ります。**
> 起動の形と `sys.path` が証明書の実行環境の指紋に入るので、切り替えの前に作った証明書は合いません
> （合わなければ B0 に倒れるだけで、冷却の制御は変わりません）。

1. `/opt/coldaisle` を更新し、root で venv を同期します（2 節と同じ形。`uv sync --no-dev`）。
   同期の後に、2 節の `.lock` の `chmod 0644` と `find`（何も出ないこと）もやり直します
2. **置いてある unit だけ**を置き直して読み込ませます。worker の unit をまだ置いていない導入先（6.8 の前）では
   fand の unit だけが対象です（ここで worker の unit を新しく置きません。6.8 の手順で置きます）。
   下の `units` は、`/etc/systemd/system/` に置いてある unit の名前だけを集めます。3〜5 も同じ shell で続けます。
   導入先で書き換えた行（`WatchdogSec=`・`--t-sensor-metric` など。6.2 / 6.5）は、置き直した後に同じく書き換えます
   （`sudo cp` の前に `diff` で差分を見ておきます）

   ```bash
   units=()
   for u in coldaisle-fand coldaisle-learnd-mpc coldaisle-learnd-supervisor; do
     [ -e "/etc/systemd/system/$u.service" ] && units+=("$u")
   done
   echo "${units[@]}"   # 置き直す unit
   for u in "${units[@]}"; do
     diff -u "/etc/systemd/system/$u.service" "/opt/coldaisle/deploy/systemd/$u.service"
     sudo cp "/opt/coldaisle/deploy/systemd/$u.service" /etc/systemd/system/
   done
   sudoedit /etc/systemd/system/coldaisle-fand.service   # 導入先で書き換えていた行を戻す（6.2 / 6.5）
   sudo systemctl daemon-reload
   ```

3. `systemd-analyze verify` で確かめます。`... is not executable` が出ないこと（`/opt/coldaisle/.venv/bin/python` が実在すること）

   ```bash
   for u in "${units[@]}"; do sudo systemd-analyze verify "/etc/systemd/system/$u.service"; done
   ```

4. `ExecStart=` が `-I -m` の形になったことを確かめます。`argv[]=` が
   `/opt/coldaisle/.venv/bin/python -I -m coldaisle.control_daemon ...`（worker は `/opt/coldaisle/.venv/bin/python -I -m coldaisle.learned_worker.cli --role ...`）で
   始まること

   ```bash
   systemctl show -p ExecStart "${units[@]}"
   ```

5. 動いている worker があれば再起動し、動いているプロセスの引数に `-I` と `-m` があることを確かめます
   （止まっている worker は起動しません）

   ```bash
   for u in "${units[@]}"; do
     [ "$u" = coldaisle-fand ] && continue
     systemctl is-active --quiet "$u" || continue
     sudo systemctl restart "$u"
     pid=$(systemctl show -p MainPID --value "$u")
     sudo tr '\0' ' ' < "/proc/$pid/cmdline"; echo
   done
   ```

6. fand は 0121 の手順のまま（disabled）です。0121 の試験で fand を手で起動するときも、unit と同じ
   `/opt/coldaisle/.venv/bin/python -I -m coldaisle.control_daemon ...` の形で起動します
   （`.venv/bin/coldaisle-fand` は使いません）
7. **fand の起動から `READY=1` までの時間を測ります**（決定記録 0157 §5 の 4）。0157 §2.2 の実行環境の指紋は
   起動時に1回、`READY=1` の前に標準ライブラリと site-packages の中身を読みます。その時間が `TimeoutStartSec=` の
   猶予に収まることを確かめます。fand を unit で起動する試験（0080 §2.10 の段階 5）のときに、次の2つの時刻の差を読みます
   （`Type=notify` なので、`ActiveEnter` は `READY=1` を受けた時刻です）

   ```bash
   systemctl show -p ExecMainStartTimestampMonotonic -p ActiveEnterTimestampMonotonic coldaisle-fand
   # 差（マイクロ秒）が起動から READY=1 までの時間。TimeoutStartSec=（unit の値）と比べる
   ```

   - 指紋の計算は、Workload Hint の Stage B の照合を入れる版から加わります。その版へ上げた後に測り直します
   - 起動を何回か繰り返し（再起動の直後の冷えた状態を含めて）、最も長いものを `TimeoutStartSec=` と比べます。
     収まらなければ fand を `enable` せず、別の決定記録で扱います（0157 §5 の 4）
   - 結果（測った回数と最も長い時間）を #288 に残します。**実機のホスト名・path は書きません**

### 6.10 Workload Hint の単調性ゲートの証明書を作る（認証ランナー。決定記録 0152 §2.1 / 0157 / 0160）

決定の理由は決定記録 [`0152`](decisions/0152-hint-monotonic-gate-certificate.md) §2.1・
[`0157`](decisions/0157-hint-runtime-launch-form.md) §2.1・[`0160`](decisions/0160-hint-conditions-digest-scope.md) §2.4 を
見てください。Workload Hint を B1 `shadow_mpc` 以上で使うには、本番のホストで認証ランナーを走らせ、合格したときに
出る証明書を Model Registry に kind `hint_certificate` として登録・昇格します。**ランナーは `--out` の1ファイルしか書きません**
（Registry にも設定にも書かない）。証明書が無い・合わないあいだ、fand は B0（記録だけ）に留まり、冷却の制御は変わりません。

- **6.9 の切り替えの後に**走らせます（起動の形と `sys.path` が実行環境の指紋に入る）
- Thermal Model の昇格・rollback、`/opt/coldaisle` の更新（`uv sync`）、Control Config・較正の変更のあとは作り直します
  （作り直さなければ照合が合わず B0 に倒れるだけ）
- ランナーは起動の直後に自分を `SCHED_IDLE` に下げ、下げられなければ何もせずに終わります（終了コード 3）。
  `-I -m` の形でない起動（console script の `coldaisle-hint-certify` を含む）も何もせずに終わります（終了コード 3）
- 格子の点の数を最初にログに出します。点が多いと時間が掛かります（`SCHED_IDLE` なので fand・worker の邪魔はしない）

path・ユーザーは**仮の値**です。`--config-dir`・`--registry-root`・`--calibration` は **fand の unit の `ExecStart=` と同じ path**、
`--hint-lockfile` は root の所有の `/opt/coldaisle/uv.lock` を渡します。制御設定と Registry を読むので、6.7 の承認者
（制御設定の読み取りと Registry の読み取りを持つ人）が自分の uid で走らせます。

```bash
/opt/coldaisle/.venv/bin/python -I -m coldaisle.hint_certify \
  --config-dir /etc/coldaisle/control-config \
  --metrics /opt/coldaisle/config/metrics.yaml \
  --registry-root /var/lib/coldaisle-registry \
  --registry-limits /opt/coldaisle/config \
  --calibration /opt/coldaisle/config/calibration.json \
  --hint-lockfile /opt/coldaisle/uv.lock \
  --out "$HOME/hint-certificate.json"
echo $?   # 0 = 合格（証明書を書いた）/ 1 = 不合格 / 3 = 起動の形・SCHED_IDLE / 4 = 入力を読めない / 5 = --out を書けない
```

- 不合格（1）のときは証明書を書きません。ログの `reason` が理由です（`grid_point_unsolved`: 格子の点で解けなかった・
  `monotonicity_violated`: ヒント有りの解が基準より冷却を弱めた・`window_metrics_mismatch` / `temperature_metric_not_in_window`:
  格子の軸と artifact の window の metric が合わない・`thermal_model_unbindable`: 較正の不一致などで束縛できない ほか）。
  `first_point` は最初の点の軸の**位置**（値は載せない）
- `--out` が既にあれば上書きしません（終了コード 5）
- 合格したら、証明書を `coldaisle-registry register` → `validate` → 承認ファイル付きの `promote` で登録します
  （metadata の欄の意味は `docs/model-registry.md` の #288 の項）。承認者は、昇格の前に 0133 §2.6 の B1 の他の前提
  （RulePolicy の本番値・本番のホストでの実時間の試験の合格）が揃っていることを確かめ、承認ファイルの `reason` に書きます
  （0152 §5 の 3）
