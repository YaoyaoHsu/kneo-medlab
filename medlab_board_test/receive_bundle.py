"""板端 USB 接收器。每段回覆編號，整包核對後才安裝。"""

import base64
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import select
import sys
import tempfile
import termios


@contextmanager
def quiet_console(fd):
    old = termios.tcgetattr(fd)
    attrs = termios.tcgetattr(fd)
    attrs[0] = (attrs[0] | termios.ICRNL) & ~(termios.IGNCR | termios.INLCR)
    attrs[3] = (attrs[3] | termios.ICANON | termios.ISIG) & ~(termios.ECHO | termios.ECHONL)
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old)


def receive(tag, expected, size):
    target = Path("bundle.zip")
    if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == expected:
        print("\n" + tag, "HAVE", flush=True)
        return
    fd = sys.stdin.fileno()
    with quiet_console(fd), tempfile.NamedTemporaryFile(dir=".", delete=False) as output:
        part = Path(output.name)
        try:
            index = 0
            print("\n" + tag, "READY", flush=True)
            while True:
                if not select.select([fd], [], [], 75)[0]:
                    raise TimeoutError("傳輸逾時")
                line = os.read(fd, 4096)
                if not line:
                    raise EOFError("USB 已中斷")
                if not line.strip():
                    continue
                if line.strip() == b"END":
                    break
                try:
                    number, digest, encoded = line.split()
                    n = int(number)
                    if n not in (index, index - 1) or hashlib.sha256(encoded).hexdigest().encode() != digest:
                        raise ValueError()
                    data = base64.b64decode(encoded, validate=True)
                    if n == index:
                        if output.tell() + len(data) > size:
                            raise ValueError()
                        output.write(data)
                        index += 1
                except ValueError:
                    print(tag, "RETRY", index, flush=True)
                    continue
                print(tag, "ACK", n, flush=True)
            output.flush()
            if output.tell() != size or hashlib.sha256(part.read_bytes()).hexdigest() != expected:
                raise ValueError("整包 SHA-256 或大小不符")
            os.replace(part, target)
            print(tag, "OK", flush=True)
        finally:
            part.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        receive(sys.argv[1], sys.argv[2], int(sys.argv[3]))
    except Exception as exc:
        print("\n" + sys.argv[1], "ERROR", str(exc), flush=True)
        sys.exit(1)
