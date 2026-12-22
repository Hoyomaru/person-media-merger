# person-media-merger（pmm）

人物ごとに分けた写真・動画のフォルダ（NAS 上）を整理する、自分用の Windows アプリです。写真と動画から顔を見つけ、似ている人物を候補に出し、1 人 1 フォルダにまとめます。**写真・動画を消すことはありません。** 移動はすべて記録され、取り消せます。何をどこへ移すかは、必ず持ち主が決めます。

何のためのものかは [PRODUCT.md](PRODUCT.md)、作りは [docs/rewrite-design.md](docs/rewrite-design.md)、文書の一覧は [docs/README.md](docs/README.md) にあります。

> [!NOTE]
> 作者の環境（Windows 11・TrueNAS・NVIDIA GPU）に合わせた個人用のツールです。ほかの環境での動作は確かめていません。不具合の報告は歓迎しますが、対応できるとは限りません。

## 作り

- `app/`: 画面と、ファイルの移動・取り消し・記録（Rust + GPUI。`pmm.exe`）
- `worker/`: 走査・解析・候補作り・検索（Python 3.14 + ONNX Runtime（CUDA）。`pmm-worker`）。アプリが必要なときに起こします
- `schema/`: DB の形、設定の既定値、アプリとワーカーのやりとりの形

DB・特徴・サムネ・記録は、1 つのフォルダ（data_dir）に入ります。写真・動画のフォルダには、道具のファイルを置きません。

## 必要なもの

- Windows 11 と PowerShell 7
- CUDA が使える NVIDIA の GPU（解析に使います）
- uv（`winget install astral-sh.uv`）。Python 3.14 は uv が見つけるか、なければ用意します
- rustup（`winget install Rustlang.Rustup`）と、Visual Studio の C++ ビルドツール

## インストール

1. 環境を作ります。部品は lock の版のとおりに入り、最後に GPU が使えるかを確かめます。作り直すときも、このスクリプトを使います。

   ```powershell
   pwsh -File scripts\setup_env.ps1
   ```

2. アプリをビルドします。

   ```powershell
   cd app
   cargo build --release -p pmm-app
   ```

3. はじめてのときは、空のフォルダに data_dir を作ります（空の DB と、設定の `pmm.toml`）。写真・動画のフォルダの外に作ってください。細かい設定は `pmm.toml` に足せます（書けるものと既定値は `schema/config_defaults.toml`）。

   ```powershell
   worker\.venv\Scripts\pmm-worker init --data-dir <空のフォルダ> --person-root <人物ごとのフォルダがある場所> --unsorted-root <まだ振り分けていないファイルの場所>
   ```

4. モデルのファイルを、解析が読む場所（data_dir の `models`。`pmm.toml` の `[analysis] models_dir` で変えられます）に置きます。新しい 3 つのモデルの配布元と SHA-256 は [docs/rewrite-models-plan.md](docs/rewrite-models-plan.md) の 3.4 にあります。集めたフォルダから写すときは、次のコマンドが SHA-256 も確かめます。InsightFace の buffalo_l は `models\insightface\models\buffalo_l` に置きます。

   ```powershell
   worker\.venv\Scripts\python scripts\copy_models.py --source <集めたフォルダ> --data-dir <data_dir>
   ```

5. アプリを開きます。

   ```powershell
   app\target\release\pmm.exe --data-dir <data_dir>
   ```

   `--dry-moves` を付けると、ファイルを動かさずに計画だけを出します。

はじめて試すときは、作り物のデモを使えます（GPU もモデルも要りません）。行き先は空のフォルダにします。

```powershell
worker\.venv\Scripts\pmm-worker demo --to <空のフォルダ>
app\target\release\pmm.exe --data-dir <空のフォルダ>\data
```

### ショートカットと毎晩の取り込み（任意）

```powershell
powershell -ExecutionPolicy Bypass -File scripts\make_app_shortcut.ps1 -DataDir <data_dir>
powershell -ExecutionPolicy Bypass -File scripts\register_nightly_app.ps1 -DataDir <data_dir> -Time 03:00
```

- 毎晩の取り込みは、「全部まとめて」を窓を出さずに流します。ファイルは動きません
- ログオン中だけ動きます。PC が止まっている夜と、アプリが開いている夜は飛ばします。長くても 12 時間で止まり、次の夜に続きから進みます
- 記録は `<data_dir>\logs\run-all.log`、最後の結果は `<data_dir>\logs\nightly.json` にあります。止まったときは画面にメッセージが出ます
- 外すときは `scripts\register_nightly_app.ps1 -Remove`

## 使い方

ファイルを足したら、「処理」の「全部まとめて」（`A`）を押します（毎晩の取り込みを登録していれば、自動です）。走査 → 解析 → 役割の推定 → 人物の同期 → 候補作り → 切り抜き探し が続けて流れます。

画面は `Ctrl+1`〜`Ctrl+9` で切り替えます。使えるキーは、いつも画面の下に出ています。

| 画面 | すること |
|---|---|
| 1 振り分け | まだ人物の決まっていないファイルを、候補（似ている 3 人）から選んで移す |
| 2 人物 | 人物の名前・分類を変える、2 人をまとめる、別人のファイルを外へ出す |
| 3 フォルダの役割 | フォルダが分類・人物・グループ・振り分ける場所のどれかを決める |
| 4 統合候補 | 同じ人らしい 2 人を見て、まとめるか別人かを決める |
| 5 混入候補 | その人らしくないファイルを見て、外へ出すか残すかを決める |
| 6 切り抜き | 動画のコマを切り出しただけの画像を見て、退避するかを決める |
| 7 検索 | 画像か動画を落とす（または `Ctrl+V`）と、写っている顔に似ている人物とファイルを出す |
| 8 記録 | これまでの操作を見て、取り消す |
| 9 処理 | 走査や解析を流す・止める・順番を変える |

小窓は、エクスプローラーで開いているフォルダに合わせて候補を出します。`1` `2` `3` でそのまま移せます。

フォルダの役割・検索・処理のほかの画面と小窓では、`Ctrl+Z` で最後の操作を戻せます。もっと前の操作は「記録」から戻します。

### バックアップと記録

- DB は、1 日 1 回、アプリを開いたときに `<data_dir>\backups` へ写します（7 世代）。DB の形を新しくする前にも写します
- NAS のスナップショットは、このツールでは取りません。NAS の側で定期的に取ってください
- ワーカーの記録は `<data_dir>\logs\worker.log`（「処理」の「ログを開く」）

## 開発メモ

- まとめて確かめる：`pwsh -File scripts\check.ps1`（ruff、`app/` の `cargo fmt`・`clippy`・`test`、`worker/` の GPU の要らないテスト。約 30 秒。初回のビルドだけ長くかかります）
- push の前に自動で：`setup_env.ps1` が git の pre-push フックを有効にし、push のたびに `check.ps1` が走ります。通らなければ push しません
- GPU とモデルの要るテスト：`$env:PMM_MODELS_DIR="<モデルのフォルダ>"; worker\.venv\Scripts\python -m pytest worker\tests -m gpu`
- Python の部品を足す：`worker\` の中で `uv add 名前`（テスト・lint 用は `uv add --dev 名前`）のあと `scripts\setup_env.ps1`
- 決まりごとは [CLAUDE.md](CLAUDE.md) にあります
- 作り直す前の pmm（Python とブラウザの画面）は、タグ `v25-final` にあります

## ライセンス

コードは [MIT License](LICENSE) です。

モデルのファイルは、このリポジトリに含めていません。それぞれの配布元の条件に従ってください。特に、InsightFace の buffalo_l は**非商用の研究目的に限って**使えます（[InsightFace のライセンス](https://github.com/deepinsight/insightface#license)）。
