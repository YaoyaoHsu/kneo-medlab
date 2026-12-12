"""Mac launcher for the KNEO Pi bottle-event experiment; only the standard library is needed."""
import argparse
import base64
import contextlib
import csv
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

import mac_medlab_usb as usb
from medcam_clock import board_epoch, confirm_clock

HERE = Path(__file__).resolve().parent
EVIDENCE = Path.home() / "KNEO" / "medlab" / "evidence"
TAIPEI = timezone(timedelta(hours=8))
SESSION = r"live_[0-9]{8}_[0-9]{6}_[0-9a-f]{6}"
LIVE_FILES = ("board_events.py", "event_store.py", "event_state.py", "medcam_board.py")
PUSH_FILES = ("event_line.py", "event_store.py", "board_line_usb.py", "medlab_stage1.py", "medcam_board.py")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def measured_model():
    pattern = re.compile(r"^板上專題資料夾 (" + re.escape(usb.BOARD) + r"/board_tests/[a-f0-9]{64})$", re.M)
    for path in sorted(EVIDENCE.glob("board_test_*/terminal.log"), reverse=True):
        if not all((path.parent / f).is_file() for f in ("cpu.json", "npu.json", "test_manifest.json")):
            continue
        match = pattern.search(path.read_text(encoding="utf-8"))
        if match:
            return match[1], read_json(path.parent / "test_manifest.json")["model_sha256"]
    raise ValueError("找不到先前成功完成的 run_board.py 板端模型紀錄。")


class WebState:
    def __init__(self, name, backend, surface, clock_delta):
        self.lock = threading.Lock()
        self.data = {"phase": "starting", "note": "正在從板子讀取攝影機。", "counts": dict.fromkeys("ABC", 0)}
        self.pending = None
        self.meta = {"session": name, "backend": backend.upper(), "surface": surface, "clock_delta": clock_delta}

    def snapshot(self):
        with self.lock:
            return {**self.data, **self.meta, "pending": self.pending is not None}

    def queue(self, cmd):
        with self.lock:
            phase = self.data["phase"]
            if self.pending:
                raise ValueError("上一個操作正在傳往板子。")
            if (cmd == "EMPTY" and phase in ("empty", "present") or
                    cmd == "ARM" and phase == "present" or cmd == "STOP" and phase != "done"):
                self.pending = cmd
                return
            raise ValueError("請等待預覽上的狀態更新。")

    def command(self):
        with self.lock:
            return self.pending or "POLL"

    def update(self, data, sent):
        with self.lock:
            self.data = data
            if self.pending == sent:
                self.pending = None


def web_handler(state, html):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, value, mime="application/json; charset=utf-8"):
            data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
            self.send_response(code)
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
            if self.path == "/":
                return self.reply(200, html, "text/html; charset=utf-8")
            if self.path == "/state":
                return self.reply(200, state.snapshot())
            self.reply(404, {})

        def do_POST(self):
            host = self.server.local_host
            if (self.headers.get("Host") != host or self.headers.get("Origin") != "http://" + host or
                    self.headers.get("X-Medlab") != "1"):
                return self.reply(403, {})
            commands = {"/empty": "EMPTY", "/arm": "ARM", "/stop": "STOP"}
            if self.path not in commands:
                return self.reply(404, {})
            try:
                state.queue(commands[self.path])
            except ValueError as e:
                return self.reply(409, {"error": str(e)})
            self.reply(202, {"ok": True})

        def log_message(self, *args):
            pass
    return Handler


def wait_line(console, tag, expected, timeout):
    end = time.monotonic() + timeout
    last = []
    while True:
        try:
            line = console.readline(end)
        except TimeoutError:
            raise TimeoutError(f"等候板端 {expected} 逾時。"+ " ".join(last[-2:])) from None
        head, _, data = line.partition(" ")
        if head != tag:
            if len(line) < 450 and tag not in line:
                last.append(line)
                last = last[-3:]
            continue
        kind, _, val = data.partition(" ")
        if kind == expected:
            return val
        if kind == "INFO":
            print(val, flush=True)
        if kind in ("ERROR", "EXIT"):
            raise RuntimeError("板端回覆 " + kind + " " + val + " " + " ".join(last[-2:]))


def fetch_report(console, name):
    directory = usb.BOARD + "/live/" + name
    for _ in range(3):
        lines = console.run(f"cd {directory} && sha256sum report.json && base64 report.json", 60)
        checks = [line[:64] for line in lines if re.fullmatch(r"[0-9a-f]{64}  report\.json", line)]
        encoded = "".join(line for line in lines if re.fullmatch(r"[a-zA-Z0-9+/=]+", line))
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            continue
        if checks and hashlib.sha256(data).hexdigest() == checks[0]:
            result = json.loads(data)
            if result["id"] != name:
                raise ValueError("傳回的紀錄屬於另一輪")
            return result
    raise ValueError("板端報表已保存，USB 回讀核對未通過。可用 --recover " + name)


def write_report(folder, result):
    folder.mkdir(exist_ok=True, parents=True)
    temp = folder / "events.json.tmp"
    temp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(folder / "events.json")
    temp = folder / "events.csv.tmp"
    with temp.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["台灣時間", "瓶位", "動作"])
        for e in result["events"]:
            writer.writerow([e["taipei"], e["slot"], {"pickup": "取走", "return": "放回"}[e["kind"]]])
    temp.replace(folder / "events.csv")
    print("實測取走次數　" + "　".join(f"{s}={n}" for s, n in result["counts"].items()))
    for e in result["events"]:
        print(e["taipei"][5:19].replace("T", " "), e["slot"], "取走" if e["kind"] == "pickup" else "放回")
    print("實驗紀錄　" + str(folder), flush=True)


def run_live(console, args, model, hashes, state, name):
    usb.BOARD_FILES = LIVE_FILES
    directory = usb.install(console)
    tag = "E" + secrets.token_hex(8)
    line = (f'export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1; python3 -u {directory}/board_events.py '
            f'{tag} {name} {shlex.quote(model)} {args.backend} {args.surface} {args.device}')
    command = f"( {line}; printf '\\n%s EXIT %s\\n' {tag} \"$?\" )"
    console.send(command.encode("ascii") + b"\r")
    started = ended = False
    try:
        wait_line(console, tag, "READY", 85)
        started = True
        page = (HERE / "live.html").read_bytes()
        with ThreadingHTTPServer(("127.0.0.1", 0), web_handler(state, page)) as server:
            server.local_host = "127.0.0.1:" + str(server.server_address[1])
            url = "http://" + server.local_host
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .15}, daemon=True)
            thread.start()
            print("在 Mac 瀏覽器操作　" + url + "\n請保持這個終端機開著。完成後按網頁的「結束並匯出」。", flush=True)
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
            try:
                request = 0
                while True:
                    cmd = state.command()
                    if cmd == "STOP":
                        break
                    request += 1
                    wire = f"{tag} {cmd} {request}\r".encode("ascii")
                    # A partial preview can occur when the kernel prints a message on the same UART.
                    # Resending a numbered calibration command is idempotent on the board.
                    for attempt in range(3):
                        console.send(wire)
                        try:
                            msg = json.loads(wait_line(console, tag, "STATE", 12))
                            if msg["jpeg"]:
                                jpeg = base64.b64decode(msg["jpeg"], validate=True)
                                if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
                                    raise ValueError("JPEG 不完整")
                            break
                        except (TimeoutError, ValueError):
                            if attempt == 2:
                                raise
                    state.update(msg, cmd)
                    time.sleep(.15)
            except KeyboardInterrupt:
                print("\n正在請板子結束並保存目前紀錄。", flush=True)
            finally:
                server.shutdown()
        console.send(f"{tag} STOP\r".encode())
        reason = wait_line(console, tag, "END", 18)
        code = wait_line(console, tag, "EXIT", 8)
        ended = True
        if reason != "finished" or code != "0":
            raise RuntimeError("板端結束狀態：" + reason + " " + code)
        result = fetch_report(console, name)
        if result["model_sha256"] != hashes[args.backend] or result["surface"] != args.surface:
            raise ValueError("本輪模型或桌面條件與紀錄不一致。")
        return result
    finally:
        if not ended:
            with contextlib.suppress(OSError, RuntimeError):
                if started:
                    console.send(f"{tag} STOP\r".encode())
                    wait_line(console, tag, "END", 4)
                else:
                    console.send(b"\x03")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--port")
    p.add_argument("--device", default="/dev/video10")
    p.add_argument("--surface", choices=("bare", "marked"), default="bare")
    p.add_argument("--backend", choices=("npu", "cpu"), default="npu")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--send-last", action="store_true", help="把最近一輪本機實驗的取走紀錄傳給本人 LINE")
    modes.add_argument("--recover", metavar="SESSION", help="重新從板子下載該輪已結束的紀錄")
    a = p.parse_args()
    if not re.fullmatch(r"/dev/video[0-9]+", a.device) or (a.recover and not re.fullmatch(SESSION, a.recover)):
        p.error("裝置或實驗識別碼無效")
    os.umask(0o077)
    usb.LOCAL = HERE
    port = usb.select_port(a.port)
    print("Mac USB　" + port, flush=True)
    with usb.open_console(port) as console:
        console.confirm_root()
        if a.recover:
            write_report(EVIDENCE / a.recover, fetch_report(console, a.recover))
            return
        if a.send_last:
            folders = sorted(f for f in EVIDENCE.glob("live_*") if f.is_dir() and re.fullmatch(SESSION, f.name))
            if not folders or not (folders[-1] / "events.json").exists():
                raise ValueError("最近一輪還沒有匯出的實驗紀錄，請先完成監測。")
            folder = folders[-1]
            result = read_json(folder / "events.json")
            if result["id"] != folder.name or result["end_reason"] != "finished" or not result["armed_ms"]:
                raise ValueError("最近一輪未完成啟動和正常結束，請先完成監測。")
            usb.BOARD_FILES = PUSH_FILES
            directory = usb.install(console)
            tag = "M" + secrets.token_hex(8)
            print("將這輪的實測表格送到課堂設定的 LINE 單人帳號：" + folder.name, flush=True)
            try:
                with (folder / "line.log").open("a", encoding="utf-8") as log:
                    def show(s):
                        # Only record status messages, never UART TLS frames.
                        if s.startswith(("LINE API HTTP", "這輪表格", "請", "板上", "未收到", "這輪已")):
                            print(s, flush=True)
                            print(s, file=log, flush=True)
                    usb.relay_line(console, f"cd {usb.BOARD} && python3 -u {directory}/event_line.py {tag} {folder.name}", tag, show)
            except BaseException:
                with contextlib.suppress(OSError):
                    console.send(b"\x03")
                raise
            return
        model, hashes = measured_model()
        confirm_clock(console)
        delta = round(board_epoch(console) - time.time())
        name = datetime.now(TAIPEI).strftime("live_%Y%m%d_%H%M%S_") + secrets.token_hex(3)
        folder = EVIDENCE / name
        folder.mkdir(parents=True)
        print(f"實驗 {name}　使用 {a.backend.upper()}　資料夾 {folder}", flush=True)
        state = WebState(name, a.backend, a.surface, delta)
        (folder / "session.json").write_text(json.dumps({**state.meta, "model_sha256": hashes[a.backend]},
                                                     ensure_ascii=False, indent=2), encoding="utf-8")
        result = run_live(console, a, model, hashes, state, name)
        write_report(folder, result)
        if result["armed_ms"]:
            print("要在手機查看這輪取用表格，可執行 python3 live_events.py --send-last。")


if __name__ == "__main__":
    def interrupt(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("已停止。")
    except (OSError, ValueError, RuntimeError, KeyError, EOFError) as e:
        sys.exit("未完成：" + str(e))
