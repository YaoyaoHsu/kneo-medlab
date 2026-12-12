"""KNEO Pi 板端環境檢查、桌面取景，以及選用的 LINE 帳號連線檢查。"""

import argparse
import csv
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import sys
import tempfile
import time as clock
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
ENV_FILES = (
    Path(".env"),
    Path("/root/kneo-line-bidirectional/.env"),
    Path("/root/neo-line-bidirectional/.env"),
    Path("/home/alarm/kneo-line-bidirectional/.env"),
)


def line_settings():
    file = next((p for p in ENV_FILES if p.is_file()), None)
    keys = {"LINE_CHANNEL_ACCESS_TOKEN", "LINE_TO", "LINE_CHANNEL_SECRET", "LINE_ALLOWED_USER_IDS"}
    values = {}
    if file:
        for line in file.read_text(encoding="utf-8-sig").splitlines():
            key, sep, val = line.strip().partition("=")
            if sep and key in keys:
                values[key] = val.strip().strip("\"'")
    for key in keys:
        if os.environ.get(key):
            values[key] = os.environ[key]
    return file, values


def can_push(settings):
    return bool(settings.get("LINE_CHANNEL_ACCESS_TOKEN") and
                re.fullmatch(r"U[0-9a-fA-F]{32}", settings.get("LINE_TO", "")))


def system_check():
    print(f"板端環境　{platform.node()} / {platform.machine()} / Python {platform.python_version()}")
    print("台灣時間　" + datetime.now(TAIPEI).isoformat(timespec="seconds"))
    print(f"SQLite　{sqlite3.sqlite_version}")
    try:
        import cv2
        print(f"OpenCV　{cv2.__version__}")
    except ImportError:
        print("OpenCV　目前這個 Python 無法匯入 cv2")
    print("相機節點　" + (", ".join(str(p) for p in sorted(Path("/dev").glob("video*"))) or "未找到"))
    print("/dev/npu　" + ("存在" if Path("/dev/npu").exists() else "未找到"))
    file, settings = line_settings()
    print(f"課堂 LINE 設定檔　{file or '未找到'}")
    print("LINE 單人推播欄位　" + ("齊全" if can_push(settings) else "待設定"))
    print("Webhook channel secret　" + ("有填" if settings.get("LINE_CHANNEL_SECRET") else "待設定"))
    ngrok = shutil.which("ngrok")
    if not ngrok:
        ngrok = next((str(p) for p in (Path("/root/bin/ngrok"), Path("/home/alarm/bin/ngrok"))
                      if p.is_file() and os.access(p, os.X_OK)), None)
    print(f"ngrok　{ngrok or '未找到'}")


def test_message():
    _, settings = line_settings()
    if not can_push(settings):
        raise ValueError("請確認課堂 LINE_CHANNEL_ACCESS_TOKEN 與 LINE_TO。")
    message = {"type": "text", "text": "服藥小幫手 LINE 連線測試"}
    return settings["LINE_CHANNEL_ACCESS_TOKEN"], {"to": settings["LINE_TO"], "messages": [message]}


def send_line_test():
    token, payload = test_message()
    request = urllib.request.Request(
        "https://api.line.me/v2/bot/message/push", method="POST",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            print(f"LINE API HTTP {response.status}。請在手機確認「服藥小幫手 LINE 連線測試」。")
    except urllib.error.HTTPError as exc:
        raise ValueError(f"LINE 帳號連線測試　HTTP {exc.code}") from None
    except OSError:
        raise ValueError("連線結果尚未確認。請先查看手機，再檢查網路與板子時間。") from None


def open_camera(cv2, explicit):
    if explicit:
        choices = [Path(explicit)]
    else:
        choices = sorted(Path("/dev/v4l/by-id").glob("*video-index0"))
        choices += sorted(Path("/dev").glob("video[0-9]*"),
                          key=lambda p: int(p.name.removeprefix("video")))
    seen = set()
    for node in choices:
        if node.resolve() in seen:
            continue
        seen.add(node.resolve())
        cap = cv2.VideoCapture(str(node), cv2.CAP_V4L2)
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            for _ in range(6):
                ok, frame = cap.read()
                if ok and frame is not None and frame.size:
                    return cap, node
        cap.release()
    raise ValueError("找不到能讀取影格的攝影機。確認 USB webcam 接在板子，並關閉正在使用相機的舊程式。")


def measure_cards(masks):
    """Locate green regions that disappear under each bottle, then test the pickup photo."""
    import numpy as np
    empty, present, cover, pickup = masks
    if any(frame.shape != empty.shape for frame in masks):
        raise ValueError("畫面解析度改變，請固定相機後重拍四幕。")
    height, width = empty.shape
    side = max(7, min(height, width) // 40)
    change = empty.astype(np.int32) - present.astype(np.int32)
    summed = np.pad(change, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    scores = summed[side:, side:] - summed[:-side, side:] - summed[side:, :-side] + summed[:-side, :-side]
    report = []
    for idx, slot in enumerate(("A", "B", "C")):
        left, right = idx * width // 3, (idx + 1) * width // 3
        sub = scores[:, left:right - side + 1]
        y, x = np.unravel_index(sub.argmax(), sub.shape)
        x, y = left + int(x), int(y)
        roi = np.s_[y:y + side, x:x + side]
        levels = [float(m[roi].mean()) for m in (empty, present, cover, pickup)]
        visible, hidden, blocked, taken = levels
        passes = visible >= .70 and hidden <= .25 and blocked <= .35
        passes = passes and (taken >= .65 if idx == 0 else taken <= .35)
        report.append({"slot": slot, "roi_xywh": [x, y, side, side],
                       "green_fraction_by_pose": [round(n, 3) for n in levels], "passes": passes})
    return report


def capture(device):
    import cv2
    import numpy as np
    phases = [
        ("1_EMPTY", "先把三罐移開，讓左、中、右三張底卡都露出"),
        ("2_PRESENT", "把 A、B、C 依序放回左、中、右，蓋住三張底卡"),
        ("3_COVER", "只用手遮住左邊 A 罐，保持藥罐在原位"),
        ("4_PICKUP", "拿走左邊 A 罐，把手移出畫面；B、C 留在原位"),
    ]
    evidence = Path("evidence")
    evidence.mkdir(exist_ok=True)
    batch = Path(tempfile.mkdtemp(prefix=datetime.now(TAIPEI).strftime("camera_%Y%m%d_%H%M%S_"),
                                  dir=evidence))
    cap, node = open_camera(cv2, device)
    tiles, masks = [], []
    try:
        print(f"相機　{node}。每一幕擺好後，回到板子視窗按 Enter。")
        with (batch / "captures.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["pose", "taipei_time", "camera", "width", "height", "filename"])
            for tag, prompt in phases:
                input(f"[{tag}] {prompt}　[Enter] ")
                # Drain frames that may have been queued while waiting for the operator.
                frame = None
                for _ in range(8):
                    ok, current = cap.read()
                    if ok and current is not None and current.size:
                        frame = current
                    else:
                        frame = None
                    clock.sleep(.025)
                if frame is None:
                    raise ValueError(f"{tag} 無法讀取新影格；已拍照片位於 {batch}")
                stamp = datetime.now(TAIPEI).isoformat(timespec="seconds")
                photo = batch / (tag + ".jpg")
                if not cv2.imwrite(str(photo), frame):
                    raise OSError(f"無法寫入 {photo}")
                height, width = frame.shape[:2]
                hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
                masks.append(cv2.inRange(hsv, (35, 65, 45), (85, 255, 255)) > 0)
                writer.writerow([tag, stamp, str(node), width, height, photo.name])
                stream.flush()
                size = (round(width * min(620 / width, 405 / height)),
                        round(height * min(620 / width, 405 / height)))
                thumb = cv2.resize(frame, size)
                tile = np.full((454, 640, 3), 245, dtype=np.uint8)
                x = (640 - size[0]) // 2
                tile[:size[1], x:x + size[0]] = thumb
                cv2.putText(tile, tag + "  " + stamp[11:19], (15, 435),
                            cv2.FONT_HERSHEY_SIMPLEX, .74, (60, 49, 35), 2, cv2.LINE_AA)
                tiles.append(tile)
                print(f"已存 {photo.name}　{width}x{height}　{stamp}")
    finally:
        cap.release()
    sheet = np.vstack((np.hstack(tiles[:2]), np.hstack(tiles[2:])))
    ok, buf = cv2.imencode(".jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 87])
    if not ok:
        raise ValueError("無法產生四格預覽")
    data = buf.tobytes()
    (batch / "camera_sheet.jpg").write_bytes(data)
    with tempfile.NamedTemporaryFile(dir=evidence, delete=False) as tmp:
        tmp.write(data)
        temp_path = Path(tmp.name)
    temp_path.replace(evidence / "camera_latest.jpg")
    print(f"CAMERA PASS　4 張實拍已保存於 {batch}；請在 Mac 檢查四個畫面的構圖。")
    results = measure_cards(masks)
    (batch / "card_check.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    for item in results:
        ratios = ' / '.join(f'{x:.0%}' for x in item['green_fraction_by_pose'])
        print(f"{item['slot']} 底卡綠色比例（全空 / 三罐在位 / 手遮左罐 / 拿走左罐）　{ratios}")
    if all(item["passes"] for item in results):
        print("CARD PASS　三個瓶位在本輪四張照片符合預期。")
    else:
        print("CARD CHECK　請檢查相機有無晃動、三罐是否各在畫面的左中右三區、底卡有無蓋好。")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=["check", "camera", "line-demo", "demo"])
    parser.add_argument("--device", help="指定攝影機，例如 /dev/video0")
    args = parser.parse_args()
    if args.stage == "check":
        system_check()
    elif args.stage == "camera":
        capture(args.device)
    elif args.stage == "line-demo":
        send_line_test()
    else:
        print("舊版示範指令已停用。請先開啟相機預覽；藥罐名稱與時段將由使用者在 LINE 填寫。")


if __name__ == "__main__":
    try:
        main()
    except (ImportError, OSError, ValueError, RuntimeError, sqlite3.Error, EOFError) as exc:
        sys.exit(f"未完成：{exc}")
    except KeyboardInterrupt:
        sys.exit("已停止。")
