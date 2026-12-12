"""Send one measured lab session to the user's existing class LINE account."""
import json
import os
from pathlib import Path
import re
import sys
import uuid

from board_line_usb import UsbTls, HOST
from event_store import SLOTS, connect, now_ms, local_time, report
from medcam_board import quiet_input
from medlab_stage1 import can_push, line_settings

SLOT_TITLE = {"A": "左 A", "B": "中 B", "C": "右 C"}
BASE = Path("/root/kneo-med-lab/live")


def cell(text, weight="regular"):
    return {"type": "text", "text": text, "size": "sm", "color": "#233C32", "weight": weight, "wrap": True}


def row(*columns):
    return {"type": "box", "layout": "horizontal", "spacing": "sm", "contents": [cell(c) for c in columns]}


def flex_message(result):
    pickups = [e for e in result["events"] if e["kind"] == "pickup"]
    start = local_time(result["armed_ms"])[:16].replace("T", " ")
    end = local_time(result["stopped_ms"])[:16].replace("T", " ")
    contents = [
        {"type": "text", "text": "藥罐取用紀錄", "size": "xl", "weight": "bold", "color": "#164B3C"},
        cell(f"{start} 至 {end}（台灣時間）"),
        row(*(SLOT_TITLE[s] for s in SLOTS)),
        row(*(f"{result['counts'][s]} 次" for s in SLOTS)),
        {"type": "separator", "margin": "md"},
        cell("取走明細" if len(pickups) <= 12 else "最近 12 筆取走明細", "bold"),
    ]
    for event in pickups[-12:]:
        time_text = event["taipei"][5:16].replace("T", " ")
        contents.append(row(time_text, SLOT_TITLE[event["slot"]]))
    if not pickups:
        contents.append(cell("本輪未記錄到取走事件。"))
    bubble = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": contents}}
    return {"type": "flex", "altText": f"藥罐取用紀錄，共 {len(pickups)} 次", "contents": bubble}


def post(tag, token, payload, key):
    if not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("請核對板上課堂的 LINE token 格式")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = (f"POST /v2/bot/message/push HTTP/1.1\r\nHost: {HOST}\r\n"
               f"Authorization: Bearer {token}\r\nX-Line-Retry-Key: {key}\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n")
    tls = UsbTls(tag)
    tls.drive(tls.session.do_handshake)
    pending = memoryview(headers.encode("ascii") + data)
    while pending:
        n = tls.drive(lambda: tls.session.write(pending))
        if not n:
            raise ConnectionError("LINE 請求傳送中斷")
        pending = pending[n:]
    raw = bytearray()
    while b"\r\n\r\n" not in raw and len(raw) < 32768:
        block = tls.drive(lambda: tls.session.read(1024))
        if not block:
            break
        raw.extend(block)
    head, sep, _ = raw.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    match = re.fullmatch(rb"HTTP/1\.[01] ([0-9]{3})(?: .*)?", lines[0])
    if not sep or not match:
        raise ConnectionError("未收到完整的 LINE 回覆，請先查看手機，再用同一輪重試")
    status = int(match[1])
    duplicate = any(v.lower().startswith(b"x-line-accepted-request-id:") for v in lines[1:])
    if status != 200 and not (status == 409 and duplicate):
        raise RuntimeError(f"LINE API HTTP {status}。板上紀錄已保留。")
    return status


def send_report(tag, session, root=BASE, deliver=post):
    with connect(root) as db:
        result = report(db, session)
        if not result["armed_ms"] or result["end_reason"] != "finished":
            raise ValueError("請先完成並結束一輪監測，再傳送實驗表格")
        _, settings = line_settings()
        if not can_push(settings):
            raise ValueError("板上課堂帳號缺少可用的單人推播設定")
        db.execute("INSERT OR IGNORE INTO session_push(session_id,retry_key,created_ms) VALUES(?,?,?)",
                   (session, str(uuid.uuid4()), now_ms()))
        db.commit()
        data = db.execute("SELECT * FROM session_push WHERE session_id=?", (session,)).fetchone()
        if data["accepted_ms"]:
            print("這輪表格先前已由 LINE 接受，請查看原訊息。", flush=True)
            return
        if now_ms() - data["created_ms"] >= 24 * 3600 * 1000:
            raise ValueError("這輪已超過 LINE 重試期限，請查看手機和保留的 CSV")
        payload = {"to": settings["LINE_TO"], "messages": [flex_message(result)]}
        status = deliver(tag, settings["LINE_CHANNEL_ACCESS_TOKEN"], payload, data["retry_key"])
        db.execute("UPDATE session_push SET accepted_ms=? WHERE session_id=?", (now_ms(), session))
        db.commit()
        print(f"LINE API HTTP {status}；本輪取用表格已由 LINE 接受。請在手機核對。", flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) != 3 or not re.fullmatch(r"M[0-9a-f]{16}", sys.argv[1]) or not re.fullmatch(r"live_[0-9]{8}_[0-9]{6}_[0-9a-f]{6}", sys.argv[2]):
        sys.exit("推播參數無效")
    try:
        with quiet_input():
            send_report(sys.argv[1], sys.argv[2])
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        sys.exit(str(exc))
