"""藥罐名稱版本、可觀測區間與到期檢查。時間與事件皆來自板端。"""
from datetime import date, datetime, time, timedelta
import json
import re
import uuid

from event_store import SLOTS, TAIPEI, local_time

SLOT = dict(zip(SLOTS, ("左 A", "中 B", "右 C")))
DAY = 86_400_000
GAP = 2500
GRACE = 4000


def schema(db):
    db.executescript("""
      CREATE TABLE IF NOT EXISTS ml_versions(
        id INTEGER PRIMARY KEY, slot TEXT NOT NULL, bottle TEXT NOT NULL, name TEXT NOT NULL,
        start_min INTEGER NOT NULL, end_min INTEGER NOT NULL, since INTEGER NOT NULL, until INTEGER);
      CREATE UNIQUE INDEX IF NOT EXISTS ml_current ON ml_versions(slot) WHERE until IS NULL;
      CREATE INDEX IF NOT EXISTS ml_history ON ml_versions(slot,since,until);
      CREATE TABLE IF NOT EXISTS ml_meta(k TEXT PRIMARY KEY,v TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS ml_seen(id TEXT PRIMARY KEY, stamp INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS ml_coverage(
        id INTEGER PRIMARY KEY, session TEXT NOT NULL, slot TEXT NOT NULL,
        lo INTEGER NOT NULL, hi INTEGER NOT NULL);
      CREATE INDEX IF NOT EXISTS ml_cov_slot ON ml_coverage(slot,hi,lo);
      CREATE TABLE IF NOT EXISTS ml_windows(
        key TEXT PRIMARY KEY, slot TEXT NOT NULL, version INTEGER NOT NULL REFERENCES ml_versions(id),
        lo INTEGER NOT NULL, hi INTEGER NOT NULL, demo INTEGER NOT NULL DEFAULT 0,
        decision TEXT, n INTEGER, second_ms INTEGER);
      CREATE INDEX IF NOT EXISTS ml_open ON ml_windows(decision,hi);
      CREATE INDEX IF NOT EXISTS ml_range ON bottle_events(kind,frame_ms,slot);
      CREATE TABLE IF NOT EXISTS ml_outbox(
        key TEXT PRIMARY KEY, method TEXT NOT NULL, payload TEXT NOT NULL, retry TEXT NOT NULL,
        created INTEGER NOT NULL, due INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'ready', info TEXT);
      CREATE INDEX IF NOT EXISTS ml_delivery ON ml_outbox(state,due);
    """)


def meta(db, key, default=None):
    row = db.execute("SELECT v FROM ml_meta WHERE k=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO ml_meta(k,v) VALUES(?,?)",
               (key, json.dumps(value, ensure_ascii=False)))


def day_of(ms):
    return datetime.fromtimestamp(ms / 1000, TAIPEI).date()


def midnight(day):
    return int(datetime.combine(day, time(), TAIPEI).timestamp()) * 1000


def occupy(db, key, value, now, method="push"):
    db.execute("""INSERT OR IGNORE INTO ml_outbox(key,method,payload,retry,created,due)
                  VALUES(?,?,?,?,?,?)""", (key, method, json.dumps(value, ensure_ascii=False),
                                          str(uuid.uuid4()), now, now))


def text_message(value):
    return {"type": "text", "text": value}


def fmt_time(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def period(value):
    """One same-day half-open period. A single time denotes a midnight start."""
    value = value.strip().replace("：", ":").replace("以前", "前")
    pat = r"(\d{1,2}):(\d{2})"
    m = re.fullmatch(pat + r"\s*[-~～–—至到]\s*" + pat, value)
    if m:
        h1, m1, h2, m2 = map(int, m.groups())
    else:
        m = re.fullmatch(pat + r"\s*前?", value)
        if not m:
            raise ValueError("請輸入開始與截止，例如 08:00–09:00，或只填 09:00 前。")
        h1, m1 = 0, 0
        h2, m2 = map(int, m.groups())
    lo, hi = h1 * 60 + m1, h2 * 60 + m2
    if not (h1 < 24 and m1 < 60 and m2 < 60 and h2 <= 24 and 0 <= lo < hi <= 1440):
        raise ValueError("時段需在同一天，截止應晚於開始，分鐘是 00–59。")
    return lo, hi


def current(db):
    return {r["slot"]: r for r in db.execute(
        "SELECT * FROM ml_versions WHERE until IS NULL ORDER BY slot")}


def daily(db, d):
    start = midnight(d)
    for v in db.execute("SELECT * FROM ml_versions WHERE since<? AND (until IS NULL OR until>?)",
                        (start + DAY, start)):
        lo, hi = start + 60_000 * v["start_min"], start + 60_000 * v["end_min"]
        if v["since"] >= hi or v["until"] is not None and v["until"] < hi:
            continue
        key = f"day/{d}/{v['id']}"
        db.execute("INSERT OR IGNORE INTO ml_windows(key,slot,version,lo,hi) VALUES(?,?,?,?,?)",
                   (key, v["slot"], v["id"], lo, hi))


def activate(db, rows, replacements, now):
    old = current(db)
    for slot, (name, begin, end) in rows.items():
        prev = old.get(slot)
        same = prev and (prev["name"], prev["start_min"], prev["end_min"]) == (name, begin, end)
        if same and slot not in replacements:
            continue
        bottle = prev["bottle"] if prev and slot not in replacements else uuid.uuid4().hex
        if prev:
            db.execute("UPDATE ml_versions SET until=? WHERE id=?", (now, prev["id"]))
            db.execute("UPDATE ml_windows SET decision='changed' WHERE version=? AND hi>? AND decision IS NULL",
                       (prev["id"], now))
        db.execute("""INSERT INTO ml_versions(slot,bottle,name,start_min,end_min,since)
                      VALUES(?,?,?,?,?,?)""", (slot, bottle, name, begin, end, now))
    daily(db, day_of(now))


class Coverage:
    """Track fresh, classified frames per slot. Across restarts a new interval is needed."""
    def __init__(self, session):
        self.session = session
        self.spans = {}

    def sample(self, db, stamp, usable):
        writes = []
        finished = []
        for slot, ok in zip(SLOTS, usable):
            if not ok:
                continue
            prev = self.spans.get(slot)
            if prev is None or not 0 <= stamp - prev[1] <= GAP:
                if prev and prev[1] != prev[2]:
                    finished.append((prev[1], prev[0]))
                writes.append((slot, None))
            elif stamp - prev[2] >= 800:
                writes.append((slot, prev[0]))
            else:
                self.spans[slot] = prev[0], stamp, prev[2]
        if writes:
            with db:
                db.executemany("UPDATE ml_coverage SET hi=? WHERE id=?", finished)
                for slot, row in writes:
                    if row is None:
                        row = db.execute("INSERT INTO ml_coverage(session,slot,lo,hi) VALUES(?,?,?,?)",
                                         (self.session, slot, stamp, stamp)).lastrowid
                    else:
                        db.execute("UPDATE ml_coverage SET hi=? WHERE id=?", (stamp, row))
                    self.spans[slot] = row, stamp, stamp

    def flush(self, db):
        with db:
            db.executemany("UPDATE ml_coverage SET hi=? WHERE id=?",
                           [(last, row) for row, last, _ in self.spans.values()])


def start_demo(db, now, seconds, camera_live):
    cfg = current(db)
    if len(cfg) != 3:
        return "請先輸入「設定」，填完三個瓶位並確認啟用。"
    if not camera_live:
        return "請先在 Mac 取景頁完成空桌校正並按「開始監測」，等三個瓶位顯示在位。"
    if db.execute("SELECT 1 FROM ml_windows WHERE demo=1 AND decision IS NULL AND hi>?", (now,)).fetchone():
        return "已有一個展示時段進行中，可輸入「展示結果」。"
    for slot, v in cfg.items():
        db.execute("INSERT INTO ml_windows(key,slot,version,lo,hi,demo) VALUES(?,?,?,?,?,1)",
                   (f"demo/{now}/{slot}", slot, v["id"], now, now + seconds * 1000))
    return (f"【展示】台灣時間 {local_time(now)[11:19]} 至 {local_time(now + seconds * 1000)[11:19]}。"
            "請把 A 取走、放回、再取走，B 取走一次，C 保持在位。請等畫面記到放回再拿第二次。")


def check_windows(db, now):
    today = day_of(now)
    cursor = meta(db, "daily_cursor")
    if cursor != today.isoformat():
        d = date.fromisoformat(cursor) if cursor and cursor < today.isoformat() else today
        while d <= today:
            daily(db, d)
            d += timedelta(days=1)
        put(db, "daily_cursor", today.isoformat())
    rows = db.execute("""SELECT w.*,v.name,v.since FROM ml_windows w JOIN ml_versions v
                         ON v.id=w.version WHERE w.decision IS NULL AND w.lo<=? ORDER BY w.hi""",
                      (now,)).fetchall()
    for w in rows:
        lo, hi = max(w["lo"], w["since"]), w["hi"]
        slot, window = w["slot"], w["key"]
        query = " FROM bottle_events WHERE slot=? AND kind='pickup' AND frame_ms>=? AND frame_ms<?"
        bounds = (slot, lo, hi)
        badge = "【展示】" if w["demo"] else ""
        label = f"{SLOT[slot]} {w['name']}"
        interval = local_time(w["lo"])[:10] + " " + local_time(w["lo"])[11:19] + "–" + local_time(hi)[11:19]
        if w["second_ms"] is None:
            second = db.execute("SELECT frame_ms" + query + " ORDER BY frame_ms,id LIMIT 1 OFFSET 1",
                                bounds).fetchone()
            if second:
                db.execute("UPDATE ml_windows SET second_ms=? WHERE key=?", (second[0], window))
                if now - second[0] < DAY:
                    occupy(db, "second/" + window, text_message(
                        f"{badge}重複取用提醒\n{label}\n{interval}（台灣時間）\n"
                        f"{local_time(second[0])[11:19]} 已記到本時段第 2 次取走，請確認。"), now)
        if now < hi + GRACE:
            continue
        n = db.execute("SELECT count(*)" + query, bounds).fetchone()[0]
        if n:
            decision = "taken"
        else:
            full = w["since"] <= w["lo"] and db.execute(
                "SELECT 1 FROM ml_coverage WHERE slot=? AND lo<=? AND hi>=? LIMIT 1",
                (slot, w["lo"], hi)).fetchone()
            decision = "missed" if full else "incomplete"
            words = ("時段內尚無取用紀錄，請確認。" if full else
                     "監測不完整。校正、遮擋、斷線或中途設定可能留下空檔，無法確認這段期間的取用。")
            # Keep older offline decisions queryable, without a burst of stale alerts on restart.
            if now - hi < DAY:
                occupy(db, "end/" + window, text_message(
                    f"{badge}{'到期未取提醒' if full else '監測不完整'}\n{label}\n"
                    f"{interval}（台灣時間）\n{words}"), now)
        db.execute("UPDATE ml_windows SET decision=?,n=? WHERE key=?", (decision, n, window))
