"""USB webcam preview on KNEO Pi. Photos are written only on a CAPTURE request."""
import argparse
import base64
import contextlib
import hashlib
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import termios
import threading
import time


POSES = ('present', 'cover_a', 'missing_a', 'cover_b', 'missing_b', 'cover_c', 'missing_c', 'empty')


def device_candidates(explicit):
    if explicit:
        return [Path(explicit)]
    usb = sorted(Path("/dev/v4l/by-id").glob("*-video-index0"))
    numbered = sorted((p for p in Path("/dev").glob("video*") if p.name[5:].isdigit()),
                      key=lambda p: int(p.name[5:]))
    # With several codec/capture nodes on KL730, try USB devices first.
    sys_video = Path("/sys/class/video4linux")
    cameras = [p for p in numbered if any(part.startswith("usb") for part in
                                          (sys_video / p.name / "device").resolve().parts)]
    return list(dict.fromkeys(p.resolve() for p in (usb + cameras or numbered)))


def info(tag, message):
    print(tag, "INFO", message, flush=True)


def report_camera_users(tag, node):
    fuser = shutil.which("fuser")
    if not fuser:
        return
    try:
        result = subprocess.run([fuser, str(node)], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return
    owners = []
    for pid in result.stdout.split():
        if not pid.isdigit():
            continue
        try:
            name = Path("/proc", pid, "comm").read_text().strip()
        except OSError:
            name = ""
        owners.append(f"{pid} {name}".strip())
    if owners:
        info(tag, f"{node} 目前被這些程序開啟：" + "、".join(owners))


def run_camera(tag, node, mode, notify_fd):
    # The controller owns the terminal state; a timed-out worker can be killed
    # without leaving the console in no-echo mode.
    import cv2 as cv
    os.write(notify_fd, b"I")
    info(tag, f"OpenCV {getattr(cv, '__version__', '')} 已載入，嘗試開啟 {node}。")
    cap = cv.VideoCapture(str(node), cv.CAP_V4L2)
    feed = None
    try:
        if not cap.isOpened():
            info(tag, f"OpenCV 無法開啟 {node}。")
            return 4
        os.write(notify_fd, b"O")
        if mode == "course":
            # Match the classroom check_env.py that previously worked on this board.
            info(tag, f"{node} 已開啟，套用課堂的 MJPG、1280×720 設定。")
            cap.set(cv.CAP_PROP_FOURCC, cv.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv.CAP_PROP_FRAME_HEIGHT, 720)
        info(tag, f"{node} 等待第一張彩色影格。")
        for _ in range(4):
            ok, frame = cap.read()
            if ok and frame is not None and frame.size and frame.ndim == 3 and frame.shape[2] == 3:
                feed = LatestFrame(cap)
                os.write(notify_fd, b"R")
                serve(cv, tag, node, frame.shape[:2], feed)
                return 0
        info(tag, f"{node} 沒有回傳可用的彩色影格。")
        return 3
    except cv.error as exc:
        info(tag, f"{node} OpenCV 回覆：{' '.join(str(exc).splitlines())}")
        return 3
    finally:
        if feed is not None:
            feed.close()
        else:
            cap.release()


# The timeout runs in the controller, outside OpenCV and its blocking V4L2 calls.
IMPORT_TIMEOUT = 20
DEVICE_TIMEOUT = 7


def try_device(tag, node, mode):
    label = "課堂模式" if mode == "course" else "相機預設模式"
    info(tag, f"檢查 {node}（{label}），載入 OpenCV。")
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as status:
        try:
            worker = subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve()), tag,
                                       "--device", str(node), "--mode", mode, "--notify-fd", str(write_fd)],
                                      pass_fds=(write_fd,))
        finally:
            os.close(write_fd)
        phase = "載入 OpenCV"
        timeout = IMPORT_TIMEOUT
        opened = False
        try:
            while True:
                if not select.select([status], [], [], timeout)[0]:
                    info(tag, f"{node} 在「{phase}」等了 {timeout} 秒。")
                    if phase == "載入 OpenCV":
                        raise RuntimeError("板端 OpenCV 載入逾時。")
                    return False, opened
                flag = status.read(1)
                if flag == b"I":
                    phase, timeout = "開啟裝置", DEVICE_TIMEOUT
                elif flag == b"O":
                    opened = True
                    phase = "設定影像格式或讀取第一張影格"
                elif flag == b"R":
                    code = worker.wait()
                    if code:
                        raise RuntimeError(f"相機已開啟，但拍攝程式結束，返回碼 {code}。")
                    return True, opened
                elif not flag:
                    code = worker.wait(timeout=2)
                    if code not in (3, 4):
                        raise RuntimeError(f"相機程式在「{phase}」結束，返回碼 {code}。")
                    return False, opened
        finally:
            if worker.poll() is None:
                worker.kill()
                try:
                    worker.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    raise RuntimeError(f"{node} 的讀取停在核心，無法在兩秒內釋放。")


class LatestFrame:
    """Always drain the webcam, including while a large JPEG crosses the UART."""
    def __init__(self, cap):
        self.cap = cap
        self.condition = threading.Condition()
        self.number = 0
        self.frame = None
        self.stamp_ms = 0
        self.error = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.read_camera, daemon=True)
        self.thread.start()

    def read_camera(self):
        misses = 0
        try:
            while not self.stop.is_set():
                ok, frame = self.cap.read()
                if not ok or frame is None or not frame.size:
                    misses += 1
                    if misses == 8:
                        raise ConnectionError("連續讀不到新影格，請檢查攝影機連線。")
                    self.stop.wait(.08)
                    continue
                misses = 0
                with self.condition:
                    self.frame = frame
                    self.stamp_ms = time.time_ns() // 1_000_000
                    self.number += 1
                    self.condition.notify_all()
        except Exception as exc:
            with self.condition:
                self.error = str(exc)
                self.condition.notify_all()
        finally:
            self.cap.release()

    def fresh(self):
        with self.condition:
            last = self.number
            self.condition.wait_for(lambda: self.number != last or self.error is not None, timeout=4)
            if self.error:
                raise ConnectionError(self.error)
            if self.number == last:
                raise TimeoutError("相機沒有提供新的影格，請檢查相機連線。")
            return self.frame, self.stamp_ms

    def close(self):
        self.stop.set()
        self.thread.join(timeout=2)


def encode_jpeg(cv, frame, quality):
    ok, result = cv.imencode(".jpg", frame, [cv.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        raise ValueError("JPEG 編碼失敗。")
    return result.tobytes()


def preview_jpeg(cv, frame):
    h, w = frame.shape[:2]
    for limit, quality in ((280, 45), (240, 34), (200, 30), (160, 25)):
        width = min(w, limit)
        small = cv.resize(frame, (width, max(1, round(h * width / w))), interpolation=cv.INTER_AREA)
        jpeg = encode_jpeg(cv, small, quality)
        if len(jpeg) <= 5200:
            break
    return jpeg


@contextlib.contextmanager
def quiet_input():
    """Suppress local command echoes on a serial tty, preserve shell settings."""
    if not sys.stdin.isatty():
        yield
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    settings = termios.tcgetattr(fd)
    settings[3] |= termios.ICANON | termios.ISIG
    settings[3] &= ~(termios.ECHO | termios.ECHONL)
    settings[0] |= termios.ICRNL
    settings[0] &= ~(termios.IGNCR | termios.INLCR)
    try:
        termios.tcsetattr(fd, termios.TCSANOW, settings)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, saved)


def serve(cv, tag, node, hw, feed):
    session = None
    sequence = 0

    def emit(kind, *args):
        print(tag, kind, *args, flush=True)

    emit("READY", str(node), hw[1], hw[0])
    for line in sys.stdin:
        command = line.split()
        if command == [tag, "STOP"]:
            emit("BYE")
            return
        if not command or command[0] != tag:
            continue
        try:
            if command == [tag, "PREVIEW"]:
                frame, stamp = feed.fresh()
                jpeg = preview_jpeg(cv, frame)
                emit("PREVIEW", stamp, base64.b64encode(jpeg).decode("ascii"))
            elif len(command) == 3 and command[1] == "CAPTURE" and command[2] in POSES:
                pose = command[2]
                frame, stamp = feed.fresh()
                jpeg = encode_jpeg(cv, frame, 86)
                if session is None:
                    evidence = Path("evidence")
                    evidence.mkdir(parents=True, exist_ok=True)
                    session = Path(tempfile.mkdtemp(prefix="webcam_", dir=evidence))
                sequence += 1
                name = f"{sequence:03d}_{pose}_{stamp}.jpg"
                staging = session / (name + ".part")
                try:
                    staging.write_bytes(jpeg)
                    staging.replace(session / name)
                finally:
                    staging.unlink(missing_ok=True)
                digest = hashlib.sha256(jpeg).hexdigest()
                emit("CAPTURE", pose, stamp, digest, base64.b64encode(jpeg).decode("ascii"))
            else:
                emit("ERROR", "相機指令或拍攝場景名稱不正確。")
        except (OSError, ValueError, cv.error) as exc:
            emit("ERROR", " ".join(str(exc).splitlines()))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--device")
    parser.add_argument("--mode", choices=("course", "native"), default="course", help=argparse.SUPPRESS)
    parser.add_argument("--notify-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.tag):
        parser.error("invalid serial session tag")
    try:
        if args.notify_fd is not None:
            with os.fdopen(args.notify_fd, "wb", buffering=0) as notify:
                return run_camera(args.tag, Path(args.device), args.mode, notify.fileno())
        info(args.tag, "板端相機程式已啟動，正在列出攝影機節點。")
        candidates = device_candidates(args.device)
        info(args.tag, "候選節點：" + ("、".join(str(p) for p in candidates) or "沒有"))
        with quiet_input():
            for node in candidates:
                done, opened = try_device(args.tag, node, "course")
                if done:
                    return 0
                if opened and try_device(args.tag, node, "native")[0]:
                    return 0
                report_camera_users(args.tag, node)
        raise ValueError("候選節點皆未取得彩色畫面，請保留上述節點名稱與最後一步。")
    except (ImportError, OSError, ValueError, RuntimeError) as exc:
        print(args.tag, "ERROR", " ".join(str(exc).splitlines()), flush=True)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
