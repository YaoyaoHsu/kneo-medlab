"""在 KNEO Pi 對同一批 28 × 28 藥罐裁圖評估指定的實體後端。"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import time

import numpy as np

from test_poses import CLASSES, SLOTS, expected_class


def bounds(rect, width, height):
    x0, y0, x1, y1 = (int(v * scale + 0.5) for v, scale in zip(rect, (width, height, width, height)))
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ValueError("瓶位或綠片座標超出影像")
    return x0, y0, x1, y1


def area_weights(length):
    edges = np.arange(29, dtype=np.float64) * length / 28
    pixels = np.arange(length)
    fractions = np.minimum(edges[1:, None], pixels + 1) - np.maximum(edges[:-1, None], pixels)
    return fractions.clip(min=0) / np.diff(edges)[:, None]


def crop_slot(bgr, region):
    h, w = bgr.shape[:2]
    x0, y0, x1, y1 = bounds(region["bottle_xyxy"], w, h)
    bottle = bgr[y0:y1, x0:x1]
    gray = 0.299 * bottle[:, :, 2] + 0.587 * bottle[:, :, 1] + 0.114 * bottle[:, :, 0]
    reduced = area_weights(gray.shape[0]) @ gray @ area_weights(gray.shape[1]).T
    small = np.clip(np.floor(reduced + 0.5), 0, 255).astype(np.uint8)
    x0, y0, x1, y1 = bounds(region["marker_xyxy"], w, h)
    patch = bgr[y0:y1, x0:x1].astype(np.int16)
    score = float(np.median(np.minimum(patch[:, :, 1] - patch[:, :, 2], patch[:, :, 1] - patch[:, :, 0])))
    return small, score


def load_samples(info, roi, evidence):
    import cv2

    regions = {r["slot"]: r for r in roi["regions"]}
    width, height = roi["source_size"]
    threshold = roi["green"]["visible_at_least"]
    samples = []
    for photo in info["photos"]:
        pose = photo["pose"]
        sha = photo["sha256"]
        # 一般直接使用取景工具剛寫在板上的原圖，也支援從 Mac 補傳整張影像。
        matches = [Path("photos") / (sha + ".jpg")]
        matches.extend(evidence.glob("webcam_*/*_" + pose + "_" + str(photo["board_frame_epoch_ms"]) + ".jpg"))
        for item in matches:
            if item.is_file():
                content = item.read_bytes()
                if hashlib.sha256(content).hexdigest() == sha:
                    break
        else:
            raise FileNotFoundError("板上缺少相符原圖：" + photo["file"] + "。在 Mac 原指令後加 --include-photos 即可補傳。")
        bgr = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
        if bgr is None or bgr.shape[1] * height != bgr.shape[0] * width:
            raise ValueError("相機畫面與建立瓶位框時的長寬比不同：" + photo["file"])
        for slot in SLOTS:
            pixels, score = crop_slot(bgr, regions[slot])
            samples.append((pixels, {
                "photo": photo["file"], "photo_sha256": sha, "pose": pose, "slot": slot,
                "expected": expected_class(pose, slot),
                "crop_sha256": hashlib.sha256(pixels.tobytes()).hexdigest(),
                "green_score": score, "green_visible": bool(score >= threshold),
            }))
    return samples


def open_backend(kind):
    from course_digits import CpuBackend, NpuBackend

    if kind == "cpu":
        return CpuBackend("bottle_cnn.onnx")
    from inspect import signature
    default = Path(signature(NpuBackend).parameters["firmware"].default)
    options = (default, Path("/root/kneo-line-bidirectional/models/kp_firmware.tar"),
               Path("/root/kneo-roi-line-alert/models/kp_firmware.tar"))
    firmware = next((p for p in options if p.is_file()), None)
    if firmware is None:
        raise FileNotFoundError("找不到手寫作業使用的 KL730 韌體：" + str(default))
    print("NPU 韌體", firmware, flush=True)
    return NpuBackend("bottle_cnn_730.nef", firmware=str(firmware))


def evaluate(kind, backend, samples):
    rows, latencies = [], []
    matrix = np.zeros((len(CLASSES), len(CLASSES)), dtype=np.int64)
    for i, (pixels, meta) in enumerate(samples):
        x = pixels.astype(np.float32)[None, None] / np.float32(255)
        if i == 0:
            backend.logits(x)  # 暖機一張，另行開始計時
        start = time.perf_counter_ns()
        scores = backend.logits(x)
        ms = (time.perf_counter_ns() - start) / 1e6
        scores = np.asarray(scores).ravel()
        if scores.size != len(CLASSES) or not np.isfinite(scores).all():
            raise ValueError(kind + " 必須輸出 A、B、C、other 四個有限分數")
        predicted = int(scores.argmax())
        matrix[CLASSES.index(meta["expected"]), predicted] += 1
        latencies.append(ms)
        rows.append(dict(meta, predicted=CLASSES[predicted], inference_ms=ms))
    correct = int(np.trace(matrix))
    return {"backend": kind, "classes": list(CLASSES), "total": len(rows), "correct": correct,
            "accuracy_pct": 100.0 * correct / len(rows), "mean_ms": float(np.mean(latencies)),
            "median_ms": float(np.median(latencies)), "warmup_excluded": 1,
            "confusion_rows_true_columns_predicted": matrix.tolist(), "rows": rows}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("backend", choices=("cpu", "npu"))
    p.add_argument("output", type=Path)
    args = p.parse_args()
    info = json.loads(Path("test_manifest.json").read_text(encoding="utf-8"))
    roi = json.loads(Path("roi.json").read_text(encoding="utf-8"))
    samples = load_samples(info, roi, Path("/root/kneo-med-lab/evidence"))
    backend = open_backend(args.backend)
    try:
        result = evaluate(args.backend, backend, samples)
    finally:
        backend.close()
    result.update(session=info["session"], model_sha256=info["model_sha256"][args.backend],
                  tested_photos=len(info["photos"]))
    args.output.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    print("{}  答對 {}/{}（{:.1f}%）  平均 {:.2f} ms／格  中位數 {:.2f} ms／格".format(
        args.backend.upper(), result["correct"], result["total"], result["accuracy_pct"],
        result["mean_ms"], result["median_ms"]), flush=True)
    totals = Counter(row["expected"] for row in result["rows"])
    hits = Counter(row["expected"] for row in result["rows"] if row["expected"] == row["predicted"])
    print("各類答對", "　".join(f"{c} {hits[c]}/{totals[c]}" for c in CLASSES), flush=True)


if __name__ == "__main__":
    main()
