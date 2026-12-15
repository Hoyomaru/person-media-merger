# person-media-merger（pmm）

人物ごとに分けた写真・動画のフォルダ（TrueNAS 上）を整理する、自分用のツールです。重複と切り抜きを見つけて退避し、顔から人物をまとめ、1 人 1 フォルダの新しい構成へ移します。ファイルを消すことはありません。移動はすべて記録されていて、バッチごとに取り消せます。何をどこへ移すかは、必ず持ち主が確認画面で決めます。

詳しい目的は [PRODUCT.md](PRODUCT.md)、文書の一覧は [docs/README.md](docs/README.md) にあります。

> [!NOTE]
> 作者の環境（Windows 11・TrueNAS・NVIDIA GPU）に合わせた個人用のツールです。ほかの環境での動作は確かめていません。不具合の報告は歓迎しますが、対応できるとは限りません。

## 必要なもの

- Windows 11 と PowerShell 7
- uv（Python の部品を入れる道具。`winget install astral-sh.uv` で入ります。Python 3.14 は uv が見つけるか、なければ用意します）
- CUDA が使える NVIDIA の GPU（顔・画像の解析に使います）
- 写真・動画を置いた NAS の共有（移動の前に TrueNAS のスナップショットを確かめます）

## インストール

1. 環境を作ります。部品は `uv.lock` の版とハッシュのとおりに `.venv` へ入り、最後に GPU が使えるかを確かめます。作り直すときも、このスクリプトを使ってください。

   ```powershell
   pwsh -File scripts\setup_env.ps1
   ```

2. 解析に使うモデルを取ってきます（既定の置き場は `D:\Tools\person-media-merger-data\models`）。

   ```powershell
   pwsh -File scripts\download_models.ps1
   ```

3. 設定の見本をコピーして、自分の環境に書き換えます。少なくとも `roots`（写真・動画の場所）と `[snapshot]`（TrueNAS のホスト・API キーのファイル・データセット）が必要です。`config.toml` は git に入れません。

   ```powershell
   Copy-Item config.example.toml config.toml
   ```

4. 環境を確かめます（GPU と速さを記録し、写真・動画のフォルダに届くか、TrueNAS のスナップショットを確かめられるかも見ます。移動の画面で初めて設定の誤りに気づくことがなくなります）。

   ```powershell
   .venv\Scripts\pmm.exe check-env --config config.toml
   ```

5. デスクトップにメニューのショートカットを置きます（任意）。

   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\make_shortcut.ps1
   ```

## 使い方

- **メニュー**：`menu.cmd` をダブルクリックします。番号でコマンドを選べて、「おすすめ」が次にやることを 1 つ出します。
- **ファイルを足したあと**：メニューの 8、または `pmm update --config config.toml`。探す → 解析 → 人物 → 人物さがし を順に行います（特徴タグは `[people] target_dir` を設定したときだけ）。
- **確認画面**：メニューの 9、または `pmm serve --config config.toml`。この PC からだけ開けるページがブラウザで開きます（`--no-browser` を付けると自動では開かず、アドレスだけを表示します。環境変数 `PMM_NO_BROWSER` があるときや、Claude Code・Codex などのコーディング AI の中で動かしたときも開きません）。ホームの「次にやること」から作業を始められます。
- **Pre を人物ごとにまとめて移す**：確認画面の左の「人物ごとにまとめて移す」。迷わない Pre のフォルダを、人物ごとにまとめて人物別へ移せます。残りは人物さがしの窓で。
- **移したあとの残り**：確認画面の左の「移したあとの残り」。人物別へ移したあとに元の Pre のフォルダに残った顔なし・未解析のファイルを、同じフォルダの写真が移った先へ、フォルダごとに見てまとめて移せます。
- **人物さがしの窓**：メニューの 6、または `pmm watch --config config.toml`。エクスプローラーで開いた Pre のフォルダに合わせて、誰でありうるかを出します。

コマンドの一覧は `pmm --help`、作業の順と細かいことは [docs/runbook-lumps.md](docs/runbook-lumps.md) を見てください。

### 記録（ログ）

時間のかかるコマンド（`update`・`analyze`・`scan`・`dups`・`framegrab`・`people`・`lookup`・`tags` など）は、画面に出したことを `data_dir\logs\pmm-日付.log` にも残します。始めと終わり（終了コードとかかった時間）、警告、止まったときのエラーの中身も入ります。進み具合の表示は最後の状態だけを残します。90 日より古い記録は、次に記録を取るときに消します。`serve` は警告とエラー（トレースバック付き）だけを、同じファイルに `[serve]` を付けて残します。`watch`・`menu` は記録しません。

### 毎晩の取り込み（任意）

`pmm update` を毎晩動かすタスクを、タスク スケジューラに登録できます（ログオン中だけ動きます。PC が止まっている夜は飛ばします）。

```powershell
powershell -ExecutionPolicy Bypass -File scripts\register_nightly.ps1 -Time 03:00
```

- ほかの時間のかかる pmm が動いているときは始めません
- 止まったときは画面にメッセージを出します。最後の結果は `.pmm-nightly.json`、出したことは上の記録にあります
- 外すときは `-Remove`

## 開発メモ

- 部品：`pyproject.toml` に書き、版は `uv.lock` で固定します。足すときは `uv add 名前`（テスト・lint 用は `uv add --dev 名前`）のあと `scripts\setup_env.ps1`。insightface が連れてくる CPU 版の `onnxruntime`・`opencv-python` は、`[tool.uv] exclude-dependencies` で入らないようにしてあります（`tests/test_uv_lock.py` が lock を確かめます）
- テスト：`.venv\Scripts\python -m pytest -m "not gpu and not twodrives"`（`gpu` は GPU とモデル、`twodrives` は C: と D: の両方が要るテストです）
- 画面の確認：`scripts\ui_demo.py` が、作り物のデータだけで確認画面を起動します（実際の写真・動画や `config.toml` は使いません）。
- lint：ruff（dev の部品として入っています。設定は `pyproject.toml`）。`.venv\Scripts\python -m ruff check src tests scripts tools`
- 画面の動きを確かめる：`pwsh -File scripts\ui_test.ps1`（Playwright で、デモに対して Z の取り消し・Enter の一度きり・見た行の確定・エラー表示・各画面のコンソールエラーを確かめます。テストのファイルを 6 つ同時に回して約 40 秒。1 つずつ回すときは `-n 0`。Playwright はアプリの環境に入れず、`tools\ui` の別の uv プロジェクトに入っています）
- まとめて確かめる：`pwsh -File scripts\check.ps1`（ruff、作り直し中の `app/` の `cargo fmt`・`clippy`・`test`、`gpu`・`twodrives` 以外のテストを 8 並列で。約 1〜2 分。`app/` の初回のビルドだけ数分かかります）
- push の前に自動で：`scripts\setup_env.ps1` が git の pre-push フック（`.githooks/pre-push`）を有効にし、push のたびに `check.ps1` が走ります。通らなければ push しません。どうしても今だけ飛ばすときは `git push --no-verify`

## ライセンス

コードは [MIT License](LICENSE) です。

顔の解析に使う InsightFace の学習済みモデル（buffalo_l。初めて使うときに InsightFace が自動で取ってきます）は、**非商用の研究目的に限って**使えます。このリポジトリにはモデルを含めていません。使う前に [InsightFace のライセンス](https://github.com/deepinsight/insightface#license) を確かめてください。そのほかのモデル（DINOv2・SigLIP 2）は Apache 2.0 です。
