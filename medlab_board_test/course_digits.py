# 手寫數字辨識共用模組：前處理 + 兩種辨識後端（CPU / Kneron NPU）
import time
import numpy as np
import cv2

ROI = 360  # 取畫面中央 360x360 當辨識區（紅框）


# ---------------------------------------------------------------- 相機
def find_camera(dev="auto"):
    """USB 相機的 /dev/videoN 編號會因為插拔順序改變（實測從 video0 變成 video10），
    所以用 /dev/v4l/by-id 找「第一支 USB 相機」"""
    import glob
    if dev != "auto":
        return dev
    ids = sorted(glob.glob("/dev/v4l/by-id/*video-index0"))
    return ids[0] if ids else "/dev/video0"


def open_camera(dev="auto", w=1280, h=720):
    cap = cv2.VideoCapture(find_camera(dev), cv2.CAP_V4L2)
    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, w); cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    return cap


# ---------------------------------------------------------------- 前處理
def crop_roi(frame_bgr, size=ROI):
    h, w = frame_bgr.shape[:2]
    s = min(size, h, w)
    y0, x0 = (h - s) // 2, (w - s) // 2
    return frame_bgr[y0:y0 + s, x0:x0 + s].copy(), (x0, y0, s)


def binarize(gray):
    """反相二值化（字變白、紙變黑）。
    回傳 (binary, 有沒有白紙)。先用 Otsu（同課程 ocr.py）：
      暗色 < 25%：紙很乾淨，直接用 Otsu 結果
      25%~50%：紙沒蓋滿或有陰影，改用自適應門檻（局部比較，比較不怕陰影）
      > 50%：和課程一樣判定「沒有白紙／光線太差」，不辨識"""
    _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    if np.mean(otsu > 0) > 0.5:
        return otsu, False
    # 實測：整張用同一個門檻（Otsu）時，光線不均處的筆畫會被當成紙而斷掉（2 只剩一半、9 的圈消失）。
    # 自適應門檻「每個像素只跟附近 41x41 的平均比」，細筆畫在陰影裡也抓得到。
    binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                   cv2.THRESH_BINARY_INV, 41, 8)
    # 紙沒蓋滿時，背景、手指是「大片的暗區」；筆畫是「細線」。
    # 對 Otsu 暗區做開運算（核 25x25）只會留下大片暗區，把它從結果中扣掉
    big_dark = cv2.morphologyEx(otsu, cv2.MORPH_OPEN,
                                cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (25, 25)))
    big_dark = cv2.dilate(big_dark, np.ones((9, 9), np.uint8))
    binary[big_dark > 0] = 0
    # 「閉運算」（先膨脹再侵蝕）：把細筆畫中間斷掉的小缺口接起來。
    # 注意不要用「開運算」MORPH_OPEN——它會把比 3 像素細的筆畫整條擦掉（9 的圈就是這樣斷的）
    binary = cv2.morphologyEx(binary, cv2.MORPH_CLOSE,
                              cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    return binary, True


def thicken(digit, target_ratio=0.12):
    """細筆寫的字加粗到 MNIST 的筆畫粗細（約字高的 1/8）。
    筆畫粗細估計：面積 ÷ (周長 / 2)"""
    area = float(np.count_nonzero(digit))
    cnts, _ = cv2.findContours(digit, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    half_perimeter = sum(cv2.arcLength(c, True) for c in cnts) / 2
    if half_perimeter <= 0:
        return digit
    stroke = area / half_perimeter
    target = target_ratio * max(digit.shape)
    k = int(round(target - stroke))
    if k < 2:
        return digit
    pad = k
    digit = cv2.copyMakeBorder(digit, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0)
    return cv2.dilate(digit, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))


def to_mnist(roi_bgr, min_area=30, min_height=40):
    """白紙黑字照片 → MNIST 格式（28x28、黑底白字、數字置中）。
    回傳 (img28 uint8 或 None, 二值圖, 數字外框 bbox)"""
    gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)   # 輕微去噪；模糊太多會把細筆畫抹淡
    binary, has_paper = binarize(gray)
    if not has_paper:  # 沒有白紙：不要硬猜
        return None, binary, None
    # 去掉太小的雜點（不再丟掉碰到邊緣的筆畫——那樣 8 會被切掉一角變成 5）
    H, W = binary.shape
    n, labels, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    clean = np.zeros_like(binary)
    for i in range(1, n):
        if stats[i, cv2.CC_STAT_AREA] >= min_area:
            clean[labels == i] = 255
    # 和課程一樣按「欄」切出一個個數字，再挑最靠近中央的那一個
    occupied = np.any(clean > 0, axis=0)
    edges = np.diff(np.r_[False, occupied, False].astype(np.int8))
    best = None
    for x0, x1 in zip(np.where(edges == 1)[0], np.where(edges == -1)[0]):
        ys = np.where(np.any(clean[:, x0:x1] > 0, axis=1))[0]
        y0, y1 = int(ys[0]), int(ys[-1]) + 1
        if y1 - y0 < min_height:
            continue
        dist = abs((x0 + x1) / 2 - W / 2) + abs((y0 + y1) / 2 - H / 2)
        if best is None or dist < best[0]:
            best = (dist, int(x0), y0, int(x1 - x0), y1 - y0)
    if best is None:
        return None, clean, None
    _, x, y, w, h = best
    if x == 0 or y == 0 or x + w >= W or y + h >= H:
        # 和課程 ocr.py 的 clipped 一樣：數字碰到紅框邊緣就不辨識（只看到半個字一定會猜錯）
        return None, clean, best[1:]
    digit = thicken(clean[y:y + h, x:x + w])
    binary = clean
    h, w = digit.shape
    # MNIST 做法：數字縮到 20x20 內（保持長寬比），再依重心放進 28x28
    s = 20.0 / max(w, h)
    nw, nh = max(1, round(w * s)), max(1, round(h * s))
    digit = cv2.resize(digit, (nw, nh), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((28, 28), np.uint8)
    ox, oy = (28 - nw) // 2, (28 - nh) // 2
    canvas[oy:oy + nh, ox:ox + nw] = digit
    m = cv2.moments(canvas)
    if m["m00"] > 0:
        dx, dy = 14 - m["m10"] / m["m00"], 14 - m["m01"] / m["m00"]
        canvas = cv2.warpAffine(canvas, np.float32([[1, 0, dx], [0, 1, dy]]), (28, 28))
    return canvas, binary, best[1:]


def to_tensor(img28):
    """28x28 uint8 → [1,1,28,28] float32（/255），訓練、量化、辨識都用同一個"""
    return (img28.astype(np.float32) / 255.0)[None, None]


def softmax(z):
    z = np.asarray(z, np.float64).ravel()
    e = np.exp(z - z.max())
    return e / e.sum()


# ---------------------------------------------------------------- 辨識後端
class CpuBackend:
    """ARM CPU：用 OpenCV DNN 直接跑 ONNX（不用另外裝 TFLite / PyTorch）"""
    name = "CPU (OpenCV DNN)"

    def __init__(self, onnx_path):
        self.net = cv2.dnn.readNetFromONNX(onnx_path)

    def logits(self, tensor):
        self.net.setInput(tensor)
        return self.net.forward().ravel()

    def close(self):
        pass


class NpuBackend:
    """Kneron KL730 NPU：載入 .nef，用 generic_data 模式送 int8 資料進去"""
    name = "NPU (Kneron KL730)"

    def __init__(self, nef_path, firmware="/home/alarm/realtime_nef_app/res/firmware/KL730/kp_firmware.tar"):
        import kp
        self.kp = kp
        devs = kp.core.scan_devices()
        if devs.device_descriptor_number == 0:
            raise RuntimeError("掃不到 Kneron NPU 裝置")
        port = devs.device_descriptor_list[0].usb_port_id
        self.dg = kp.core.connect_devices(usb_port_ids=[port])
        kp.core.set_timeout(device_group=self.dg, milliseconds=10000)
        if firmware:
            kp.core.load_firmware_from_file(device_group=self.dg, scpu_fw_path=firmware, ncpu_fw_path="")
        desc = kp.core.load_model_from_file(device_group=self.dg, file_path=nef_path)
        self.model = desc.models[0]
        node = self.model.input_nodes[0]
        info = node.tensor_shape_info.v2
        self.shape = list(info.shape)
        fp = node.quantization_parameters.v1.quantized_fixed_point_descriptor_list
        self.factor = np.float32(2.0 ** fp[0].radix * fp[0].scale.value)  # float → int8 的倍率
        # 預先算好「ONNX 排列 → NPU 記憶體排列」的索引，辨識時一行搬完
        def offsets(strides):
            off = np.zeros(self.shape, np.int64)
            for d, (n, s) in enumerate(zip(self.shape, strides)):
                idx = [1] * len(self.shape); idx[d] = n
                off += (np.arange(n, dtype=np.int64) * s).reshape(idx)
            return off.ravel()
        self.src, self.dst = offsets(info.stride_onnx), offsets(info.stride_npu)
        self.size = max(n * s for n, s in zip(self.shape, info.stride_npu))
        self.layout = node.data_layout

    def logits(self, tensor):
        kp = self.kp
        q = np.clip(np.round(tensor * self.factor), -128, 127).astype(np.int8).ravel()
        buf = np.zeros(self.size, np.int8); buf[self.dst] = q[self.src]
        d = kp.GenericDataInferenceDescriptor(model_id=self.model.id, inference_number=0,
                                              input_node_data_list=[kp.GenericInputNodeData(buffer=buf.tobytes())])
        kp.inference.generic_data_inference_send(device_group=self.dg, generic_inference_input_descriptor=d)
        raw = kp.inference.generic_data_inference_receive(device_group=self.dg)
        out = kp.inference.generic_inference_retrieve_float_node(
            node_idx=0, generic_raw_result=raw, channels_ordering=kp.ChannelOrdering.KP_CHANNEL_ORDERING_DEFAULT)
        return out.ndarray.ravel()

    def close(self):
        if getattr(self, "dg", None) is not None:
            self.kp.core.disconnect_devices(device_group=self.dg)
            self.dg = None


def make_backend(kind, onnx_path="models/digit_cnn.onnx", nef_path="models/digit_cnn_730.nef"):
    return NpuBackend(nef_path) if kind == "npu" else CpuBackend(onnx_path)


def predict(backend, img28):
    t0 = time.perf_counter()
    p = softmax(backend.logits(to_tensor(img28)))
    ms = (time.perf_counter() - t0) * 1000
    order = np.argsort(p)[::-1]
    return {"digit": int(order[0]), "conf": float(p[order[0]]),
            "second": int(order[1]), "second_conf": float(p[order[1]]),
            "probs": [round(float(v), 4) for v in p], "ms": round(ms, 2)}
