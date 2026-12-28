# AGENTS.md — person-media-merger（pmm）

NAS 上の人物別の写真・動画を、顔で人物ごとにまとめて 1 人 1 フォルダに移すツール。画面と移動は Rust + GPUI のアプリ（`app/`）、走査・解析・候補作りは Python 3.14 のワーカー（`worker/`。uv・ONNX Runtime（CUDA））で、SQLite の DB を共有する。
使い方は README.md、何のためのものかは PRODUCT.md、作りと決まりは docs/design.md（画面は 6.3 節）、作り直しの計画と決めた理由は docs/history/ にある。触る前に該当するものを読む。

## 確かめるコマンド

変えたら push の前にこれを通す。pre-push フック（`.githooks/pre-push`）も同じものを回し、通らなければ push しない。Rust とワーカーのそれぞれは、1 日以内に同じ中身で通っていれば飛ばす（リポジトリの外のもの、たとえば ffmpeg や `.venv` を変えたあとは `-All` で全部回す）。

```
pwsh -File scripts\check.ps1      # ruff、app/ の cargo fmt・clippy・test、worker/ の gpu 以外の pytest
```

一部だけなら、`app\` で `cargo test -p pmm-ui --lib -- 名前`、ワーカーは `worker\.venv\Scripts\python -m pytest worker\tests\test_scan.py -q`。
画面を大きく変えたときは、`app\` で `cargo test -p pmm-ui --test snapshot -- --ignored` で絵を撮って目で見る（窓は画面の外。作り物のデモだけ）。直した画面だけなら、`PMM_SNAPSHOT_ONLY=people,pairs` のように名前を渡すと 1 枚 5〜10 秒で済む（全部は 35 秒。名前は `app/crates/pmm-ui/tests/snapshot.rs` の `SCREENS` と `sort`・`search`）。

## 進め方

- **CI は `check.ps1` と同じものだけ**（`.github/workflows/ci.yml`。GPU とモデルの要るテストは手元だけ）。文章だけの変更と、PR で通った（回っている途中の）中身のままの main では回らない。必須のチェックにはしていない。まず `check.ps1` と pre-push フックで確かめる。`git push --no-verify` は文章だけの直しなど、持ち主に言われたときだけ。
- main へ直接 push しない。ブランチを切って PR を作り、手元で `check.ps1` が通ったことを PR に書く（ルールセットは強制 push と削除を止めるだけで、直接 push は止まらないので、決まりとして守る）。
- 必須のチェックがないので、auto-merge はオフのまま（付けても待つものがなく、すぐマージされるだけ）。CI の終わりは待たずに進めてよく、落ちたら直す。手元で `check.ps1` が通り、PR を作ったら、コーディング AI がそのまま squash マージしてよい（持ち主の了承済み）。
- squash でマージされ、PR のタイトルと本文がそのままコミットになる。タイトルは「何をするか（補足）」、本文は「## 内容」と「## 確かめたこと（手元）」。
- コードのコメントと docstring は英語、README・docs・PR・画面の文言は日本語。

## 待ち時間を作らない

ここでの作業は、道具の時間の 8 割が「終わるのを待つ」時間だった（2026-12-25〜28 の履歴）。

- 長い処理（`check.ps1`・push・ビルド・絵・CI）を待つ呼び出しを、ほかの呼び出しと同じ通で並べない。順番に実行され、0.01 秒の `tail` まで終わりを待つ（170 秒になった例がある）。先に読むものを読んでから待つ。同じ処理を待つ呼び出しを、1 通に 2 つ以上入れない。
- 長い処理は裏で始め、終わりの知らせで続ける（Claude Code なら Bash の `run_in_background`）。その間は、次の調べものや PR の文章を進める。確かめている途中のファイルは直さない（`check.ps1` は、途中で変わった中身を通ったことにしない）。
- CI の終わりは待たない。結果が要るときだけ、裏で `gh event listen --resource PR の URL --event com.github.pull_request.check_suite.status.changed.v1` を待つ（くり返し見に行かない）。
- Rust の依存を作り直させない（約 5 分かかる）。`RUSTC_BOOTSTRAP`・`RUSTFLAGS` などの環境変数、別の `CARGO_TARGET_DIR`、`cargo build -p pmm-app` は使わない。アプリの exe は、`cargo test --workspace` が作る `app\target\debug\pmm.exe` で足りる。

## 気をつけること

- 大原則は **消さない・全部記録・取り消せる**（PRODUCT.md）。写真・動画を消す・上書きする処理を足さない。動かすのは持ち主が確かめたものだけで、記録（`move_log`）を残し、取り消せるようにする。
- 本物の写真・動画・data_dir・DB に触るテストやデモを書かない。デモは `pmm-worker demo --to 空のフォルダ` の作り物だけを使う。
- 本番は、`scripts\install_app.ps1` でリポジトリの外の 1 つのフォルダに入れたもの（アプリ・ワーカー・data_dir・毎晩の取り込みが全部そこにある。docs/design.md 6.6）。リポジトリの変更は入れ直すまで本番に届かない。入れ直すのは main にマージしたあとで、アプリが閉じていて毎晩の取り込みが動いていないときにする。
- 部品は `worker\` の中で `uv add 名前`（テスト・lint 用は `uv add --dev 名前`）のあと `scripts\setup_env.ps1`。CPU 版の `onnxruntime`・`opencv-python` は入れない（`[tool.uv] exclude-dependencies`。`worker/tests/test_uv_lock.py` が確かめる）。
- GPU とモデルが要るテストには、Python は `@pytest.mark.gpu`、Rust は `#[ignore]` を付ける。マーカーの書き間違いはエラーになる（`--strict-markers`）。
- テストにドライブ文字を決め打ちしない。
- DB の形（`schema/pmm.sql`）を変えるときは `app/crates/pmm-db/src/lib.rs` の `UPGRADES` の説明に従う（今の形を `app/crates/pmm-db/tests/fixtures/schema_v{版}.sql` に残す・版を上げる・上げ方の Step を足す・`tests/golden/schema_objects.json` を直す）。schema だけを変えるとテストが落ちる。
- `tests/golden` の `name_key`・`numbering`・`path_root`・`judge` は、旧 pmm の答えを固定したもの。Rust と Python の両方がこれに合うことを確かめる。手で直さない。
- コメントの「design doc 〇」は docs/design.md を、「M4 plan 〇」「models plan 〇」などは docs/history/ の計画を指す。設計書の節番号は変えない。作りを変えたら design.md も同じ PR で直す（history/ は直さない）。旧 pmm から持ってきたコードの「設計書 〇章」は、公開していない旧い設計書を指す。旧 pmm のコードは、タグ `v25-final` にある。
