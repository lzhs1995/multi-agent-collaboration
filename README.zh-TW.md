<div align="center">

<img src="assets/logo.svg" alt="多 Agent 協作：有界分工、共享證據" width="720">

# 多 Agent 協作

**讓既有 Codex 與 Claude Code 會話組成團隊的規則與本機工具：已送出、已收到、已產出與已驗收分別記錄、分別可查。**

[![Offline Checks](https://github.com/lzhs1995/multi-agent-collaboration/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lzhs1995/multi-agent-collaboration/actions/workflows/ci.yml)
[![License MIT](https://img.shields.io/badge/license-MIT-39744b)](LICENSE)
![Live transport: macOS](https://img.shields.io/badge/live_transport-macOS-555)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-356484)

[English](README.md) · 繁體中文

[觀看示範](#demo) · [功能](#features) · [架構](#architecture) · [版本](#版本與協作環境) · [先檢查](#先檢查再安裝) · [驗證](#驗證與維護) · [相關專案](#related-projects) · [更新紀錄](#更新紀錄) · [引用](#引用) · [Star 歷史](#star-歷史)

</div>

[Agent 入門](docs/agent-quickstart.md) · [技能契約](SKILL.md) · [版本紀錄](CHANGELOG.md)

讓既有 Codex 與 Claude Code 會話以明確分工、可追溯交接及獨立審查共同完成任務。保留各自上下文，分別記錄「已送出」「已收到」「已產出」與「已驗收」，避免把終端活動當成工作完成。

本專案提供協作規則、任務紀錄與本機輔助程式。模型訂閱、憑證及終端應用需自行備妥。

<a id="demo"></a>

## 示範

<a href="https://youtu.be/wdnxgLSzQDc"><img src="https://i.ytimg.com/vi/wdnxgLSzQDc/maxresdefault.jpg" alt="交接要有證據" width="400"></a>
<br><sub>English / 繁體中文字幕 · 合成夾具</sub>

- [交接要有證據（0:30）](https://youtu.be/wdnxgLSzQDc)
- [六項離線傳輸測試（3:03）](https://youtu.be/TQ26dOofnvs)

以合成終端與轉錄夾具測試實際傳輸程式的六個案例；涵蓋送出與收件，未拍攝真實雙代理交接或後續讀取、回報、驗收階段。兩支影片皆為無聲剪輯版，附繁中／英文燒錄字幕。

<a id="features"></a>

## 功能

<p align="center"><img src="assets/features-overview.png" width="100%" alt="圖 1：六格編號的離線傳輸測試終端畫面。1 重送得 RECEIPT_EXISTS，改過的正文得 BINDING_CHANGED；2 貼上確認遺失得 ATTEMPT_EXISTS，之後唯讀核對；3 完全相符的原生使用者紀錄回傳唯讀證據；4 assistant 或 tool 的回顯被拒；5 有草稿或對話框時在貼上前以 PROMPT_NOT_EMPTY 拒絕；6 貼上被回報為排隊時不補 Enter，之後的補鍵以 BUDGET_UNAVAILABLE 拒絕；每項測試都印出 OK"></p>
<p align="center">圖 1. 以合成夾具執行的六項離線傳輸測試（取自<a href="https://youtu.be/TQ26dOofnvs">長片</a>畫面，圖內文字為英文）</p>

畫面只經裁切、縮放與標記。命令由腳本輸入。每項都是公開提交 `ffe6e00` 裡的實際測試，使用合成的終端與轉錄夾具。這六項測試分布於三個測試檔案。這三個檔案在 `992b448` 均未變更，六項測試也都通過。它們涵蓋送出與收件，不包括真實的雙代理交接，也不包括後續的讀取、回報與驗收。

1. **確認送達後不重送。** 一次確認送達後，同一份正文以 `RECEIPT_EXISTS` 停下，改過的正文以 `BINDING_CHANGED` 停下。夾具總共只記到一次貼上與一次按鍵。
2. **確認遺失時不重試。** 貼上的回覆遺失時，第二次呼叫以 `ATTEMPT_EXISTS` 停下，不重貼也不按鍵。等原生使用者紀錄出現，呼叫改為唯讀核對，記錄 `input_operations` 為 0。
3. **收件要看原生使用者紀錄。** 轉錄裡完全相符的使用者紀錄回傳唯讀證據（路徑、行號與紀錄），檔案不變。
4. **回顯不算收件。** 同一筆紀錄的角色改為 `assistant` 或 `tool` 時，不能當作收件證據。
5. **別人的草稿會擋下輸入。** 輸入框有草稿或開著對話框時，在任何貼上之前以 `PROMPT_NOT_EMPTY` 拒絕，沒有事件也沒有按鍵。
6. **排隊中的貼上不補 Enter。** 主機回報貼上在排隊時，送出不算確認，也不補按 Enter；之後的補鍵以 `BUDGET_UNAVAILABLE` 拒絕。

<a id="architecture"></a>

## 架構

<p align="center"><a href="assets/architecture.svg"><img src="assets/architecture.png" width="100%" alt="圖 2：訊息與證據腳本 1 collaboration_profile.py、2 herdr_roster.py、3 chapter_delta_validator.py、4 cmux_bridge.py 及其輸入、日誌與收件模組；選用的 mac-orch 0.6.1：5 mac_orch.py、6 引擎與驅動、7 寫入邊界 hook、8 worktree 與合併佇列、9 resource_broker.py；倉庫外有 Herdr、cmux、agent 轉錄、切片用的 Herdr 面板、Git 倉庫與共用應用"></a></p>
<p align="center">圖 2. 訊息腳本、選用的 mac-orch 與倉庫外的部分（main 992b448，圖內文字為英文）</p>

實線表示執行程式或送出輸入，虛線表示讀取；編號與方框對應。檔名均相對於 [`scripts/`](scripts/)。

- **訊息與證據（1–4）。** `collaboration_profile.py route` 讀取任務登記、接收端與呼叫端，判斷該用 Herdr 或 cmux，本身不送出（1）。在 Herdr 中，`herdr_roster.py` 為工作區、分頁與面板命名，並在 agent 以 `herdr agent prompt` 送出前讀取目標面板，確認輸入框為空（2）。`chapter_delta_validator.py` 離線檢查交接的差量欄位與驗收狀態（3）。cmux 方面，`cmux_bridge.py` 以 UUID 綁定工作區與 surface，`cmux_direct_input.py` 只貼上一次、按一次 Enter，`cmux_message_journal.py` 拒絕重送或改過的正文，`delivery_receipts.py` 唯讀讀取 agent 轉錄裡的原生使用者紀錄（4）。
- **mac-orch 0.6.1，選用（5–9）。** `mac_orch.py up` 執行 `run.json` 計畫中的各個切片（5）。引擎為每個切片送出一個 Herdr 回合或執行本機命令；`max_turns` 預設為 1（6）。PreToolUse hook 擋下切片範圍外的寫入（7）。每個切片有自己的 git worktree 與連接埠，合併佇列逐一 rebase、執行檢查並快轉合併（8）。`resource_broker.py` 在 `queue.sqlite3` 管理 Word/Zotero、Stata、RStudio 與連接埠的租約（9）。

## 三個專案如何配合

| 專案 | 負責內容 |
|---|---|
| **多 Agent 協作** | 身分綁定、任務權責、通訊、交接及審查邊界 |
| [論文精煉助手](https://github.com/lzhs1995/thesis-refiner) | 研究問題、NotebookLM 來源審查與本地逐條裁定 |
| [Word 論文修訂工具](https://github.com/lzhs1995/officecli-word-revision) | DOCX 修改、Word 原生排版、Zotero 欄位及文件驗證 |

<img src="assets/workflow.svg" alt="確認範圍與身分 → 分工 → 證據審查 → 驗收交接" width="1112">

主管負責範圍與驗收，執行者各自負責獨立產物。針對具名問題安排互核，記錄未決事項並沿用已驗收成果。檔案分析可並行；共用應用的寫入仍須遵守原資源契約。

## 版本與協作環境

**2026-12-16 核對。** 下方的檢查步驟固定使用 `v0.5.2`。圖 1 顯示錄製的測試，圖 2 與圖 3 依據 12 月 8 日的版本。

| 參照 | 身分 | 內容 |
|---|---|---|
| `main` 快照 | [`18a3c4cb`](https://github.com/lzhs1995/multi-agent-collaboration/commit/18a3c4cb5c7b4a74372749febde089a119c69218) | 儲存庫的 [`VERSION`](https://github.com/lzhs1995/multi-agent-collaboration/blob/18a3c4cb5c7b4a74372749febde089a119c69218/VERSION) 為 `0.6.0`，選用的 [`mac-orch`](https://github.com/lzhs1995/multi-agent-collaboration/blob/18a3c4cb5c7b4a74372749febde089a119c69218/scripts/mac_orch.py) 為 `0.6.1`。這兩項變更尚未發布為 GitHub Release。 |
| GitHub 最新 Release | [`v0.5.0`](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.5.0)，`7409ebf`（2026-11-27） | Herdr 與 cmux 協作。tag `v0.5.1`、`v0.5.2` 沒有各自的 GitHub Release |
| `v0.5.2` | `f7c8a84`（2026-12-05） | 下方檢查步驟使用的標籤。已含 [#110](https://github.com/lzhs1995/multi-agent-collaboration/pull/110)、[#111](https://github.com/lzhs1995/multi-agent-collaboration/pull/111)、[#115](https://github.com/lzhs1995/multi-agent-collaboration/pull/115) 合入的 Herdr 整合。Herdr 負責終端內協作，cmux 負責跨終端協調，另支援章節團隊。 |
| `v0.5.2` 的傳輸版本 | [`VERSION`](https://github.com/lzhs1995/multi-agent-collaboration/blob/f7c8a84a63b11112dd7cdf9896001a86f767711f/VERSION) = `0.4.79` | 此標籤沿用較早的 cmux 訊息傳輸版本。 |
| 先前的 cmux 線 | [`v0.4.79`](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.79)，`d1f7848` | Herdr 整合之前的 macOS cmux 通訊 |

圖 2 和圖 3 以 [`992b448`](https://github.com/lzhs1995/multi-agent-collaboration/commit/992b4482785d07379706237338619053c01349d7)（2026-12-08）為準。[#127](https://github.com/lzhs1995/multi-agent-collaboration/pull/127)、[#128](https://github.com/lzhs1995/multi-agent-collaboration/pull/128) 與 [#124](https://github.com/lzhs1995/multi-agent-collaboration/pull/124) 加入 mac-orch 0.6.0、`herdr-ref` 技能與新的資源佇列。[#129](https://github.com/lzhs1995/multi-agent-collaboration/pull/129) 將 mac-orch 升至 0.6.1，訊息傳輸維持不變。[#126](https://github.com/lzhs1995/multi-agent-collaboration/pull/126) 新增 Word 鎖持有時間的回報。詳見[更新紀錄](CHANGELOG.md)。

本頁先前連結的 Herdr 開發分支已經由 #111 合入。既有任務保留原版本、控制器及原嘗試；移動終端不會自動遷移任務。

## 先檢查，再安裝

在 macOS 上，Herdr 團隊內的既有會話使用 Herdr，獨立的終端 surface 使用 cmux。以下檢查命令需要 Git 與 Python 3.10+，只下載並檢查套件，不派發任務、不安裝 hook：

```sh
git clone https://github.com/lzhs1995/multi-agent-collaboration.git
cd multi-agent-collaboration
git checkout --detach f7c8a84a63b11112dd7cdf9896001a86f767711f
git rev-parse HEAD
python3 scripts/manage_install.py install
python3 scripts/mac_harness.py --help
```

將 `git rev-parse HEAD` 的完整結果記入任務。新任務固定使用上面已審過的完整提交 `f7c8a84a63b11112dd7cdf9896001a86f767711f`；該檢出中的 README 早於本頁。要改為復現先前的 cmux 線，請檢出 `d1f78482909fe9828b854e42e66651b932449156`（0.4.79）。既有任務沿用原控制器；不要暗中升級執行中的控制器。

`install` 預設為預演。先讀 [SKILL.md](SKILL.md)，確認原執行者與預計修改；確定要安裝時執行：

```sh
python3 scripts/manage_install.py install --apply
python3 scripts/manage_install.py doctor
```

安裝器將本工作目錄連結至支援的客戶端，合併本專案擁有的 hook，因此須保留此目錄。已有共用安裝時須沿完整固定版本與升級流程；基本安裝器不是全安裝原子交易。`doctor` 只檢查設定與無害 hook 執行，不能證明執行中的客戶端已載入，亦不能證明真實任務已收到。

首次任務應告訴主管：目標、指定既有執行者、允許修改的檔案及驗收條件。雙方讀取同一技能。不要為通訊失敗清空會話；輸入結果不明時先核回原次，再決定後續。

## 其他 Agent 與平台

能讀 Markdown 的 Agent 可從 [AGENTS.md](AGENTS.md) 開始手動遵循契約。[CLAUDE.md](CLAUDE.md) 與 [GEMINI.md](GEMINI.md) 僅轉接入口；檔案存在不代表所有客戶端自動載入。套件為 macOS 上受支援的 Codex 與 Claude Code 會話提供 Herdr 內層工作流程與受保護的 cmux 投遞；CI 在 Ubuntu 與 macOS 上執行離線測試；Linux 僅支援離線測試。此版沒有 Windows／tmux／ACP 通訊實作，也未認證所有 Agent。詳見 [Agent 入門](docs/agent-quickstart.md)。

## 驗證與維護

```sh
python3 scripts/test_all.py
```

測試使用隔離檔案及模擬終端，不發送真實提示。測試成功、通知送達、正文讀取、業務驗收與資源歸還須分別記錄。

[維護歷史](docs/MAINTENANCE-NOTES.md) · [交付契約](references/verified-compose-delivery.md) · [經驗](references/lessons.md) · [安全說明](SECURITY.md)

<a id="related-projects"></a>

## 相關專案

本倉庫不是 GitHub fork，也沒有複製下列專案的程式碼。兩種傳輸會呼叫需另行安裝的 Herdr 與 cmux。Codex 與 Claude Code 是獨立產品，本套件配合你已在執行的工作階段。

<p align="center"><a href="assets/related-projects.svg"><img src="assets/related-projects.png" width="100%" alt="圖 3：thesis-refiner 使用本套件的資源仲裁程式；officecli-word-revision 是 Word 與 Zotero 層；ccc 內含本套件 0.4.58 版副本；herdrdev/herdr 與 manaflow-ai/cmux 是 Herdr 與 cmux 傳輸的執行期依賴"></a></p>
<p align="center">圖 3. Herdr、cmux 與同作者的其他專案（核查於 2026-12-09，圖內文字為英文）</p>

| 專案 | 關係 | 授權 | ★ / 最近提交（UTC） | 本倉用到什麼 | 不同之處 |
| --- | --- | --- | --- | --- | --- |
| [herdrdev/herdr](https://github.com/herdrdev/herdr) | 傳輸依賴，另行安裝 | Apache-2.0 | 54,823 / 2026-12-05 | `herdr_roster.py` 以 `herdr pane read` 讀取面板；agent 與 `orch/drivers.py` 以 [`herdr agent prompt`](https://github.com/herdrdev/herdr/blob/fc0f99a5c54e40e60270c4f91c20ebaef03bb924/src/cli/agent/bindings.rs#L262) 送出 | Herdr 提供 agent 所在的終端工作區、分頁與面板。本套件在其上加命名、空輸入框檢查、任務紀錄與收件證據 |
| [manaflow-ai/cmux](https://github.com/manaflow-ai/cmux) | 傳輸依賴，另行安裝（macOS 應用） | 應用與 CLI 為 GPL-3.0-or-later；部分伺服器目錄為 BUSL-1.1，因此 GitHub 顯示 `NOASSERTION` | 29,117 / 2026-12-08 | `cmux_bridge.py` 呼叫 [`paste`](https://github.com/manaflow-ai/cmux/blob/147d4c258e8e84248561bdd814b271d5bdfc8ef1/CLI/CMUXCLI%2BPaste.swift#L81)、`send-key` 與 [`read-screen`](https://github.com/manaflow-ai/cmux/blob/147d4c258e8e84248561bdd814b271d5bdfc8ef1/CLI/CMUXCLI%2BSurfaceSelection.swift#L185) | cmux 是以 Ghostty 為基礎、為 coding agent 設計的終端應用。本套件把每次送出綁到工作區與 surface 的 UUID，只貼上一次、按一次 Enter，並以日誌讓不確定的送出改為唯讀核對 |

星標、授權與最近提交於臺北時間 2026-12-09 03:17 由 GitHub API 讀取；最近提交指預設分支上最新的提交。cmux 的授權取自其 [LICENSE](https://github.com/manaflow-ai/cmux/blob/147d4c258e8e84248561bdd814b271d5bdfc8ef1/LICENSE) 檔案。另見 [NOTICE](NOTICE)。

同作者的專案：[論文精煉助手](https://github.com/lzhs1995/thesis-refiner) 釘選本套件的 `scripts/resource_broker.py` 管理共用 NotebookLM 帳號租約；[Word 論文修訂工具](https://github.com/lzhs1995/officecli-word-revision) 是[三個專案如何配合](#三個專案如何配合)中的 Word 與 Zotero 層。[ccc](https://github.com/lzhs1995/ccc) 在同一個終端機裡接續停下的 Codex 或 Claude Code 工作階段，其 `integrations/herdr/runtime/mac/source/` 內含本套件 0.4.58 版（提交 `366ac76`）的副本；改過哪些檔案見其 [NOTICE](https://github.com/lzhs1995/ccc/blob/main/NOTICE)。下列專案也出自同一作者，與本倉庫沒有共用程式碼：

- [cross-device-remote](https://github.com/lzhs1995/cross-device-remote)：讓 Mac 上的 agent 在 Windows 電腦執行已授權工作並取回經校驗的結果。
- [agent-ops-skills-public](https://github.com/lzhs1995/agent-ops-skills-public)：百度網盤傳輸驗證與有界的本機磁碟維護。
- [runtime-recovery-kit](https://github.com/lzhs1995/runtime-recovery-kit)：Agent 執行環境的合成恢復檢查與有界診斷。

## 更新紀錄

| 版本 | 改動 | 發布日期 |
| --- | --- | --- |
| main（`mac-orch` 0.6.1／`VERSION` 0.6.0） | Herdr 切片須確認已開始回合才算完成；支援 `max_turns` 續輪；閘道中斷時 fail-closed 並提供 `mac-orch resume`；`herdr-ref` 涵蓋全部執行中 Herdr 工作階段。 | 未發布 |
| [0.5.0](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.5.0) | Herdr 空間面板命名、精簡 cmux 分頁狀態、唯讀草稿檢查、章節差異校驗與連續性指南；傳輸驅動維持 0.4.79。 | 2026-11-27 |
| [0.4.79](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.79) | 受保護終端前置檢查可辨識實測的 Claude 2.1.303 ultracode 空輸入框。 | 2026-10-29 |
| [0.4.78](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.78) | 新增選用唯讀觀察器，驗證連續請求中 Claude 模型上下文的依序消費。 | 2026-10-29 |
| [0.4.77](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.77) | 新增 Word 修訂作業的雙視圖語意契約（選用）。 | 2026-10-28 |
| [0.4.76](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.76) | 新增 Claude 模型上下文唯讀觀察器、Word 失敗作業原執行者收尾與標準信箱建立。 | 2026-10-27 |
| [0.4.75](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.75) | `consume-resumed` 允許重啟後的原 Claude 工作階段預覽並消費單一已回覆檔案。 | 2026-10-27 |
| [0.4.74](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.74) | Word AX 索引視窗盤點與穩定性檢查，以及輸入前失敗的精確 SHA 受限收尾。 | 2026-10-26 |
| [0.4.73](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.73) | 精確 PRE 逾時復原與未儲存 Word 文件的顯示參照保留。 | 2026-10-26 |

完整紀錄見 [CHANGELOG.md](CHANGELOG.md)（英文）與 [Releases](https://github.com/lzhs1995/multi-agent-collaboration/releases)。

## 引用

如果 multi-agent-collaboration 對已發表的研究有幫助，請引用：

```text
Lu, R. (2026). multi-agent-collaboration (Version 0.5.0) [Computer software]. https://github.com/lzhs1995/multi-agent-collaboration
```

```bibtex
@software{Lu_multi-agent-collaboration_2026,
author = {Lu, Ruipeng},
license = {MIT},
month = nov,
title = {{multi-agent-collaboration}},
url = {https://github.com/lzhs1995/multi-agent-collaboration},
version = {0.5.0},
year = {2026}
}
```

GitHub 儲存庫側欄的「Cite this repository」按鈕會根據 [CITATION.cff](CITATION.cff) 給出相同的 APA 與 BibTeX 條目。

## Star 歷史

[![Star History Chart](https://api.star-history.com/svg?repos=lzhs1995/multi-agent-collaboration&type=Date)](https://star-history.com/#lzhs1995/multi-agent-collaboration&Date)

## 公開資料與授權

公開修改使用合成任務與終端測試資料。憑證、原生會話、研究原件及安裝備份保持私有。本次工作樹掃描與測試資料清理不代表所有 Git 歷史、討論及外部副本已完成脫敏。

程式與原創 [SVG 圖像](assets/README.md) 採 [MIT 授權](LICENSE)。cmux、Herdr、Codex 與 Claude Code 是獨立產品，圖像為本專案原創標誌。
