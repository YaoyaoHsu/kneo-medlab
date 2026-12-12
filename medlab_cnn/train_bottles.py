"""用 KNEO Pi 實拍的藥罐裁圖訓練四類 CNN。架構改自課堂 pc/train_mnist.py。"""

import argparse
from collections import Counter
from datetime import datetime
import hashlib
from io import BytesIO
import json
from pathlib import Path
import struct
import tempfile
from zipfile import ZipFile


CLASSES = ("A", "B", "C", "other")


def read_training_archive(path):
    """核對清單、影像檔名與 PNG 尺寸。--check 在 Mac 標準 Python 即可執行。"""
    with ZipFile(path) as archive:
        damaged = archive.testzip()
        if damaged is not None:
            raise ValueError(f"壓縮檔 CRC 錯誤：{damaged}")
        manifest = json.loads(archive.read("manifest.json"))
        roi = json.loads(archive.read("roi.json"))
        if manifest["split"] != "train" or tuple(manifest["classes"]) != CLASSES:
            raise ValueError("請選藥罐取景工具匯出的四類訓練集。")
        samples = manifest["samples"]
        paths = [s["path"] for s in samples]
        listed = [n for n in archive.namelist() if n.endswith(".png")]
        if len(paths) != len(set(paths)) or sorted(listed) != sorted(paths):
            raise ValueError("樣本清單和 ZIP 中的 PNG 不一致。")
        counts = Counter(s["class"] for s in samples)
        if set(counts) != set(CLASSES):
            raise ValueError("四個類別都需要訓練圖。")
        images = []
        for s in samples:
            label = s["class"]
            if not s["path"].startswith(f"train/{label}/"):
                raise ValueError(f"類別與路徑不符：{s['path']}")
            png = archive.read(s["path"])
            if (png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR"
                    or struct.unpack(">II", png[16:24]) != (28, 28)):
                raise ValueError(f"需要 28 × 28 PNG：{s['path']}")
            images.append(png)
    return manifest, roi, images


def make_network():
    import torch
    from torch import nn
    from torch.nn import functional as F

    class BottleNet(nn.Module):
        def __init__(self):
            super().__init__()
            self.c1 = nn.Conv2d(1, 16, kernel_size=3, padding=1)
            self.b1 = nn.BatchNorm2d(16)
            self.c2 = nn.Conv2d(16, 32, kernel_size=3, padding=1)
            self.b2 = nn.BatchNorm2d(32)
            self.c3 = nn.Conv2d(32, 64, kernel_size=3, padding=1)
            self.b3 = nn.BatchNorm2d(64)
            self.fc1 = nn.Linear(64 * 3 * 3, 128)
            self.fc2 = nn.Linear(128, len(CLASSES))

        def forward(self, x):
            x = F.max_pool2d(F.relu(self.b1(self.c1(x))), 2)
            x = F.max_pool2d(F.relu(self.b2(self.c2(x))), 2)
            x = F.max_pool2d(F.relu(self.b3(self.c3(x))), 2)
            return self.fc2(F.relu(self.fc1(torch.flatten(x, 1))))

    return BottleNet()


def train(args, manifest, roi, pngs):
    import numpy as np
    import onnx
    from onnx.reference import ReferenceEvaluator
    from PIL import Image
    import torch
    from torch.nn import functional as F

    gray = []
    for sample, png in zip(manifest["samples"], pngs):
        with Image.open(BytesIO(png)) as im:
            rgba = np.asarray(im.convert("RGBA"))
        channel = rgba[:, :, 0]
        if (not np.array_equal(channel, rgba[:, :, 1])
                or not np.array_equal(channel, rgba[:, :, 2])
                or not np.all(rgba[:, :, 3] == 255)):
            raise ValueError(f"影像含彩色或透明像素：{sample['path']}")
        gray.append(channel)
    pixels = np.stack(gray)
    x = torch.from_numpy(pixels[:, None]).to(torch.float32) / 255.0
    y = torch.tensor([CLASSES.index(s["class"]) for s in manifest["samples"]])

    torch.manual_seed(0)
    torch.set_num_threads(2)
    model = make_network()
    optimizer = torch.optim.Adam(model.parameters(), lr=0.001)
    batch_size = 8
    metrics = []
    for epoch in range(1, args.epochs + 1):
        model.train()
        loss_sum = 0.0
        for idx in torch.randperm(len(x)).split(batch_size):
            optimizer.zero_grad()
            loss = F.cross_entropy(model(x[idx]), y[idx])
            loss.backward()
            optimizer.step()
            loss_sum += loss.item() * len(idx)
        model.eval()
        with torch.no_grad():
            logits = model(x)
            correct = int((logits.argmax(dim=1) == y).sum().item())
        mean_loss = loss_sum / len(x)
        metrics.append({"epoch": epoch, "loss": mean_loss, "train_correct": correct})
        if epoch == 1 or epoch % 5 == 0 or epoch == args.epochs:
            print(f"epoch {epoch:2d}/{args.epochs}  loss={mean_loss:.4f}  訓練集答對 {correct}/{len(x)}")

    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".running-", dir=args.out) as temp:
        run = Path(temp) / "result"
        run.mkdir()
        onnx_path = run / "bottle_cnn.onnx"
        # 固定單張輸入與 opset 11，沿用課堂轉檔程式的輸入介面。
        torch.onnx.export(model, x[:1], str(onnx_path), input_names=["input"],
                          output_names=["logits"], opset_version=11, dynamo=False)
        saved = onnx.load(str(onnx_path))
        onnx.checker.check_model(saved)
        evaluator = ReferenceEvaluator(saved)
        exported = np.concatenate([evaluator.run(None, {"input": row.numpy()})[0] for row in x.split(1)])
        expected = logits.numpy()
        if exported.shape != (len(x), len(CLASSES)):
            raise ValueError(f"ONNX 輸出形狀錯誤：{exported.shape}")
        np.testing.assert_allclose(exported, expected, rtol=1e-4, atol=3e-4)
        if not np.array_equal(exported.argmax(1), expected.argmax(1)):
            raise ValueError("ONNX 與 PyTorch 的預測類別有差異。")
        print(f"ONNX 核對通過　{len(x)} 張輸出與 PyTorch 一致")
        np.save(run / "calib_u8.npy", pixels)
        torch.save(model.state_dict(), run / "bottle_cnn.pt")
        (run / "roi.json").write_text(json.dumps(roi, ensure_ascii=False, indent=2), encoding="utf-8")
        report = {
            "session": manifest["session"], "split": "train", "classes": CLASSES,
            "counts": dict(Counter(s["class"] for s in manifest["samples"])),
            "source_photos": len({s["source_sha256"] for s in manifest["samples"]}),
            "seed": 0, "epochs": args.epochs, "batch_size": batch_size,
            "optimizer": "Adam", "learning_rate": 0.001, "augmentation": "none",
            "input": "float32 [1,1,28,28], grayscale / 255", "output": "logits [1,4]",
            "history": metrics, "train_total": len(x), "train_correct": correct,
            "independent_test": None,
            "onnx_comparison_images": len(x),
            "onnx_max_abs_logit_difference": float(np.max(np.abs(exported - expected))),
            "train_zip_sha256": hashlib.sha256(args.data.read_bytes()).hexdigest(),
            "onnx_sha256": hashlib.sha256(onnx_path.read_bytes()).hexdigest(),
            "versions": {"torch": str(torch.__version__), "numpy": np.__version__, "onnx": onnx.__version__},
        }
        (run / "run.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        destination = args.out / datetime.now().strftime("run_%Y%m%d_%H%M%S_%f")
        run.rename(destination)
    print(f"模型與紀錄已存到 {destination}/")
    print(f"模型　{destination / 'bottle_cnn.onnx'}")
    print(f"紀錄　{destination / 'run.json'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("train.zip"))
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument("--epochs", type=int, default=30)
    parser.add_argument("--check", action="store_true", help="只核對資料，不需安裝訓練套件")
    args = parser.parse_args()
    if args.epochs < 1:
        parser.error("--epochs 須為正整數")
    manifest, roi, pngs = read_training_archive(args.data)
    samples = manifest["samples"]
    counts = Counter(s["class"] for s in samples)
    sources = {s["source_sha256"] for s in samples}
    print(f"資料核對完成　{len(sources)} 張原圖裁出 {len(pngs)} 張 28 × 28 訓練圖")
    print("　".join(f"{name}={counts[name]}" for name in CLASSES))
    if not args.check:
        train(args, manifest, roi, pngs)


if __name__ == "__main__":
    main()
