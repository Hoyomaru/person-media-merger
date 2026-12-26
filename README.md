![pmm — 1 人に、1 フォルダ。](docs/images/banner.png)

# person-media-merger（pmm）

A Windows app that sorts a private photo and video collection into one folder per person, by face.

人物ごとに分けた写真・動画のフォルダ（NAS 上）を整理する、自分用の Windows アプリです。写真と動画から顔を見つけ、似ている人物を候補に出し、1 人 1 フォルダにまとめます。

![pmm の振り分けの画面。左に振り分ける場所、中央に写真と動画、右に似ている人物の候補が 3 人、顔を並べて出る（人物も写真もすべて作り物）](docs/images/sort.png)

## 何ができるか

- **振り分け**：新しい写真・動画に似ている人物を 3 人まで出し、`1` `2` `3` のキー 1 つでその人のフォルダへ移す
- **小窓**：エクスプローラーで開いているフォルダに合わせて候補を出し、その場で移す
- **人物の整理**：同じ人らしい 2 人をまとめ、別人のファイルを外へ出す
- **切り抜き探し**：動画のコマを切り出しただけの画像を見つけて退避する
- **検索**：画像か動画を落とすと、写っている人に似ている人物とファイルを出す
- **毎晩の取り込み**：新しいファイルの走査から候補作りまでを、夜のうちに済ませる

何をどこへ移すかは、必ず持ち主が決めます。**写真・動画を消すことはありません。** 移動はすべて記録され、取り消せます。

> [!NOTE]
> 作者の環境（Windows 11・TrueNAS・NVIDIA GPU）に合わせた個人用のツールです。ほかの環境での動作は確かめていません。不具合の報告は歓迎しますが、対応できるとは限りません。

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

3. はじめてのときは、空のフォルダに data_dir を作ります（空の DB と、設定の `pmm.toml`）。写真・動画のフォルダの外で、このリポジトリの外に作ってください（中だと断られます）。細かい設定は `pmm.toml` に足せます（書けるものと既定値は `schema/config_defaults.toml`）。

   ```powershell
   worker\.venv\Scripts\pmm-worker init --data-dir <空のフォルダ> --person-root <人物ごとのフォルダがある場所> --unsorted-root <まだ振り分けていないファイルの場所>
   ```

4. モデルのファイルを、解析が読む場所（data_dir の `models`。`pmm.toml` の `[analysis] models_dir` で変えられます）に置きます。新しい 3 つのモデルの配布元と SHA-256 は [docs/models.md](docs/models.md) にあります。集めたフォルダから写すときは、次のコマンドが SHA-256 も確かめます。InsightFace の buffalo_l は `models\insightface\models\buffalo_l` に置きます。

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

### 毎日使う場所へ入れる（任意）

開発とは分けて使うときは、アプリ・ワーカー・夜間用のスクリプトを 1 つのフォルダに入れます。data_dir もその中の `data` に置けば、使うものが全部 1 か所にまとまります。リポジトリを直しても、入れ直すまで使う側は変わりません（[docs/design.md](docs/design.md) 6.6 節）。

```powershell
pwsh -File scripts\install_app.ps1 -To <入れる先>
<入れる先>\pmm.exe
```

`pmm.exe` は、ダブルクリックでも開けます。引数なしのときは、隣の `data` を開きます。data_dir を別の場所に置いたときは、`--data-dir <data_dir>` を付けてください。

### ショートカットと毎晩の取り込み（任意）

入れた先の `scripts` から登録すると、入れたアプリが動きます（リポジトリの `scripts` からなら、リポジトリのアプリ）。

```powershell
powershell -ExecutionPolicy Bypass -File <入れる先>\scripts\make_app_shortcut.ps1 -DataDir <data_dir>
powershell -ExecutionPolicy Bypass -File <入れる先>\scripts\register_nightly_app.ps1 -DataDir <data_dir> -Time 03:00
```

- 毎晩の取り込みは、「全部まとめて」を窓を出さずに流します。ファイルは動きません
- ログオン中だけ動きます。PC が止まっている夜は飛ばします。長くても 12 時間で止まり、次の夜に続きから進みます
- アプリを開いたままの夜は、PC に 10 分間だれもさわっていなければ、アプリが代わりに取り込みます
- 途中で止まったときは、画面にメッセージが出ます。飛ばした夜、止まった夜、1 日以上取り込んでいないときは、アプリの上にも知らせが出て、そこから「いま全部まとめて流す」を押せます
- 記録は `<data_dir>\logs\run-all.log`、最後の結果は `<data_dir>\logs\nightly.json` にあります
- 外すときは `<入れる先>\scripts\register_nightly_app.ps1 -Remove`

## 使い方

ファイルを足したら、「処理」の「全部まとめて」（`A`）を押します（毎晩の取り込みを登録していれば、自動です）。走査 → 解析 → 役割の推定 → 人物の同期 → 候補作り → 切り抜き探し が続けて流れます。

画面は `Ctrl+1`〜`Ctrl+9` で切り替えます。画面の名前の右の数は、まだ決めていないものの残りです。使えるキーは、いつも画面の下に出ています。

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

振り分けでは、まとめて片付けることもできます。

- `B`: 同じ人物らしいフォルダを並べ、印を付けたものを一度に移す
- `T` を押してから `1` `2` `3`: いろいろな人が混ざったフォルダから、その人の分だけを移す

小窓は、`Ctrl+0` か、メイン窓の左下の「小窓」で出します（もう一度で閉じます）。エクスプローラーで開いているフォルダに合わせて候補を出します。`1` `2` `3` でそのまま移せます。

フォルダの役割・検索・処理のほかの画面と小窓では、`Ctrl+Z` で最後の操作を戻せます。もっと前の操作は「記録」から戻します。

### バックアップと記録

- DB は、1 日 1 回、アプリを開いたとき（開いたままなら日が変わったとき）に `<data_dir>\backups` へ写します（7 世代）。DB の形を新しくする前にも写します
- この写しは DB と同じドライブにあるので、ドライブの故障には備えられません。`<data_dir>\backups` を、お使いのバックアップの対象に入れてください（人物・判断・移動の記録は、作り直せません）
- NAS のスナップショットは、このツールでは取りません。NAS の側で定期的に取ってください
- ワーカーの記録は `<data_dir>\logs\worker.log`（「処理」の「ログを開く」）

## 作り

- `app/`: 画面と、ファイルの移動・取り消し・記録（Rust + GPUI。`pmm.exe`）
- `worker/`: 走査・解析・候補作り・検索（Python 3.14 + ONNX Runtime（CUDA）。`pmm-worker`）。アプリが必要なときに起こします
- `schema/`: DB の形、設定の既定値、アプリとワーカーのやりとりの形

DB・特徴・サムネ・記録は、1 つのフォルダ（data_dir）に入ります。写真・動画のフォルダには、道具のファイルを置きません。

## 開発する人へ

何のためのものかは [PRODUCT.md](PRODUCT.md)、作りは [docs/design.md](docs/design.md)、文書の一覧は [docs/README.md](docs/README.md) にあります。確かめ方・部品の足し方・PR の出し方は [CONTRIBUTING.md](CONTRIBUTING.md) にあります。作り直す前の pmm（Python とブラウザの画面）は、タグ `v25-final` にあります。

## ライセンス

コードは [MIT License](LICENSE) です。

モデルのファイルは、このリポジトリに含めていません。それぞれの配布元の条件に従ってください。特に、InsightFace の buffalo_l は**非商用の研究目的に限って**使えます（[InsightFace のライセンス](https://github.com/deepinsight/insightface#license)）。
