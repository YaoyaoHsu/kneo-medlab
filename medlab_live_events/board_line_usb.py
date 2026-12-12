"""Send one explicitly requested LINE connectivity message. The board owns the TLS session and credentials."""
import base64
import json
import re
import ssl
import sys

from medlab_stage1 import test_message

HOST = "api.line.me"


class UsbTls:
    def __init__(self, tag):
        self.tag = tag
        self.incoming = ssl.MemoryBIO()
        self.outgoing = ssl.MemoryBIO()
        self.session = ssl.create_default_context().wrap_bio(
            self.incoming, self.outgoing, server_side=False, server_hostname=HOST
        )

    def flush(self):
        while self.outgoing.pending:
            block = self.outgoing.read(768)
            print(self.tag, "OUT", base64.b64encode(block).decode("ascii"), flush=True)

    def read_network(self):
        self.flush()
        print(self.tag, "NEED", flush=True)
        line = sys.stdin.readline().strip()
        prefix = self.tag + " IN "
        if not line.startswith(prefix):
            raise ConnectionError("USB 或 Mac 網路連線中斷")
        encoded = line[len(prefix):]
        if encoded == "EOF":
            self.incoming.write_eof()
        else:
            self.incoming.write(base64.b64decode(encoded, validate=True))

    def drive(self, operation):
        while True:
            try:
                result = operation()
            except ssl.SSLWantReadError:
                self.read_network()
            except ssl.SSLWantWriteError:
                self.flush()
            else:
                self.flush()
                return result


def send_test_message(tag):
    token, payload = test_message()
    if not token.isascii() or any(ch.isspace() for ch in token):
        raise ValueError("請確認板上的 LINE token 格式。")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = (f"POST /v2/bot/message/push HTTP/1.1\r\nHost: {HOST}\r\n"
               f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n")
    net = UsbTls(tag)
    net.drive(net.session.do_handshake)
    pending = memoryview(headers.encode("ascii") + body)
    while pending:
        count = net.drive(lambda: net.session.write(pending))
        if not count:
            raise ConnectionError("尚未送完 HTTP 請求")
        pending = pending[count:]
    reply = bytearray()
    while b"\r\n" not in reply and len(reply) < 4096:
        part = net.drive(lambda: net.session.read(1024))
        if not part:
            break
        reply.extend(part)
    match = re.match(rb"HTTP/1\.[01] ([0-9]{3})(?: |\r)", reply)
    if not match:
        raise ConnectionError("尚未收到可確認的 LINE 回覆。請先查看手機。")
    status = int(match.group(1))
    print(f"LINE API HTTP {status}", flush=True)
    if status != 200:
        raise ValueError("請回報 HTTP 代碼，再核對課堂官方帳號設定。")
    print("請在手機確認「服藥小幫手 LINE 連線測試」。", flush=True)


if __name__ == "__main__":
    import termios
    tag = sys.argv[1]
    if not re.fullmatch(r"M[A-Fa-f0-9]{16}", tag):
        sys.exit("USB 工作識別碼無效")
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    quiet = termios.tcgetattr(fd)
    quiet[3] &= ~(termios.ECHO | termios.ECHONL)
    try:
        termios.tcsetattr(fd, termios.TCSANOW, quiet)
        send_test_message(tag)
    except (ValueError, OSError) as exc:
        sys.exit(f"LINE 測試未完成：{exc}")
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, original)
