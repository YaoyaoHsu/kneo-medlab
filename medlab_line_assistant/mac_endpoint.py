"""Only /callback is public. The browser preview uses its own loopback-only port."""
import base64
import contextlib
import getpass
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import threading
import time

PRIVATE=Path.home()/"Library"/"Application Support"/"KNEO Medlab"
LIMIT=1024*1024
def credential(folder=PRIVATE, replace=False):
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    path=folder/"webhook.secret"
    def clean(s):
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}",s):
            raise ValueError("Channel secret 格式有誤。請複製 Basic settings 的 Channel secret。")
        return s
    if path.exists() and not replace:
        return clean(path.read_text().strip()).encode()
    print("請在這個 Mac 終端機貼上課堂 LINE 頻道 Basic settings 的 Channel secret，再按 Enter。")
    val=clean(getpass.getpass("Channel secret（輸入時隱藏）：").strip())
    with tempfile.NamedTemporaryFile(mode="w",dir=folder,delete=False) as f:
        f.write(val)
    os.replace(f.name,path)
    return val.encode()


def short_event(e):
    if not isinstance(e,dict):
        return None
    source=e.get("source")
    eid=e.get("webhookEventId")
    reply=e.get("replyToken")
    if not (isinstance(source,dict) and source.get("type")=="user" and e.get("mode","active")=="active"
            and re.fullmatch(r"U[0-9A-Fa-f]{32}",str(source.get("userId","")))
            and isinstance(eid,str) and 0<len(eid)<=128 and isinstance(reply,str) and 0<len(reply)<=128):
        return None
    r={"source":{"type":"user","userId":source["userId"]},"type":e.get("type"),
       "webhookEventId":eid,"replyToken":reply}
    if isinstance(e.get("timestamp"),int) and e["timestamp"]>0:
        r["timestamp"]=e["timestamp"]
    if e.get("type")=="message" and isinstance(e.get("message"),dict) and e["message"].get("type")=="text":
        text=e["message"].get("text")
        if not isinstance(text,str):
            return None
        r["message"]={"type":"text","text":text if len(text.encode("utf-8"))<=640 else ""}
    elif e.get("type")=="postback" and isinstance(e.get("postback"),dict):
        data=e["postback"].get("data")
        if not isinstance(data,str) or len(data)>256:
            return None
        r["postback"]={"data":data}
    elif e.get("type")!="follow":
        return None
    return r


class Inbox:
    def __init__(self,folder):
        folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.path=folder/"inbox.sqlite3"
        with contextlib.closing(self.open()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS queue(
                seq INTEGER PRIMARY KEY,id TEXT UNIQUE,enqueued INTEGER, payload TEXT)""")

    def open(self):
        return sqlite3.connect(self.path,timeout=2)

    def add(self, events):
        stamp=int(time.time())
        with contextlib.closing(self.open()) as db, db:
            db.executemany("INSERT OR IGNORE INTO queue(id,enqueued,payload) VALUES(?,?,?)",
                           [(v["webhookEventId"],stamp,json.dumps(v,ensure_ascii=False)) for v in events])

    def first(self):
        with contextlib.closing(self.open()) as db, db:
            db.execute("DELETE FROM queue WHERE enqueued<?",(int(time.time())-52,))
            row=db.execute("SELECT payload FROM queue ORDER BY seq LIMIT 1").fetchone()
            return json.loads(row[0]) if row else None

    def ack(self,eid):
        with contextlib.closing(self.open()) as db, db:
            db.execute("DELETE FROM queue WHERE id=?",(eid,))


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def reply(self, code, data=b"", mime="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Frame-Options","DENY")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError,ConnectionResetError):
            self.wfile.write(data)
    def log_message(self,*args):
        pass


def webhook(secret,inbox,log=print):
    class Endpoint(Handler):
        def do_GET(self):
            self.reply(200,b"OK") if self.path=="/healthz" else self.reply(404)
        def do_POST(self):
            if self.path!="/callback":
                return self.reply(404)
            try:
                size=int(self.headers.get("Content-Length","-1"))
            except ValueError:
                return self.reply(400)
            if not 0<=size<=LIMIT:
                return self.reply(413)
            raw=self.rfile.read(size)
            given=self.headers.get("X-Line-Signature","")
            want=base64.b64encode(hmac.digest(secret,raw,"sha256"))
            if len(raw)!=size or not hmac.compare_digest(want,given.encode("utf-8")):
                if given:
                    log("LINE 簽章核對失敗。請比對同一頻道的 Channel secret。")
                return self.reply(403)
            try:
                body=json.loads(raw)
                events=body["events"]
                if not isinstance(events,list):
                    raise ValueError()
                filtered=[r for e in events if (r:=short_event(e)) is not None]
                if filtered:
                    inbox.add(filtered)
                elif not events:
                    log("LINE Webhook Verify 成功（已驗簽的空 events）")
            except (ValueError,KeyError,TypeError,UnicodeError):
                return self.reply(400)
            except sqlite3.Error:
                return self.reply(503)
            self.reply(200,b"OK")
    return Endpoint


class Preview:
    def __init__(self,backend):
        self.lock=threading.Lock()
        self.data={"phase":"starting","note":"連接板子中。"}
        self.backend=backend
        self.op=None
        self.receipt=""
    def snapshot(self):
        with self.lock:
            return {**self.data,"counts":self.data.get("counts",dict.fromkeys("ABC",0)),
                    "surface":"bare","backend":self.backend.upper(),"pending":self.op is not None,
                    "delivery":self.receipt}
    def take(self):
        with self.lock:
            return self.op
    def queue(self,op):
        valid={"OPEN":{"idle"},"EMPTY":{"empty","present"},"ARM":{"present"},
               "STOP":{"empty","present","live","sampling_empty","sampling_present","camera_error"}}
        with self.lock:
            if self.op or self.data["phase"] not in valid[op]:
                raise ValueError("請等板端狀態更新。")
            self.op=[op,secrets.token_hex(8)]
    def update(self,data,op,receipt):
        with self.lock:
            self.data=data
            if self.op==op:
                self.op=None
            if receipt:
                self.receipt=receipt


def local_ui(state,html):
    class Local(Handler):
        def do_GET(self):
            if self.headers.get("Host")!=self.server.local_host:
                return self.reply(403)
            if self.path=="/":
                return self.reply(200,html,"text/html; charset=utf-8")
            if self.path=="/state":
                return self.reply(200,json.dumps(state.snapshot()).encode(),"application/json")
            self.reply(404)
        def do_POST(self):
            host=self.server.local_host
            if (self.headers.get("Host")!=host or self.headers.get("Origin")!="http://"+host
                    or self.headers.get("X-Medlab")!="1"):
                return self.reply(403)
            cmds={"/open":"OPEN","/empty":"EMPTY","/arm":"ARM","/stop":"STOP"}
            if self.path not in cmds:
                return self.reply(404)
            try:
                state.queue(cmds[self.path])
            except ValueError as e:
                return self.reply(409,json.dumps({"error":str(e)}).encode(),"application/json")
            self.reply(202,b"{}","application/json")
    return Local
