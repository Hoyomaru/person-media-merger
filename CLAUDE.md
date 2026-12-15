# CLAUDE.md — person-media-merger（pmm）

NAS 上の人物別の写真・動画の重複を退避し、顔で人物をまとめて 1 人 1 フォルダに移すツール（Python 3.14・uv・SQLite・ONNX Runtime（CUDA）・ローカル Web 画面）。
使い方は README.md、何のためのものかは PRODUCT.md、画面の見た目の決まりは DESIGN.md、作業の手順は docs/ にある。触る前に該当するものを読む。

## 確かめるコマンド

変えたら push の前にこれを通す。pre-push フック（`.githooks/pre-push`）も同じものを回し、通らなければ push しない。

```
pwsh -File scripts\check.ps1      # ruff、app/ の cargo fmt・clippy・test、gpu・twodrives 以外のテスト（8 並列、約 1 分）、tests/golden の確かめ、worker/ の ruff と pytest
pwsh -File scripts\ui_test.ps1    # 画面を変えたとき：Playwright でデモ画面を確かめる（約 35 秒。1 つずつは -n 0）
```

1 ファイルだけなら `.venv\Scripts\python -m pytest tests\test_db.py -q`。

## 進め方

- **CI はない**（GPU と NAS が要るので、意図して手元だけ）。`check.ps1` と pre-push フックが頼り。`git push --no-verify` は文章だけの直しなど、持ち主に言われたときだけ。
- main へ直接 push しない。ブランチを切って PR を作り、手元で `check.ps1` が通ったことを PR に書く（ルールセットは強制 push と削除を止めるだけで、直接 push は止まらないので、決まりとして守る）。
- 待つべき CI がないので、auto-merge はオフのまま（付けても待つものがなく、すぐマージされるだけ）。手元で `check.ps1` が通り、PR を作ったら、コーディング AI がそのまま squash マージしてよい（持ち主の了承済み）。
- squash でマージされ、PR のタイトルと本文がそのままコミットになる。タイトルは「何をするか（補足）」、本文は「## 内容」と「## 確かめたこと（手元）」。
- コードのコメントと docstring は英語、README・docs・PR・画面の文言は日本語。

## 気をつけること

- 大原則は **消さない・全部記録・取り消せる**（PRODUCT.md）。写真・動画を消す・上書きする処理を足さない。動かすのは持ち主が確かめたものだけで、記録（journal）を残し、まとめて取り消せるようにする。
- 本物の写真・動画、`config.toml`、DB に触るテストやデモを書かない。データは `tests/*_fixtures.py` と `scripts\ui_demo.py` の作り物だけを使う。
- 部品は `uv add 名前`（テスト・lint 用は `uv add --dev 名前`）のあと `scripts\setup_env.ps1`。作り直しのワーカー（`worker/`）は uv の別のプロジェクトなので、`worker\` の中で `uv add` する。CPU 版の `onnxruntime`・`opencv-python` は入れない（`[tool.uv] exclude-dependencies`。`tests/test_uv_lock.py` が確かめる）。
- GPU とモデルが要るテストには `@pytest.mark.gpu`、C: と D: の両方が要るテストには `@pytest.mark.twodrives` を付ける。マーカーの書き間違いはエラーになる（`--strict-markers`）。
- pytest の並列は 8〜14。`-n auto`（20 並列）は `can't start new thread` で落ちる。
- テスト用の動画は `%TEMP%\pmm-test-clips` に残して使い回す（消しても作り直すだけ）。
- テストにドライブ文字を決め打ちしない（`twodrives` のテストを除く）。
- DB の形（`src/pmm/schema.sql`）を変えるときは `src/pmm/db.py` の先頭の手順に従う（今の形を `tests/fixtures/schema_v{版}.sql` に残す・版を上げる・`tests/test_db_schema.py` のハッシュを直す・上げ方の Step を足す）。schema.sql だけを変えるとテストが落ちる。
- コメントの「設計書 〇章」は公開していない設計書を指す。
- 画面を確かめるために `pmm serve` を起動するときは `--no-browser` を付ける（コーディング AI の環境変数 `AI_AGENT`・`CLAUDECODE` などがあれば付け忘れても開かないが、念のため付ける）。本物の `config.toml` では起動せず、デモは `scripts\ui_demo.py` を使う。
