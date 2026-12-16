# 開發與維護

本文件說明 repo 的開發與維護。工具規則以 [SPEC](../SPEC.zh-TW.md) 為準，效果以對應的[測試報告](../benchmark/README.zh-TW.md)為準。

## 原始碼與外掛的關係

| 位置 | 責任 |
|---|---|
| `buddy-prompt.txt` | 現行兩步選題、五條品味準則與欄位語意 |
| `nudge-schema.json`、`masters_nudge/provider_contract.py` | 四欄 JSON 與字元限制 |
| `masters_nudge/contracts.py` | 共用材料、結果形狀與額度常數 |
| `masters_nudge/prompting.py` | 唯一 Actor 回饋格式與固定尾端引導 |
| `masters_nudge/codex_adapter.py`、`hook_entry.py`、`mcp_entry.py` | 原生事件、命令／MCP 接入與回覆 |
| `masters_nudge/core.py`、`evidence.py`、`storage.py` | 組包、來源事實、呼叫順序、結果與計次 |
| `masters_nudge/providers.py`、`windows_process.py`、`read_only_repo_mcp.py` | 外部 Provider、期限與唯讀搜尋／讀取 |
| `masters_nudge/runtime.py`、`settings.py`、`management.py`、`masters_nudge_cli.py` | 預設、設定、診斷與歷史查詢 |
| `masters_nudge/plugin_inventory.py` | 外掛生成檔與靜態檔的唯一清單 |
| `plugins/masters-nudge/` | 可分發外掛；生成程式不得另行手改成第二套實作 |
| `tests/spec/` | 現行工程契約檢查 |
| `tools/`、`benchmark/`、`experiments/` | 開發驗證、效果證據與 Host 問題重現；不在日常外掛執行路徑 |

外掛清單在 `plugins/masters-nudge/.codex-plugin/plugin.json`；Hook 在 `hooks/hooks.json`，接入 `UserPromptSubmit`、`PreToolUse`、`PostToolUse` 與 `Interrupt`。`.mcp.json` 宣告常駐 Nudge MCP。SessionEnd 標記正常結束的會話。三個管理技能是靜態外掛文件，由技能自身說明使用時機。

現行 Provider 提示採 2026-10-01 定稿；載入後去除首尾空白的 SHA-256 為 `e67172b2e0daa982139a2c99b1656b6e01982ec7ee54d96193395e3763eb0214`。四欄上限依顯示順序為 **40／25／61／35**，含標籤總上限 **200**；Provider 五條準則與盲評拆開的六項準則各有用途。

## 設定與本機資料

預設設定是使用者目錄下 `.masters-nudge/config.json`，工作狀態及近期摘要在 `.masters-nudge/data/feedback.sqlite3`，故障透過 Hook／MCP 回應與程序標準錯誤回報。

| 環境變數 | 現行用途 |
|---|---|
| `MASTERS_NUDGE_DATA_DIR` | 覆蓋設定與資料目錄；指定後兩者都直接位於該目錄 |
| `MASTERS_NUDGE_RUNTIME_DIR` | 覆蓋提示、schema 等執行檔案所在目錄 |
| `MASTERS_NUDGE_TEST_MODE=1` | 將故障向測試執行器拋出；一般使用只回故障狀態並讓 Actor 繼續 |
| `MASTERS_NUDGE_ACTIVE=1` | Provider 子程序的重入防護，避免自己的工具動作再次觸發 Nudge |

模型與思考深度設定只改 Provider。預設模型為 `auto`：不傳 `--model`，交由 Codex 選擇當前推薦模型；指定的模型 ID 固定保留。深度預設 `medium`，可由使用者或其 Agent 設定為模型支援的值。七臂研究使用明確的封存配置，不跟隨現行預設變動。

可用 `python masters_nudge_cli.py provider set openai --model auto --reasoning-effort medium` 設定，或只傳其中一個選項以保留另一項；`provider get` 同時回傳模型模式與深度。設定檔新增 `reasoning_effort`，缺少此欄的舊設定採 `medium`；舊版程式會拒絕此新增欄位，回退前須移除此欄，舊版仍使用原本固定深度。`provider reset` 移除儲存選擇，恢復 `auto`／`medium`。常駐 MCP 在啟動載入設定，儲存後重連服務或重啟 Codex生效，Actor不變。

`recent-nudges` 讀取有限的近期摘要，包括結果、原因和送出狀態。送出只表示外掛已寫出回覆。不要從不存在的欄位推論完成率、誤報率或 Actor 採納率。

Journal 的生命週期以自身的輪次／評審 UUID、持久化期限與終止事實為準，無須 Host 的 `HookCompleted`。中斷、換輪和到期共用終止路徑；初始化及下一次工作會復原遺棄紀錄，排隊等待也執行期限檢查。MCP 佇列上限 64 個未完成請求，每行上限 1 Mi 字元，拒收不阻塞取消通知。

工作庫的容量由現行會話、未收尾審查和欄位上限決定。摘要循環覆寫，超時回合的空間可供下一個會話使用。

從舊版切換前先關閉使用相同資料目錄的 Codex／Nudge 程序。如需保留舊版完整審查歷史，先備份並驗證 `feedback.sqlite3`。新版本首次寫入時用單一 SQLite 交易替換舊表，回收頁面供新工作使用，需有足夠的磁碟空間容納回滾檔。檔案大小可能維持在原先的高水位。切換後重新提交提示，建立新的任務交接。

## 手動設定與診斷

以下指令供已下載 repo 的使用者，從 repo 根目錄以 PowerShell 執行。外掛版本記載於[外掛清單](../plugins/masters-nudge/.codex-plugin/plugin.json)。

Codex 啟動環境的 `python` 必須指向 Python 3.10+。只有 `py` 或 `python3` 的環境，需要先讓 `python` 可用；修改 PATH 後重新開啟 Codex。Hook 與 MCP 共用這個 Python 入口。Actor 執行環境須支援 `UserPromptSubmit`、同步 MCP `PostToolUse`、`Interrupt` 與 `turn_id`。

```powershell
codex login
python masters_nudge_cli.py provider set openai --model auto --reasoning-effort medium
python masters_nudge_cli.py provider get --host codex
python masters_nudge_cli.py doctor --host codex
python masters_nudge_cli.py recent-nudges --limit 10
```

就緒診斷檢查依賴、登入與啟用狀態，並透過 Codex 實際載入的 MCP 檢查初始化與工具探索，不呼叫 Provider。最近紀錄中的 `feedback` 表示已產生建議，`silence` 表示成功判斷後沒有建議；故障另列原因。若有建議，可核對 Actor 上下文中的四欄提醒與後續程式改動。

在 Codex CLI 輸入 `/hooks`，可核對 Masters’ Nudge 的三項 Hook 是否啟用並受信任。更新外掛後重新開啟 Codex；若 Hook 被標為已修改，檢查新命令並重新信任，再開始新對話。模型與深度的獨立設定、MCP 重連及舊版相容性見前節「設定與本機資料」。

官方說明：[外掛安裝](https://developers.openai.com/learn/developers-codex-plugin) · [Hook](https://learn.chatgpt.com/docs/hooks) · [模型選擇](https://learn.chatgpt.com/docs/models#configure-your-default-local-model)。

## 修改後如何核對

先確認 Python 與 Git 已可用。從 repo 根目錄執行 PowerShell：

```powershell
python --version
git --version
python tools/build_plugin.py --write
python tools/build_plugin.py --check
python tools/check_docs.py
python -m unittest discover -s tests -v
git diff --check
```

只有修改生成來源後才需要 `--write`；文件整理可直接 `--check`。檢查成功分別表示副本同步、README 本地連結有效、既有工程契約通過、差異沒有空白錯誤；不證明模型選題、採納或程式品味改善。套件同步及文件連結各由獨立檢查負責，不重複列入行為測試。CI 定義在 `.github/workflows/ci.yml`，設定涵蓋 Windows／Ubuntu／macOS 與 Python 3.10／3.14；本機執行不能代表那些遠端工作均已通過。

離線核對模型配置對比結果：

```powershell
python -X utf8 .\benchmark\model-comparison-20261004\aggregate.py --verify
```

這只讀包內凍結材料並重建統計，不呼叫 Actor、Provider 或評審。用 `--originals` 才額外核對原研究電腦的 D/E 槽來源；一般 clone 不需要它。完整方法見[harness 說明](../benchmark/model-comparison-20261004/HARNESS.zh-TW.md)。

另有四個需明確指定輸出／執行條件的診斷工具：`verify_spec_provider.py` 測真實 Provider／MCP 能力；`verify_spec_recorded_reads.py` 重播已記錄的唯讀操作；`verify_spec_actor.py` 測原生 Actor 至外掛的交付路徑；`verify_spec_app_server.py` 測事件、故障與中斷。它們不屬一般單元測試，其中模型診斷會消耗模型用量；單次路徑通過不代表多題品味改善。執行前讀各程式的參數與用途，不把歷史輸出當目前驗證。

## 文件維護規則

現行改動須核對中英文 README、SPEC、固定提示、schema、實作與生成副本。只改字數或 JSON 不足以宣告內容品質改善；模型效果需用對應材料實測。

公開文件說明工具現況與支撐效果結論的證據；開發交接、提示迭代與撤回嘗試留在本機交接或封存。對比資料包的任務、驗收、提示、原票與數值保留測試當時條件，以指紋核對；不為了對齊現行措辭而改寫。結果總覽、查驗方法與連結須保持一致。
