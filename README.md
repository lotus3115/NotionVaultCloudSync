# NotionVaultCloudSync

v0.3.0-alpha は、合成データを使って Notion のページ階層を作品別に探索し、Obsidian 向けの Markdown と索引を生成するローカル試作です。Python 3.13 の標準ライブラリで動作します。P2・P2.1・P3とP4-BのLinux隔離環境内ローカルGit開発は完了承認済みです。P4-Cはオフライン準備のみ承認されています。GitHub接続、repo作成、初回転送、Actions、実Notion、Linux本番書込み、別Vault、定期実行は未承認です。Windows実Git取得はP4-Fへ移管され、実装・受入開始は別指示待ちです。

## ローカルで試す

プロジェクトのルートから実行します。Dry-run では設定、取得データ、出力先を検証し、変更の有無を表示します。`-B` は Python のバイトコードキャッシュの作成を抑止します。

Windows の通常の PowerShell では、以下のコマンドの `python` を `py -3.13` に置き換えます。Codex サンドボックス内で実行ファイルを直接指定する必要がある場合は、`python` を `py -3.13` に置き換えます。

```shell
python -B -m src.main --project sample --projects tests/fixtures/projects.json --fixture tests/fixtures/page.json --dry-run
python -B -m src.main --project sample --projects tests/fixtures/projects.json --fixture tests/fixtures/page.json
python -B -m unittest discover -s tests -v
```

1. 初回の Dry-run は `status=would_write` を返します。
2. 通常実行は `status=written` を返し、`vaults/sample/_NotionSync/pages/00000000000040008000000000000001.md` を生成します。
3. 同じ入力で再実行すると `status=unchanged` を返し、出力ファイルの更新日時を維持します。

終了コードは成功が `0`、実行時の異常が `1`、引数の不足や誤りが `2` です。ログには状態、件数、時間またはエラー分類を表示します。

## 設定と出力

- `config/projects.json` のサンプルはダミー UUID を持ち、既定で無効です。上のコマンドでは、有効な合成試験用設定を読み込みます。P1 では有効な作品を一つ、root UUID を一つ指定できます。
- `config/sync_settings.json` でスキーマ版、Notion のバージョン、処理期限、再試行と容量の上限を検証します。既定の容量上限は Markdown 1 件につき 5 MiB、対象作品のページ出力合計 100 MiB です。
- `tests/fixtures/page.json` は、Markdown の取得前後のページ情報と Markdown 応答を表します。ページ ID、タイトル、親、更新日時を検証し、UTF-8・LF の Markdown を UUID ベースの固定パスへ生成します。空ページも扱えます。
- 更新はリポジトリ外での一時保存と SHA-256 の検証を経て、出力と同じファイルシステム上でアトミックに反映します。パスの衝突、リンク、既存の管理対象外ファイルを検出した場合は停止します。
- `vaults/<project_key>/_NotionSync/pages/` は生成専用です。P3では合成fixtureを使うローカル差分同期、checkpoint、成功state、欠落候補を実装しました。P3の完了は実Notion API、リモート同期、Linux本番書き込みの受入を意味しません。

## P2 で複数作品を試す

隔離した作業コピーのルートで、次のコマンドを実行します。通常の PowerShell では先頭を `py -3.13` とします。Codex サンドボックスの例です。

```powershell
py -3.13 -B -m src.main --all-projects --projects tests/fixtures/p2_projects.json --tree-fixture tests/fixtures/p2_tree.json --dry-run
```

Dry-run は `would_write`、`--dry-run` を外した初回実行は `written`、同じ入力での再実行は `unchanged` を返します。上の fixture は有効な 2 作品の 6 ページと索引 2 件を生成します。単一作品を出力するときは `--all-projects` を `--project sample` に置き換えます。所有権の検証には、出力対象の指定にかかわらず有効な全作品の root を使用します。

- 設定は `schema_version: 1` です。有効な作品ごとに 1 件以上の root UUID を設定します。既定サンプルは無効です。P1 の単一ページ用 `--fixture` も利用できます。
- 出力は作品別の `vaults/<project_key>/_NotionSync/pages/<UUID>.md` と `_Index.md` です。索引は今回の探索範囲を示します。旧ページは保持し、作品間移動は保留します。
- 同一作品のページへの単独行の単純な Notion Markdown リンクを Wiki リンクに変換します。コード、HTML、画像、別作品、範囲外、ブロック参照のリンクはそのままです。限定した `file` 要素の合成契約では添付名だけを残し、その他のクエリ付き URL を含むページは保留します。
- 期限は 120 秒、探索上限は 1,000 ページ、10,000 オブジェクト、深さ 64、一覧ごとに 1,000 リクエストです。tree fixture は最大 100 MiB、出力は 1 ファイル 5 MiB、既存の索引とページも含め全作品で 100 MiB です。
- Windows の P2 書き込みには Transactional NTFS（TxF）が必要です。Linux の通常 CLI は書き込みを拒否し、合成試験ランチャーが確保する隔離領域でのみ書き込みを試験できます。独立 Linux 受入は OverlayFS 上の合成試験で合格しました。本番 Linux の書き込みには P4 の別承認が必要です。競合時は対象を維持し、反映確定後の後処理失敗は `written_cleanup_failed` として報告します。強制終了・停電時の全体復元は保証範囲外です。[P2.1 互換性設計と試験](docs/03_P2.1_互換性設計.md)

## API とフェーズ範囲

### P3 の隔離 fixture 試験

Windows では正式作業ディレクトリ直下に新規作成した `.p3-fixture-*` の隔離コピーに `src`、`config`、`tests/fixtures` を置き、コピーのルートから実行します。合成 fixture の配置先もコピー内とします。Linux の書き込み試験は従来の隔離ランチャー経由です。

```powershell
py -3.13 -B -m src.main --all-projects --projects tests/fixtures/p2_projects.json --tree-fixture tests/fixtures/p2_tree.json --incremental --dry-run
```

通常実行では `--dry-run` を外します。`partial` は途中経過です。探索中は worklist の次の未処理タスクから進みます。両探索パスを終えた後は、同じ fixture と設定であれば検証済み graph から本文処理を再開します。`body_requests` は合成本文の取得数、`exploration_requests` は新たに行った階層照会数、`planned_pages` は反映予定の変更ページ数です。本文は変更条件または最後の取得確認から 7 日で再検証します。完了済みの別世代で 2 回未検出のページは候補として記録し、旧ファイルを保持します。

固定 state は `state/page_index.json`、`state/sync_state.json`、`state/pending_batch.json` です。Dry-run は出力と state を維持します。混在状態や確認できない一時ファイルを検出した場合は `recovery_required` で停止します。P3 の結果はローカル同期成功までを扱います。非公開リポジトリへの同期は別承認です。[P3 詳細設計](docs/04_P3_詳細設計.md)

P3 の本文バッチは最大5ページ・新規Markdown 20MiBです。旧版、新版、索引、両state、intent、退避物を含むstaging見積りが64MiBを超える場合は、候補を縮小して索引・state・pending計画を再構成します。採用されなかったページは成功扱いせず、後続の実行で処理します。1ページでも予算を超える場合は既存の正常出力とstateを保持して停止します。単一Markdown 5MiB、現行Markdown合計100MiB、state各5MiB・合計15MiBの上限は維持します。

P1 の CLI はオフライン fixture 専用です。API モジュールは、ページ情報と Markdown を対象とする二種の GET、固定の `Notion-Version: 2026-03-11`、`NOTION_TOKEN` 環境変数、リダイレクト拒否、逐次のレート制限と再試行を実装しています。ローカル試験は合成データとモックで行います。API版は所有者承認で更新しましたが、外部通信を伴う公式仕様の再確認と実API互換性は未検証です。

P2 では子ブロック、database、data source の GET と読み取り用 query POST の契約をモックで検証します。CLI は両フェーズとも fixture 専用です。内容欠落、未知ブロック、取得前後のメタデータ・探索構造の不一致は保留します。添付実体の取得と永続状態の管理は範囲外です。

実 API との互換性、Private リポジトリでの実行、定期実行にはそれぞれ承認と検証が必要です。開発時の判定と試験結果は開発履歴に記載しています。[要件定義](docs/01_要件定義.md) · [開発履歴](docs/99_開発履歴.md)

### P3 正式受入

所有者はP3のローカル・オフライン開発を正式完了承認済みです。WindowsはPython 3.13.17で125件中109件合格・16件Skip、独立Linux r5はPython 3.13.5/OverlayFSで125件中105件合格・20件Skip、いずれも失敗0件でした。これは実Notion API、Linux本番書き込み、GitHub Actions、リモート同期の受入を意味しません。実bind mount、容量上限近傍、最大state/intent、強制終了・停電時の完全復元などの制約は[P3詳細設計](docs/04_P3_詳細設計.md)に記載しています。

### P4-B完了・P4-Cオフライン準備

P4-BのLinux隔離合成fixtureによるローカルGit統合は、所有者の限定完了承認を受けました。r4の独立Linux通常回帰は154件中133件合格・21件skip・失敗0、統合モードは134件合格・20件skip・失敗0でunittestはOKでしたが、外側ランチャーの終了コードは未取得です。P4限定実Git試験は29件すべて合格しています。Windows実Git取得は未実施でP4-Fへ移管されました。P4-Cのオフライン準備は承認済みですが、GitHub接続、repo作成、初回転送、Actions、実Notion、Linux本番書込み、別Vault、定期実行は未承認です。r4 ZIPの結果とP4-T01〜20の範囲・未検証事項は[P4詳細設計](docs/05_P4_詳細設計.md)に記録しています。Windowsで過去試験の後処理がsandboxに拒否された2領域は保持し、再利用・削除しません。workflow草案はコメントのみの非実行ファイルです。
