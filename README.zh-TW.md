<div align="center">

<img src="assets/logo.svg" alt="多 Agent 協作：有界分工、共享證據" width="720">

# 多 Agent 協作

**讓既有 Codex 與 Claude Code 會話組成團隊的規則與本機工具：已送出、已收到、已產出與已驗收分別記錄、分別可查。**

[![Offline Checks](https://github.com/lzhs1995/multi-agent-collaboration/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lzhs1995/multi-agent-collaboration/actions/workflows/ci.yml)
[![License MIT](https://img.shields.io/badge/license-MIT-39744b)](LICENSE)
![Live transport: macOS](https://img.shields.io/badge/live_transport-macOS-555)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-356484)

[English](README.md) · 繁體中文

[觀看示範](#demo) · [版本](#版本與協作環境) · [先檢查](#先檢查再安裝) · [驗證](#驗證與維護)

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

## 三個專案如何配合

| 專案 | 負責內容 |
|---|---|
| **多 Agent 協作** | 身分綁定、任務權責、通訊、交接及審查邊界 |
| [論文精煉助手](https://github.com/lzhs1995/thesis-refiner) | 研究問題、NotebookLM 來源審查與本地逐條裁定 |
| [Word 論文修訂工具](https://github.com/lzhs1995/officecli-word-revision) | DOCX 修改、Word 原生排版、Zotero 欄位及文件驗證 |

<img src="assets/workflow.svg" alt="確認範圍與身分 → 分工 → 證據審查 → 驗收交接" width="1112">

主管負責範圍與驗收，執行者各自負責獨立產物。針對具名問題安排互核，記錄未決事項並沿用已驗收成果。檔案分析可並行；共用應用的寫入仍須遵守原資源契約。

## 版本與協作環境

以下依 GitHub 儲存庫記錄於 **2026-12-05**：

| 參照 | 身分 | 內容 |
|---|---|---|
| `v0.5.2` | `f7c8a84`（2026-12-05） | 撰寫本頁時預設分支 `main` 的程式碼。已含 [#110](https://github.com/lzhs1995/multi-agent-collaboration/pull/110)、[#111](https://github.com/lzhs1995/multi-agent-collaboration/pull/111)、[#115](https://github.com/lzhs1995/multi-agent-collaboration/pull/115) 合入的 Herdr 整合：Herdr 終端內協作、cmux 跨終端協調與章節團隊 |
| GitHub 最新 Release | [`v0.5.0`](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.5.0)，`7409ebf`（2026-11-27） | Herdr 與 cmux 協作。tag `v0.5.1`、`v0.5.2` 沒有各自的 GitHub Release |
| 傳輸版本 | `VERSION` = `0.4.79` | v0.5 線刻意保留，見 [CHANGELOG.md](CHANGELOG.md) 開頭 |
| 先前的 cmux 線 | [`v0.4.79`](https://github.com/lzhs1995/multi-agent-collaboration/releases/tag/v0.4.79)，`d1f7848` | Herdr 整合之前的 macOS cmux 通訊 |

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

## 相關專案

- [cross-device-remote](https://github.com/lzhs1995/cross-device-remote)：讓 Mac 上的 agent 在 Windows 電腦執行已授權工作並取回經校驗的結果。
- [agent-ops-skills-public](https://github.com/lzhs1995/agent-ops-skills-public)：百度網盤傳輸驗證與有界的本機磁碟維護。
- [runtime-recovery-kit](https://github.com/lzhs1995/runtime-recovery-kit)：Agent 執行環境的合成恢復檢查與有界診斷。
- [ccc](https://github.com/lzhs1995/ccc)：在同一個終端機裡接續停下的 Codex 或 Claude Code 工作階段。

## 公開資料與授權

公開修改使用合成任務與終端測試資料。憑證、原生會話、研究原件及安裝備份保持私有。本次工作樹掃描與測試資料清理不代表所有 Git 歷史、討論及外部副本已完成脫敏。

程式與原創 [SVG 圖像](assets/README.md) 採 [MIT 授權](LICENSE)。cmux、Herdr、Codex 與 Claude Code 是獨立產品，圖像為本專案原創標誌。
