"""Live browser preview for a KNEO Pi webcam connected to a Mac over USB serial."""
import argparse
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import sys
import threading
import time
import webbrowser
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

import mac_medlab_usb as usb
from medcam_clock import confirm_clock

HERE = Path(__file__).resolve().parent
TARGET = Path.home() / "KNEO" / "medlab" / "evidence"
TAIPEI = timezone(timedelta(hours=8))
POSES = {"empty": "三格空位", "present": "三罐在位", "cover": "手遮左罐", "pickup": "左罐已拿走"}


def jpeg_data(encoded):
    data = base64.b64decode(encoded, validate=True)
    if not (data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")):
        raise ValueError("USB 收到的 JPEG 不完整。")
    return data


class BoardCamera:
    def __init__(self, console):
        self.console = console
        self.tag = "M" + secrets.token_hex(8)
        self.ready = False
        self.exited = False
        self.shell_ack = False
        self.last_step = ""
        self.start_messages = deque(maxlen=3)

    def response(self, expected, timeout):
        deadline = time.monotonic() + timeout
        startup = expected == "READY"
        hard_deadline = time.monotonic() + 180 if startup else deadline
        marker = self.tag + " "
        while True:
            try:
                line = self.console.readline(min(deadline, hard_deadline))
            except TimeoutError:
                if startup:
                    if self.last_step:
                        detail = "最後收到的狀態是「" + self.last_step + "」"
                    elif self.shell_ack:
                        detail = "板子已接到啟動命令，尚未回報相機程式的進度"
                    else:
                        detail = "檔案已核對，但尚未收到板子 shell 的啟動確認"
                    raise TimeoutError("開啟相機逾時。" + detail + "。" + self.diagnostics()) from None
                operation = {"PREVIEW": "預覽影格", "CAPTURE": "拍照原圖", "BYE": "關閉相機確認"}
                raise TimeoutError("等候板子傳回" + operation.get(expected, expected) + "時逾時。") from None
            if startup and line == marker + "SHELL":
                self.shell_ack = True
                print("板子已接到相機啟動命令。", flush=True)
                deadline = time.monotonic() + timeout
                continue
            if line.startswith(marker + "INFO "):
                step = line[len(marker + "INFO "):]
                if step != self.last_step:
                    print(step, flush=True)
                    self.last_step = step
                    if startup:
                        deadline = time.monotonic() + timeout
                continue
            if line.startswith(marker + "ERROR "):
                raise ValueError(line[len(marker + "ERROR "):])
            if line.startswith(marker + "EXIT "):
                self.exited = True
                code = line[len(marker + "EXIT "):]
                raise RuntimeError(f"板上的相機啟動命令已結束（返回碼 {code}）。" + self.diagnostics())
            if line == marker + expected:
                return []
            if line.startswith(marker + expected + " "):
                return line[len(marker + expected + " "):].split()
            if startup and self.tag not in line:
                clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line).strip()
                if self.shell_ack or re.search(r"(?:bash|python3):|error|not found", clean, re.I):
                    if clean:
                        self.start_messages.append(clean[:350])

    def diagnostics(self):
        return ("板端最後輸出：" + " | ".join(self.start_messages)) if self.start_messages else ""

    def start(self, script, device):
        local_script = os.path.relpath(script, usb.BOARD)
        cmd = ("( t=" + self.tag + "; printf '\\n%s SHELL\\n' \"$t\"; cd " + shlex.quote(usb.BOARD) +
               " && python3 -u " + shlex.quote(local_script) + ' "$t"')
        if device:
            cmd += " --device " + shlex.quote(device)
        cmd += "; printf '\\n%s EXIT %s\\n' " + '"$t" "$?" )'
        self.console.send(cmd.encode("ascii") + b"\r")
        node, width, height = self.response("READY", 30)
        self.ready = True
        return f"{node} · {int(width)} × {int(height)}"

    def request(self, text):
        self.console.send(f"{self.tag} {text}\r".encode("ascii"))

    def preview(self):
        self.request("PREVIEW")
        stamp, encoded = self.response("PREVIEW", 18)
        jpeg_data(encoded)
        return int(stamp), encoded

    def capture(self, pose):
        self.request("CAPTURE " + pose)
        returned, stamp, digest, encoded = self.response("CAPTURE", 90)
        data = jpeg_data(encoded)
        if returned != pose or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("原圖的瓶位情境或 SHA-256 核對失敗，請重新拍攝。")
        return int(stamp), data, digest

    def stop(self):
        if self.exited:
            return
        if not self.ready:
            # A startup timeout can leave Bash at a continuation prompt or Python stalled in device setup.
            # Interrupt our foreground attempt without sending a camera command into the shell.
            with contextlib.suppress(OSError):
                self.console.send(b"\x03")
            return
        try:
            self.request("STOP")
            self.response("BYE", 4)
        except (OSError, RuntimeError, ValueError):
            with contextlib.suppress(OSError):
                self.console.send(b"\x03")


class Lab:
    def __init__(self, root, source):
        self.root = root
        self.source = source
        self.lock = threading.Lock()
        self.frame = ""
        self.number = 0
        self.pending = None
        self.stamp = ""
        self.status = "等待第一張預覽。"
        self.ended = False
        self.saved = {}
        self.paths = {}
        self.counts = {pose: 0 for pose in POSES}

    def state(self, after):
        with self.lock:
            return {"id": self.number, "frame": self.frame if self.number > after else "",
                    "status": self.status, "pending": self.pending, "ended": self.ended,
                    "source": self.source, "saved": self.saved.copy(), "counts": self.counts.copy(),
                    "previewTime": self.stamp, "folder": str(self.root)}

    def queue(self, pose):
        if pose not in POSES:
            raise ValueError("請選擇畫面上的拍照情境。")
        with self.lock:
            if self.ended or not self.number:
                raise ValueError("請等到出現相機預覽，再按拍照。")
            if self.pending:
                raise ValueError("前一張正在拍攝或傳回。")
            self.pending = pose
            self.status = "請保持桌面姿勢，原圖正在傳回 Mac。"

    def record(self, pose, stamp, data, digest):
        now = datetime.now(TAIPEI)
        filename = now.strftime("%H%M%S-%f") + "-" + pose + "-" + secrets.token_hex(2) + ".jpg"
        path = self.root / filename
        self.root.mkdir(parents=True, exist_ok=True)
        row = {"file": filename, "pose": pose, "mac_received_at": now.isoformat(timespec="milliseconds"),
               "board_frame_epoch_ms": stamp, "sha256": digest, "camera": self.source}
        with path.open("xb") as image:
            try:
                image.write(data)
                with (self.root / "captures.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps(row, ensure_ascii=False) + "\n")
            except Exception:
                path.unlink()
                raise
        with self.lock:
            self.paths[filename] = path
            self.saved[pose] = filename
            self.counts[pose] += 1
            self.pending = None
            self.status = "已存「" + POSES[pose] + "」，可以更換桌面姿勢。"
        print("已存", path, flush=True)

    def run(self, camera):
        bad_previews = 0
        while True:
            with self.lock:
                pose = self.pending
            if pose:
                try:
                    self.record(pose, *camera.capture(pose))
                except (ValueError, OSError) as exc:
                    if isinstance(exc, (TimeoutError, ConnectionError)):
                        raise
                    with self.lock:
                        self.pending = None
                        self.status = "本次照片未存成功：" + str(exc)
                    print(self.status, flush=True)
            else:
                try:
                    _, frame = camera.preview()
                except ValueError as exc:
                    bad_previews += 1
                    if bad_previews >= 3:
                        raise
                    with self.lock:
                        self.status = f"正在重讀預覽（{exc}）"
                    continue
                with self.lock:
                    self.number += 1
                    self.frame = frame
                    self.stamp = datetime.now(TAIPEI).strftime("%H:%M:%S")
                    if self.number == 1 or bad_previews:
                        self.status = "可以拍照。"
                bad_previews = 0


def handler(lab, page):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, obj, mime="application/json; charset=utf-8"):
            data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") != self.server.local_host:
                return self.reply(403, {})
            parsed = urlsplit(self.path)
            if parsed.path == "/":
                return self.reply(200, page, "text/html; charset=utf-8")
            if parsed.path == "/state":
                try:
                    after = int(parse_qs(parsed.query).get("after", ["0"])[0])
                except ValueError:
                    return self.reply(400, {})
                return self.reply(200, lab.state(after))
            if parsed.path.startswith("/photo/"):
                with lab.lock:
                    path = lab.paths.get(parsed.path[len("/photo/"):])
                if path and path.is_file():
                    return self.reply(200, path.read_bytes(), "image/jpeg")
            return self.reply(404, {})

        def do_POST(self):
            if (self.headers.get("Host") != self.server.local_host or
                    self.headers.get("Origin") != "http://" + self.server.local_host or
                    self.headers.get("X-MedCam") != "1"):
                return self.reply(403, {})
            if self.path != "/capture":
                return self.reply(404, {})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size < 160:
                    return self.reply(400, {})
                data = json.loads(self.rfile.read(size))
                lab.queue(data["pose"])
                return self.reply(202, {"ok": True})
            except (KeyError, TypeError, ValueError) as exc:
                return self.reply(409, {"error": str(exc)})

        def log_message(self, *args):
            pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="Mac 的 USB 序列埠")
    parser.add_argument("--device", help="指定板子上的攝影機，例如 /dev/video0")
    args = parser.parse_args()
    if args.device and not re.fullmatch(r"/dev/video[0-9]+", args.device):
        parser.error("--device 請填 /dev/video 加數字。")
    os.umask(0o077)
    url_page = (HERE / "medcam.html").read_bytes()
    usb.LOCAL = HERE
    usb.BOARD_FILES = ("medcam_board.py",)
    port = usb.select_port(args.port)
    print(f"由 Mac 開啟 {port}，攝影機請接在板子上。", flush=True)
    with usb.open_console(port) as console:
        console.confirm_root()
        confirm_clock(console)
        print("準備板端的相機程式…", flush=True)
        directory = usb.install(console)
        camera = BoardCamera(console)
        active = False
        try:
            active = True
            source = camera.start(directory + "/medcam_board.py", args.device)
            print("板子已開啟 USB webcam：", source, flush=True)
            session_id = datetime.now(TAIPEI).strftime("camera_%Y%m%d_%H%M%S_") + secrets.token_hex(2)
            lab = Lab(TARGET / session_id, source)
            with ThreadingHTTPServer(("127.0.0.1", 0), handler(lab, url_page)) as server:
                server.local_host = "127.0.0.1:%d" % server.server_address[1]
                url = "http://" + server.local_host + "/"
                print("Mac 瀏覽器預覽　" + url + "\n手動拍攝後儲存於　" + str(lab.root) +
                      "\n保留此終端視窗；結束時在這裡按 Control+C。", flush=True)
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .2}, daemon=True)
                thread.start()
                threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
                try:
                    lab.run(camera)
                finally:
                    with lab.lock:
                        lab.ended = True
                    server.shutdown()
        finally:
            if active:
                camera.stop()


if __name__ == "__main__":
    def interrupt(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        main()
    except KeyboardInterrupt:
        print("\n已結束預覽。")
    except (OSError, ValueError, RuntimeError, EOFError) as exc:
        sys.exit("未完成：" + str(exc))
