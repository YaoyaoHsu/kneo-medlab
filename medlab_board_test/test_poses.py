"""桌面實拍時由操作者指定的情境，以及各瓶位預期的分類。"""

LABELS = {
    "present": "三罐在位",
    "cover_a": "手遮左罐", "missing_a": "左罐已拿走",
    "cover_b": "手遮中罐", "missing_b": "中罐已拿走",
    "cover_c": "手遮右罐", "missing_c": "右罐已拿走",
    "empty": "三格空位",
}
SLOTS = ("A", "B", "C")
CLASSES = SLOTS + ("other",)


def expected_class(pose, slot):
    if pose not in LABELS or slot not in SLOTS:
        raise ValueError("無法辨認的情境或瓶位")
    return "other" if pose == "empty" or pose.endswith("_" + slot.lower()) else slot
