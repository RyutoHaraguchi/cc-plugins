# cc-rex-harness 実装計画

設計は `docs/superpowers/specs/2026-12-30-cc-rex-harness-design.md`。この文書は、コードの形と完了条件を決める。

## 完了条件

1. 単体テストがすべて通る（rex を呼ばない）。
2. 偽の worker を実際の rex のタブで動かす接続テストが通る（完了、質問、失敗、報告なしの終了）。
3. claude と codex を 1 つずつ使い、依存関係のある 2 タスクが完了する。
4. 作業流儀が「なし」とテスト用の流儀の両方で、同じタスクが完了する。
5. 敵対的レビューで再現した不具合がすべて直っている。
6. `claude plugin validate` が通る。

## 置き場所

```text
plugins/cc-rex-harness/
  .claude-plugin/plugin.json
  README.md
  commands/rex-harness.md
  skills/rex-harness/SKILL.md
  skills/rex-harness/scripts/rexh            実行ファイル。隣の rexhlib を読む
  skills/rex-harness/scripts/rexhlib/
    model.py      状態、遷移表、判断だけの純粋な関数
    store.py      SQLite。書き込みはすべて BEGIN IMMEDIATE の 1 トランザクション
    rexio.py      rex の CLI を呼ぶ薄い層（launch / status / send / press / capture / close）
    trust.py      信頼の確認画面の形。文字列を受けて型を返す純粋な関数
    engine.py     1 回分の tick。store と rexio と時計を受け取る
    verify.py     検証の子プロセス
    prompt.py     依頼文の組み立て
    worktree.py   git worktree の作成と削除
    cli.py        引数の解釈と出力
  tests/          unittest（標準ライブラリのみ）
```

Python 3.9 以上（/usr/bin/python3 で動くこと）。外部パッケージは使わない。

## データの形

台帳は `$REXH_HOME`、なければ `~/.local/state/rexh/`。`ledger.db`（WAL）、`logs/`、`prompts/`、`locks/` を置く。フォルダの権限は 0700。

| 表 | 主な列 |
|---|---|
| runs | id, name, cwd, env（渡す環境変数）, session_id（rex のセッション）, created_at |
| tasks | id, run_id, name, spec, agent, model, style, edits, workspace（絶対パス）, branch / base（専用 worktree のときだけ）, prepare, verify, verify_timeout, state, reason, last_report, rejections, attempt |
| deps | task_id, depends_on, notice_id, integrated_at |
| attempts | task_id, n, block_id, agent_session_id, turn（starting / running / ended）, turn_deadline, launched_at |
| reports | id, task_id, attempt, kind（done / ask / fail）, body, handled_at, told_at |
| outbox | id, task_id, attempt, body, state（queued / sending / sent） |
| verifications | id, task_id, attempt, pid, started_at, exit_code, timed_out, log_path, finished_at |
| notices | id, run_id, task_id, kind, body, prompt（確認の記録）, created_at, delivered_at, allowed_at |

タスクの状態は 1 つの列だけで表し、真偽値を並べない。

`waiting, launching, running, asking, verifying, approval, attention, done, cancelled`

遷移は model.py の表 1 つで定義し、表にない遷移は例外にする。

## 守る不変条件

- **worker は台帳に書かない。** 書けるのは試行ごとの `inbox/<task>-<attempt>/` だけ。`rexh done|fail|ask` は、そこへ報告を 1 件 1 ファイルで書く（一時ファイルに書いてから名前を変える）。台帳は開かない。`wait` が種類と大きさを確かめてから台帳に取り込む。worker が検証コマンドなどを書き換え、サンドボックスの外で実行させるのを防ぐため。
- **古い試行の inbox は、残りを取り込んでから消す。** `retry`、`cancel`、完了のときに閉じ、終わった試行の報告も履歴に残して通知する。フォルダがなければ `rexh done` などは終了コード 3 で失敗する。
- **編集権は状態から導く。** 別のロックは作らない。`edits` のタスクが、同じ workspace で `launching` から `attention` までの状態にあれば、その workspace は使用中。判定と `launching` への変更は同じトランザクションで行い、run をまたいで調べる。パスは realpath で比べる。
- **起動は 1 試行につき 1 回。** `launching` と試行番号を記録してから rex を呼び、block_id を記録する。途中で落ちて block_id がなければ、タブのラベル `rexh:<task>:<attempt>` で探す。見つかれば引き継ぎ、見つからなければ `attention`。
- **入力の送信は多くても 1 回。** `sending` を記録してから送る。`sending` のまま再開したら `attention`。worker のターンが終わっているときだけ送る。
- **報告は現在の試行だけ受け付ける。** 古い試行の報告は終了コード 3 で拒否する。`asking`、`verifying`、`approval`、`attention` に新しい報告が届いたら `running` に戻して扱う。
- **検証は worker のターンが終わってから。** 子プロセスを別セッションで起動し、`wait` が終了しても続ける。子が `locks/verify.lock` を flock で取り、制限時間を守り、結果を台帳に書く。時間切れでは孫まで含めて止める。検証コマンドは、プロセスを台帳に記録してから走らせる。子が結果なしで消えていたら、もう一度検証する。待ち時間は制限時間に含めない。
- **`wait` は run ごとに 1 つ。** `locks/wait-<run>.lock` を flock で取る。取れなければ終了コード 4。
- **通知は届くまで消さない。** 出力してから `delivered_at` を書く。確認待ちの通知は、その確認が画面に出ている間だけ届ける。
- **フォルダは、完了した worker のタブが閉じ、検証のプロセスが止まるまで空かない。**
- **branch は最初に登録した run のもの。** 別の run や、違う `--base` での登録は拒否する。
- **worker が書いた文章は引用として渡す。** 前のタスクの報告と、前回の試行の失敗内容が対象。

## レビューで足した規則

- `verifying` と `approval` でもタブを見る。作業が再開したら検証を止めて `running` に戻す。先の `done` は有効で、ターンが終われば検証か承認をやり直す。worker が動いている間の `approve` は終了コード 3。
- `blocked` は `done` の報告では解除しない。
- 確認は rex の記録の `updated_at`、`id`、`msg` で見分ける。違う確認が出たら伝え直し、同じ確認は `wait` をやり直しても 1 回だけ伝える。
- `attention` でも、理由ごとの再開条件に当てはまる状態を見ている間は、進むタスクとして数える。
- `allow` は 1 つの確認につき 1 回だけ操作し、キーを送る前に台帳へ記録する。タスクの状態は変えない。
- 状態を決めた後に新しい報告が取り込まれていたら、その決定は使わず、次の周回で決め直す。
- `answer`、`approve`、`reject` は、`wait` が main に届けた最新の依頼にだけ効く。新しい依頼があれば終了コード 3。
- 試行が終わるとき（`cancel`、`retry`、完了）、main に伝えていない報告は、同じトランザクションで `report_late` の通知にする。検証が合否を決めた `done` は除く。
- `worktree rm` は、消す前に `.removed-<名前>` へ移す。途中で止まったら、もう一度実行すると続きを片付ける。移した先に作業の跡があるか、未完了のタスクが使っていれば、消さずに場所を示す。移した先は `task add` で登録できない。フォルダがなく git の登録だけが残っていれば、登録を消して終わる。
- `asking` のまま 30 秒続けて作業していれば、タブで回答されたとみなして `running` に戻す。
- 届いていない入力を残して worker が終了したら、報告があっても `attention`（理由 `exited`）。
- 別の run がフォルダを使い、その run の `wait` が 60 秒続けて動いていなければ、「進められるタスクがない」で終わり、使っている run を示す。
- 後続の専用 worktree は、最初の統合待ちの通知か起動のときに作る。
- 編集しない依存先でも、同じ run の始まった編集タスクが使うフォルダを見ていたなら、統合を求める。
- `worktree rm` は、未完了のタスクがその中のフォルダを使うとき、git に変更を無視させたファイルがあるときも拒否する。

## ターンの追跡

入力（起動を含む）を送るたびに turn を `starting` とし、期限を 60 秒後にする。

- `working` を見たら `running`。
- `running` の後に `done` か `idle` が 3 秒続いたら `ended`。
- `starting` のまま報告が届き、状態が `done` か `idle` で 3 秒続いたら `ended`（短いターンを見逃した場合）。
- `starting` のまま期限が来たら `attention`（理由 `not_started`）。
- `blocked` は `attention`（理由 `blocked`）。確認の文言を通知に含める。
- 報告なしで `ended` なら `attention`（理由 `no_report`）。
- タブかプロセスが消えていれば `attention`（理由 `exited`）。ただし報告が先に届いていれば報告を優先する。
- 理由が `blocked`、`not_started`、`no_report` の `attention` で、同じ試行が `working` に戻るか報告が届けば `running` に戻す。
- rex の呼び出し自体の失敗は、worker の停止とみなさない。続けて 30 秒失敗したら `wait` が理由を出して終了する。

## CLI

出力は人が読める文章。`--json` で JSON。終了コードは 0 成功、2 引数の誤り、3 状態に合わない操作、4 `wait` の重複。

```text
rexh run create --name N [--cwd DIR]
rexh run list
rexh task add --run R --name N (--spec TEXT | --spec-file F) --agent claude|codex
     [--model M] [--after TASK]... [--verify CMD] [--verify-timeout SEC]
     [--read-only] [--style NAME|none]
     [--worktree BRANCH [--base REF] [--prepare CMD] | --workspace DIR]
rexh wait --run R
rexh status [--run R]
rexh show TASK                    依頼文、報告、検証ログの場所
rexh answer TASK (TEXT | --file F)
rexh approve TASK
rexh reject TASK (TEXT | --file F)
rexh retry TASK [--note TEXT]
rexh cancel TASK
rexh allow TASK                   フォルダの信頼の確認に答える
rexh integrated TASK [--into TASK]...   省略時は、通知が届いた、まだ始まっていない後続すべて
rexh worktree rm TASK [--discard-ignored]
rexh done|fail|ask --task T --attempt N (TEXT | --file F)
```

- 編集するタスクが既定。調査やレビューは `--read-only`。
- worktree の場所は `<リポジトリの親>/<リポジトリ名>.rexh/<branch>`。`--worktree` に同じ run の別タスクと同じ branch を渡すと、同じ worktree を使う。
- `worktree rm` は、未コミットの変更があるとき、または branch のコミットが run の cwd の HEAD に含まれないときに拒否する。無視対象のファイルがあるときは一覧を出して拒否し、`--discard-ignored` を付けたときだけ消す。ほかの拒否を外す引数は作らない。branch は消さない。
- `reject` は `approval` だけでなく、検証に 3 回落ちた `attention` にも使える。差し戻しの回数を 0 に戻す。
- `cancel` は worker のタブを閉じ、`waiting` の後続を `attention`（理由 `dependency_cancelled`）にする。
- `retry` は先に `waiting` へ戻し、前のタブが閉じ、前の検証が止まるまで新しい worker を起動しない。閉じられなければ `wait` が続きを行う。`dependency_cancelled` には使えない。

## worker の起動

- `rex run --focus=false --keep-open --json --label rexh:<task>:<attempt> -c <workspace> -s <session>` を使う。
- claude は `claude --permission-mode auto --session-id <uuid> [--model M] <prompt>`。
- codex は `codex --approve-for-me --add-dir <その試行の inbox> [--model M] <prompt>`。台帳のフォルダは渡さない。
- `CLAUDE_CONFIG_DIR` と `CODEX_HOME` は、run の作成時に設定されていた場合だけ `--env` で渡す。
- 依頼文は `prompts/` にも保存する。
- テスト用に `REXH_AGENT_CMD_CLAUDE` / `REXH_AGENT_CMD_CODEX` で実行ファイルを差し替えられる。

## 作業流儀

`$REXH_HOME/styles/<name>.md`、次に plugin の `styles/<name>.md` の順に探す。既定は `$REXH_HOME/config.json` の `default_style`、なければ `none`。見つからなければ `task add` が終了コード 2 で止まり、起動時にもう一度確かめる。

## 進め方

1 つの担当が順に作る。状態、台帳、CLI が同じデータの形を共有するため、分けると食い違う。

1. model と store と単体テスト
2. prompt、rexio、engine、verify
3. CLI
4. worktree と統合待ち
5. 偽の worker による接続テスト

skill、README、実物の worker での通し確認、レビューは main が行う。
