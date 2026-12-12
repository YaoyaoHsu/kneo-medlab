"""Run bottle inference, empty-table comparison and event storage on KNEO Pi."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import select
import sys
import threading
import time

import numpy as np
from event_state import SlotState
from event_store import SLOTS, connect, local_time, now_ms, report
from medcam_board import LatestFrame, preview_jpeg, quiet_input

BASE = Path("/root/kneo-med-lab")
SAMPLES = 7
REGION_LABELS = (*SLOTS, "other")


def distance(a, b):
    # A hand can cover just part of a crop. Use the most changed fifth of its pixels.
    changes = np.abs(a - b).max(axis=2).reshape(-1)
    n = max(1, len(changes) // 5)
    return float(np.partition(changes, len(changes) - n)[-n:].mean())


class Vision:
    def __init__(self, cv, backend, roi, frame):
        from eval_bottles import area_weights, bounds
        h, w = frame.shape[:2]
        rw, rh = roi["source_size"]
        if w * rh != h * rw:
            raise ValueError("相機的長寬比已改變，請使用原本的 1280 × 720 鏡位。")
        regions = {r["slot"]: r["bottle_xyxy"] for r in roi["regions"]}
        self.boxes = [bounds(regions[s], w, h) for s in SLOTS]
        self.weights = [(area_weights(y1 - y0), area_weights(x1 - x0).T) for x0, y0, x1, y1 in self.boxes]
        self.cv, self.backend = cv, backend
        self.normalized = [regions[s] for s in SLOTS]

    def describe(self, frame):
        # The static strip above the bottle boxes tracks small room-light changes.
        h, w = frame.shape[:2]
        strip = frame[round(.05 * h):round(.17 * h):8, round(.12 * w):round(.83 * w):8]
        light = np.median(strip.reshape(-1, 3), axis=0).astype(np.float32)
        patches, labels = [], []
        for (x0, y0, x1, y1), (vertical, horizontal) in zip(self.boxes, self.weights):
            crop = frame[y0:y1, x0:x1]
            thumb = self.cv.resize(crop, (28, 28), interpolation=self.cv.INTER_AREA).astype(np.float32)
            patches.append(thumb - light)
            gray = .299 * crop[:, :, 2] + .587 * crop[:, :, 1] + .114 * crop[:, :, 0]
            small = np.clip(np.floor(vertical @ gray @ horizontal + .5), 0, 255)
            tensor = small.astype(np.float32)[None, None] / np.float32(255)
            scores = np.asarray(self.backend.logits(tensor)).reshape(-1)
            if scores.size != 4 or not np.isfinite(scores).all():
                raise ValueError("模型沒有回傳四個有效類別分數")
            labels.append(REGION_LABELS[int(np.argmax(scores))])
        return np.stack(patches), labels


class Tracker:
    def __init__(self, session, root, surface, kind, model_sha):
        self.session, self.root = session, root
        self.folder = root / session
        self.folder.mkdir(parents=True, exist_ok=False)
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.lock = threading.RLock()
        self.phase = "empty"
        self.note = "請清空三個瓶位並將手移出畫面。"
        self.failure = None
        self.jpeg = ""
        self.ms, self.last_preview = 0, 0.0
        self.samples, self.votes = [], []
        self.empty = self.full = self.separation = None
        self.states = [SlotState() for _ in SLOTS]
        self.views = ["unknown"] * 3
        self.boxes = []
        self.sequence = 0
        self.last_command = None
        self.recent = []
        self.counts = dict.fromkeys(SLOTS, 0)
        self.db = connect(root)
        with self.db:
            self.db.execute("INSERT INTO capture_sessions(id,backend,surface,model_sha256,opened_ms) VALUES(?,?,?,?,?)",
                            (session, kind, surface, model_sha, now_ms()))

    def snapshot(self):
        with self.lock:
            if self.failure:
                raise RuntimeError(self.failure)
            return {"phase": self.phase, "note": self.note, "jpeg": self.jpeg, "frame_ms": self.ms,
                    "boxes": self.boxes, "views": list(self.views), "counts": self.counts.copy(),
                    "events": list(self.recent[-12:]), "sequence": self.sequence}

    def action(self, cmd, number):
        with self.lock:
            if self.last_command == (cmd, number):
                return
            self.last_command = (cmd, number)
            if cmd == "EMPTY" and self.phase in ("empty", "present"):
                self.empty = None
                self.phase = "sampling_empty"
            elif cmd == "ARM" and self.phase == "present":
                self.phase = "sampling_present"
            else:
                return
            self.note = "正在取樣，請保持桌面與手的位置。"
            self.samples, self.votes = [], []

    def calibrate(self, patches, labels, frame, cv, db, stamp):
        self.samples.append(patches)
        self.votes.append(labels)
        if len(self.samples) < SAMPLES:
            return
        first = self.phase == "sampling_empty"
        ref = np.median(self.samples, axis=0)
        unstable = [s for i, s in enumerate(SLOTS)
                    if max(distance(row[i], ref[i]) for row in self.samples) > 25]
        if unstable:
            self.phase = "empty" if first else "present"
            self.note = "取樣期間畫面變動，請移開手後再按一次：" + "、".join(unstable)
            return
        if first:
            self.empty = ref
            self.phase, self.note = "present", "空桌已記錄。請依原本的位置放回 A、B、C 三罐，手離開後再開始。"
            if not cv.imwrite(str(self.folder / "empty.jpg"), frame):
                raise OSError("板上無法寫入空桌參考照")
            return
        sep = [distance(self.empty[i], ref[i]) for i in range(3)]
        invalid = [s for i, s in enumerate(SLOTS)
                   if sep[i] < 22 or sum(v[i] == s for v in self.votes) < 5]
        if invalid:
            self.phase = "present"
            self.note = "請核對 " + "、".join(invalid) + " 的原擺位與藥罐，確認空桌參考，再按開始監測。"
            return
        if not cv.imwrite(str(self.folder / "present.jpg"), frame):
            raise OSError("板上無法寫入三罐參考照")
        self.full, self.separation = ref, sep
        with db:
            db.execute("UPDATE capture_sessions SET armed_ms=? WHERE id=?", (stamp, self.session))
        self.phase, self.note = "live", "監測中。可先遮住一罐，再試著拿走與放回。"
        self.views = ["present"] * 3

    def observe(self, patches, labels, db, stamp, tick):
        for i, slot in enumerate(SLOTS):
            de = distance(patches[i], self.empty[i])
            df = distance(patches[i], self.full[i])
            sep = self.separation[i]
            if de <= max(12, min(36, .37 * sep)) and de < .70 * df:
                view = "empty"
            elif labels[i] == slot and df <= max(20, min(76, .72 * sep)) and df < .90 * de:
                view = "present"
            else:
                view = "unknown"
            self.views[i] = view
            event = self.states[i].observe(view, tick)
            if event is None:
                continue
            with db:
                cur = db.execute("INSERT INTO bottle_events(session_id,slot,kind,frame_ms) VALUES(?,?,?,?)",
                                 (self.session, slot, event, stamp))
            self.counts[slot] += int(event == "pickup")
            self.recent.append({"id": cur.lastrowid, "slot": slot, "kind": event, "taipei": local_time(stamp)})
            self.recent = self.recent[-12:]

    def capture(self, kind, node):
        cap = feed = backend = db = None
        try:
            import cv2 as cv
            from eval_bottles import open_backend
            backend = open_backend(kind)
            cap = cv.VideoCapture(str(node), cv.CAP_V4L2)
            if not cap.isOpened():
                raise RuntimeError(f"無法開啟 {node}，請關閉舊的取景程式。")
            cap.set(cv.CAP_PROP_FOURCC, cv.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv.CAP_PROP_FRAME_WIDTH, 1280)
            cap.set(cv.CAP_PROP_FRAME_HEIGHT, 720)
            feed = LatestFrame(cap)
            frame, _ = feed.fresh()
            vision = Vision(cv, backend, json.loads(Path("roi.json").read_text()), frame)
            self.boxes = vision.normalized
            db = connect(self.root)
            previous = 0.0
            while not self.stop.is_set():
                # Use distinct fresh frames. Web preview and the UART run on a separate thread.
                if self.stop.wait(max(0, .14 - (time.monotonic() - previous))):
                    break
                frame, stamp = feed.fresh()
                previous = time.monotonic()
                patches, labels = vision.describe(frame)
                with self.lock:
                    if self.phase.startswith("sampling_"):
                        self.calibrate(patches, labels, frame, cv, db, stamp)
                    elif self.phase == "live":
                        self.observe(patches, labels, db, stamp, previous)
                    if previous - self.last_preview >= .30:
                        self.jpeg = base64.b64encode(preview_jpeg(cv, frame)).decode("ascii")
                        self.ms, self.last_preview = stamp, previous
                        self.sequence += 1
                        self.ready.set()
        except Exception as exc:
            with self.lock:
                self.failure = f"{type(exc).__name__}：{exc}"
        finally:
            self.ready.set()
            if feed is not None:
                feed.close()
            elif cap is not None:
                cap.release()
            if backend is not None:
                backend.close()
            if db is not None:
                db.close()

    def finish(self, reason):
        with self.db:
            self.db.execute("UPDATE capture_sessions SET stopped_ms=?, end_reason=? WHERE id=?",
                            (now_ms(), reason, self.session))
        result = report(self.db, self.session)
        target = self.folder / "report.json"
        partial = target.with_suffix(".tmp")
        partial.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        partial.replace(target)
        self.db.close()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("tag")
    p.add_argument("session")
    p.add_argument("model_dir", type=Path)
    p.add_argument("backend", choices=("cpu", "npu"))
    p.add_argument("surface", choices=("bare", "marked"))
    p.add_argument("camera")
    a = p.parse_args()
    os.umask(0o077)
    if not re.fullmatch(r"E[0-9a-f]{16}", a.tag) or not re.fullmatch(r"live_[0-9]{8}_[0-9]{6}_[0-9a-f]{6}", a.session):
        raise ValueError("實驗識別碼無效")
    if not re.fullmatch(r"/dev/video[0-9]+", a.camera):
        raise ValueError("攝影機路徑無效")
    directory = a.model_dir.resolve()
    os.chdir(directory)
    sys.path.insert(0, str(directory))
    record = json.loads(Path("test_manifest.json").read_text())
    model = Path("bottle_cnn_730.nef" if a.backend == "npu" else "bottle_cnn.onnx")
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    if record["model_sha256"][a.backend] != digest:
        raise ValueError("板端模型檔和獨立測試紀錄的 SHA-256 不符")
    root = BASE / "live"
    lab = Tracker(a.session, root, a.surface, a.backend, digest)
    worker = threading.Thread(target=lab.capture, args=(a.backend, a.camera), daemon=True)
    reason = "interrupted"
    def emit(k, val=""):
        print(a.tag, k, val, flush=True)
    try:
        with quiet_input():
            emit("INFO", f"正在開啟 {a.backend.upper()} 與 {a.camera}")
            worker.start()
            if not lab.ready.wait(65):
                raise TimeoutError("相機或後端啟動逾時，請檢查取景程式已結束。")
            lab.snapshot()
            emit("READY")
            while True:
                if not select.select([sys.stdin], [], [], 90)[0]:
                    reason = "host_disconnected"
                    break
                line = sys.stdin.readline()
                if not line:
                    reason = "host_disconnected"
                    break
                parts = line.strip().split()
                if len(parts) < 2 or parts[0] != a.tag:
                    continue
                cmd = parts[1]
                if cmd == "STOP":
                    reason = "finished"
                    break
                if cmd in ("EMPTY", "ARM") and len(parts) == 3:
                    lab.action(cmd, parts[2])
                if cmd in ("POLL", "EMPTY", "ARM"):
                    emit("STATE", json.dumps(lab.snapshot(), ensure_ascii=True, separators=(",", ":")))
    except Exception as exc:
        reason = "error"
        emit("ERROR", str(exc))
    finally:
        lab.stop.set()
        if worker.is_alive():
            worker.join(timeout=5)
        lab.finish(reason)
    emit("END", reason)
    return 0 if reason == "finished" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, RuntimeError, KeyError) as exc:
        print("板端初始化失敗：", exc, file=sys.stderr, flush=True)
        sys.exit(1)
