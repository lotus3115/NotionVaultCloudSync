# NotionVaultCloudSync — P4-C GitHub準備手順

作成日：2026-12-08（JST）／対象版：0.3.0-alpha

## 1. 位置づけ・承認

所有者はP4-BのLinux隔離環境での限定ローカルGit開発の完了と、Windows実Git取得機能のP4-Fへの移管を承認した。Windows実Gitは未検証・現在拒否のまま。P4全体は未完了。今回の依頼はP4-Cの手順と指示書の作成であり、実アカウント操作、repo作成、初回転送をChatGPT/Codexに一括で委任したものではない。

P4詳細設計§2の個別承認を維持する。次の順で進め、各段階で証拠と対象を確認する。

| ゲート | 作業 | 実施者・許可 |
|---|---|---|
| C0 | P4-B完了記録、アカウント・費用確認 | Codexはオフライン文書更新のみ、所有者はブラウザ確認 |
| C1 | 新規空のPrivate repo作成・Actions無効化 | 所有者が対象を確認し個別に実施。コードはまだ転送しない |
| C2 | 初回コード転送候補の作成・検査 | 新規のローカル専用領域。外部送信なし |
| C3 | 初回転送・remote tree検証 | C1/C2の証拠と方式を確認後、所有者が別承認。現時点では実行しない |
| C4 | P4-C受入・P4-D準備の判断 | 所有者承認。Actionsの有効化・実行は含まない |

## 2. C0：GitHub Freeの確認

1. https://github.com/signup で個人無料アカウントを登録（既存アカウントがあれば https://github.com/login からログイン）。メール認証、2FA、復旧コードの安全な保管を行う。パスワード・認証コードは第三者・AI・Codexに渡さない。
2. アカウント右上の画像 → Settings → Billing and licensing（Billing等の表記の場合あり）。https://github.com/settings/billing も入口候補。対象が自分の個人アカウントであることを確認する。
3. Plans/Overview等で GitHub Free、Payment informationで有効な支払い方法なし、Usageで当月の使用量・含有残枠・他用途の消費、Billingで未払いや有料契約・試用契約の有無を確認。カード登録、有料プラン/試用の開始は禁止。支払い方法がある場合は勝手に削除せず停止。
4. Budgets and alertsで超過使用を停止する設定を確認。利用可能であれば、無料枠を超える支出を許可しない設定（該当する0 USD予算とStop usage等）の適用範囲を所有者が確認する。設定変更は別承認、通知だけでは不可。設定の意味が不明、適用が確認できない場合はActions実行を保留する。初回周期の遅延等があり、予算だけで絶対的な無課金を保証しない。
5. 確認日時(JST)、プラン、課金主体、支払い方法有無、未払い/有料契約の有無、含有枠/使用/残量、他用途、予算停止状態を記録。不明は不明と記録し、推定で通過させない。スクリーンショットを共有する場合は個人情報や支払情報を隠す。

公式資料（2026-12-08確認）：Freeの含有computeは月12 USD相当。標準Linux $0.006/分なら2,000分相当。cloud sandbox等と共有される。支払い方法なしの場合は含有枠消費後に利用が停止されると記載されている。実アカウントの状態を確認したわけではない。

定期運用の計画（今回は設定しない）：3時間ごと、31日248回＋手動等30回、1 job最大3分で834分相当（含有消費$5.004相当）、自主目標1,000分相当。これは請求上限ではない。他用途・端数・再試験・失敗・計測遅延を考慮。枠が十分かを実行直前にも確認する。P4-CのActions起動は0回。

## 3. C1：空のPrivateリポジトリ

C0確認後、所有者が作成を個別承認する場合だけ https://github.com/new を開く。

| 項目 | 入力・確認 |
|---|---|
| Owner | 自分の個人アカウント |
| Repository name | NotionVaultCloudSync（候補。同名が存在する場合は停止） |
| Description | One-way private Notion sync（任意、実作品名なし） |
| Visibility | Private（必須、Public/Internal不可） |
| Add README | Off |
| .gitignore | None |
| License | None |
| Template/import | なし |

Create repository前にPrivateを再確認。作成直後にリポジトリのPrivate表示を確認し、Settings → Actions → General → Actions permissionsのDisable actions相当を選択してSave、再読込して状態を確認。画面名称や選択肢が異なる場合は操作せず報告。Actionsタブに実行がないこと、SettingsのCollaborators/accessに第三者・招待なし、Pages未設定、Secrets/Variablesに本件の値なし、Deploy keys/Apps等の不必要なアクセスなしを確認。有料セキュリティ機能、Pages、Codespaces等を有効にしない。作成/設定変更はこの新規repoのみ。既存repoには触れない。

記録：正確なowner/repo、HTTPS URL（認証情報なし）、Private、numeric repository ID（信頼できる公式UI/APIで確認できる範囲、取得不能は未確認）、予定branch main、Actions無効、第三者アクセスなし。空repoのbranch/HEADはまだ存在しないことがあるため未確定と区別。ID/実branch/HEAD未確認のままP4-Dへ進まない。確認に認証付きAPI等が必要なら別承認し、tokenをチャットやCodexに渡さない。

## 4. C2：転送候補の作成（オフライン）

正式開発場所 <PROJECT_ROOT> は引き続きGit未初期化。r4の48等の過去件数を流用せず、最新ローカルファイルと承認済みr4（47ファイル、SHA-256 b92670be3f6eb251a8a271fe034f9c9dabeeb40009e6f311b99841db7151246e）を照合する。CodexはP4-B完了文書更新後、明示した個々のファイルだけで転送候補一覧を作る。新規専用領域に作成する場合は境界/所有者/リンク/同一性確認が成立する範囲だけ。sandbox拒否は停止。親全体のコピーは不可。

候補：srcの検証済みPythonソース、合成fixtureと試験、無効なダミーconfig、必要な開発文書、コメントのみのdocs/05_P4_sync.yml.example、明示承認した.gitignore等。r4 ZIPには.gitignoreが含まれていないので、現在の有無と内容を確認し、未作成なら案を提示して承認を得る。将来trackする同期用state/生成物とローカル専用ファイルのignore設計を混同しない。ローカル専用ノート、.obsidian、キャッシュ、資格情報、一時領域、ログ、ZIP等は除外。ignoreだけに頼らず明示allowlistを使う。

除外：.git、実行時state、生成vaults、実作品名/本文/実UUID、.env、秘密鍵、token、署名URL、認証設定、ログ、レビューZIP、過去の残存試験領域、キャッシュ、.github/workflows、任意実行物。不明なファイルは除外して承認待ち。文書に含まれる個人PCパスや識別情報も確認し、転送不要なら除外または所有者承認で別の転送用文書にする（開発履歴を無断で書き換えない）。

出力：相対パス、サイズ、SHA-256（必要ならGit blob hashも別欄）、通常ファイル・リンクなし・大小文字衝突なし・予約名なしの確認、secret scan結果と限界、設定が全作品無効・ダミーで固定API版2026-03-11であること、候補総数と総容量。manifestはローカルで保管し、送信対象とは分ける。機械検査だけで秘密なしと断定しない。所有者の目視レビュー必須。r4にはconfig/projects.jsonのsample enabled=falseとダミーUUIDがあるが、実PCの最新版は再確認する。

## 5. C3：初回転送の方式（提案・別承認）

現在のGitアダプターは隔離されたローカルfile protocol専用で、Windows所有者検証が成立せずGit subprocessを拒否する。制限を解除してGitHubへpushすることは禁止。通常のPowerShellで直接Gitを呼ぶことを代替の安全策とはしない。

提案：所有者が別承認した場合のみ、GitHub公式ブラウザUIでレビュー済みコードを初回commitする。これは初回準備専用の手動方式であり、P4の自動push gate・Windows取得機能を迂回して有効化するものではない。従来のinit/push計画からの変更として明示承認が必要。公式のブラウザアップロード上限は1ファイル25MiB、同時100ファイル。空repoのUIがアップロードを提供しない場合、承認済みの最小README等でbranchを初期化する追加操作を事前に提案する（無断実行不可）。パス階層、隠しファイル、内容・modeを期待値通り転送できないなら停止し、別の信頼済み初回転送環境を設計し承認を得る。GitHub Desktop、外部ツール導入、PAT発行、正式ディレクトリinitを無断で行わない。

実施直前：C0とC1を再確認、対象URLとrepo ID、branch、HEAD（空の場合は未作成）を確認。Actions無効、アクセス権、承認された転送manifestを照合。他の変更者がいない条件を維持。候補だけを選択し、フォルダー階層とファイル一覧をcommit前に確認。ZIP全体や開発フォルダー全体をアップロードしない。初回commitメッセージ候補：Initial reviewed source baseline (v0.3.0-alpha)。

commit後：Private、Actions無効、実branch、commit IDを確認。remote treeのパス/mode/blob/bytesをmanifestと照合（所有者の承認済み読み取り手段を使用。必要なら当該commitのソースZIPをダウンロードして、新規ローカル領域で検査。symlink/submodule/mode等はZIPだけでは証明できないため公式tree情報等で追加確認）。差異・未確認があればC3未完了として停止。追加の修正commit、削除、履歴書き換えは無断で行わない。初回コード転送はNotion同期成功ではない。

## 6. C4：完了条件と後続工程

- C0/C1の証拠、C2のmanifestと所有者承認、C3の初回commit・正確なremote tree・HEAD、Private/Actions無効、アクセス権・費用再確認が揃うこと。
- P4-B限定完了とWindows取得のP4-F移管を文書に反映。Linux全実GitスイートOK、外側終了コード未取得、P4限定29/29かつ終了コード0を区別。
- P4-Dの前に本番supervisor/worker隔離、安全なFD転送、転送容量、期限、push gate、remote identity、依存の完全SHAを設計・検証・別承認する。公式actions/checkout、setup-python候補のSHAはこの段階で未確定。架空SHA、タグのみ、第三者Actionは禁止。
- Notion token、実Notion、実作品、workflow配置/有効化/実行、schedule、Windows clone/Vault、P5は別承認。版0.3.0-alpha維持。
- 事故時：可視性不明/費用不明/秘密混入/差分不一致なら停止。自動削除、履歴書き換え、強制push禁止。露出した資格情報は所有者が失効し、影響評価を別途実施する。

## 7. 所有者確認記録（秘密は記入しない）

| 項目 | 記入欄 |
|---|---|
| 確認日時（JST） | 未確認 |
| GitHub登録/2FA | 未確認 |
| Free／支払い方法なし | 未確認 |
| 含有枠／使用／残量／他用途 | 未確認 |
| 未払い／有料契約／停止予算 | 未確認 |
| C1作成承認／owner/repo／Private | 未確認 |
| numeric repo ID／branch／HEAD | 未確認 |
| Actions無効／実行数0 | 未確認 |
| 第三者アクセスなし／Pages未設定 | 未確認 |
| C2 manifest／秘密検査／承認 | 未実施 |
| C3方式の別承認／remote tree一致 | 未実施 |
| 追加費用／不明事項 | 未確認 |

## 8. 公式参照資料

確認日2026-12-08。アカウントの実状態は未確認。
- https://docs.github.com/en/billing/concepts/product-billing/github-actions
- https://docs.github.com/en/billing/how-tos/set-up-budgets
- https://docs.github.com/en/billing/concepts/budgets-and-alerts
- https://docs.github.com/ja/repositories/creating-and-managing-repositories/creating-a-new-repository
- https://docs.github.com/ja/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository
- https://docs.github.com/en/repositories/working-with-files/managing-files/adding-a-file-to-a-repository
- https://docs.github.com/en/actions/reference/security/secure-use
- https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens

根拠：NotionVaultCloudSync-P4B-review-r4.zip（47ファイル、整合性・SHA確認済み）、同梱AGENTS.md、docs/05_P4_詳細設計.md、config、src/git_sync.py、独立Linuxログ3件、所有者の今回の承認。準備手順の作成のみ。アカウント操作、転送、GitHub/Notion実API実行は行っていない。
