# NotionVaultCloudSync — Phase P3 Codex CLI 開発指示書

作成日：2026-12-07。対象：`<PROJECT_ROOT>`。本書はP3実施時に承認されたローカル・オフライン実装範囲の指示書・記録です。現在はP3が完了しており、本書の配置や過去の指示内容は新しい実装承認を意味しません。

状態：所有者はP3を正式完了承認し、版を `0.3.0-alpha` に更新済み。P4は未着手・開始承認待ち。本書の以下の開始条件・基準版・完了指示はP3実施時の記録であり、新たな実装やP4開始を許可しない。

## 1. 所有者承認と作業開始条件

（P3実施時の記録）所有者はPhase P2・P2.1の正式完了と `0.2.1-alpha` への更新を承認済みとしてP3を開始した。P3実装中は0.2.1-alphaを維持し、Windows・独立Linux試験と所有者の受入承認後に0.3.0-alphaへ変更する条件だった。現在はその承認・版更新が完了済み。P4開始は承認されていない。

必読：
- AGENTS.md、README.md、docs/01_要件定義.md
- docs/02_P2_詳細設計.md、docs/03_P2.1_互換性設計.md
- docs/04_P3_詳細設計.md、docs/99_開発履歴.md、本書
- 現行src/、config/、tests/、合成fixture一式

通常Windowsサンドボックスでcwd、Git root、Git statusを読み取り確認する。Gitリポジトリ未作成は記録のみ。Git statusは任意のindex更新を抑制するオプションを使う（例 `git --no-optional-locks status --short`）。親・別リポジトリなら停止。既存ユーザー変更を維持。Git/Pythonは必要に応じ絶対パスを使用する。

`AGENTS.md` と詳細要件が上位。矛盾・追加の安全判断が必要なら該当箇所、理由、最小修正案を示し、安全側で停止。未承認範囲を自主的に解禁しない。

## 2. P2・P2.1の完了処理と基準試験（P3-00）

最新の提出版がまだ0.2.0-alphaである場合のみ、所有者の既承認に従い `src/__init__.py` と関連文書の版を0.2.1-alphaへ更新する。同期処理は変えない。AGENTS、README、要件定義、P2/P2.1設計、開発履歴の現在フェーズと正式受入を整合させる。過去の実測結果を改変せず追記する。既に完了処理済みの場合は重複変更しない。

記録する試験証跡：
- Windows Python 3.13.17：登録75件、合格62、skip13、失敗0、9.147秒（Codex報告）。
- 独立Linux Python 3.13.5 / OverlayFS：登録75件、合格61、skip14、失敗0、2.714秒、終了0。`python3.13 -S -B tests/run_linux_isolated.py 29173 29174`。Distinct UID write denied。-Sはsite起動時の追加スレッドを回避するためで安全検査は維持。これは所有者提示の独立結果であり、自分のWindows実測ではない。
- P21-001/002合格。実bind mount、実Notion API、Actions、本番Linux書込み、停電時の完全復元は未検証。

版と基準試験：

```powershell
cd '<PROJECT_ROOT>'
py -3.13 -B -m src.main --version
py -3.13 -B -m unittest discover -s tests -v
```

期待：0.2.1-alpha、75件登録、62合格、13 skip、0失敗。既存版と相違・失敗時は停止し報告。P3の実装開始前に基準を確定する。

## 3. 実装開始時に許可する範囲

詳細設計のF-007/F-008/F-009/F-010/F-014のみをP3の主対象とする。既存F-001〜006を維持する。

本書を所有者が実装開始指示として投入する際は、次の新規設計を明示的に承認するものとする。ただし上位規則と残存矛盾がある場合の停止条件を維持する。
- 固定 `state/page_index.json`、`state/sync_state.json`、`state/pending_batch.json` の合成fixture用作業領域での生成・更新と、既存OS別publisherの許可リストへの限定拡張。
- 同一失敗実行が新規作成した上記stateファイルの取り消しは、従来の限定ロールバックと同じ厳格な同一性確認条件を全て満たす場合だけ許可。既存stateの削除は不可、検証済み旧版への復元のみ。過去実行の残存物は自動削除・自動復元しない。
- 完全before/afterが証明され、未知の残存物がない場合の固定intentの安全な状態更新のみ、次回起動時に許可。混在/不明はrecovery_requiredで停止。一般的な削除・修復ツールの承認ではない。
- `--incremental` による明示モード、最大5ページ/20MiB、state各5MiB/合計15MiB、staging64MiB/バッチ、残15秒で新規作業を停止する。staging超過時は§8の安全な候補縮小を行い、1ページも収まらなければ停止する。既存120秒、Markdown5MiB、現行合計100MiB、API制約を維持。上限を無断拡張しない。

実装・試験の書き込みは合成fixtureと隔離試験領域に限る。正式ディレクトリではソース・文書・テストの変更のみ。既存Vaultや実データをstate移行の材料にしない。試験用の新規一時領域は自ら作成したものだけ後処理可能。一般の同期ファイル・過去scratchの削除は禁止。

## 4. 最初の設計照合

着手前に実装計画、変更予定ファイル、テスト計画を日本語で提示する。特に次の安全条件を実際のソースと照合する。
- `tree_sync.prepare()` と `page_discovery.Discovery` の現行全取得・二度目の探索、`Source`/`FixtureSource`の境界。
- `batch_publish.validate_targets()` がstateを現在許可していないこと、Linux preflightもvaultsのみ対象であること。
- Windows TxF、LinuxFilesの権限・mount/FD/renameat2/一時物検証、確定点と退避物後処理の現行動作。
- stateを含む論理確定点を構成する方法（既存publishを複数回呼ぶだけでは不可）。旧版を廃棄する順序とintentの安全な永続化。
- 既存P1/P2との並行実行、stateあり領域での旧CLI書き込み拒否、P1コアの維持。
- P3のstateに保存する厳密schema、サイズ・項目・世代/キュー上限、持ち越し可能な同一性証拠、エラー分類。

実装できない安全条件をフラグで無効化しない。特に既存のLinux隔離やWindows TxFを回避しない。論理確定点を安全に実装できない場合はこの段階で停止し、案を報告する。

## 5. 実装工程

### P3-01：state管理・baseline
`src/state_manager.py` を中心に、3固定パス、schema v1、revision、厳密JSON、UTC/hash/UUID/relative_pathの検証、OS別読み取り安全性、上限、canonical JSONを追加。既存P2出力は全探索/再renderと完全一致の場合のみ採用。未知・手動編集・破損stateは上書きや自動初期化をしない。stateが既にあるとき旧CLIからの書き込みを拒否する。

### P3-02：世代付き探索・checkpoint
全有効作品の所有権を確認するworklist。タスク、親、depth、cursor/seen、visited、metadata、累積件数、世代、fixture/config fingerprintを保存/復元。MAX_PAGES=1000、MAX_OBJECTS=10000、MAX_DEPTH=64、MAX_LIST_REQUESTS=1000等の既存上限を維持。二度目の検証パスまで完了すること。途中の探索を欠落判定/索引更新に使わない。cursor無効/fixture変更は旧成功情報を守って新世代。破損は停止。

### P3-03：差分・週次照合・索引・リンク

探索の二度目の検証が終わっても、小バッチやリンク再変換が残っている間は検証済み graph と世代内の欠落計上情報を維持する。再開時は一致する合成 fixture の graph を検証してから未処理の本文へ進む。探索の完了、ローカルのバッチ確定、作品全体の完了は別に扱う。
`src/incremental_sync.py` 等に候補抽出、本文取得、バッチ計画、キュー、7日照合を追加。更新時刻、title/親/構造、変換版、失敗、照合期限、解決集合を考慮。before/afterの検証を維持。変換前本文hashとrendered hashを別にする。同一出力を書き直さない。未反映を索引/リンクの成功対象にしない。解決集合変更は再変換をキュー化し、最終集合で収束する。別作品へのリンク誤変換や通常リンク先巡回は禁止。

### P3-04：バッチ反映・intent・回復

追加の所有者承認により、P3 のローカル同期成功と P4 以降のリモート同期成功を区別する。P3 の承認済み隔離 fixture 試験では idle の安全な置換と再検証がローカル同期成功の確定点。Push前検証、非公開リポジトリへの同期、リモート同期成功の記録は別承認の対象。
詳細設計§9に従う。Windows TxF、Linux専用UID・親認証・単一スレッド・0700・mount ID・O_PATH/FD相対・RENAME_NOREPLACE・flock・scratch追跡を維持。stateは同じ保護に従う。協調ロックを計画の読み取り前から後処理まで保持。未知の書き込み権限の付与やfallback禁止。dry-runで書込みprobeも実行しない。

全対象の準備→prepared intent→ページ/索引/両state反映→全検証→idle確定→後処理。全体確定まで復元元を維持。反映確定前の通常例外では同一runの限定ロールバックのみ。確定後のcleanup失敗は既存のwritten_cleanup_failed等を維持し、成功にしない。状態だけ先行させない。次回起動は全before/afterが証明される場合に限り収束可能。混在・未知の残存物・不明な同一性はrecovery_requiredで停止し、過去ファイルを消さない。OSの強制終了/停電に対する完全復元を保証しない。

### P3-05：欠落候補・移動・報告
完全探索の別2世代で連続未検出の場合のみmissing_candidate、同世代の再検証は1回。途中探索/404/権限変更等を削除証拠にしない。選択外作品は候補回数を増やさない。再出現時は再検証し復帰。改名/作品内移動はUUIDパスを維持、作品間移動はblocked/旧版保持。削除や自動移動は行わない。

正常完了、部分完了、dry-run、blocked、回復必要、cleanup異常を区別。`partial` は有効な進捗保存のみで全体成功ではない。最終ローカル正常同期/照合状況をremote成功と混同しない。ログは件数、固定エラー分類、時刻/elapsedのみを中心とし、token/本文/title/cursor/署名URLを出さない。

### P3-06：総合試験・文書更新
各工程で標準unittestと対象試験を実施し、最終的に詳細設計§12のP3-T01〜22をカバーすること。既存75件を削除・弱体化しない。新規テストの件数を水増ししない。失敗、skip、未実施を区別する。

## 6. 必須試験・測定

Windows（通常サンドボックス）：

```powershell
py -3.13 -B -m unittest discover -s tests -v
```

Linux（承認済み既存環境、管理者が予約した未使用UID2つ、合成試験ランチャー経由）：

```bash
python3.13 -S -B tests/run_linux_isolated.py <試験UID> <別UID>
```

-Sは必要に応じて使用し、単一スレッド条件を回避しない。Windowsで実施不能ならLinuxを未検証と報告。新規環境導入は禁止。P3用fixture/testをランチャーのコピー許可リストに含め、安全に隔離したうえでLinux実機試験に対応する。

特に以下の証跡を残す。
- 同じfixtureを2回実行し、照合未到来時の本文取得数0、Markdown/stateのSHA-256・mtime不変。
- 100ページ等の合成データで1ページのみ変更、本文取得回数比較、構造/リンク変更・照合時は必要な再取得が発生すること。探索要求数と本文要求数を分離。通信を行わない。
- fake clockで安全停止・探索checkpoint・バッチcheckpoint・複数runの完了、欠落候補2世代、二重計上防止。
- 5ページ/20MiBと1ファイル5MiBを維持し、既存/新規Markdown、索引、両state、intent、退避物を含む64MiB staging超過時に安全に縮小・再計画する。実ファイルで約4.5MiBのMarkdownを4件生成し、更新を複数回に分け、pendingと成功state、rollback、Dry-run、完了後no-opを検証する。1ページでも入らない場合は拒否し、既存正常出力/stateを維持する。
- すべての反映境界（intent、ページ、索引、page_index、sync_state、確定、後処理）の障害注入。破損や混在時に旧成功情報を捏造しない。合成試験の自分の子プロセスだけを中断する検証。過去scratchの自動削除なし。
- 縮小後の反映失敗試験はWindowsの `batch_publish._apply` とLinux隔離workerの `LinuxFiles._apply` を個別に注入先とし、2ページ目の反映時に一度だけ例外が発生し、1ページ目がrollbackされることをカウンターと旧ファイル内容/mtimeで検証する。索引反映失敗の既存ケースも独立して実行する。
- Linux通常CLIでのstate書込み拒否、別UID拒否、flock、mount差、P21-001/002、Windows TxF非対応時の停止、state symlink/junction/hardlink/特殊ファイル/ケース衝突拒否。
- dry-runに永続変更なし、保護領域のSHA-256/mtime不変、ログ/stateへの秘密混入なし、時間・容量制約、P1/P2回帰。

## 7. 文書更新と提出物

- README.md：P3モード、stateの扱い、部分完了と成功の違い、dry-run、週次照合、容量超過時の縮小・再計画とpending、回復停止、試験手順、対応条件。
- AGENTS.md / docs/01_要件定義.md：所有者が今回承認した範囲で現在フェーズ、固定stateパス、同一失敗実行の限定例外と非削除規則を整合。P4ゲートは維持。
- docs/04_P3_詳細設計.md：実装との差異・所有者承認済み変更のみ反映。旧版設計の安全性を勝手に緩和しない。
- docs/99_開発履歴.md：P2/P2.1完了処理、基準試験、P3の変更、Windows実測、Linux未実施/実測、制限、外部操作、費用を追記。
- 必要に応じLinux試験手順書を追加。次回レビュー用ZIPにはAGENTS、README、.gitignore、P3指示書、docs、src、config、tests、合成fixture、試験ランチャーを含める。実token、.env、認証情報、実Vault、実state、実データ、.git、キャッシュは除外する。

## 8. 非交渉の禁止事項

追加費用発生、外部ネットワーク通信、実Notion API、実作品データ、書き込みAPI、API版の無断変更、Git初期化/add/commit/push/pull/強制操作、Actions作成/実行、cron、Linux本番書込み有効化、外部ライブラリ導入、WSL/Docker/VM導入、ACL/PATH/Codex/OS設定変更、サンドボックス解除・権限昇格による代替、既存NotionObsidianSync/既存Vault/他repo/親ディレクトリへの干渉、一般的な同期データ/state削除、過去実行の残存物の自動削除、無断修復/移動、成功状態の捏造、P4以降の先行実装を禁止。

## 9. P3完了記録と停止

所有者はWindows最終試験（125件登録、109合格、16 skip、失敗0）とr5独立Linux試験（125件登録、105合格、20 skip、失敗0、終了0）を確認し、P3正式完了と `0.3.0-alpha` を承認した。詳細な未検証事項はdocs/04_P3_詳細設計.mdとdocs/99_開発履歴.mdに記録する。P4は未着手・開始承認待ちであり、本書はP4を許可しない。
