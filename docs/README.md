# docs の案内

| 文書 | 内容 |
|---|---|
| [../README.md](../README.md) | セットアップの手順とふだんの使い方 |
| [runbook-lumps.md](runbook-lumps.md) | 作業の手順（塊の層：Pre を 0 にする）。ふだんはメニューの「おすすめ」とホームの「次にやること」で足ります |
| [../PRODUCT.md](../PRODUCT.md) | このツールが何のためのものか |
| [../DESIGN.md](../DESIGN.md) | 画面の見た目の決まりごと |
| [rewrite-design.md](rewrite-design.md) | 作り直しの設計書（Rust + GPUI 本体と Python ワーカー。承認済み、これから実装） |
| [rewrite-m0-plan.md](rewrite-m0-plan.md) | 作り直しの M0 の計画（GPUI が使えるかを試作で確かめる） |
| [rewrite-m0-result.md](rewrite-m0-result.md) | M0 の結果（測った数字と合否。試作の `spikes/` は M1 で取り除き、git の履歴にある）。GPUI に決まった |
| [rewrite-m1-plan.md](rewrite-m1-plan.md) | 作り直しの M1 の計画（移行・走査・watch 小窓・基本の移動・記録） |
| [rewrite-models-plan.md](rewrite-models-plan.md) | 顔と場面のモデルの切り替えの計画（選んだ根拠・読み直し・新旧の比較・切り替え） |
| [rewrite-m4-plan.md](rewrite-m4-plan.md) | 作り直しの M4 の計画（切り抜き探しと退避・検索） |
| [rewrite-m5-plan.md](rewrite-m5-plan.md) | 作り直しの M5 の計画（旧 pmm・移行・古いモデルと特徴の片付け） |
| [rewrite-migration-rehearsal.md](rewrite-migration-rehearsal.md) | 移行のリハーサルの手順（旧 DB から新しいアプリの data_dir を作って試す。写真・動画は動かない） |

コードのコメントにある「設計書 〇章」などは、公開していない設計書を指しています。
