# NotionVaultCloudSync — P4 Codex CLI 開発指示書

2026-12-08 / P4 目標 0.4.0-alpha / 現在: P4-B Linux隔離ローカルGit開発は完了承認済み。P4-Cオフライン準備のみ承認済み。版は0.3.0-alphaのまま。GitHub接続・repo作成・初回転送は未承認。Windows取得はP4-Fへ移管済みで開始指示待ち。
この指示を所有者が Codex に入力した場合に限り、下記オフライン作業の開始指示とする。後続の外部操作・本番書き込み・Git変更・定期実行は個別承認が必要。

## 1. 承認と正式作業場所

所有者は P3 の正式完了と0.3.0-alphaを承認済み。P4-A修正、P4-Bの隔離一時repo実Git試験、Notion API版2026-03-11への更新、P4-Cのオフライン準備を承認。正式作業場所 <PROJECT_ROOT>。通常 Windows サンドボックスを維持。正式作業場所自体はGit repoでなく、初期化しない。GitHub接続・repo作成・初回転送等の外部操作は未承認。

必読: AGENTS.md、README.md、docs/01_要件定義.md、02_P2_詳細設計.md、03_P2.1_互換性設計.md、04_P3_詳細設計.md、05_P4_詳細設計.md、99_開発履歴.md、P3_Codex_開発指示書.md、現行 src/config/tests/.gitignore。上位規則に矛盾した場合は無断修正せず停止し判断を求める。

## 2. P4-00 — P3 正式完了処理

未実施なら src/__init__.py の版を 0.2.1-alpha→0.3.0-alpha、AGENTS/README/要件/詳細設計/開発履歴/P3 指示書の現在フェーズを整合。過去の履歴を消さない。P3-T01〜22 は r5 実測を反映するが未検証・部分検証を全合格に変えない。機能変更なし。

基準: r5 SHA-256 c923e35a118c90e337215c568f5299f71495e58fb88dd8572c480239700dc226。Windows 125/109合格/16skip/0失敗、152.781秒。独立 Linux 125/105合格/20skip/0失敗、20.996秒、Python3.13.5/OverlayFS、終了0、別UID拒否。実 bind mount、100MiB近傍、最大state/intent、不正state・照合複合障害、停電、120秒厳密終了等の未検証を維持。

```
py -3.13 -B -m src.main --version
py -3.13 -B -m unittest discover -s tests -v
```
期待 0.3.0-alpha、125登録、109合格、16skip、失敗0。基準不合格なら停止。必要なら Git の絶対パス `<GIT_EXECUTABLE>` を読み取り専用確認に使用。Git 未初期化を異常扱いしない。

## 3. P4-A — まず設計照合・承認事項を明示

P4 詳細設計 §§2–10 に従い、次の差異を調査して実装計画を記録する。

- 固定 Notion-Version は所有者承認で2026-03-11に更新済み。archived/in_trash、block types、Markdown、data_sources、pagination/partial、HTTP 契約をfixture/mockで照合する。外部通信禁止のため公式資料の独立再取得は行わず、未確認契約を明記する。
- `main.py` の fixture 専用 CLI、`NotionClient` の既存 Source 契約、`incremental_sync.run` の fixture fingerprint/verify_fingerprint と live source の差。実 API の全体 snapshot を偽装しない。live の小規模単一実行試験案、live 途中再開/欠落候補の保留案は P4-B の owner 判断が必要。state schema と source-mode 移行も別承認。
- LinuxFiles の試験専用認証、root 親/専用非root UID、FD/mount/排他、信頼済み runner supervisor、worker からのコード・Git token 隔離。通常CLI拒否を維持。runner の sudo は別承認、ローカル権限昇格禁止。本番書き込みを許可する入口はまだ無効。
- Git の許可パス、index/HEAD/通常push、push応答喪失時の不明報告、checkpointとリモート成功の区別、別 clone 先 <READ_ONLY_CLONE_ROOT>（提案）と要件書の暫定パス、ff-only/ignored保護。
- 要件書と AGENTS の P3限定ローカル確定規定を P4 の承認済み隔離環境へ適用するための文案。上位規則を変更する必要があれば修正案だけ提示し、owner 承認まで当該機能を実装・有効化しない。

上記の未承認事項に依存しないオフライン実装だけ続行できる。安全に分離できない場合は停止して報告。

## 4. P4-Aおよび承認済みP4-Bで許可する実装

- Git/remote preflight の純粋判定、Git subprocess のモック、allowlist/NUL status/index/差分検証、通常 push の計画、unknown status、秘密情報非出力。
- API Source adapter のモック契約（現行固定版のまま、実接続入口は無効）。fixture の完全探索・再開を維持、live の snapshot 偽装禁止。
- Linux supervisor の設計とモック/既存合成ランチャー試験。新しい本番認証権限は付与しない。既存試験ランチャーの用途を拡張しない。
- 手動専用 workflow 草案 `docs/05_P4_sync.yml.example` を作成。`.github/workflows/` に配置禁止。公式 Action の完全 SHA は owner 確認前は未確定と明記し、架空 SHA を使わない。schedule なし、単一 Ubuntu 標準 runner、3分、app120秒、concurrency group、private/default branch/actor/repo/flag 条件、最小権限。実行可能にしない。
- Windows clone/pull の検証計画とモック、実行しない手順書/スクリプト草案。空の別 clone、保護ディレクトリ、ignored/untracked衝突、ff-only、未知状態拒否。
- P4-T01〜20 のオフライン実施可能な試験。既存 125 件の削除、弱体化、理由のない skip 禁止。実時間待機を避け注入時計を使用。ネットワーク接続を拒否する fixture/mock で実施。
- Windows通常回帰と実Git統合試験を分離する。実Git統合は明示フラグがある場合のみ実行し、Linuxでは専用非root worker・試験bare repo・明示指定したローカルGit binaryで実施する。通常Linux回帰では実Git試験をskipし、skip理由を表示する。

変更候補: src/live_source.py、src/cloud_supervisor.py、src/git_sync.py、src/remote_preflight.py、tests/test_p4*.py、docs/05_P4_sync.yml.example、docs/05_P4_Windows_pull_plan.md、README、05_P4_詳細設計、99_開発履歴。必要最小限。既存 main/設定/state/publisher の変更は既存契約を維持する範囲のみ、上位規則に抵触すれば停止。state 実ファイルは既存の承認済み合成試験領域の3点だけ。実 repo への state 生成禁止。

## 5. 費用・安全制約

追加サービス料金0円。Free、支払い方法なし、共有無料枠残、Private、予算停止を owner が確認するまでは実行禁止。標準 Linux 単一 job 3分、app120秒、計画 248+30 回×3=834分相当/月、目標1000分相当。計画は請求上限でない。P4-A に実クラウド操作なし。Python3.13標準ライブラリのみ、Markdown5MiB/合計100MiB、state各5MiB/合計15MiB、5ページ/20MiB、staging64MiB 維持。追加の転送一時領域も上限と安全検証を設計。

禁止: 外部通信、実 API、実 token 要求、実作品データ、Git init/add/commit/push/pull/clone/fetch（ローカル bare repo を含む変更操作も今回は不可）、GitHub repo/Secrets/Settings操作、Actions 実行/有効化、実行可能workflow配置、schedule、Windows ACL/PATH/Codex設定変更、WSL/Docker/VM導入、サンドボックス解除、既存同期システム/既存Vaultへの干渉、外部依存/課金サービス、一般的な自動削除、過去残存物の削除、強制Git操作、P5/P6先行実装。P3の限定rollbackと隔離条件を弱めない。Private の外に送信しない。Notion書き戻し禁止。

## 6. 次の承認へ向けた提出物

P4-Bはowner承認済みのローカル合成repo操作に限定する。P4-C以降の外部操作は実施しない。

1. API 版の具体的な変更案、公式契約との差異、必要な追加fixture、state移行案、liveの小規模試験範囲と大規模再開の保留。
2. runnerの信頼境界、専用UID、実FS/mount検証、権限/token分離と本番書き込み有効化の別承認案。
3. ローカル bare repo を使う場合、独立一時領域、Git操作一覧と限定承認案。初回の実repo作成/登録/転送は別途。
4. owner が確認する Free・支払い方法なし・共有枠・Private・権限・月次許可期限のチェックリスト。設定値/認証情報を捏造しない。
5. 公式 Action 完全 SHA と検証手順（未確認なら未確定）。非実行 workflow 草案と手動実行の個別承認案。
6. 試験専用 Notion root と合成→live の state分離案、別clone先、実データ保管範囲。実作品はP5まで禁止。

## 7. 試験と報告

P4-A の開始前と終了後に Windows 全試験。新規テストは P4-T01〜20 と対応させ、テスト名/OS/結果/skip/未実施/証拠/残存リスクを記録。独立Linux再試験用ZIP（ソース、文書、設定ダミー、合成fixture、試験のみ）を作成し、ファイル一覧/sha256/整合性を報告。state、Vault、認証情報、.env、.git、ログ本文、残存物を含めない。Windows基準と独立Linux基準を混同しない。

2026-12-08 owner r2 review: P4-010〜012修正後も版0.3.0-alphaを維持し、P4-Cを実施しない。Linux directory link countは通常fileのhardlink判定に流用しない。P3 Git integration testは同一p2_projects設定・fixture UUIDを使い、初回とP3経由更新のMarkdown/state同一commit、index blob/tree/HEAD/branch/remote、push後bare HEAD、no-op無commitを検証する。bare repository config、root直下の空global config guard、空hooks directory guardをsubprocess前後に検証し、不正入力ではsubprocess未起動を試験する。Windows通常回帰は実施するが、Windows実Git試験は過去残存領域のcleanup安全性が解決しない限り再実行しない。Linux独立再試験は通常回帰と `--git-integration /usr/bin/git` を分ける。r2正式提出版の失敗値と修正候補/修正版の値は別々に記録し、独立再試験前に合格扱いしない。

2026-12-08 owner r3 review / P4-013: r3 Linux通常回帰154/133 pass/21 skip/0 fail、32.692秒。実Git統合154/133 pass/1 error/20 skip、33.428秒。P3生成物の初回・更新commit、push、bare HEAD、clone/fetch/FFと関連検証は到達したが、最後の競合試験が未定義`page_path`でNameError。テストに `page_path = writer / Path(*self.PAGE.split("/"))` を追加し、同期本体を変更しない。修正候補test_p4.py 29/29成功は全suite合格ではない。Windows実Git統合は実行せず、所有者検証を証明できない現行runnerはfail-closedを維持する。Windows owner SID/ACL読み取りをctypesで確認する案はP4-F設計候補のみで、今回は実装しない。P4-T01〜20の正式版結果・候補結果・未検証範囲を分けて記録する。

2026-12-08 owner r4 acceptance: P4-B Linux隔離環境のローカルGit開発は限定完了承認済み。Windowsは154/137 pass/17 skip/0 fail、197.071秒（Git integration未実施）。Linux通常は154/133/21/0、31.845秒、exit 0。Git integration込みunittestは154/134 pass/20 skip/0 fail、34.530秒でOKだが外側runner exit code未取得。P4限定 `test_p4.py` は29/29 pass、skip0、2.295秒、exit 0。P3生成物初回/更新、同一commit、blob/tree/HEAD、push、clone/fetch/FF、no-op不変、競合/外部先拒否の範囲をdocsに記録。これはbare repo試験でGitHub同期ではない。Windows実Git取得はP4-Fに移管したが実装開始は次指示待ち。ctypes SID/ACL読み取り案は設計候補のみ。P4-C、repo作成/設定、commit/push、Actions、P4-F実装は今回許可されない。P4全体未完了、版0.3.0-alpha維持。

最終報告は日本語で、対象Gate、実装内容と変更ファイル、実行したテスト、P4-T対応表、未検証事項、外部操作件数、追加費用、次の承認事項を記載。0.3.0-alphaを維持して停止。P4-BのローカルGit試験は許可された範囲だけを記録し、P4-C以降の実GitHub/Notion、Actions、定期実行、0.4.0-alpha更新、P5へ進まない。

## 8. P4-A 実施記録（2026-12-08）

P3完了処理は既に承認済みであり、現行版 `0.3.0-alpha` を維持した。着手前Windows回帰は125件登録、109合格、16 skip、失敗0（173.561秒）。P4-AではGit/remote admissionの純粋判定、Git allowlist/NUL status/staged plan parser、通常pushの不活性引数計画、Windows incoming path判定とmock試験を追加した。Git subprocess・外部通信・実Notion・Actions・clone/pullは実行しない。

workflow草案は `docs/05_P4_sync.yml.example`（コメントのみ、実行不能）、Windows pull計画は `docs/05_P4_Windows_pull_plan.md`。P4-T01〜20の段階別結果、API版の未確認契約、Linux信頼境界、承認済みローカル成功条件、およびP4-BローカルGit試験の停止点は `docs/05_P4_詳細設計.md` を参照する。P4-Cはオフライン準備のみ承認済み。C1 repo作成、C3初回転送、GitHub接続、Actions、後続Gateは別承認待ち。

### 2026-12-08 · P4-007〜009追加試験手順

通常回帰は `python -B -m unittest discover -s tests -v`。Windows実Git統合は `P4B_RUN_LOCAL_GIT=1` と承認済みGit絶対パス指定が必要だが、過去のcleanup拒否のため現Windowsでは実施しない。Linux独立試験では通常モードに加えて、所有者指定の専用UIDで以下の明示モードを実行する。

```sh
python3.13 -S -B tests/run_linux_isolated.py <worker-uid> <other-uid> --git-integration /usr/bin/git
```

このモードは別の隔離fixture rootを作成し、P3合成fixtureから生成したMarkdown・索引・固定stateをローカルbare repoへ反映する。後処理に失敗した場合はoperation resultとcleanup resultを別記し、試験成功にしない。過去の残存試験rootは再利用・削除しない。
