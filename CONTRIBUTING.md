# 開発のしかた

作者の環境に合わせた個人用のツールです。不具合の報告は歓迎しますが、変更の提案（PR）は受け取れるとは限りません。

## どこに何があるか

| 場所 | 中身 |
|---|---|
| `app/` | 画面と、ファイルの移動・取り消し・記録（Rust + GPUI） |
| `worker/` | 走査・解析・候補作り・検索（Python） |
| `schema/` | DB の形、設定の既定値、アプリとワーカーのやりとりの形 |
| `scripts/` | 環境作り・確かめ・毎日使う場所へ入れる・毎晩の取り込み |
| `tests/golden/` | Rust と Python で同じ答えになるべき例 |
| `docs/` | [設計書と記録](docs/README.md) |

作りは [docs/design.md](docs/design.md)、守る決まりは [AGENTS.md](AGENTS.md) にあります（コーディング AI への指示ですが、人が直すときも同じです）。

## 環境を作る

[README の「インストール」](README.md#インストール)の 1 と 2 のとおりです。`setup_env.ps1` は、git の pre-push フックも有効にします。

テストは作り物の動画を ffmpeg で作るので、`ffmpeg` を PATH に入れておきます（`winget install Gyan.FFmpeg` など。アプリを使うだけなら要りません）。

## 確かめる

```powershell
pwsh -File scripts\check.ps1
```

ruff、`app/` の `cargo fmt`・`clippy`・`test`、`worker/` の GPU の要らないテストをまとめて流します（ビルド済みなら 1 分弱。初回のビルドだけ長くかかります）。push のたびにも自動で走り、通らなければ push しません。`app/` の分と `worker/` の分は、1 日以内に同じ中身で通っていれば飛ばします（全部回すには `-All`）。PR と main では、CI（`.github/workflows/ci.yml`）も同じものを回します。

GPU とモデルの要るテスト：

```powershell
$env:PMM_MODELS_DIR="$PWD\models"; worker\.venv\Scripts\python -m pytest worker\tests -m gpu
```

モデルの写しは、リポジトリのフォルダの `models\` に置きます（git には入れません。`.gitignore` で外してあります）。中の並びと配布元は [docs/models.md](docs/models.md) にあり、`scripts\copy_models.py` も既定でここから写します。本番の data_dir の `models` は使いません。

テストとデモには作り物のデータだけを使います。本物の写真・動画・DB には触りません。

## Python の部品を足す

`worker\` の中で `uv add 名前`（テスト・lint 用は `uv add --dev 名前`）のあと、`scripts\setup_env.ps1` を実行します。

## PR

main へは直接 push せず、ブランチから PR を作ります。squash でマージするので、PR のタイトルと本文がそのままコミットになります。本文は「## 内容」と「## 確かめたこと（手元）」です。
