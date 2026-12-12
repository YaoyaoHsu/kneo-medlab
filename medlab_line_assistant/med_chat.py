"""LINE 對話、版本化的設定、跨日查詢及分頁。"""
from datetime import date, timedelta
import re
import unicodedata

from med_rules import (SLOT, SLOTS, activate, current, day_of, fmt_time, local_time,
                       meta, midnight, occupy, period, put, start_demo, text_message)

MENU = ("今日", "近七天", "查日期", "我的設定", "展示 2 分鐘", "提醒紀錄")
PAGE = 5

def choices(message, labels):
    if isinstance(message, str):
        message = text_message(message)
    message["quickReply"] = {"items": [
        {"type": "action", "action": {"type": "message", "label": label, "text": label}}
        for label in labels]}
    return message


def context_text(config):
    return "\n".join(f"{SLOT[s]}　{v['name']}　{fmt_time(v['start_min'])}–{fmt_time(v['end_min'])}"
                     for s, v in config.items())


def draft_prompt(draft):
    if draft["step"] == "confirm":
        rows = [f"{SLOT[s]}　{val[0]}　{fmt_time(val[1])}–{fmt_time(val[2])}"
                for s, val in draft["rows"].items()]
        return choices("請核對藥罐設定（台灣時間）\n" + "\n".join(rows) +
                       "\n每罐每天在指定時段取用一次。", ("確認啟用", "修改 A", "修改 B", "修改 C", "取消"))
    slot = draft["todo"][0]
    if draft["step"] == "name":
        return choices(f"{SLOT[slot]} 的藥罐叫什麼名字？請輸入你想在紀錄中看到的名稱。",
                       ("取消",))
    return choices(f"{SLOT[slot]}「{draft['name']}」每天幾點要拿一次？\n可填 08:00–09:00，或只填 09:00 前。",
                   ("取消",))


def edit(draft, db, text, now):
    if draft["step"] == "confirm":
        if text in ("確認啟用", "確認"):
            if len(draft["rows"]) != 3:
                raise ValueError("請先填完三個瓶位。")
            activate(db, draft["rows"], draft["replace"], now)
            put(db, "draft", None)
            return choices("已啟用，每日時段採台灣時間。\n" + context_text(current(db)), MENU)
        match = re.fullmatch(r"修改\s*([ABC])", text, re.I)
        if match:
            draft.update(todo=[match[1].upper()], step="name")
    else:
        slot = draft["todo"][0]
        if draft["step"] == "name":
            lines = text.splitlines()
            name = (lines[0] if lines else "").strip()
            if not name or len(name) > 32 or len(lines) > 2 or any(unicodedata.category(c)[0]=="C" for c in name):
                raise ValueError("請填 1–32 字的名稱。可將時段放在第二行。")
            draft["name"], draft["step"] = name, "time"
            if len(lines) == 2:
                text = lines[1]
            else:
                put(db, "draft", draft)
                return draft_prompt(draft)
        if draft["step"] == "time":
            begin, end = period(text)
            draft["rows"][slot] = [draft["name"], begin, end]
            draft["todo"].pop(0)
            draft["step"] = "name" if draft["todo"] else "confirm"
    put(db, "draft", draft)
    return draft_prompt(draft)


def begin(db, slot=None, replace=False):
    cfg = current(db)
    rows = {s: [v["name"], v["start_min"], v["end_min"]] for s,v in cfg.items()}
    draft = {"rows": rows, "todo": [slot] if slot and len(cfg)==3 else list(SLOTS),
             "replace": [slot] if replace and slot else [], "step":"name"}
    put(db, "draft", draft)
    return draft_prompt(draft)


def dates(text):
    x = text.strip().replace("/", "-")
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:\s*(?:到|至|~|～|–|—|\s)\s*(\d{4}-\d{2}-\d{2}))?", x)
    if not m:
        raise ValueError("請填日期，例如 2026-12-08 到 2026-12-09。")
    try:
        a, b = date.fromisoformat(m[1]), date.fromisoformat(m[2] or m[1])
        if b < a or b == date.max or a.year < 1970:
            raise ValueError
    except ValueError:
        raise ValueError("請確認日期有效，並把較早的日期放在前面。") from None
    return a,b


def label(value, size="sm", bold=False, flex=None):
    o = {"type":"text", "text":str(value), "size":size,"wrap":True,
         "color":"#194E40" if bold else "#253D35", "weight":"bold" if bold else "regular"}
    if flex is not None:
        o["flex"] = flex
    return o


def row(*items):
    return {"type":"box","layout":"horizontal","spacing":"sm","contents":list(items)}


def button(title, data):
    return {"type":"button","style":"link","height":"sm","action":{"type":"postback","label":title,"data":data}}


JOIN = """ FROM bottle_events e LEFT JOIN ml_versions v ON v.slot=e.slot AND v.since<=e.frame_ms
           AND (v.until IS NULL OR e.frame_ms<v.until)
           WHERE e.kind='pickup' AND e.frame_ms>=? AND e.frame_ms<? AND e.id<=? """

def card(db, a, b, view="events", offset=0, ceiling=None):
    if ceiling is None:
        ceiling = db.execute("SELECT coalesce(max(id),0) FROM bottle_events").fetchone()[0]
    params = (midnight(a),midnight(b+timedelta(days=1)),ceiling)
    parts = [label("藥罐取用紀錄","xl",True),label(f"{a} 至 {b}（台灣時間）")]
    agg = db.execute("SELECT e.slot,count(*)" + JOIN + "GROUP BY e.slot",params).fetchall()
    totals = {**dict.fromkeys(SLOTS,0), **dict(agg)}
    configs = {}
    for v in db.execute("SELECT slot,name FROM ml_versions WHERE since<? ORDER BY since,id",(params[1],)):
        configs[v["slot"]] = v["name"]
    parts.append(row(*(label(SLOT[s],bold=True,flex=1) for s in SLOTS)))
    parts.append(row(*(label(configs.get(s,"未命名"),flex=1) for s in SLOTS)))
    parts.append(row(*(label(f"{totals[s]} 次",bold=True,flex=1) for s in SLOTS)))
    parts.append({"type":"separator","margin":"md"})
    if view == "events":
        parts.append(label("逐筆取走明細","md",True))
        rows = db.execute("SELECT e.frame_ms,e.slot,v.name,v.start_min,v.end_min"+JOIN+
                          "ORDER BY e.frame_ms DESC,e.id DESC LIMIT ? OFFSET ?",(*params,PAGE+1,offset)).fetchall()
        for r in rows[:PAGE]:
            stamp = local_time(r["frame_ms"])
            minute = int(stamp[11:13])*60 + int(stamp[14:16])
            state = ("設定前" if r["name"] is None else
                     "時段內" if r["start_min"] <= minute < r["end_min"] else "時段外")
            parts.append(row(label(stamp[:16].replace("T","\n"),flex=5),
                             label(SLOT[r["slot"]]+"\n"+(r["name"] or "未命名"),flex=5),label(state,flex=3)))
    else:
        parts.append(label("依當時的藥罐統計","md",True))
        rows = db.execute("""SELECT e.slot,coalesce(v.bottle,'before') bid,
                     v.name,count(*) n, max(e.frame_ms) latest""" + JOIN +
                     "GROUP BY e.slot,bid ORDER BY e.slot,latest DESC,bid LIMIT ? OFFSET ?",
                     (*params,PAGE+1,offset)).fetchall()
        for r in rows[:PAGE]:
            parts.append(row(label(SLOT[r["slot"]],flex=2),label(r["name"] or "設定前（未命名）",flex=5),
                             label(f"{r['n']} 次",flex=2)))
    if not rows:
        parts.append(label("這個區間沒有取走紀錄。"))
    def target(mode, start=0, limit=ceiling):
        return f"Q|{a}|{b}|{mode}|{start}|{limit}"
    buttons = [button("更新紀錄",target("events",0,-1)),
               button("依藥罐統計" if view=="events" else "逐筆明細",
                      target("bottles" if view=="events" else "events"))]
    if offset:
        buttons.append(button("上一頁", target(view,max(0,offset-PAGE))))
    if len(rows)>PAGE:
        buttons.append(button("更多明細",target(view,offset+PAGE)))
    bubble = {"type":"bubble","size":"mega",
              "body":{"type":"box","layout":"vertical","spacing":"sm","contents":parts},
              "footer":{"type":"box","layout":"vertical","contents":buttons}}
    return choices({"type":"flex","altText":f"藥罐取用紀錄 {a} 至 {b}，共 {sum(totals.values())} 次",
                    "contents":bubble}, MENU)


def demo_or_alerts(db, demo):
    if demo:
        last = db.execute("SELECT max(lo) FROM ml_windows WHERE demo=1").fetchone()[0]
        if last is None:
            return "這台板子還沒有展示時段。"
        rows = db.execute("""SELECT w.*,v.name,v.since FROM ml_windows w JOIN ml_versions v ON v.id=w.version
                              WHERE demo=1 AND lo=? ORDER BY slot""",(last,))
    else:
        rows = db.execute("""SELECT w.*,v.name,v.since FROM ml_windows w JOIN ml_versions v ON v.id=w.version
                             WHERE second_ms IS NOT NULL OR decision IN ('missed','incomplete')
                             ORDER BY hi DESC,slot LIMIT 9""")
    parts = ["最近一輪展示（台灣時間）" if demo else "最近的取用提醒（台灣時間）"]
    for r in rows:
        n=r["n"]
        if n is None:
            n=db.execute("""SELECT count(*) FROM bottle_events WHERE slot=? AND kind='pickup'
                            AND frame_ms>=? AND frame_ms<?""",
                         (r["slot"],max(r["lo"],r["since"]),r["hi"])).fetchone()[0]
        state={"taken":"有取用","missed":"到期未取","incomplete":"監測不完整","changed":"已修改設定",
               None:"進行中"}[r["decision"]]
        if r["second_ms"]:
            state += "、重複取用"
        parts.append(f"{'【展示】' if r['demo'] else ''}{local_time(r['lo'])[5:16].replace('T',' ')}–"
                     f"{local_time(r['hi'])[11:19]}　{SLOT[r['slot']]} {r['name']}　{n} 次（{state}）")
    return "\n".join(parts) if len(parts)>1 else "目前沒有取用提醒紀錄。"


def respond(db, text, now, camera_live, follow=False, postback=False):
    today = day_of(now)
    text = text.strip()
    draft = meta(db,"draft")
    if postback:
        args = text.split("|")
        if len(args)!=6 or args[0]!="Q" or args[3] not in ("events","bottles"):
            raise ValueError("請重新輸入「今日」以更新表格。")
        a,b=dates(args[1]+" 到 "+args[2])
        offset,ceiling=int(args[4]),int(args[5])
        if not (0<=offset<=2**31-1 and -1<=ceiling<=2**63-1):
            raise ValueError("請重新查詢日期。")
        return card(db,a,b,args[3],offset,None if ceiling==-1 else ceiling)
    if follow:
        if not current(db):
            return draft_prompt(draft) if draft else begin(db)
        return choices("歡迎回來。\n"+context_text(current(db)),MENU)
    if text=="取消":
        put(db,"draft",None)
        return choices("已結束這次輸入。",MENU)
    if text in ("設定","設定我的三個藥罐","我的設定","重新設定"):
        if draft and text!="重新設定":
            return draft_prompt(draft)
        cfg=current(db)
        if cfg and text!="重新設定":
            return choices(context_text(cfg)+"\n修改名稱或時段，請選「修改」。換成另一罐請輸入「換罐 B」等指令，會分開統計。",
                           ("修改 A","修改 B","修改 C","重新設定","今日"))
        return begin(db)
    if text in ("今日","今天","今日紀錄","近七天","近七日"):
        return card(db,today-timedelta(days=6) if text.startswith("近") else today,today)
    if text=="查日期" or text.startswith("查日期 "):
        if text=="查日期":
            return choices("請輸入起日與迄日，例如 2026-12-08 到 2026-12-09。兩天都會計入。",("今日","近七天"))
        text=text[4:].strip()
    if re.match(r"^\d{4}[-/]",text):
        a,b=dates(text)
        return card(db,a,b)
    if text in ("展示結果","提醒紀錄"):
        return choices(demo_or_alerts(db,text=="展示結果"),MENU)
    if text.replace(" ","") in ("展示30秒","展示2分鐘"):
        return choices(start_demo(db,now,30 if "30" in text else 120,camera_live),("展示結果","今日","提醒紀錄"))
    if draft:
        return edit(draft,db,text,now)
    m=re.fullmatch(r"(修改|換罐)\s*([ABC])",text,re.I)
    if m:
        return begin(db,m[2].upper(),m[1]=="換罐")
    if not current(db):
        return begin(db)
    return choices("可查「今日」「近七天」或「查日期」。要查看或修改藥罐，請輸入「我的設定」。",MENU)


def accept(db, event, owner, now, camera_live):
    # The Mac has checked LINE's signature over the original bytes. Only one private chat is authorized.
    if (event.get("source",{}).get("type")!="user" or event["source"].get("userId")!=owner or
            event.get("mode","active")!="active"):
        return
    event_id=event.get("webhookEventId")
    reply=event.get("replyToken")
    if not event_id or not reply:
        return
    if not db.execute("INSERT OR IGNORE INTO ml_seen VALUES(?,?)",(event_id,now)).rowcount:
        return
    kind=event.get("type")
    if kind=="follow":
        text=""
    elif kind=="message" and event.get("message",{}).get("type")=="text":
        text=event["message"].get("text","")
    elif kind=="postback":
        text=event.get("postback",{}).get("data","")
    else:
        return
    sent=event.get("timestamp")
    if isinstance(sent,int) and sent < meta(db,"latest_message_time",0) and kind!="postback":
        message=text_message("這則訊息比目前的對話晚送達。請重新傳送，會接續最新的設定。")
    else:
        if isinstance(sent,int) and kind!="postback":
            put(db,"latest_message_time",sent)
        try:
            message=respond(db,text,now,camera_live,follow=kind=="follow",postback=kind=="postback")
        except ValueError as exc:
            message=text_message(str(exc))
    occupy(db,"reply/"+event_id,{"replyToken":reply,"messages":[message]},now,"reply")
