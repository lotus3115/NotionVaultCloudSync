# Windows 別 clone / pull の P4-F 計画（未実行）

この文書は実行手順の設計だけを記録する。P4-Aではclone/fetch/pull/mergeを行わない。

## 事前条件（所有者の個別承認後）

- 開発ディレクトリ `<PROJECT_ROOT>`、既存 `NotionObsidianSync`、既存Vaultを対象外にする。
- 所有者がPrivate repo、owner/repo、数値repo ID、既定branch、空の別clone先を確認する。現候補 `<READ_ONLY_CLONE_ROOT>` は未承認。
- 既存ディレクトリを削除・再利用しない。対象が存在する、junction/reparse pointである、空でない、親を安全確認できない場合は停止する。
- Git資格情報をURL、引数、設定ファイルへ書かない。Git Credential Manager等の既存手段のみを所有者が確認する。

## pull前後の検証案

1. clone root、remote URL/identity、branch、HEAD、作業tree/indexを読み取り確認する。
2. incoming commitのpath/statusをNUL区切りで解析する。削除、rename、mode変更、symlink/submodule、state外、生成Markdown/index以外は拒否する。
3. untracked/ignored、`.obsidian`、`_LocalNotes`、`_AIAnalysis`、`_Canvas`、Windows予約名、大文字小文字衝突、手動ノートとの衝突を事前拒否する。
4. incoming tree全体と既存生成物/stateのhash・参照整合性を検証する。
5. remote HEADを固定し、検証したcommitだけをfast-forward適用する方式を別承認で決める。単純な`pull --ff-only`だけでignored/untrackedの保護を保証しない。
6. 競合、remote HEAD変更、dirty/diverged、push/decode不明は停止し、stash/reset/cleanで回避しない。
7. 適用後に生成物/stateの整合、hash/mtime、Vault内ローカル専用ノートの不変を再確認する。

P4-Aではmockによるpath allowlist、case collision、protected path、remote result分類だけを試験し、Git subprocessは起動しない。
