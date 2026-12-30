# cc-rex-harness

[rex](https://www.superlogical.com/rex/docs) のタブで claude / codex の worker を動かし、main の Claude が作業を分担させて結果を回収するプラグイン。

- 依存関係のあるタスクを、検証に通ったものから順に自動で起動する
- 検証に落ちたら、出力を添えて同じ worker に 2 回まで差し戻す
- worker の質問、失敗、停止で main を起こす
- 編集するタスクは同じフォルダで 1 つずつ動かし、同時に進めるときは専用 worktree を使う

常駐プロセスはない。main の裏で動く `rexh wait` が、台帳（SQLite）を見て進める。

## 必要なもの

rex、claude、git、Python 3.9 以上。codex の worker を使うなら codex も要る。main は rex のタブで動く Claude Code に限る。

## 使い方

```text
/rex-harness この計画を worker に分担させて実装して docs/plan.md
```

手順は [SKILL.md](./skills/rex-harness/SKILL.md)、コマンドは `skills/rex-harness/scripts/rexh --help` を参照。

`rexh status` を自分で実行すれば、いつでも進み具合を見られる。worker のタブに直接入力してもよい。報告の後に入力して作業が再開したときは、終わってからもう一度、検証か承認をする。

## 作業流儀

worker の進め方（読む skill、実装の流儀）は、文章ファイルで差し替えられる。

1. `~/.local/state/rexh/styles/<名前>.md` に進め方を書く
2. `rexh task add --style <名前>` で指定する

既定にするには `~/.local/state/rexh/config.json` に `{"default_style": "<名前>"}` と書く。報告の方法、作業場所、検証などハーネスとの約束は、流儀より優先される。

## 知っておくこと

- worker は claude が auto モード、codex が `--approve-for-me` で動く。確認画面で止まったら、そのタブで人が答える。フォルダの信頼だけは次の項のとおり。
- 初めて使うフォルダでは、claude と codex がフォルダを信頼するか尋ねて止まる。一度答えれば次から出ない。信頼の範囲が run のフォルダと一致するときは、main が `rexh allow` で答えられる。専用 worktree では、元のリポジトリ全体が信頼されて保存される。
- `rexh allow` は画面とフォルダを照合するが、run のフォルダを選ぶのは main なので、信頼してよいかの判断は機械的に保証しない。信頼できないリポジトリでは、main に任せず自分で答える。
- `--read-only` は worker への指示で、書き込みを機械的に止めるものではない。
- 検証コマンドは main の権限で動き、codex のサンドボックスは効かない。worker が書いたテストもそのまま実行される。信頼できないコードを扱うタスクでは `--verify` を付けず、差分を読んでから承認する。
- 台帳とログは `~/.local/state/rexh/` にある。`REXH_HOME` で場所を変えられる。
- 検証ログは、完了か取り消しになったタスクのものを、検証が終わってから 30 日で消す。日数は `~/.local/state/rexh/config.json` の `{"keep_logs_days": 30}` で変えられる。0 なら日数では消さない。10MB を超えたログは、日数の設定にかかわらず末尾の 10MB だけを残す。
- 依頼文、報告、検証の出力の一部は、平文のまま期限なく残る。ログの片付けは、機密情報を消すための機能ではない。
- 別マシンでの実行には対応していない。

## テスト

```bash
python3 -m unittest discover -s tests
REXH_REX_TESTS=1 python3 -m unittest discover -s tests   # 実際の rex のタブも使う
```
