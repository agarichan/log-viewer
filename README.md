# log-viewer

複数のログファイルをリアルタイムで監視できるターミナルUI（TUI）ツールです。[Textual](https://github.com/Textualize/textual) を使用しています。

## 機能

- 複数のログファイルを同時に監視
- **Split モード**: ログを横並びで表示
- **Merged モード**: タイムスタンプ順に統合して表示
- リアルタイム更新（0.1秒ごとにポーリング）
- ANSIカラーコード対応
- キーワードフィルタリング・検索
- 行選択とクリップボードコピー
- 折り返し表示・フルスクリーン表示

## 必要環境

- Python 3.11+
- [uv](https://github.com/astral-sh/uv)

## インストール

### GitHub から直接インストール

```bash
uv tool install git+https://github.com/agarichan/log-viewer
```

インストール後は `log-viewer` コマンドとして使えます。

### 開発用

```bash
git clone https://github.com/agarichan/log-viewer.git
cd log-viewer
uv sync
```

## 使い方

```bash
uv run log-viewer [--timestamp-re PATTERN] label=path [label2=path2 ...]
```

引数は `ラベル=パス` の形式で指定します。ラベルは Merged モードでの識別子として表示されます。

### 例

```bash
# 基本的な使い方
uv run log-viewer app=/var/log/app.log db=/var/log/db.log

# タイムスタンプ形式を指定する
uv run log-viewer --timestamp-re '^\[?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]?' app=app.log

# タイムスタンプ解析を無効化する
uv run log-viewer --timestamp-re '' app=app.log
```

## オプション

| オプション | 説明 |
|-----------|------|
| `--timestamp-re PATTERN` | タイムスタンプを抽出する正規表現（キャプチャグループ1がソートキー）。省略時は `^\[(\d{2}:\d{2}:\d{2})\]`（`[HH:MM:SS]` 形式）。空文字列を指定するとタイムスタンプ解析を無効化。 |

## キーバインド

| キー | 動作 |
|------|------|
| `s` | Split モード（横並び表示） |
| `m` | Merged モード（タイムスタンプ順統合表示） |
| `t` | タイムスタンプ表示のON/OFF |
| `w` | 折り返し表示のON/OFF |
| `Tab` | フォーカスを次のペインへ移動（Split モード） |
| `ctrl+f` | フォーカス中のペインをフルスクリーン表示（Split モード） |
| `/` | フィルターバーの表示/非表示（非マッチ行を非表示） |
| `f` | 検索バーの表示/非表示（マッチ行をハイライト） |
| `n` | 次の検索マッチへ移動 |
| `N` | 前の検索マッチへ移動 |
| `Space` | 現在行の選択トグル |
| `a` | 全行を選択 |
| `y` | 選択行をクリップボードにコピー |
| `Esc` | 選択解除 / フィルター・検索バーを閉じる |
| `q` | 終了 |

フィルターバーでは `-word` 形式で除外ワードを指定できます（スペース区切りでAND条件）。

## Merged モードのタイムスタンプ

Merged モードでは、`--timestamp-re` で指定した正規表現のキャプチャグループ1をタイムスタンプとして使用し、その値でソートします。タイムスタンプが見つからない行は `00:00:00` として扱われます。

デフォルトは `[HH:MM:SS]` 形式（例: `[12:34:56] some log message`）です。
