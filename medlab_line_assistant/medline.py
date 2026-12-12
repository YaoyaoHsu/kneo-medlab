#!/usr/bin/env python3
"""Mac 端：本機監測頁、課堂 LINE webhook 與 USB 串接。"""
import argparse
import base64
import contextlib
from datetime import datetime
import getpass
import hashlib
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
import zipfile

from mac_endpoint import PRIVATE, Inbox, Preview, credential, local_ui, webhook

HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
LIVE=ROOT/"medlab_live_events"
TEST=ROOT/"medlab_board_test"
SHARED=("event_store.py","event_state.py","board_events.py","medcam_board.py","medlab_stage1.py","board_line_usb.py")
NEW=("med_rules.py","med_chat.py","board_assistant.py","start_line.sh")
PORT=8787
SERIAL_PREFIX=re.compile(r"(?:[\r\t ]|\x1b\[[0-?]*[ -/]*[@-~])*")
BOOT_STAGES={"shell":"板端 shell 已執行啟動命令","python":"板端 Python 已載入",
             "settings":"正在讀取板上的課堂 LINE 設定","sqlite":"正在開啟取用紀錄 SQLite"}


def bundle():
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w") as z:
        for folder,names in ((HERE,NEW),(LIVE,SHARED)):
            for n in names:
                z.writestr(zipfile.ZipInfo(n), (folder/n).read_bytes(),compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def ngrok(action):
    exe=shutil.which("ngrok")
    if not exe:
        for p in (Path.home()/"bin/ngrok",Path("/opt/homebrew/bin/ngrok"),Path("/usr/local/bin/ngrok")):
            if os.access(p,os.X_OK):
                exe=str(p)
                break
    if not exe:
        brew=shutil.which("brew")
        if not brew:
            raise ValueError("這台 Mac 還沒有 ngrok。請從 https://ngrok.com/download/mac-os 安裝後再執行 tunnel。")
        if input("這台 Mac 還沒有 ngrok。用 Homebrew 安裝嗎？[y/Enter 略過] ").lower() not in ("y","yes"):
            raise ValueError("安裝 ngrok 後再執行 tunnel。")
        subprocess.run([brew,"install","ngrok"],check=True)
        exe=shutil.which("ngrok") or str(Path(brew).parent/"ngrok")
    def auth():
        print("請從 https://dashboard.ngrok.com/get-started/your-authtoken 複製 ngrok authtoken。")
        token=getpass.getpass("ngrok authtoken（輸入時隱藏）：").strip()
        if not token or any(c.isspace() for c in token):
            raise ValueError("ngrok authtoken 是一段連續字元。")
        # Do not echo the token or copy ngrok's raw config into the project.
        if subprocess.run([exe,"config","add-authtoken",token],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
            raise ValueError("ngrok 無法儲存 authtoken，請檢查安裝及帳戶。")
    if action=="ngrok-token":
        auth()
        return
    for attempt in range(2):
        cmd=[exe,"http",f"http://127.0.0.1:{PORT}","--inspect=false","--log=stdout","--log-format=json"]
        print(f"正在開啟給 LINE 的 HTTPS 隧道（本機埠 {PORT}）。",flush=True)
        p=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        auth_needed=False
        link=False
        errors=set()
        try:
            for line in p.stdout:
                try:
                    obj=json.loads(line)
                except ValueError:
                    obj={}
                url=obj.get("url","") if isinstance(obj,dict) else ""
                if isinstance(url,str) and url.startswith("https://") and not link:
                    link=True
                    print("\n請貼到 LINE Developers 的 Webhook URL：\n"+url.rstrip("/")+"/callback\n隧道運作中，請保持這個終端機開著。",flush=True)
                for err in re.findall(r"ERR_NGROK_\d+",line):
                    if err not in errors:
                        print("ngrok："+err,flush=True)
                    errors.add(err)
                if re.search(r"ERR_NGROK_(?:4018|105|107)\b|authtoken.*(?:invalid|required)|authentication failed",line,re.I):
                    auth_needed=True
            code=p.wait()
        finally:
            if p.poll() is None:
                p.terminate()
                p.wait(timeout=6)
            p.stdout.close()
        if code==0:
            return
        if auth_needed and attempt==0:
            auth()
            continue
        raise ValueError("ngrok 隧道未開啟。可執行 ngrok http http://127.0.0.1:8787 --inspect=false 查看診斷，再將 HTTPS Forwarding 網址加上 /callback。")


@contextlib.contextmanager
def serve(handler,port=0):
    with ThreadingHTTPServer(("127.0.0.1",port),handler) as server:
        server.local_host="127.0.0.1:"+str(server.server_address[1])
        thread=threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.12},daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)


def record(line,tag):
    prefix,found,message=line.partition(tag+" ")
    if not found or (prefix and SERIAL_PREFIX.fullmatch(prefix) is None):
        return "", ""
    kind,_,value=message.partition(" ")
    return kind,value


def wait_ready(console,tag,log=print,limit=45,probe_every=6):
    end=time.monotonic()+limit
    next_probe=time.monotonic()+probe_every
    stage="尚未收到板端 shell 的啟動確認"
    error=""
    while time.monotonic()<end:
        try:
            line=console.readline(min(next_probe,end))
        except TimeoutError:
            if time.monotonic()>=end:
                break
            # An active service replays READY. At a shell prompt this is a harmless comment.
            console.send(("# "+tag+" PING\r").encode("ascii"))
            next_probe=time.monotonic()+probe_every
            continue
        kind,value=record(line,tag)
        if kind=="READY" and value=="LINE":
            return
        if kind=="BOOT" and value in BOOT_STAGES:
            stage=BOOT_STAGES[value]
            log("啟動進度　"+stage)
        elif kind=="FAIL":
            raise RuntimeError(f"板端啟動失敗（{stage}）。{value}")
        elif kind=="EXIT" and value.isdecimal():
            raise RuntimeError(f"板端程式已結束（返回碼 {value}，{stage}）。"+error)
        elif not kind:
            # Use only a known error type, never raw terminal output or .env content.
            missing=re.match(r"ModuleNotFoundError: No module named '([\w.]+)'\s*$",line)
            exc=re.match(r"^(?:sqlite3\.)?(ImportError|SyntaxError|PermissionError|OperationalError|OSError|RuntimeError):",line)
            if missing:
                error="Python 缺少模組 "+missing[1]+"。"
            elif exc:
                error="Python 錯誤類型 "+exc[1]+"。"
    raise TimeoutError(f"等候板端 READY 逾時（{stage}）。"+error) from None


def received(console,tag,expected,limit=60):
    deadline=time.monotonic()+limit
    net=None
    failed=False
    try:
        while True:
            line=console.readline(deadline)
            kind,value=record(line,tag)
            if kind in ("FAIL","EXIT"):
                raise RuntimeError("板端服務："+value)
            if kind=="RETRY":
                raise ValueError("USB 封包請求重送")
            if kind==expected:
                return value
            if kind=="OUT" and not failed:
                try:
                    if net is None:
                        net=socket.create_connection(("api.line.me",443),timeout=5)
                    net.sendall(base64.b64decode(value,validate=True))
                except (OSError,ValueError):
                    failed=True
            elif kind=="NEED":
                block=b""
                if net and not failed:
                    try:
                        block=net.recv(768)
                    except OSError:
                        failed=True
                packet=base64.b64encode(block) if block else b"EOF"
                console.send(tag.encode()+b" IN "+packet+b"\r",frame=True)
    finally:
        if net:
            net.close()


def tick(console,tag,work):
    body=json.dumps(work,ensure_ascii=False,separators=(",",":")).encode()
    wire=(tag+" TICK "+hashlib.sha256(body).hexdigest()+".").encode()+base64.b64encode(body)+b"\r"
    if len(wire)>3800:
        raise ValueError("USB 請求超出序列埠單行上限")
    for attempt in range(3):
        console.send(wire,frame=True)
        try:
            msg=json.loads(received(console,tag,"STATE",45))
            if msg["seq"]==work["seq"]:
                return msg
        except (ValueError,TimeoutError):
            if attempt==2:
                raise
    raise ConnectionError("USB 回覆編號不同，請重新連接")


class Reports:
    """After STOP, fetch the board's immutable report. Check size and digest before committing."""
    def __init__(self,live):
        self.live=live
        self.got=set()
        self.name=None
        self.data=bytearray()

    def request(self):
        return [self.name,len(self.data)] if self.name else None

    def consume(self,msg):
        name=msg["camera"].get("last_session")
        if name and name not in self.got and self.name is None:
            self.name=name
            self.data.clear()
        if not msg.get("part"):
            return
        sid,off,size,digest,encoded=msg["part"]
        if sid!=self.name or off!=len(self.data):
            return
        self.data.extend(base64.b64decode(encoded,validate=True))
        if len(self.data)<size:
            return
        if len(self.data)!=size or hashlib.sha256(self.data).hexdigest()!=digest:
            self.data.clear()
            return
        result=json.loads(self.data)
        if result["id"]!=sid or not re.fullmatch(self.live.SESSION,sid):
            raise ValueError("匯出的實驗識別碼有誤")
        self.live.write_report(self.live.EVIDENCE/sid,result)
        self.got.add(sid)
        self.name=None
        self.data.clear()


def start(args):
    if not (LIVE/"live_events.py").is_file() or not (TEST/"run_board.py").is_file():
        raise ValueError("請將本包解壓到 ~/KNEO/medlab，讓它和已完成的 medlab_live_events、medlab_board_test 並排。")
    sys.path.extend([str(LIVE),str(TEST)])
    import live_events as live
    import run_board
    import mac_medlab_usb as usb
    from medcam_clock import confirm_clock,board_epoch
    port=usb.select_port(args.port)
    secret=credential()
    inbox=Inbox(PRIVATE)
    preview=Preview(args.backend)
    def log(msg):
        print(msg,flush=True)
    try:
        model,_=live.measured_model()
    except ValueError:
        model="-"
        log("目前找不到模型紀錄，可先做 LINE 設定與歷史查詢。")
    with usb.open_console(port) as console:
        log("Mac USB　"+port)
        console.confirm_root()
        confirm_clock(console)
        if abs(time.time()-board_epoch(console))>120:
            raise ValueError("板端與 Mac 時間差超過兩分鐘，請重啟並在校時詢問按 y，才能依時段判斷。")
        payload=bundle()
        log("正在把 LINE 服務傳到板子，既有模型與取用資料可直接沿用。")
        directory=run_board.send_bundle(console,payload,log)
        tag="L"+secrets.token_hex(8)
        cmd=shlex.join(["sh",directory+"/start_line.sh",tag,model,args.backend,args.device])
        with serve(webhook(secret,inbox,log),PORT),serve(local_ui(preview,(HERE/"line_monitor.html").read_bytes())) as dashboard:
            log("啟動板端 LINE 服務，等候 READY…")
            console.send(cmd.encode("ascii")+b"\r")
            started=False
            try:
                wait_ready(console,tag,log)
                started=True
                url="http://"+dashboard.local_host
                log("LINE 服務已就緒。公開隧道只接 127.0.0.1:8787/callback。")
                log("Mac 取景頁　"+url+"　（此頁只在本機開啟）")
                log("保持終端機運作。用另一個 Mac 終端機執行 python3 medline.py tunnel。")
                if not args.no_browser:
                    threading.Thread(target=webbrowser.open,args=(url,),daemon=True).start()
                events_log=live.EVIDENCE/("line_"+datetime.now(live.TAIPEI).strftime("%Y%m%d_%H%M%S")+"_"+secrets.token_hex(2)+".jsonl")
                events_log.parent.mkdir(exist_ok=True,parents=True)
                reports=Reports(live)
                seq=0
                last_issue=None
                while True:
                    seq+=1
                    op=preview.take()
                    msg=tick(console,tag,{"seq":seq,"op":op,"event":inbox.first(),"file":reports.request()})
                    if msg["ack"]:
                        inbox.ack(msg["ack"])
                    rec=msg["delivery"]
                    notice=""
                    if rec:
                        notice=f"{rec['time'][11:19]}　{rec['type']}　{rec['status']}"
                        log(notice)
                        with events_log.open("a",encoding="utf-8") as f:
                            f.write(json.dumps(rec,ensure_ascii=False)+"\n")
                    if msg.get("issues") and msg["issues"]!=last_issue:
                        log("、".join(msg["issues"]))
                    last_issue=msg.get("issues")
                    reports.consume(msg)
                    preview.update(msg["camera"],op,notice)
                    time.sleep(.15 if msg["camera"]["phase"]!="idle" else .3)
            except KeyboardInterrupt:
                log("正在結束服務；板端已寫入的事件和設定會保留。")
            finally:
                if started:
                    try:
                        console.send((tag+" QUIT\r").encode())
                        received(console,tag,"BYE",14)
                    except (OSError,ValueError,RuntimeError):
                        # An interrupted TLS exchange may have consumed QUIT as its pending input.
                        with contextlib.suppress(OSError):
                            console.send(b"\x03")
                else:
                    with contextlib.suppress(OSError):
                        console.send(b"\x03")


def main():
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",choices=("start","tunnel","ngrok-token","secret"),nargs="?",default="start")
    p.add_argument("--port")
    p.add_argument("--device",default="/dev/video10")
    p.add_argument("--backend",choices=("cpu","npu"),default="npu")
    p.add_argument("--no-browser",action="store_true")
    a=p.parse_args()
    if not re.fullmatch(r"/dev/video[0-9]+",a.device):
        p.error("攝影機名稱需要是 /dev/video 加編號")
    if a.command in ("tunnel","ngrok-token"):
        ngrok(a.command)
    elif a.command=="secret":
        credential(replace=True)
        print("已儲存。若服務正在執行，請重新啟動。")
    else:
        start(a)


if __name__=="__main__":
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGHUP,interrupt)
    signal.signal(signal.SIGTERM,interrupt)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("已結束。")
    except (OSError,ValueError,RuntimeError,EOFError,subprocess.SubprocessError) as exc:
        sys.exit(f"未完成：{exc}")
