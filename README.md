# Pi ハーネス（止血改善版）: Claude Opus 5.5

Physical-Engineering's Last Exam ハーネスコンペティションへのエントリー。
[Pi](https://github.com/badlogic/pi-mono) コーディングエージェントが
`google-cloud/claude-opus-5-5` を呼び出す公式テンプレートをベースに、
採点以前に失点する事故を止める「止血」層を追加した。設計の詳細は
[WRITEUP.md](WRITEUP.md) を参照。

## 止血改善の概要

- **提出前決定論ゲート**（`gate.py`）: セッション終了ごとに成果物を機械検査する
  （成果物の有無・空ファイル・プレースホルダ・JSON/Python/CSV 等の破損・
  課題指定ファイルの欠落）。不合格なら問題一覧を渡して新しい Pi セッションで
  修正させる。回数上限と残り時間で必ず提出へ進む fail-open。
- **ウォッチドッグ**: 無イベント（既定 900 秒）、ツール実行の滞留（780 秒）、
  同一ツール呼び出しの連続（6 回）、ツールエラーの連続（8 回）を検出して
  セッションを止め、ファイルを引き継いで再開する。
- **チェックポイント・リザーブ**: 初回セッションは残り時間の 12%（最大 20 分）を
  検証・修正用に残して止める。早期ドラフト作成もプロンプトで指示する。
- **原子的な書き込み**: `write`/`edit` は一時ファイル＋rename で、途中停止でも
  既存の成果物が切り捨てられない。
- **無応答終了からの再開**: Pi がモデル応答なしで終了しても再試行し、
  成果物があれば最終メッセージなしでも提出する。

設定は `submission.yaml` の `env`（`GATE_MAX_ROUNDS` / `MAX_PI_RUNS` /
`WATCHDOG_STALL_SEC`）で変更できる。

> **注意**: `artifacts/` はベースライン（無改変テンプレート）の dev セット実行結果の
> ままで、このハーネスの結果ではない。提出前に下記手順で再生成すること。

## 使い方

1. コンペティションリポジトリの隣に clone し、`submission.yaml` の `name` を設定する。
   （テンプレートとして使う場合は **Use this template** をクリックし、
   [PLE-submission](https://github.com/apps/ple-submission) アプリをインストールする。）
2. コンペティションリポジトリから、エントリーのチェックと dev セット実行を行う
   （`google-cloud` モデルにはローカルプロキシが必要。`docs/models.md` 参照）:
   ```bash
   uv run python -m kit check ../your-repo
   uv run python eval/run.py ../your-repo     # writes artifacts/
   ```
3. `artifacts/` を含めてすべてコミット・push し、コンペティションサイトで
   そのコミットを提出する。

## ファイル

| ファイル | 役割 |
|---|---|
| `submission.yaml` | モデル、install/start コマンド、ゲート／ウォッチドッグ設定 |
| `serve.py` | WebSocket エンドポイント。各課題を `harness.solve` へ渡す |
| `harness.py` | Pi の実行、提出前ゲート、ウォッチドッグ、再開の制御 |
| `gate.py` | 提出前決定論ゲート（成果物の機械検査） |
| `task-tools.ts` | Pi の `read`/`write`/`edit`/`bash` をタスクコンテナへ向ける（書き込みは原子的） |
| `taskbridge.py` | コンペティションプロトコル（ウォッチドッグ停止を含む） |
| `tests/test_gate.py` | ゲートとウォッチドッグ判定の単体テスト |
| `.github/workflows/test.yml` | CI（構文チェック＋単体テスト） |
| `WRITEUP.md` | 設計・検証・限界の Writeup |
| `package.json`, `package-lock.json` | Pi 1.1.0 と依存パッケージの固定 |
| `artifacts/` | ポータルが採点する dev セットの成果物（要再生成） |
| `AGENTS.md` | エントリー作業用の全ルール |
