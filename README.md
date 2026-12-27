# バイト先用AIエージェント（開示用 clean copy）

## このリポジトリの現状

この clean copy は、店舗のシフト・勤怠・売上・応援を助ける AI エージェントのソースの一部です。AI が参照・更新ツールを呼び、更新は店長の確定後に実行する流れ、SQLite のスキーマ、取り込みフォルダ、日本語検索の機能が含まれています。

**ただし、現状の clean copy は完全な起動可能なアプリケーションではありません。** `app/main.py` が参照する `app/auth.py`、`app/config.py`、`app/models/`、`app/routers/admin_pages.py`、`app/routers/api_admin.py`、`app/routers/kiosk.py`、`app/services/face.py`、`app/services/face_engine.py`、`agent/llm_client.py`、`agent/builtin_tools.py`、`agent/server.py`、`agent/thermal.py`、`index/embeddings.py`、`data/init_db.py`、`data/service.py` などが追跡されていません。`settings.toml`、`models/`、`index/store_docs/`、`app/static/` もありません。したがって、依存パッケージを入れても、このコピーだけで `app.main` や全テストを実行することはできません。

## 用途と含まれる部品

- `agent/`: 対話、ツール登録、確認カード、勤務ルール、体調チェック、応援・人員予測、見張り通知、メモリ上の見本サービス。
- `app/`: FastAPI の起動処理、SQLAlchemy の DB 接続、マスタ管理、打刻、売上、取り込みフォルダの処理と API の一部。
- `data/`: SQLite のテーブル・インデックス・FTS5 スキーマと設定の既定値。
- `index/`: Markdown の分割、日次記録の要約、FTS5／ベクトル／ハイブリッド検索の処理の一部。
- `frontend/`、`agent/console.html`: 店舗管理画面と窓口コンソールの静的 HTML/JavaScript。対応するサーバー側のルートが clean copy にないため、単体で動作保証されるものではありません。

## 依存関係とインストール

`requirements.txt` は Python 3.12 以上（`tomllib` を使用）を想定しています。仮想環境を作成してから、必要な依存関係をインストールします。

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

テストまで使う場合は、開発用依存も含めて次のようにします。

```sh
python -m pip install -r requirements-dev.txt
```

Windows の場合は `.venv\Scripts\activate` を使います。本作業では依存関係をインストールしていません。

## 起動（意図されたコマンドと現在の制約）

`app/main.py` の docstring にある本来の起動コマンドは次のとおりです。

```sh
python -m app.main
python -m app.main --settings 別の.toml
```

デフォルトの設定ファイルはリポジトリ直下の `settings.toml` です。しかし、この clean copy には `settings.toml` と起動に必要な模組がないため、**上記コマンドは現状では起動できません**。完全なアプリを実行するには、権限のある完全なソースを別途用意する必要があります。

## 設定とデータ

- `app/main.py` は `--settings` で TOML ファイルを選べます。`AppSettings`／`load_settings` の実装が `app/config.py` にないため、このコピーだけで設定項目の完全な仕様を確認できません。
- 起動処理は `db_path`、`data_dir`、`logs_dir`、`host`、`port`、取り込み間隔、顔認証のモデル／鍵のパス、セッション時間、SSL 証明書・鍵のパスなどを参照します。証明書と鍵の両方が設定された場合だけ SSL を使います。
- `data/schema.py` の SQLite `setting` テーブルには、例えば店舗時間 `09:00`〜`21:00`、連続勤務の上限 6 日、遅刻猶予 1 分、欠勤判定 10 分、1 人あたり売上 20,000 円、体温基準 37.5℃、検索チャンク 500 文字などの既定値があります。これは `settings.toml` の設定とは別の DB 設定です。
- 取り込みフォルダは DB の `import.base_dir` で指定できます。未設定時は `USERPROFILE` またはホームディレクトリの下の `Documents/バイトAI_データ` です。
- 起動時に `logs_dir/app.log` へ日次ローテーション（90 件保持）で出力します。パスワード・暗証番号・顔画像はログに出さない設計です。
- 顔認証モデル、鍵、DB、画像、個人情報はリポジトリに含めないでください。`.gitignore` でも `/models/`、`*.key`、`*.db`、`data/*` などを除外しています。

## 取り込みフォルダ

`app/services/imports.py` は、次のフォルダを作成してテンプレートを生成します。

- `01_スタッフ`: スタッフ一覧
- `02_シフト`: 希望休・必要人数・勤務パターン
- `03_勤怠`: 打刻修正
- `04_売上`: レジ CSV・売上手入力
- `05_商品`: 商品一覧
- `06_出力`: システムが出力するファイル

読み取れるのは `.csv` と `.xlsx` です。ファイルが安定するまで待ってから検査し、プレビュー後に店長が確定します。売上はエラー・未登録商品・期間重複がなければ自動確定される設定もあります。取り込み済みファイルは `取り込み済み` へ、読めないファイルやエラーは `エラー` と理由メモへ移動します。テンプレートそのものは読み取り対象から除外されます。

## テスト

リポジトリのルートで、テストファイルに記載されたコマンドは次のとおりです。

```sh
python -m pytest
python -m unittest discover -s agent/tests -t .
python -m unittest discover -s index/tests -t .
python -m unittest discover -s data/tests -t .
```

`pytest.ini` の `testpaths` は `tests` だけで、`agent/tests`、`index/tests`、`data/tests` はそれぞれ上の unittest コマンドで指定します。

現状の clean copy で実際に確認した結果は次のとおりです（依存関係はインストールしていません）。

- `python3 -m pytest`: 現在の環境に `pytest` がなく `No module named pytest` で実行できませんでした。
- `agent/tests`: `agent.builtin_tools` がないため `ModuleNotFoundError` でテストモジュールを読み込めませんでした。
- `index/tests`: `agent.server` がないため `ModuleNotFoundError` で読み込めませんでした。
- `data/tests`: `agent.builtin_tools` がないため `ModuleNotFoundError` で読み込めませんでした。

したがって、このコピーでテストが成功したとは主張しません。完全なソースと依存関係を揃えた後に再実行する必要があります。

## 常見なエラー

- `ModuleNotFoundError: No module named 'app.auth'` など: clean copy に起動に必要な模組がありません。完全なソースを確認してください。
- `No module named pytest`: `requirements-dev.txt` をインストールした環境で実行してください（本作業では未実施）。
- `settings.toml` がない、または設定値が不足: `--settings` で正しいファイルを指定してください。機密情報を README に追記しないでください。
- 顔認証のモデルがない: `models/` に対応する ONNX ファイルが必要です。モデルがない場合でも、完全なアプリでは暗証番号打刻と管理画面を使える設計ですが、この clean copy では起動自体ができません。
- 取り込みで `読めるのは .csv と .xlsx です`: `.xls`、`.xlsm`、`.ods`、`.tsv` などは変換して入れてください。
- 見出しがテンプレートと合わない、日付・時刻・数値が読めない: 各テンプレートの見出しと記入例を確認してください。
- 暗証番号を続けて間違えた: `app/services/attendance.py` の設定に従い、ロック時間経過後または店長による再設定が必要です。
- SQLite の FTS5 が使えない環境では検索機能を利用できません。Python の SQLite が FTS5 をサポートしているか確認してください。

## 第三方ライセンスと制限

この clean copy にはプロジェクト自身の `LICENSE` がありません。プロジェクトの再配布条件は別途確認してください。第三方パッケージはそれぞれのライセンスが適用され、`requirements.txt` / `requirements-dev.txt` の直接依存は次のとおりです。実際の再配布前に、インストールした各パッケージに同梱される LICENSE と依存関係の通知を必ず確認してください。

| パッケージ | 一般的なライセンス標示 |
| --- | --- |
| FastAPI | MIT |
| Starlette | BSD-3-Clause |
| Uvicorn | BSD-3-Clause |
| Jinja2 | BSD-3-Clause |
| python-multipart | Apache-2.0 |
| SQLAlchemy | MIT |
| bcrypt | Apache-2.0 |
| cryptography | Apache-2.0 または BSD-3-Clause |
| NumPy | BSD-3-Clause |
| opencv-python-headless | Apache-2.0 |
| ONNX Runtime | MIT |
| openpyxl | MIT |
| watchdog | Apache-2.0 |
| pytest | MIT |
| httpx | BSD-3-Clause |

顔認証に使う YuNet、ArcFace、SFace などのモデルはこのリポジトリに含まれておらず、モデル固有のライセンス・利用条件を別途確認する必要があります。顔画像・特徴量・従業員情報・売上データを公開リポジトリに入れないでください。AI の更新案は確定前に実行されず、確定は店長が行う設計ですが、現状の clean copy は不完全なため本番運用や個人情報の取り扱いを保証するものではありません。
