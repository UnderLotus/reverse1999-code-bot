# R1999 Code Bot

[English](README.md)

自動監控《重返未來：1999》公開兌換碼來源，透過 LLM 抽取有效序號、在 SQLite 去重與判斷期限，並彙整發布至 Bluesky。

若只需要接收通知而不需自架，直接追蹤即可：[@r1999-code-kanban.bsky.social](https://bsky.app/profile/r1999-code-kanban.bsky.social)。

## 架構

```text
公開來源（4 來源低阻力配置）
  ├─ 台服 TW：Facebook (FetchRSS) ＋ 巴哈姆特集中串
  ├─ 日服 JP：Wikiru JP ＋ 巴哈姆特集中串
  └─ 國際服 GL：Reddit (r/Reverse1999Codes via Arctic Shift JSON API) ＋ 巴哈姆特集中串
        ↓
正規化 → 粗篩 → 依來源分批的 LLM 抽取
        ↓
SQLite 去重（依權威層級記錄 provenance）、過期解析與 resume 狀態
        ↓
統一 Step 7 Publish Planner → Bluesky 格式化與發布
```

- **健康策略**：單一來源失效只記錄 `*_source_unavailable`，不阻斷其他來源推進 checkpoint；只有任一伺服器的「專屬來源＋巴哈姆特」同時失效才判定 `server_health_fail`。
- **發布流程**：Step 0 僅補齊中斷的抽取；Step 6 標記過期；Step 7 單次整合歷史待發與本輪新碼發布。跨服共用碼會在各服區塊（`TW`、`JP`、`GL`）各自保留。
- **Cold-start 防洗版**：任一來源首次建立 checkpoint 前抽出的歷史碼會標為 `baseline_suppressed`，不當成新碼發布。

## 快速開始

需要 Python 3.12+。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# 啟動前由 shell / Docker / supervisor 載入環境變數
python -m pytest -q
PUBLISH_DRY_RUN=true python main.py
```

程式只讀取 process environment variables（不會自動讀 `.env`）。初次上線建議先以 `PUBLISH_DRY_RUN=true` 確認 log、資料庫與貼文格式無誤再開啟正式發布。

## 常用設定

完整清單見 [`.env.example`](.env.example)。正式運作必填項目：

| Variable | 用途 |
| --- | --- |
| `LLM_PRIMARY_BASE_URL` / `LLM_PRIMARY_API_KEY` / `LLM_PRIMARY_MODEL` | 主要 OpenAI-compatible LLM 端點（`LLM_FALLBACK_*` 選填）。 |
| `FACEBOOK_FETCHRSS_FEED_URL` | TW Facebook 的 FetchRSS URL。 |
| `PUBLISH_DRY_RUN` | 預設 `true`；改為 `false` 才會實際發文至 Bluesky。 |
| `BLUESKY_HANDLE` / `BLUESKY_APP_PASSWORD` | 僅正式發文需要（使用 App Password）。 |

常用可調項目：

| Variable | 預設值 |
| --- | --- |
| `DB_PATH` | `data/r1999_codes.db` |
| `CYCLE_INTERVAL_HOURS` | `6` |
| `ENABLE_FACEBOOK` / `ENABLE_BAHAMUT` / `ENABLE_WIKIRU` / `ENABLE_REDDIT` | `true` |
| `BAHAMUT_FETCH_PROVIDER` | `jina_reader`（異常時可設 `desktop_html` 回滾） |
| `REDDIT_FEED_URLS` | Arctic Shift JSON API（`r/Reverse1999Codes`，亦相容 Atom XML） |
| `PUBLISH_MAX_BATCHES_PER_CYCLE` | `1`（超出上限順延下一輪） |

## Docker

```bash
docker build -t r1999-code-bot .
mkdir -p ./data
docker run --rm \
  --env-file .env \
  -e DB_PATH=/app/data/r1999_codes.db \
  -v "$(pwd)/data:/app/data" \
  r1999-code-bot
```

Synology DSM Compose 部署見 [`docs/deploy-synology-dsm.md`](docs/deploy-synology-dsm.md)。

## 測試指令

```bash
python -m pytest -q                                           # 離線測試（預設）
python -m pytest tests/test_integration.py -m integration -v  # 真實 LLM 整合測試（選用）
```

## 目錄結構

| Path | 說明 |
| --- | --- |
| `main.py`, `main_policy.py`, `config.py` | 主排程、健康與 checkpoint 策略、環境變數設定 |
| `collectors/` | Facebook、巴哈姆特、Wikiru JP、Reddit GL 採集器、來源權威與短標籤 |
| `filters/`, `llm/` | 多語粗篩、來源專屬 prompt、OpenAI-compatible 抽取 |
| `pipeline/` | 抽取持久化與統一 Step 7 publish planner |
| `publisher/` | Bluesky 精簡排版與限流發布 |
| `storage/` | SQLite schema、自動遷移、過期解析、checkpoint |
| `docs/` | 部署指南、發版流程與架構決策紀錄 |

## License

MIT — 詳見 [`LICENSE`](LICENSE)。
