"""Mac 端以 USB 傳送已核對的模型，在 KNEO Pi 上測 CPU 和 NPU。"""

import argparse
import base64
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import secrets
import sys
import time
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

import mac_medlab_usb as usb
from test_poses import LABELS, CLASSES

HERE = Path(__file__).resolve().parent
LAB = Path.home() / "KNEO" / "medlab"
TAIPEI = timezone(timedelta(hours=8))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def select_photos(folder, forbidden):
    if not folder.is_dir() or not (folder / "captures.jsonl").is_file():
        raise ValueError(f"找不到這次的實拍清單：{folder}")
    last = {}
    for line in (folder / "captures.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if row["pose"] not in LABELS:
                raise ValueError("請選這次『藥罐獨立測試』拍的資料夾。")
            last[row["pose"]] = row
    missing = [name for key, name in LABELS.items() if key not in last]
    if missing:
        raise ValueError("本次取景還缺：" + "、".join(missing))
    seen = set()
    for key in LABELS:
        row = last[key]
        filename = row["file"]
        if Path(filename).name != filename or not filename.endswith(".jpg"):
            raise ValueError("拍攝清單中的檔名無效。")
        digest = sha((folder / filename).read_bytes())
        if digest != row["sha256"]:
            raise ValueError("Mac 原圖的 SHA-256 不符：" + filename)
        if digest in forbidden or digest in seen:
            raise ValueError("這張和訓練、校正或其他測試原圖完全相同：" + filename)
        if not isinstance(row["board_frame_epoch_ms"], int):
            raise ValueError("找不到板端影格時間：" + filename)
        seen.add(digest)
    return [last[key] for key in LABELS]


def make_bundle(compiled, folder, include_photos):
    run = compiled.parent
    training = read_json(run / "run.json")
    conversion = read_json(compiled / "compile.json")
    onnx = (run / "bottle_cnn.onnx").read_bytes()
    nef = (compiled / "bottle_cnn_730.nef").read_bytes()
    if list(CLASSES) != training["classes"] or training["classes"] != conversion["classes"]:
        raise ValueError("模型必須有 A、B、C、other 四類。")
    if conversion["target"] != "KL730" or not (sha(onnx) == training["onnx_sha256"] == conversion["onnx_sha256"]):
        raise ValueError("ONNX、run.json 和 KL730 編譯紀錄不是同一輪。")
    if sha(nef) != conversion["nef_sha256"] or len(nef) != conversion["nef_bytes"]:
        raise ValueError("NEF 與編譯紀錄不符。")
    train_zip = run.parent.parent / "train.zip"
    if sha(train_zip.read_bytes()) != training["train_zip_sha256"]:
        raise ValueError("原本訓練用的 train.zip 與紀錄不符。")
    with ZipFile(train_zip) as archive:
        train_manifest = json.loads(archive.read("manifest.json"))
        roi_bytes = archive.read("roi.json")
    roi = json.loads(roi_bytes)
    if read_json(run / "roi.json") != roi:
        raise ValueError("瓶位座標與訓練資料中的 roi.json 不符。")
    blocked = {row["source_sha256"] for row in train_manifest["samples"]}
    blocked.update(row["sha256"] for row in roi["reference_files"].values())
    photos = select_photos(folder, blocked)
    manifest = {"session": folder.name, "split": "test", "photos": photos,
                "model_sha256": {"cpu": sha(onnx), "npu": sha(nef)}}
    contents = {
        "bottle_cnn.onnx": onnx, "bottle_cnn_730.nef": nef, "roi.json": roi_bytes,
        "test_manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
        **{name: (HERE / name).read_bytes() for name in ("eval_bottles.py", "test_poses.py", "course_digits.py")},
    }
    if include_photos:
        for row in photos:
            contents["photos/" + row["sha256"] + ".jpg"] = (folder / row["file"]).read_bytes()
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, data in contents.items():
            archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    return buffer.getvalue(), manifest


def reply(console, tag, seconds):
    until = time.monotonic() + seconds
    prefix = tag + " "
    while True:
        line = console.readline(until)
        if line.startswith(prefix):
            message = line[len(prefix):]
            if message.startswith("ERROR "):
                raise RuntimeError(message[6:])
            return message


def send_bundle(console, data, show):
    usb.LOCAL = HERE
    usb.BOARD_FILES = ("receive_bundle.py",)
    tools_dir = usb.install(console)
    digest = sha(data)
    dest = usb.BOARD + "/board_tests/" + digest
    tag = "T" + secrets.token_hex(8)
    console.run("umask 077 && mkdir -p " + dest)
    cmd = f"cd {dest} && python3 -u {tools_dir}/receive_bundle.py {tag} {digest} {len(data)}"
    # A trailing token reports early startup failures without waiting on a silent board.
    cmd += "; printf '\\n%s EXIT %s\\n' " + tag + ' "$?"'
    console.send(cmd.encode("ascii") + b"\r")
    active = True
    try:
        ready = reply(console, tag, 30)
        if ready == "READY":
            n_chunks = (len(data) + 1151) // 1152
            last_progress = 0
            for i, start in enumerate(range(0, len(data), 1152)):
                body = base64.b64encode(data[start:start + 1152])
                packet = str(i).encode() + b" " + sha(body).encode() + b" " + body + b"\n"
                for attempt in range(4):
                    console.send((b"\n" if attempt else b"") + packet, frame=True)
                    try:
                        ack = reply(console, tag, 6)
                        while ack == "ACK " + str(i - 1):
                            ack = reply(console, tag, 6)
                    except TimeoutError:
                        continue
                    if ack == "ACK " + str(i):
                        break
                    if not ack.startswith("RETRY "):
                        raise RuntimeError("板端傳輸狀態：" + ack)
                else:
                    raise RuntimeError("第 {} 段無法核對，保留本次紀錄後可重跑。".format(i + 1))
                pct = (i + 1) * 100 // n_chunks
                if pct // 10 > last_progress:
                    show(f"USB 傳輸 {pct}%")
                    last_progress = pct // 10
            console.send(b"END\n", frame=True)
            if reply(console, tag, 30) != "OK":
                raise RuntimeError("沒有收到整包 SHA-256 確認。")
        elif ready != "HAVE":
            raise RuntimeError("板端未啟動傳輸：" + ready)
        if reply(console, tag, 12) != "EXIT 0":
            raise RuntimeError("板端接收程式未正常結束。")
        active = False
    finally:
        if active:
            with contextlib.suppress(OSError):
                console.send(b"\x03")
    console.run(f"cd {dest} && python3 -m zipfile -e bundle.zip .", 45)
    show("板上專題資料夾 " + dest)
    return dest


def fetch_report(console, dest, filename):
    for attempt in range(2):
        reply_lines = console.run(f"cd {dest} && sha256sum {filename} && base64 {filename}", 35)
        checksums = [v.split()[0] for v in reply_lines if re.fullmatch("[a-f0-9]{64}  " + re.escape(filename), v)]
        pieces = [v for v in reply_lines if re.fullmatch(r"[A-Za-z0-9+/=]+", v)]
        try:
            data = base64.b64decode("".join(pieces), validate=True)
        except ValueError:
            continue
        if checksums and sha(data) == checksums[0]:
            return json.loads(data)
    raise ValueError("板上結果已寫入，但 USB 回讀未通過 SHA-256：" + dest + "/" + filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiled", type=Path, help="含 compile.json 和 NEF 的 kl730_... 資料夾")
    parser.add_argument("--photos", type=Path, help="指定已拍完的一次 test_... 資料夾，預設選最近一輪")
    parser.add_argument("--include-photos", action="store_true", help="板端原圖遺失時從 Mac 補傳")
    parser.add_argument("--port")
    args = parser.parse_args()
    candidates = sorted((LAB / "test_photos").glob("test_*/captures.jsonl"))
    if args.photos is None and not candidates:
        parser.error("請先用 capture_test.py 拍攝新的八種情境。")
    folder = args.photos or candidates[-1].parent
    data, manifest = make_bundle(args.compiled, folder, args.include_photos)
    port = usb.select_port(args.port)
    stamp = datetime.now(TAIPEI).strftime("%Y%m%d_%H%M%S_") + secrets.token_hex(3)
    result_dir = LAB / "evidence" / ("board_test_" + stamp)
    result_dir.mkdir(parents=True)
    (result_dir / "test_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    with (result_dir / "terminal.log").open("w", encoding="utf-8") as log:
        def show(line):
            print(line, flush=True)
            print(line, file=log, flush=True)
        show("獨立測試照片 " + str(folder))
        show("8 張原圖、每張 3 個瓶位，共 24 個裁圖。訓練原圖與校正參考照已核對。")
        show("Mac 實驗紀錄 " + str(result_dir))
        with usb.open_console(port) as console:
            console.confirm_root()
            dest = send_bundle(console, data, show)
            results = {}
            for kind in ("cpu", "npu"):
                show("開始在 KNEO Pi 測試 " + kind.upper())
                filename = f"result_{stamp}_{kind}.json"
                console.run(f"cd {dest} && python3 -u eval_bottles.py {kind} {filename}", timeout=85, on_line=show)
                report = fetch_report(console, dest, filename)
                if (report["session"] != folder.name or report["backend"] != kind
                        or report["model_sha256"] != manifest["model_sha256"][kind] or report["total"] != 24):
                    raise ValueError("板上結果與這次輸入不符。")
                (result_dir / (kind + ".json")).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                results[kind] = report
        left, right = results["cpu"]["rows"], results["npu"]["rows"]
        if [(r["crop_sha256"], r["expected"]) for r in left] != [(r["crop_sha256"], r["expected"]) for r in right]:
            raise ValueError("CPU 與 NPU 的測試影像或標籤不相符。")
        agreed = sum(a["predicted"] == b["predicted"] for a, b in zip(left, right))
        show("=== KNEO Pi 獨立測試摘要 ===")
        for kind, r in results.items():
            show("{}  {}/{}（{:.1f}%），平均 {:.2f} ms／格，中位數 {:.2f} ms／格".format(
                kind.upper(), r["correct"], r["total"], r["accuracy_pct"], r["mean_ms"], r["median_ms"]))
        show(f"CPU / NPU 對同一裁圖的分類一致 {agreed}/{len(left)}")
        show("實測紀錄 " + str(result_dir))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("已中止。")
    except (OSError, ValueError, RuntimeError, KeyError, EOFError) as exc:
        sys.exit("未完成：" + str(exc))
