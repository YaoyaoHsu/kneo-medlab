# 服藥小幫手｜LINE 雙向實驗

手機填寫左 A、中 B、右 C 的藥罐名稱和每日取用時段，KNEO Pi 依攝影機觀察到的取走動作計次。手機可查日期區間、每罐次數、逐筆台灣時間，也可接收到期未取或重複取用的提醒。攝影機能記錄藥罐離開瓶位，實際服藥情形仍須由使用者確認。

## 1. Mac 終端機 A 啟動服務

若上一輪仍在監測，先在舊頁按「結束並匯出」，等原終端機顯示實驗紀錄並回到 `%`。保留板子電源、USB 序列線及板子上的 webcam。Mac 使用能上網的 Wi-Fi。下列指令從專案根目錄開始。請先按根目錄 README 完成板端模型測試。

```bash
cd medlab_line_assistant

python3 medline.py
```

首次啟動會詢問 **Channel secret**。在 LINE Developers Console 開啟上課推播成功的 Messaging API channel，從 **Basic settings → Channel secret** 複製現有的值，貼進 Mac 終端機後按 Enter。輸入時看不到字是正常的。等到「LINE 服務已就緒」，保留終端機 A。自動開啟的本機網頁用來操作攝影機。

已執行過舊版時，程式會沿用 Mac 儲存的設定。若已在 LINE 按 Issue 換發 secret，可在同一目錄執行 `python3 medline.py secret` 輸入新值，接著再執行 `python3 medline.py`。正常啟動會依序看到板端 shell、Python、課堂 LINE 設定、SQLite 的進度，最後顯示「LINE 服務已就緒」與本機網址。

## 2. Mac 終端機 B 啟動 ngrok

另開一個終端機視窗，回到專案根目錄後執行

```bash
cd medlab_line_assistant

python3 medline.py tunnel
```

若 Mac 已裝 Homebrew 且第一次裝 ngrok，安裝詢問時輸入 `y`。若出現 ngrok authtoken 提示，從 [ngrok 帳戶](https://dashboard.ngrok.com/get-started/your-authtoken) 複製自己的值，貼入該隱藏欄位；Mac 已設定 ngrok 的話直接沿用。也可依 [ngrok macOS 安裝說明](https://ngrok.com/download/mac-os) 安裝後重跑。保留終端機 B。

在同一個 LINE channel 的 **Messaging API → Webhook settings → Edit** 貼上終端機 B 顯示的完整 `https://…/callback`，按 **Update → Verify**，看到 **Success** 後打開 **Use webhook**。若課堂已有舊 URL，要還原時可先記下來。Mac 取景頁的 `127.0.0.1` 網址只給自己的瀏覽器操作。

## 3. 在手機命名與查詢

打開之前收到取用表格的那個 LINE 官方帳號。既有好友傳「設定」。新加入的指定帳號會由加入好友事件開始設定。系統依序詢問 A、B、C，每次填入自己的名稱，再回覆時段，例如 `08:00–09:00`。也可以只填 `09:00 前`，代表從當天 00:00 到 09:00 前。收到三罐摘要後按「確認啟用」。時段採台灣時間，含開始、不含截止，目前支援每罐每日一段同日時段。

| 手機輸入或按鈕 | 結果 |
| --- | --- |
| 我的設定 | 顯示三個名稱與時段 |
| 修改 B ／ 換罐 B | 修改同一罐的名稱、時段；實際換成另一罐時，可讓新舊兩罐分開統計 |
| 今日 ／ 近七天 | 三個瓶位的取走次數及逐筆時間，包括零次的瓶位 |
| 查日期 | 依提示回覆，例如 `2026-12-08 到 2026-12-09`，包含兩端日期 |
| 更多明細 ／ 依藥罐統計 | 查看下一頁或依藥罐加總，每頁最多五列 |
| 提醒紀錄 ／ 展示結果 | 查看最近的提醒，或單獨查看上一次展示時段 |

查詢沿用實際板端 SQLite。設定前的取走保留在原瓶位，明細標為「未命名／設定前」。之後更名不會改寫先前逐筆名稱。聊天表格統計「取走」，Mac 的本輪明細同時列出取走與放回。

## 4. 用兩分鐘驗收三種結果

1. 在終端機 A 開的網頁按「開啟攝影機」。三格清空、手離開後按「記錄空桌」。看到提示後，把三罐依原位置放回，按「開始監測」。等畫面顯示「監測中」、三罐皆在位。
2. 在手機傳 `展示 2 分鐘`。看到機器人回覆的起訖時間再動手。這兩分鐘使用即時鏡頭與同一套排程規則，每日正式時段另行計算。
3. 左 A 取走一次，等畫面記到取走，放回並等畫面記到放回，再取走一次。中 B 取走一次。右 C 一直放在原位。讓右側瓶位保持可見，兩個終端機與監測持續運作到時段結束數秒後。
4. 手機應在 A 第二次取走後收到一則「重複取用提醒」。到期時 C 應收到一則「到期未取提醒」。B 正常取用一次。傳 `展示結果` 應看到 A＝2、B＝1、C＝0。傳 `今日` 則會合計當日所有實驗。
5. 可留存「確認啟用」後的摘要、兩則提醒及「展示結果」做 Demo。拍完在取景頁按「結束並匯出」。等終端機 A 顯示新的紀錄資料夾再停止服務。結束相機後仍可用手機查詢，整個實驗結束時再於兩個 Mac 終端機各按 Control+C。

若一罐整段都沒有取走，必須有足夠的可辨識影格覆蓋整個時段，才能推送「到期未取」。長時間遮擋、相機停用、時段中途才啟用或服務中斷，會記為「監測不完整」。網路暫時中斷時，板端保留事件並重試仍有效的待送提醒。兩個終端機和 Mac 須持續運作，供課堂現場展示及接收雙向訊息。

## 5. 問題定位

| 現象 | 檢查位置 |
| --- | --- |
| 序列埠正在使用 | 先讓舊的取景或實驗終端機回到 `%`。若需找出佔用者，在另一個 Mac 視窗執行 `lsof /dev/cu.usbserial-142140`；只結束對應的程式 |
| USB 校驗成功後停在啟動階段 | 保留最後一行「啟動進度」及「未完成」的文字即可判斷中斷位置。Mac 等候板子回覆 READY 時，會自動再詢問已啟動的服務 |
| Verify 失敗 | A 應顯示「LINE 服務已就緒」，B 應顯示 HTTPS 網址。核對 `/callback` 尾碼。如 A 顯示「LINE 簽章核對失敗」，停止 A，執行 `python3 medline.py secret` 重新輸入同頻道 secret，再執行 `python3 medline.py` |
| Verify 成功，手機訊息無回覆 | 核對 Use webhook，以及是否正在與原本收到取用卡片的帳號一對一聊天。看終端機 A 有無「聊天回覆 HTTP 200」 |
| 網頁提示尚未準備好展示 | 三罐完成校正並穩定在位後，再從手機傳一次「展示 2 分鐘」 |

## 程式與實驗證據

| 檔案或位置 | 作用 |
| --- | --- |
| `medline.py`、`mac_endpoint.py`、`line_monitor.html` | Mac 負責 webhook 驗簽、USB 傳輸、取景頁及匯出。LINE channel secret 留在 Mac 個人設定目錄 |
| `board_assistant.py`、`med_rules.py`、`med_chat.py` | 板上接既有 NPU 取放事件，管理設定、跨日查詢、到期檢查與 LINE 回覆。推播用 access token 沿用板端上課設定 |
| `/root/kneo-med-lab/live/medlab.sqlite3` | 板上舊有取用紀錄與新增的藥罐設定、提醒判定及傳送佇列 |
| `~/KNEO/medlab/evidence/live_…/`、`line_….jsonl` | Mac 的實拍實驗明細與 LINE 傳送狀態，可用來核對 Demo |

本包和已安裝的 `medlab_live_events`、`medlab_board_test` 並排使用。若想核對規則，在新目錄執行 `python3 verify_lab.py`。它會用暫存資料庫測試，與本人的實測紀錄分開。

課堂串接參考：[Webhook 驗簽](https://developers.line.biz/en/docs/messaging-api/verify-webhook-signature/)、[接收事件](https://developers.line.biz/en/docs/messaging-api/receiving-messages/)、[推播重試](https://developers.line.biz/en/docs/messaging-api/retrying-api-request/)。
