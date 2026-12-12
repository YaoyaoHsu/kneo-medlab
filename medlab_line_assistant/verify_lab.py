"""離線驗收。所有測試使用暫存 SQLite；不連 LINE 或攝影機。"""
import base64
import contextlib
from datetime import date, datetime
import hmac
import http.client
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

HERE=Path(__file__).resolve().parent
# Same relative layout as the user's installed experiment; 'live' is the development checkout.
sys.path.extend(str(p) for p in (HERE.parent/"medlab_live_events",HERE.parent/"live"))
from event_store import connect, TAIPEI
from med_chat import accept, card, respond
from med_rules import Coverage, GRACE, activate, check_windows, current, meta, period, schema
from board_assistant import deliver_one
from mac_endpoint import Inbox, Preview, local_ui, webhook
from medline import record, serve, wait_ready

DAY=date(2026,12,9)
OWNER="U"+"1"*32
def clock(text):
    return int(datetime.fromisoformat("2026-12-09T"+text).replace(tzinfo=TAIPEI).timestamp()*1000)

class Lab(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.db=connect(self.root)
        self.addCleanup(self.db.close)
        schema(self.db)
        self.db.execute("INSERT INTO capture_sessions(id,backend,surface,model_sha256,opened_ms) VALUES('test','npu','bare','test',?)",(clock("07:00"),))
        self.n=0
    def chat(self,text,t=None):
        self.n+=1
        return respond(self.db,text,t or clock("07:00")+self.n,True)
    def setup_user(self):
        for text in ("設定","測試用甲","08:00–09:00","測試用乙\n08:00-09:00","測試用丙","08:00–09:00","確認啟用"):
            self.chat(text)
    def add(self,s,t,kind="pickup"):
        self.db.execute("INSERT INTO bottle_events(session_id,slot,kind,frame_ms) VALUES('test',?,?,?)",(s,kind,clock(t)))
    def pushes(self):
        return [json.loads(v[0])["text"] for v in self.db.execute("SELECT payload FROM ml_outbox WHERE method='push' ORDER BY key")]
    def test_ready_after_bash_control_characters(self):
        tag="L"+"a"*16
        raw="\x1b[?2004l\r"+tag+" READY LINE"
        self.assertFalse(raw.startswith(tag+" "))
        self.assertEqual(record(raw,tag),("READY","LINE"))
        self.assertEqual(record("root# echo "+tag+" READY LINE",tag),("",""))
        self.assertEqual(record("# "+tag+" PING",tag),("",""))
        wait_ready(Mock(readline=Mock(side_effect=["echo "+tag+" READY LINE",raw])),tag)
    def test_lost_ready_is_requested_again(self):
        tag="L"+"b"*16
        conn=Mock()
        conn.readline.side_effect=[tag+" BOOT shell",TimeoutError(),tag+" READY LINE"]
        progress=[]
        wait_ready(conn,tag,progress.append)
        conn.send.assert_called_once_with(("# "+tag+" PING\r").encode())
        self.assertIn("shell",progress[0])
    def test_boot_failure_identifies_stage(self):
        tag="L"+"c"*16
        conn=Mock()
        conn.readline.side_effect=[tag+" BOOT shell","ModuleNotFoundError: No module named 'offline_dep'",
                                   tag+" EXIT 1"]
        with self.assertRaisesRegex(RuntimeError,r"返回碼 1.*offline_dep"):
            wait_ready(conn,tag,lambda _:None)
    def test_onboarding_invalid_and_confirmation(self):
        self.chat("hello"); self.chat("自填名稱")
        with self.assertRaises(ValueError):self.chat("09:70")
        self.assertEqual(meta(self.db,"draft")["step"],"time")
        self.chat("09:00 前");self.chat("第二罐\n10:30–12:00");self.chat("第三罐");self.chat("20:00 前")
        self.assertEqual(current(self.db),{})
        self.chat("修改 B");self.chat("修正名");self.chat("11:00-12:00");self.chat("確認啟用")
        self.assertEqual(current(self.db)["B"]["name"],"修正名")
        self.assertEqual(current(self.db)["A"]["start_min"],0)
        self.assertEqual(period("23:10–24:00"),(1390,1440))
        for bad in ("24:00-24:30","23:00–01:00","09:99","09:30-09:30"):
            with self.assertRaises(ValueError):period(bad)
    def test_regular_duplicate_missed_and_boundaries(self):
        self.setup_user()
        self.db.execute("INSERT INTO ml_coverage(session,slot,lo,hi) VALUES('test','C',?,?)",(clock("07:59:58"),clock("09:00:03")))
        for s,t in (("A","07:59:59"),("A","08:00"),("B","08:59:59"),("A","08:05"),("A","08:06"),("C","09:00")):self.add(s,t)
        self.add("A","08:02","return")
        check_windows(self.db,clock("08:05:01"));self.assertEqual(len(self.pushes()),1)
        for _ in range(3):check_windows(self.db,clock("09:00")+GRACE)
        self.assertEqual(len(self.pushes()),2)
        self.assertTrue(any("到期未取" in x and "測試用丙" in x for x in self.pushes()))
        self.assertTrue(any("第 2 次" in x and "08:05:00" in x for x in self.pushes()))
        self.assertEqual([(r["slot"],r["n"]) for r in self.db.execute("SELECT * FROM ml_windows ORDER BY slot")],[("A",3),("B",1),("C",0)])
    def test_blind_gap_is_not_a_missed_alert(self):
        self.setup_user()
        cov=Coverage("test")
        for t in (clock("08:00"),clock("08:00:01"),clock("08:00:02"),clock("08:59:59"),clock("09:00:00")):
            cov.sample(self.db,t,[True,False,True])
        cov.flush(self.db)
        check_windows(self.db,clock("09:00")+GRACE)
        self.assertEqual(sum("監測不完整" in x for x in self.pushes()),3)
        self.assertFalse(any("到期未取" in x for x in self.pushes()))
    def test_first_enable_midwindow_incomplete(self):
        activate(self.db,{"A":["中途",480,540]},[],clock("08:20"))
        self.db.execute("INSERT INTO ml_coverage(session,slot,lo,hi) VALUES('test','A',?,?)",(clock("07:59"),clock("09:01")))
        check_windows(self.db,clock("09:01"))
        self.assertIn("監測不完整",self.pushes()[0])
    def test_real_history_range_pagination_rename_swap(self):
        self.add("A","06:00");self.setup_user();self.add("A","08:01");self.add("A","08:02","return")
        self.chat("修改 A",clock("08:10"));self.chat("新標示",clock("08:10"));self.chat("08:00–09:00",clock("08:10"));self.chat("確認",clock("08:10"))
        self.add("A","08:20")
        self.chat("換罐 A",clock("09:10"));self.chat("另一罐",clock("09:10"));self.chat("09:00–10:00",clock("09:10"));self.chat("確認",clock("09:10"))
        for t in ("09:15","09:16","09:17","09:18"):self.add("A",t)
        v=card(self.db,DAY,DAY)
        raw=json.dumps(v,ensure_ascii=False)
        self.assertIn("共 7 次",raw);self.assertIn("0 次",raw);self.assertIn("更多明細",raw)
        more=next(x["action"]["data"] for x in v["contents"]["footer"]["contents"] if x["action"]["label"]=="更多明細")
        self.add("B","10:00")
        page=respond(self.db,more,clock("10:05"),True,postback=True)
        txt=json.dumps(page,ensure_ascii=False)
        self.assertIn("共 7 次",txt);self.assertIn("設定前",txt);self.assertIn("測試用甲",txt)
        ranks=json.dumps(card(self.db,DAY,DAY,view="bottles"),ensure_ascii=False)
        self.assertIn("另一罐",ranks);self.assertIn("4 次",ranks);self.assertIn("2 次",ranks)
        self.assertIn("共 8 次",self.chat("2026-12-08 到 2026-12-09")["altText"])
    def test_demo_and_restart_dedup(self):
        self.setup_user()
        r=respond(self.db,"展示 30 秒",clock("07:50"),False)
        self.assertIn("開始監測",r["text"])
        r=self.chat("展示 30 秒",clock("07:50"));self.assertIn("【展示】",r["text"])
        self.add("A","07:50:01");self.add("A","07:50:04","return");self.add("A","07:50:10");self.add("B","07:50:12")
        self.db.execute("INSERT INTO ml_coverage(session,slot,lo,hi) VALUES('test','C',?,?)",(clock("07:49:59"),clock("07:50:32")))
        check_windows(self.db,clock("07:50:15"));self.db.commit()
        with contextlib.closing(connect(self.root)) as other, other:
            check_windows(other,clock("07:50:35"));check_windows(other,clock("07:50:36"))
        self.assertEqual(len(self.pushes()),2);self.assertTrue(all("【展示】" in x for x in self.pushes()))
        self.assertIn("2 次",self.chat("展示結果")["text"])
    def test_range_uses_both_local_days_and_excludes_next_midnight(self):
        for wall in ("2026-12-07T23:59:59","2026-12-08T00:00:00","2026-12-08T23:59:59",
                     "2026-12-09T00:00:00","2026-12-09T23:59:59","2026-12-10T00:00:00"):
            stamp=int(datetime.fromisoformat(wall).replace(tzinfo=TAIPEI).timestamp()*1000)
            self.db.execute("INSERT INTO bottle_events(session_id,slot,kind,frame_ms) VALUES('test','B','pickup',?)",(stamp,))
        answer=self.chat("2026-12-08 到 2026-12-09")
        self.assertIn("共 4 次",answer["altText"])
        self.assertIn("共 2 次",self.chat("2026-12-09")["altText"])
    def test_delayed_message_cannot_cancel_a_newer_draft(self):
        def inbound(eid,sent,text):
            ev={"type":"message","source":{"type":"user","userId":OWNER},"webhookEventId":eid,
                "replyToken":"local-only","timestamp":sent,"message":{"type":"text","text":text}}
            accept(self.db,ev,OWNER,clock("07:01"),False)
        inbound("new",500,"設定")
        inbound("older",400,"取消")
        self.assertEqual(meta(self.db,"draft")["todo"],list("ABC"))
        self.assertIn("晚送達",self.db.execute("SELECT payload FROM ml_outbox WHERE key='reply/older'").fetchone()[0])
    def test_verify_webhook_and_public_route_isolation(self):
        key=b"local-synthetic-signing-key"
        end=Inbox(self.root)
        good={"type":"message","source":{"type":"user","userId":OWNER},"message":{"type":"text","text":"設定"},
              "webhookEventId":"q01","replyToken":"unit-test-token"}
        with serve(webhook(key,end,lambda x:None)) as svc:
            client=http.client.HTTPConnection(*svc.server_address)
            def post(path,data,signed=True):
                binary=json.dumps(data,ensure_ascii=False).encode()
                sig=base64.b64encode(hmac.digest(key,binary,"sha256")).decode()
                client.request("POST",path,binary,{"X-Line-Signature":sig if signed else ""})
                out=client.getresponse();out.read();return out.status
            self.assertEqual(post("/callback",{"events":[]}),200)
            self.assertEqual(post("/callback",{"events":[good]},False),403)
            self.assertIsNone(end.first())
            for _ in range(2):self.assertEqual(post("/callback",{"events":[good]}),200)
            self.assertEqual(end.first()["webhookEventId"],"q01")
            end.ack("q01");self.assertIsNone(end.first());self.assertEqual(post("/arm",{"events":[]}),404)
            client.close()
    def test_allowed_private_chat_dedup_and_retry(self):
        probe={"type":"follow","source":{"type":"user","userId":OWNER},"webhookEventId":"e1","replyToken":"fake"}
        accept(self.db,probe,"U"+"8"*32,clock("07:01"),False);self.assertIsNone(meta(self.db,"draft"))
        for _ in range(2):accept(self.db,probe,OWNER,clock("07:01"),False)
        self.assertEqual(self.db.execute("SELECT count(*) FROM ml_outbox").fetchone()[0],1)
        self.assertEqual(meta(self.db,"draft")["todo"],list("ABC"))
        self.db.execute("DELETE FROM ml_outbox")
        self.setup_user();self.add("A","08:01");self.add("A","08:02");check_windows(self.db,clock("08:03"))
        keys=[]
        def send(tag,tok,method,payload,key):
            keys.append(key);return (503,False) if len(keys)==1 else (409,True)
        cfg={"LINE_CHANNEL_ACCESS_TOKEN":"fake", "LINE_TO":OWNER}
        self.assertEqual(deliver_one(self.db,"TAG",cfg,clock("08:03"),send)["state"],"ready")
        self.assertEqual(deliver_one(self.db,"TAG",cfg,clock("08:03:05"),send)["state"],"accepted")
        self.assertEqual(len(set(keys)),1)
    def test_preview_commands_require_local_origin(self):
        p=Preview("npu");p.update({"phase":"idle"},None,"")
        with serve(local_ui(p,b"test")) as s:
            c=http.client.HTTPConnection(*s.server_address)
            for headers,wanted in (({},403),({"Origin":"http://"+s.local_host,"X-Medlab":"1"},202)):
                c.request("POST","/open",headers=headers);res=c.getresponse();res.read();self.assertEqual(res.status,wanted)
            c.close()
        self.assertEqual(p.take()[0],"OPEN")

if __name__=="__main__":
    unittest.main(verbosity=2)
