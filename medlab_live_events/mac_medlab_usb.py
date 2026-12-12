"""Mac launcher for the KNEO Pi serial console. Python standard library only."""
import argparse
import base64
import contextlib
from datetime import datetime
import fcntl
import gzip
import hashlib
import os
from pathlib import Path
import re
import secrets
import select
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import termios
import time
import tty

BOARD = "/root/kneo-med-lab"
LOCAL = Path(__file__).resolve().parent
BOARD_FILES = ("medlab_stage1.py", "board_line_usb.py")
EVIDENCE = Path.home() / "KNEO" / "medlab" / "evidence"


def select_port(explicit):
    if explicit:
        ports = [Path(explicit)]
    else:
        ports = sorted({p for mask in ("cu.usbserial*", "cu.SLAB_USBtoUART*", "cu.wchusbserial*",
                                       "cu.usbmodem*") for p in Path("/dev").glob(mask)})
    if len(ports) != 1:
        listed = "、".join(map(str, ports)) or "沒有找到"
        raise ValueError(f"USB 序列埠：{listed}。請看 ls -1 /dev/cu.*，有多個時可加 --port /dev/cu.實際名稱。")
    port = ports[0]
    if not port.exists() or not stat.S_ISCHR(port.stat().st_mode):
        raise ValueError(f"找不到序列裝置 {port}")
    return str(port)


@contextlib.contextmanager
def open_console(port):
    aliases = [port]
    if port.startswith("/dev/cu."):
        dialin = port.replace("/dev/cu.", "/dev/tty.", 1)
        if os.path.exists(dialin):
            aliases.append(dialin)
    if shutil.which("lsof"):
        holders = subprocess.run(["lsof", "-nP", "-Fpc", *aliases],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if holders.stdout.strip():
            owners, pid = [], ""
            for field in holders.stdout.decode(errors="replace").splitlines():
                if field.startswith("p"):
                    pid = field[1:]
                elif field.startswith("c") and pid.isdigit():
                    owners.append(f"{field[1:]} (PID {pid})")
            raise ValueError("Mac 序列埠正由 " + "、".join(owners) +
                             " 使用。若為取景程式，請在啟動它的 Mac 終端機按 Control+C；若為 screen，請以 screen -S 實際PID -X quit 關閉該工作階段。")
    fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    original = None
    try:
        if hasattr(termios, "TIOCEXCL"):
            fcntl.ioctl(fd, termios.TIOCEXCL)
        original = termios.tcgetattr(fd)
        tty.setraw(fd)
        attrs = termios.tcgetattr(fd)
        attrs[2] |= termios.CLOCAL | termios.CREAD
        for flag in ("CRTSCTS", "CCTS_OFLOW", "CRTS_IFLOW", "CDTR_IFLOW", "CDSR_OFLOW", "CCAR_OFLOW"):
            attrs[2] &= ~getattr(termios, flag, 0)
        attrs[4] = attrs[5] = termios.B115200
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIFLUSH)
        yield Console(fd)
    finally:
        try:
            if original is not None:
                termios.tcsetattr(fd, termios.TCSANOW, original)
        finally:
            os.close(fd)


class Console:
    def __init__(self, fd):
        self.fd = fd
        self.buffer = bytearray()

    def send(self, data, frame=False):
        # Bash on the physical UART can drop long unpaced pastes.
        width, delay = (64, .008) if frame else (12, .012)
        for start in range(0, len(data), width):
            part = memoryview(data[start:start + width])
            while part:
                if not select.select([], [self.fd], [], 4)[1]:
                    raise TimeoutError("USB 寫入逾時。")
                part = part[os.write(self.fd, part):]
            time.sleep(delay)

    def readline(self, deadline):
        while True:
            end = self.buffer.find(b"\n")
            if end >= 0:
                raw = bytes(self.buffer[:end]).rstrip(b"\r")
                del self.buffer[:end + 1]
                return raw.decode("utf-8", errors="replace")
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                raise TimeoutError("等不到板子回覆。請確認板子仍停在 root 命令列、序列線仍接著。")
            data = os.read(self.fd, 16384)
            if not data:
                raise ConnectionError("USB 序列線中斷。")
            self.buffer.extend(data)

    def run(self, command, timeout=15, on_line=None):
        tag = "R" + secrets.token_hex(8)
        start, end = tag + " BEGIN", tag + " END "
        wire = ("printf '\\n%s BEGIN\\n' " + tag + "; ( " + command +
                " ); printf '\\n%s END %s\\n' " + tag + ' "$?"')
        self.send(wire.encode("ascii") + b"\r")
        started, output = False, []
        deadline = time.monotonic() + timeout
        while True:
            line = self.readline(deadline)
            if not started:
                started = line == start
            elif line.startswith(end) and line[len(end):].isdigit():
                code = int(line[len(end):])
                if code:
                    detail = ' '.join(output[-3:]) if on_line is None else '請見上方板端訊息。'
                    raise RuntimeError(f"板端程式返回 {code}。{detail}")
                return output
            elif line:
                if on_line is None:
                    output.append(line)
                else:
                    on_line(line)
                    # A person can take as long as needed to arrange each shot.
                    deadline = time.monotonic() + timeout

    def confirm_root(self):
        for attempt in range(2):
            self.send(b"\x11\x15")
            try:
                if "0" in self.run("id -u", 8):
                    return
                raise ValueError("請先在板子的序列終端登入 root，看到 # 後退出 screen。")
            except TimeoutError:
                if attempt:
                    raise
                self.send(b"\x15\r")
                time.sleep(.3)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def install(console):
    files = [(name, (LOCAL / name).read_bytes()) for name in BOARD_FILES]
    version = sha("".join(sha(data) for _, data in files).encode())[:20]
    directory = f"{BOARD}/usb/{version}"
    console.run(f"umask 077 && mkdir -p {directory}")
    for name, data in files:
        target = directory + "/" + name
        digest = sha(data)
        known = console.run(f"if test -s {target}; then sha256sum {target}; fi")
        if any(line.split()[:1] == [digest] for line in known):
            continue
        encoded = base64.b64encode(gzip.compress(data, mtime=0)).decode("ascii")
        temp = directory + "/.rx-" + secrets.token_hex(8)
        console.run(f"umask 077 && mkdir {temp}")
        pieces = []
        try:
            for offset in range(0, len(encoded), 384):
                chunk = encoded[offset:offset + 384]
                part = f"{temp}/p{offset // 384:05}"
                pieces.append(part)
                for attempt in range(3):
                    try:
                        reply = console.run(f"umask 077 && printf %s '{chunk}' > {part} && sha256sum {part}")
                    except (RuntimeError, TimeoutError):
                        if attempt == 2:
                            raise
                        console.send(b"\x03\x15")
                        continue
                    if any(line.split()[:1] == [sha(chunk.encode())] for line in reply):
                        break
                else:
                    raise ValueError(f"{name} 第 {len(pieces)} 段的 USB 回讀不符。")
            joined, candidate = temp + "/payload.gz", temp + "/program.py"
            console.run(f"umask 077 && cat {temp}/p* | base64 -d > {joined} && "
                        f"gzip -dc {joined} > {candidate} && "
                        f"echo '{digest}  {candidate}' | sha256sum -c - && mv {candidate} {target}")
        finally:
            try:
                console.run(f"rm -f {temp}/p* {temp}/program.py {temp}/payload.gz && rmdir {temp}", 5)
            except (OSError, RuntimeError):
                pass
    print("USB 檔案 SHA-256 已核對。", flush=True)
    return directory


def call_camera(console, script, show):
    tag = "Q" + secrets.token_hex(8)
    wrapper = ('import builtins,sys,runpy; tag,path=sys.argv[1:3]; '
               'builtins.input=lambda prompt: (print(tag+" "+prompt,flush=True),sys.stdin.readline())[1]; '
               'sys.argv=[path,"camera"]; runpy.run_path(path,run_name="__main__")')

    def each_line(line):
        if line.startswith(tag + " "):
            input(line[len(tag) + 1:])
            console.send(b"\r")
        else:
            show(line)

    console.run(f"cd {BOARD} && python3 -u -c {shlex.quote(wrapper)} {tag} {script}",
                timeout=75, on_line=each_line)


def fetch_photo(console):
    source = "evidence/camera_latest.jpg"
    for attempt in range(2):
        encoded, expected = [], []
        def receive(line):
            if re.fullmatch(r"[0-9a-f]{64}  evidence/camera_latest\.jpg", line):
                expected.append(line.split()[0])
            elif re.fullmatch(r"[A-Za-z0-9+/]{1,76}={0,2}", line):
                encoded.append(line)
        console.run(f"cd {BOARD} && sha256sum {source} && base64 {source}", 60, receive)
        try:
            image = base64.b64decode("".join(encoded), validate=True)
        except ValueError:
            image = b""
        if expected and sha(image) == expected[0] and image.startswith(b"\xff\xd8"):
            filename = EVIDENCE / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-camera.jpg")
            filename.write_bytes(image)
            print(f"四格圖已傳回 Mac，SHA-256 一致。\n{filename}")
            if sys.platform == "darwin":
                subprocess.run(["open", str(filename)], check=False)
            return filename
        if not attempt:
            print("四格圖第一次回讀未通過 SHA-256，重新讀取同一張。", flush=True)
    raise ValueError("USB 四格圖回讀不符。照片仍在板上，可執行 photo 重新取回。")


def relay_line(console, command, tag, show):
    with contextlib.ExitStack() as stack:
        net = None

        def line_io(line):
            nonlocal net
            if line.startswith(tag + " OUT "):
                if net is None:
                    net = stack.enter_context(socket.create_connection(("api.line.me", 443), timeout=20))
                net.sendall(base64.b64decode(line[len(tag + " OUT "):], validate=True))
            elif line == tag + " NEED":
                if net is None:
                    raise ConnectionError("LINE 的 TLS 連線尚未建立。")
                data = net.recv(768)
                payload = base64.b64encode(data).decode("ascii") if data else "EOF"
                console.send((tag + " IN " + payload + "\r").encode(), frame=True)
            else:
                show(line)

        console.run(command, 60, line_io)


def line_demo(console, directory, show):
    tag = "M" + secrets.token_hex(8)
    relay_line(console, f"cd {BOARD} && python3 -u {directory}/board_line_usb.py {tag}", tag, show)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("check", "camera", "photo", "line-demo"))
    parser.add_argument("--port", help="明確指定 Mac 的 /dev/cu.* 序列埠")
    args = parser.parse_args()
    port = select_port(args.port)
    print(f"連接 {port}（115200）", flush=True)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    log_path = EVIDENCE / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + args.stage + ".txt")
    with open_console(port) as console, log_path.open("x", encoding="utf-8") as log:
        def show(line):
            print(line, flush=True)
            print(line, file=log, flush=True)

        console.confirm_root()
        owns_command = True
        try:
            if args.stage == "photo":
                fetch_photo(console)
            else:
                directory = install(console)
                script = directory + "/medlab_stage1.py"
                if args.stage == "check":
                    console.run(f"cd {BOARD} && python3 -u {script} check", 45, show)
                    clock_read = console.run("date +%s")
                    stamps = [int(v) for v in clock_read if re.fullmatch(r"[0-9]{10,11}", v)]
                    if stamps and abs(time.time() - stamps[-1]) > 120:
                        show("板子和 Mac 的時間相差超過兩分鐘；請一起回報，方便校正事件時間。")
                elif args.stage == "camera":
                    call_camera(console, script, show)
                    fetch_photo(console)
                else:
                    print("以課堂官方帳號傳送一則「服藥小幫手 LINE 連線測試」。", flush=True)
                    line_demo(console, directory, show)
            owns_command = False
        finally:
            if owns_command:
                try:
                    console.send(b"\x03")
                except OSError:
                    pass
    print(f"本輪紀錄　{log_path}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("已停止。")
    except (ValueError, OSError, RuntimeError, EOFError) as exc:
        sys.exit(f"未完成：{exc}")
