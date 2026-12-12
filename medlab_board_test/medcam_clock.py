"""Compare the board system clock with the Mac at the start of a camera session."""
from datetime import datetime, timedelta, timezone
import re
import time

TAIWAN = timezone(timedelta(hours=8))


def board_epoch(console):
    for line in console.run("date +%s"):
        if re.fullmatch(r"[0-9]{1,12}", line):
            return int(line)
    raise ValueError("讀不到板子回傳的秒數")


def taiwan_text(epoch):
    return datetime.fromtimestamp(epoch, TAIWAN).strftime("%Y-%m-%d %H:%M:%S")


def confirm_clock(console):
    try:
        board = board_epoch(console)
        mac = int(time.time())
        print(f"台灣時間　板子 {taiwan_text(board)}　Mac {taiwan_text(mac)}", flush=True)
        if abs(board - mac) < 120:
            return
        answer = input("兩台時間相差超過兩分鐘。要把板子的系統時間校成 Mac 現在的時間嗎？[y/Enter 略過] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("已略過校時。照片在 Mac 以接收時間存檔。", flush=True)
            return
        console.run(f"date -s '@{int(time.time())}'")
        corrected = board_epoch(console)
        if abs(corrected - time.time()) > 5:
            print("時間仍有差異，可以繼續預覽。請保留這段輸出。", flush=True)
            return
        print(f"板子已校時　{taiwan_text(corrected)}（台灣）", flush=True)
    except (OSError, OverflowError, RuntimeError, ValueError) as exc:
        print(f"時間未核對　{exc}。可繼續預覽。", flush=True)
