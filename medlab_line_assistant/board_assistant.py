"""KNEO Pi 主程式。SQLite、LINE access token、NPU 與排程都放在板端。"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import sqlite3
import sys
import threading
import time
import uuid

from board_line_usb import HOST, UsbTls
from event_store import connect, local_time, now_ms
from med_chat import accept
from med_rules import Coverage, GRACE, check_windows, schema
from medcam_board import quiet_input
from medlab_stage1 import can_push, line_settings

ROOT = Path("/root/kneo-med-lab/live")
SESSION = re.compile(r"live_\d{8}_\d{6}_[a-f0-9]{6}")


def line_post(tag, token, method, payload, key):
    if method not in ("reply","push") or not token.isascii() or any(ch.isspace() for ch in token):
        raise ValueError("請檢查 LINE 帳號設定")
    data = json.dumps(payload,ensure_ascii=False).encode()
    head = [f"POST /v2/bot/message/{method} HTTP/1.1", f"Host: {HOST}",
            "Authorization: Bearer "+token,"Content-Type: application/json",
            f"Content-Length: {len(data)}","Connection: close"]
    if method=="push":
        head.append("X-Line-Retry-Key: "+key)
    net=UsbTls(tag)
    net.drive(net.session.do_handshake)
    pending=memoryview(("\r\n".join(head)+"\r\n\r\n").encode("ascii")+data)
    while pending:
        sent=net.drive(lambda:net.session.write(pending))
        if not sent:
            raise ConnectionError("傳送中斷")
        pending=pending[sent:]
    raw=bytearray()
    while b"\r\n\r\n" not in raw and len(raw)<32768:
        data=net.drive(lambda:net.session.read(2048))
        if not data:
            break
        raw.extend(data)
    header, sep, _ = raw.partition(b"\r\n\r\n")
    lines=header.split(b"\r\n")
    m=re.match(rb"HTTP/1\.[01] (\d{3})\b",lines[0])
    if not sep or not m:
        raise ConnectionError("HTTP 標頭不完整")
    return int(m[1]), any(s.lower().startswith(b"x-line-accepted-request-id:") for s in lines[1:])


def deliver_one(db, tag, settings, now, send=line_post):
    r=db.execute("""SELECT * FROM ml_outbox WHERE state='ready' AND due<=?
                    ORDER BY CASE method WHEN 'reply' THEN 0 ELSE 1 END,created,key LIMIT 1""",(now,)).fetchone()
    if r is None:
        return None
    method=r["method"]
    expired=now-r["created"] >= (52_000 if method=="reply" else 86_400_000)
    key=r["key"]
    if expired:
        state,info="expired","逾時"
    else:
        payload=json.loads(r["payload"])
        if method=="push":
            payload={"to":settings["LINE_TO"],"messages":[payload]}
        try:
            status,accepted=send(tag,settings["LINE_CHANNEL_ACCESS_TOKEN"],method,payload,r["retry"])
            info=f"HTTP {status}"
            if status==200 or method=="push" and status==409 and accepted:
                state="accepted"
            elif status>=500 or status in (408,429):
                state="ready"
            else:
                state="failed"
        except (OSError,ValueError,EOFError):
            state,info="ready","連線待重試"
    delay=min(120_000,2000 * (2**min(r["tries"],6)))
    with db:
        db.execute("""UPDATE ml_outbox SET state=?,info=?,tries=tries+1,due=?,
                   payload=CASE WHEN ?='ready' THEN payload ELSE '{}' END WHERE key=?""",
                   (state,info,now+delay,state,key))
    label="聊天回覆" if method=="reply" else ("重複取用" if key.startswith("second/") else "到期檢查")
    return {"time":local_time(now),"type":label,"status":info,"state":state}


def scheduler(stop, root, failures):
    with contextlib.closing(connect(root)) as db:
        while not stop.is_set():
            try:
                with db:
                    check_windows(db,now_ms())
                failures.clear()
            except sqlite3.Error:
                failures[:] = ["板端資料庫暫時忙碌，排程正在重試"]
            stop.wait(.5)


class Camera:
    def __init__(self, root, directory, kind, device):
        self.root,self.directory,self.kind,self.device=root,directory,kind,device
        self.lab=self.thread=None
        self.message="可先在手機設定藥罐。要測告警時，按「開啟攝影機」。"
        self.last_session=None

    def open(self):
        if self.lab is not None:
            return
        if not self.directory:
            self.message="找不到板端模型紀錄，仍可在手機設定和查詢。"
            return
        from board_events import Tracker
        class ObservedTracker(Tracker):
            def observe(self,patches,labels,db,stamp,tick):
                super().observe(patches,labels,db,stamp,tick)
                self.cover.sample(db,stamp,[v!="unknown" and st.stable is not None
                                            for v,st in zip(self.views,self.states)])
        os.chdir(self.directory)
        if str(self.directory) not in sys.path:
            sys.path.insert(0,str(self.directory))
        data=json.loads(Path("test_manifest.json").read_text())
        model=Path("bottle_cnn_730.nef" if self.kind=="npu" else "bottle_cnn.onnx")
        digest=hashlib.sha256(model.read_bytes()).hexdigest()
        if digest!=data["model_sha256"][self.kind]:
            raise ValueError("板上模型 SHA-256 未通過")
        stamp=local_time(now_ms())[:19].replace("-","").replace(":","").replace("T","_")
        name=f"live_{stamp}_{secrets.token_hex(3)}"
        self.lab=ObservedTracker(name,self.root,"bare",self.kind,digest)
        self.lab.cover=Coverage(name)
        self.thread=threading.Thread(target=self.lab.capture,args=(self.kind,self.device),daemon=True)
        self.thread.start()

    def stop(self):
        if self.lab is None:
            return
        lab=self.lab
        lab.stop.set()
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            self.message="相機尚在結束。請稍候再按一次。"
            return
        lab.cover.flush(lab.db)
        lab.finish("error" if lab.failure else "finished")
        self.last_session=lab.session
        self.lab=self.thread=None
        self.message="已保存這輪取放紀錄。LINE 查詢與到期檢查繼續運作。"

    def view(self):
        if self.lab is not None:
            if not self.lab.failure:
                return {**self.lab.snapshot(),"session":self.lab.session}
            return {"phase":"camera_error","note":self.lab.failure+"；可先結束本輪。LINE 仍可使用。",
                    "session":self.lab.session}
        return {"phase":"idle","note":self.message,"last_session":self.last_session}

    def demo_ready(self):
        lab=self.lab
        if lab is None:
            return False
        with lab.lock:
            stamp=now_ms()
            return (not lab.failure and lab.phase=="live" and lab.views==["present"]*3
                    and all(st.stable=="present" for st in lab.states)
                    and len(lab.cover.spans)==3
                    and all(0<=stamp-last<=2500 for _,last,_ in lab.cover.spans.values()))


def run(args):
    os.umask(0o077)
    tag=args.tag
    def emit(code,value=""):
        # A protocol record starts on a fresh line even if the tty last wrote only a carriage return.
        print("\n"+tag,code,value,flush=True)
    emit("BOOT","python")
    root=ROOT
    root.mkdir(parents=True,exist_ok=True)
    guard=(root/"line-service.lock").open("a")
    try:
        fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        raise ValueError("上一個 LINE 服務仍在執行。請關閉原終端，或等 USB 斷線逾時後重試。") from None
    # Read only the existing classroom settings. The token never leaves the board.
    emit("BOOT","settings")
    _,settings=line_settings()
    if not can_push(settings):
        raise ValueError("請核對上課用 .env 的 LINE_TO 與 LINE_CHANNEL_ACCESS_TOKEN。")
    model=Path(args.model) if args.model!="-" else None
    if model and not re.fullmatch(r"/root/kneo-med-lab/board_tests/[a-f0-9]{64}",str(model)):
        raise ValueError("板上模型路徑不正確")
    emit("BOOT","sqlite")
    db=connect(root)
    schema(db)
    camera=Camera(root,model,args.backend,args.device)
    stopping=threading.Event()
    issues=[]
    clock=threading.Thread(target=scheduler,args=(stopping,root,issues),daemon=True)
    with quiet_input():
        clock.start()
        lastop=None
        last_download=None
        emit("READY","LINE")
        try:
            while select.select([sys.stdin],[],[],90)[0]:
                wire=sys.stdin.readline()
                if not wire or wire.strip()==tag+" QUIT":
                    break
                if wire.strip()=="# "+tag+" PING":
                    emit("READY","LINE")
                    continue
                parts=wire.strip().split(" ",2)
                if len(parts)!=3 or parts[:2]!=[tag,"TICK"]:
                    continue
                try:
                    digest, encoded = parts[2].split(".",1)
                    raw = base64.b64decode(encoded,validate=True)
                    if digest != hashlib.sha256(raw).hexdigest():
                        raise ValueError("USB 校驗")
                    work=json.loads(raw)
                except (ValueError,UnicodeError):
                    emit("RETRY")
                    continue
                stamp=now_ms()
                command=work.get("op")
                note=None
                if command and command[1]!=lastop:
                    action,opid=command
                    if action=="OPEN":
                        try:
                            camera.open()
                        except Exception as exc:
                            camera.message="相機啟動失敗："+str(exc)
                    elif action=="STOP":
                        camera.stop()
                    elif camera.lab and action in ("EMPTY","ARM"):
                        camera.lab.action(action,opid)
                    lastop=opid
                event=work.get("event")
                if event:
                    with db:
                        accept(db,event,settings["LINE_TO"],stamp,camera.demo_ready())
                receipt=deliver_one(db,tag,settings,stamp)
                view=camera.view()
                state={"seq":work["seq"],"ack":event.get("webhookEventId") if event else None,
                       "camera":view,"delivery":receipt,"issues":issues[:]}
                if work.get("file"):
                    wanted,offset=work["file"]
                    if SESSION.fullmatch(wanted) and isinstance(offset,int) and offset>=0:
                        if last_download is None or last_download[0]!=wanted:
                            f=root/wanted/"report.json"
                            if f.is_file():
                                blob=f.read_bytes()
                                last_download=(wanted,blob,hashlib.sha256(blob).hexdigest())
                        if last_download and last_download[0]==wanted:
                            _,blob,digest=last_download
                            state["part"]=[wanted,offset,len(blob),digest,base64.b64encode(blob[offset:offset+2048]).decode()]
                emit("STATE",json.dumps(state,ensure_ascii=True,separators=(",",":")))
        finally:
            stopping.set()
            clock.join(3)
            camera.stop()
            db.close()
            guard.close()
            emit("BYE")


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("tag")
    p.add_argument("model")
    p.add_argument("backend",choices=("cpu","npu"))
    p.add_argument("device")
    args=p.parse_args()
    if not re.fullmatch(r"L[0-9a-f]{16}",args.tag) or not re.fullmatch(r"/dev/video\d+",args.device):
        sys.exit(2)
    try:
        run(args)
    except (ValueError,OSError,RuntimeError,sqlite3.Error) as exc:
        print("\n"+args.tag,"FAIL",str(exc),flush=True)
        sys.exit(1)
