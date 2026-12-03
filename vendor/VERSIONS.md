# Vendor Libraries

外部提供モジュールのバージョン管理ファイルです。
HTML版・Python版で共有して使用します。

## mermaid.min.js

| 項目 | 値 |
|---|---|
| バージョン | 12.4.1 |
| 取得元 | https://cdn.jsdelivr.net/npm/mermaid@12.4.1/dist/mermaid.min.js |
| 最新版確認 | https://www.npmjs.com/package/mermaid |

**更新手順:**
```bash
# 現在版と最新版を確認
python3 update_mermaid.py --check

# 最新版に更新（バージョン指定も可: python3 update_mermaid.py 12.4.1）
python3 update_mermaid.py

# VERSIONS.md のバージョン番号を手で更新する
```

`update_mermaid.py` は `vendor/mermaid.min.js`・`VERSIONS.json`・HTML版（埋め込みスクリプトと画面のバージョン表記）を更新します。

## elk.bundled.js (elkjs)

| 項目 | 値 |
|---|---|
| バージョン | 0.12.2 |
| 取得元 | https://cdn.jsdelivr.net/npm/elkjs@0.12.2/lib/elk.bundled.js |
| 最新版確認 | https://www.npmjs.com/package/elkjs |

エッジ数が 20 以上の複雑な flowchart で、Mermaid のレイアウトエンジンとして自動適用されます（`defaultRenderer: 'elk'` を自動挿入）。

**更新手順:**
```bash
# 現在版と最新版を確認
python3 update_elk.py --check

# 最新版に更新（バージョン指定も可: python3 update_elk.py 0.12.2）
python3 update_elk.py

# VERSIONS.md のバージョン番号を手で更新する
```

`update_elk.py` は `vendor/elk.bundled.js`・`VERSIONS.json`・HTML版（埋め込みスクリプトと画面のバージョン表記）を更新します。

## plantuml.jar

| 項目 | 値 |
|---|---|
| バージョン | 1.2026.10 |
| 取得元 | https://github.com/plantuml/plantuml/releases |
| 最新版確認 | https://plantuml.com/download |

> `plantuml.jar` は `.gitignore` で除外されています（大容量バイナリのため）。
> 各自が公式サイトからダウンロードして `vendor/plantuml.jar` に配置してください。

**更新手順:**
```bash
# 公式リリースページからダウンロード
curl -fsSL "https://github.com/plantuml/plantuml/releases/latest/download/plantuml.jar" \
  -o vendor/plantuml.jar

# jar のバージョンを確認
unzip -p vendor/plantuml.jar META-INF/MANIFEST.MF | grep Implementation-Version

# VERSIONS.json と VERSIONS.md のバージョン番号を更新する
```
