# Multi-site Video Downloader Qt

以 PySide6 製作的多網站 HLS 下載器。每個網址都是獨立任務，可同時執行、暫停、恢復、取消及查看進度。

> 僅能下載你有權保存的內容，使用者須自行遵守網站條款與所在地法律。

## 主要功能

- 自動辨識 MissAV 與 123AV。
- 網站 Provider 動態載入，新增網站不必修改主視窗或排程器。
- 每筆任務有獨立狀態、進度、速度、ETA、紀錄及控制按鈕。
- 可設定整體同時任務數，以及各網站自己的同時任務數。
- 相同影片不會同時重複下載。
- 支援分片續傳與自動重試。
- 優先使用 FFmpeg 合併，找不到或失敗時自動改用 PyAV。
- 合併並驗證 MP4 成功後，才清除該任務的分片及暫存資料夾。
- 合併失敗時永久保留完整分片；按「重試」會略過下載並重新合併。
- 程式重新啟動後會載入任務；先前執行中的任務會以暫停狀態恢復。

## 下載前的既有成果檢查

任務開始後，在建立暫存資料夾及下載分片以前，程式會檢查結果存放資料夾：

1. 查詢 .video-download-history 內以正規化影片網址建立的成功紀錄。
2. 確認紀錄指向的 MP4 仍位於結果資料夾內。
3. 使用 PyAV 確認檔案包含可讀取的影片串流。
4. 為相容舊版下載器，也會檢查預期的同名 MP4。

檢查成功後，任務狀態會變成「已存在，略過」，不會建立分片資料夾或重新下載。

## 安裝與啟動

需要 Python 3.11 以上。

~~~powershell
py -3 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python main.py
~~~

Windows 也可以直接雙擊 launch_video_downloader.bat。

若 MissAV 頁面受到 Cloudflare 保護，可選擇安裝：

~~~powershell
pip install playwright
playwright install chromium
~~~

## 任務狀態

- 排隊中：等待整體或網站名額。
- 執行中／檢查結果：確認是否已成功下載。
- 執行中／解析來源：取得實際 HLS playlist。
- 執行中／下載：下載及保存分片續傳狀態。
- 暫停處理中：等待安全中斷點。
- 已暫停：不占用同時任務名額。
- 等待重試：暫時錯誤，倒數後重新排隊。
- 執行中／合併：以 PyAV 合併 MP4。
- 已存在，略過：結果資料夾已有通過驗證的影片。
- 已完成、失敗、已取消。

## 新增網站 Provider

在 video_downloader/providers/ 新增 Python 模組並實作 BaseProvider。啟動時 ProviderRegistry 會掃描並載入模組。Provider 只負責網站辨識與解析；下載、續傳、合併、清理及 UI 都由共用核心處理。

## 測試

~~~powershell
python -m compileall -q .
python -m unittest discover -s tests -v
~~~
