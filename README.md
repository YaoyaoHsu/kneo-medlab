# 服藥小幫手與 LINE 告警

用 KNEO Pi（KL730）與 USB 攝影機觀察左 A、中 B、右 C 三個固定位置。模型辨識瓶罐，程式再比對空桌與在位影像。確認由在位變成空位後，才寫入取走時間。使用者可以在 LINE 設定時段、查紀錄、接收重複取用與到期未取提醒。

本專題記錄藥罐的移動。使用者是否服藥、服用了多少，仍需本人確認。測試時僅需移動瓶罐。

## 先在電腦驗證

在專案根目錄執行下列三行。只需 Python 3.10 或更新版本，不要求實體板子、LINE 憑證或 Docker。

```bash
python3 medlab_cnn/train_bottles.py --check --data medlab_cnn/train.zip
python3 medlab_line_assistant/verify_lab.py
python3 tests/test_events.py
```

第一項應顯示 8 張原圖、20 張小圖，A、B、C、other 各 5 張。第二項使用暫存資料庫與本機測試伺服器，預期通過 14 項測試。第三項是整理專案時新增的 6 項瓶位狀態測試，涵蓋短暫遮擋、重複計數與觀測中斷。三項檢查不會發送 LINE 訊息。

## 目錄

| 路徑 | 內容 |
| --- | --- |
| [medlab_usb_stage1](medlab_usb_stage1) | 檢查 USB、相機和板端環境 |
| [medlab_camera_r2](medlab_camera_r2) | 用 Mac 瀏覽器操作板端相機與校時 |
| [medlab_samples.html](medlab_samples.html) | 下載後在電腦瀏覽器開啟，校正瓶位、修正標籤、匯出灰階訓練圖 |
| [medlab_cnn](medlab_cnn) | train.zip、CNN 訓練、ONNX 核對與 NEF 編譯 |
| [medlab_board_test](medlab_board_test) | 另外拍攝八種情境，板上 CPU、NPU 使用同批照片比較 |
| [medlab_live_events](medlab_live_events/實驗步驟.md) | 取走與放回、SQLite、匯出與單次推播 |
| [medlab_line_assistant](medlab_line_assistant/README.md) | 最終版本，串接即時辨識、雙向設定、查詢和自動告警 |
| [results](results) | 按實驗截圖、訓練終端機和簡報數據整理的 CSV 摘要 |

請保留目錄並排。最終版本會打包前兩階段的共用程式。各資料夾內同名檔案保留該階段使用的版本。

## 從訓練資料重建

本專案附 20 張灰階小圖、原圖雜湊、標籤與三格座標。可直接用現有 train.zip 重訓。若改拍自己的桌面，請先從根目錄執行 `python3 medlab_camera_r2/medcam_mac.py`，拍完後以 medlab_samples.html 開啟該輪資料夾。檢查三個框與每張標籤，另存原始資料後才換用新的訓練檔，並重拍獨立測試照。綠色貼紙用於初期對齊和檢查空桌標籤。

### 1. Mac 訓練與編譯

安裝 Docker Desktop。下列指令從根目錄執行，選取最近一次成功產生 run.json 的訓練目錄。在 Apple Silicon 上需允許執行 linux/amd64 映像。

```bash
cd medlab_cnn
docker build -t medlab-cnn:1 .
docker run --rm -v "$PWD:/work" medlab-cnn:1
RUN=$(python3 -c 'from pathlib import Path; print(sorted(Path("out").glob("run_*/run.json"))[-1].parent)')
docker run --rm --platform linux/amd64 -v "$PWD:/work" kneron/toolchain:v0.33.1 /workspace/miniconda/envs/onnx1.13/bin/python /work/compile_bottles.py "/work/$RUN"
KL=$(python3 -c 'from pathlib import Path; import sys; print(sorted(Path(sys.argv[1]).glob("kl730_*/compile.json"))[-1].resolve().parent)' "$RUN")
```

檢查 run.json、bottle_cnn.onnx、compile.json、bottle_cnn_730.nef。讀取模型時會核對檔案雜湊，請保留目錄結構。若上一步失敗，先排除錯誤再繼續，避免選到舊模型。套件版本、硬體與重新拍攝都可能影響結果。

### 2. KNEO Pi 獨立測試

板子須具備課程映像、Python 3、NumPy、OpenCV、Kneron PLUS 的 kp 模組與對應 KL730 韌體。攝影機接板子，使用 1280 × 720，實驗裝置為 `/dev/video10`。Mac 以 USB 序列線連接板子，速率 115200。先登入板端 root 命令列並釋放序列埠。各階段一次只執行一個序列埠程式。

沿用上一節的終端機。取景頁拍齊八種情境，等全部存好後按 Control+C 結束取景程式，再執行最後一行。

```bash
cd ../medlab_board_test
python3 capture_test.py
python3 run_board.py "$KL"
```

實驗資料寫入 Mac 的 `~/KNEO/medlab/evidence/` 和 `~/KNEO/medlab/test_photos/`。後續服務會從成功的板測紀錄定位模型，請一併保留。照片、原始資料庫、SDK、韌體和編譯輸出不隨本專案散布。

### 3. 即時紀錄與雙向通知

若只測取放，參照[連續取放實驗](medlab_live_events/實驗步驟.md)。如需完整服務，請參照 [LINE 操作說明](medlab_line_assistant/README.md)。板端需有本人課堂 LINE 設定，例如 `/root/kneo-line-bidirectional/.env` 的 LINE_CHANNEL_ACCESS_TOKEN、LINE_TO。請自行使用本人的測試帳號。Mac 的 Channel secret 只在程式提示時輸入。不要把密鑰或 webhook 畫面放進版本庫。

完成板測後，從專案根目錄分兩個終端機執行 `python3 medlab_line_assistant/medline.py` 和 `python3 medlab_line_assistant/medline.py tunnel`。只讓 ngrok 連到 8787 的 /callback，取景頁留在本機。確認 webhook 已驗證並啟用。

1. LINE 傳「設定」，依序填好三罐名稱與時段，按「確認啟用」。
2. 網頁開啟攝影機，移開三罐及手，按「記錄空桌」。三罐放回框內後按「開始監測」。
3. 三格都顯示「在位」才傳「展示 2 分鐘」。A 取走、放回、再取走，B 取走一次，C 留在原位。每一步都等畫面記錄後再動作。
4. 核對 A 重複提醒與 C 到期提醒。傳「展示結果」查看該時段。重做前放回所有瓶罐並確認在位。結束後按「結束並匯出」，保留資料，再停止兩個終端機。

## 實驗結果與限制

[板端測試](results/board.csv)每種桌面各拍 8 張，每張 3 格，兩個處理器共用同一組影像。兩種桌面每個處理器各答對 24/24。無貼紙時，單格平均 CPU 1.47 ms、NPU 4.77 ms，時間不包含取景與網路。固定鏡位下的小樣本無法代表所有家庭。

[取放明細](results/events.csv)與[訓練摘要](results/training.csv)均為從當時實驗紀錄轉錄的資料。首輪取走 A 兩次、B 與 C 各一次，B 放回未被記錄。另一次針對 B 測試，兩次取走及放回均有紀錄。兩分鐘告警展示為另一輪，不能將首輪數字當成展示結果。

## 來源

板端的 course_digits.py 沿用課堂 Kneopi_mnist_lab.zip 中的 board/digits.py（調整註解用語）。模型訓練與轉換參考課堂 PC 範例，LINE 串接參考 kneo-line-bidirectional.zip。課堂程式仍依原提供者的授權條件使用。

- [PyTorch ONNX](https://docs.pytorch.org/docs/stable/onnx_export.html) 與 [ONNX ReferenceEvaluator](https://onnx.ai/onnx/api/reference.html)
- [Kneron Toolchain](https://doc.kneron.com/docs/toolchain/manual_1_overview/) 與 [OpenCV DNN](https://docs.opencv.org/4.x/d6/d0f/group__dnn.html)
- [LINE webhook](https://developers.line.biz/en/docs/messaging-api/receiving-messages/)、[簽章驗證](https://developers.line.biz/en/docs/messaging-api/verify-webhook-signature/)、[ngrok](https://ngrok.com/docs/getting-started/) 與 [SQLite](https://www.sqlite.org/about.html)
