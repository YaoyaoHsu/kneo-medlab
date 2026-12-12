"""將一次藥罐訓練產生的 ONNX 編成 KL730 NEF。改自課堂的 pc/compile_nef.py。"""

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

import numpy as np


CLASSES = ["A", "B", "C", "other"]
MODEL_ID = 32770  # 與課堂 KL730 範例相同，這份 NEF 只包含藥罐模型。
FLOW_DIR = "/data1/kneron_flow"


def file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_run(run):
    record = json.loads((run / "run.json").read_text(encoding="utf-8"))
    model = run / "bottle_cnn.onnx"
    if record["classes"] != CLASSES or record["split"] != "train":
        raise ValueError("選到的資料夾不是 A、B、C、other 四類的藥罐訓練結果。")
    if file_sha256(model) != record["onnx_sha256"]:
        raise ValueError("bottle_cnn.onnx 與同資料夾 run.json 的 SHA-256 不符。")
    images = np.load(str(run / "calib_u8.npy"), allow_pickle=False)
    if (images.dtype != np.uint8 or images.shape != (record["train_total"], 28, 28)
            or len(images) == 0):
        raise ValueError("校正圖應為這次訓練的 uint8 灰階圖，形狀是 [張數,28,28]。")
    # 與 PyTorch 訓練時相同，每張保留 batch、channel 兩個維度。
    tensors = [(image.astype(np.float32) / np.float32(255))[None, None] for image in images]
    return model, record, tensors


def predicted_class(outputs):
    scores = np.asarray(outputs[0]).reshape(-1)
    if scores.size != len(CLASSES) or not np.isfinite(scores).all():
        raise ValueError("模擬器必須對一張圖輸出四個有限的類別分數。")
    return CLASSES[int(np.argmax(scores))]


def compile_run(run):
    import ktc
    import onnx

    source, record, tensors = load_run(run)
    print("1/4  核對 ONNX 與訓練紀錄，最佳化藥罐模型")
    model = onnx.load(str(source))
    shape = [d.dim_value for d in model.graph.input[0].type.tensor_type.shape.dim]
    if shape != [1, 1, 28, 28]:
        raise ValueError("藥罐 ONNX 輸入維度應為 [1,1,28,28]，實際為 {}".format(shape))
    model = ktc.onnx_optimizer.torch_exported_onnx_flow(model)
    model = ktc.onnx_optimizer.onnx2onnx_flow(model)
    input_name = model.graph.input[0].name

    # 在同一磁碟暫存，成功後一次移到新目錄。重跑時保留上一份轉檔結果。
    with tempfile.TemporaryDirectory(prefix=".building-", dir=str(run)) as tmp:
        stage = Path(tmp) / "result"
        stage.mkdir()
        opt_path = stage / "bottle_cnn.opt.onnx"
        onnx.save(model, str(opt_path))
        config = ktc.ModelConfig(MODEL_ID, "0001", "730", onnx_model=model)
        print("KL730 evaluate:", config.evaluate())

        print("2/4  使用 {} 張藥罐與其他類別的灰階訓練圖校正 INT8".format(len(tensors)))
        bie = config.analysis({input_name: tensors}, output_dir=FLOW_DIR, threads=8)
        shutil.copyfile(bie, str(stage / "bottle_cnn_730.bie"))

        print("3/4  逐張比較浮點 ONNX 與 INT8 模擬結果")
        differences = []
        for i, tensor in enumerate(tensors):
            floating = predicted_class(ktc.kneron_inference(
                [tensor], onnx_file=str(opt_path), input_names=[input_name]))
            quantized = predicted_class(ktc.kneron_inference(
                [tensor], bie_file=bie, input_names=[input_name], platform=730))
            if floating != quantized:
                differences.append({"index": i, "float": floating, "int8": quantized})
        agreed = len(tensors) - len(differences)

        print("4/4  編譯 KL730 NEF")
        built = ktc.compile([config], output_dir=FLOW_DIR)
        nef = stage / "bottle_cnn_730.nef"
        shutil.copyfile(built, str(nef))
        size = nef.stat().st_size
        if not size:
            raise ValueError("編譯器輸出的 NEF 是空檔。")
        report = {
            "target": "KL730", "model_id": MODEL_ID, "classes": CLASSES,
            "training_run": run.name, "input_name": input_name,
            "onnx_sha256": record["onnx_sha256"], "nef_sha256": file_sha256(nef),
            "nef_bytes": size, "calibration_file": "calib_u8.npy",
            "calibration_sha256": file_sha256(run / "calib_u8.npy"),
            "calibration_count": len(tensors), "float_int8_top1_agree": agreed,
            "float_int8_disagreements": differences, "independent_test": None,
        }
        (stage / "compile.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        dest = run / datetime.utcnow().strftime("kl730_%Y%m%d_%H%M%S_%f")
        stage.rename(dest)
    print("校正圖浮點 / INT8 分類一致：{}/{}".format(agreed, len(tensors)))
    print("KL730 NEF 已產生：{}  ({} bytes)".format(dest / nef.name, size))
    print("轉檔紀錄：{}".format(dest / "compile.json"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="包含 bottle_cnn.onnx、calib_u8.npy、run.json 的目錄")
    compile_run(parser.parse_args().run)
