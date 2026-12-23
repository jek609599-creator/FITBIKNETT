import os, json, subprocess, sys, tempfile, time, unittest, urllib.request, urllib.error, http.cookiejar, socket
from pathlib import Path
import server

class Integration(unittest.TestCase):
    def test_platform(self):
        with tempfile.TemporaryDirectory() as tmp:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0)); port=sock.getsockname()[1]
            env={**os.environ,"FITBIK_DB":str(Path(tmp)/"test.sqlite3"),"FITBIK_SECURE_COOKIE":"0"}
            def start():
                p=subprocess.Popen([sys.executable,"server.py","--port",str(port)],cwd=Path(__file__).parent,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                for _ in range(100):
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state",timeout=.2).close();return p
                    except OSError: time.sleep(.05)
                p.terminate();raise RuntimeError("Server startup failed")
            def stop(p): p.terminate();p.wait(timeout=5)
            def browser(): return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            def api(b,path,d=None,expected=200):
                req=urllib.request.Request(f"http://127.0.0.1:{port}/api/{path}",data=None if d is None else json.dumps(d).encode(),headers={"Content-Type":"application/json"})
                try: r=b.open(req);status=r.status
                except urllib.error.HTTPError as e: r=e;status=e.code
                self.assertEqual(status,expected);return json.load(r)
            p=start()
            try:
                a,b,c=browser(),browser(),browser()
                self.assertIsNone(api(c,"state")["user"])
                api(c,"queue",{},401)
                for br,n in [(a,"alpha"),(b,"bravo"),(c,"charlie")]:
                    api(br,"register",{"login":n,"password":"test-pass-123","nickname":n})
                api(c,"logout",{})
                api(c,"login",{"login":"charlie","password":"bad-pass-123"},401)
                api(c,"login",{"login":"charlie","password":"test-pass-123"})
                api(c,"profile",{"nickname":"Charlie"})
                s={"map":"Linear","client":"KRX","kit":"Aim Avoid","rounds":1}
                def duel(n,i, conflict=False):
                    setting={**s,"rounds":n}
                    self.assertEqual(api(a,"queue",setting)["phase"],"searching")
                    self.assertEqual(api(c,"queue",{**setting,"kit":"Avoid Aim"})["phase"],"searching")
                    api(c,"cancel",{})
                    state=api(b,"queue",setting);self.assertEqual(state["phase"],"found")
                    mid=state["match"]["id"]
                    api(a,"accept",{"id":mid})
                    api(a,"score",{"id":mid,"myScore":n,"opponentScore":i},409)
                    api(b,"accept",{"id":mid})
                    api(c,"score",{"id":mid,"myScore":n,"opponentScore":i},409)
                    api(a,"score",{"id":mid,"myScore":n,"opponentScore":n},400)
                    astate=api(a,"score",{"id":mid,"myScore":n,"opponentScore":i})
                    self.assertTrue(astate["match"]["submitted"])
                    if conflict:
                        st=api(b,"score",{"id":mid,"myScore":n,"opponentScore":i});self.assertTrue(st["match"]["conflict"]);self.assertEqual(st["history"],[])
                    st=api(b,"score",{"id":mid,"myScore":i,"opponentScore":n})
                    self.assertEqual(st["phase"],"idle")
                    api(b,"score",{"id":mid,"myScore":i,"opponentScore":n},409)
                # Cancellation never affects calibration, even after acceptance.
                api(a,"queue",s)
                mid=api(b,"queue",s)["match"]["id"]
                api(a,"accept",{"id":mid});api(b,"accept",{"id":mid})
                self.assertTrue(api(a,"cancel",{"id":mid})["match"]["cancelRequested"])
                self.assertEqual(api(b,"cancel",{"id":mid})["phase"],"idle")
                self.assertEqual(api(a,"state")["history"],[])
                duel(1,0,True)
                self.assertEqual(api(a,"state")["ratings"][0]["elo"],100)
                self.assertEqual(api(b,"state")["ratings"][0]["elo"],0)
                self.assertEqual(api(a,"ladder",s)["entries"],[])
                for n,i in [(3,1),(5,4),(10,9)]+[(1,0)]*6: duel(n,i)
                ratings=api(a,"state")["ratings"]
                self.assertEqual(len(ratings),1)
                self.assertEqual(ratings[0]["games"],10)
                self.assertEqual(ratings[0]["elo"],800)
                self.assertEqual(api(a,"ladder",s)["entries"][0]["n"],"alpha")
                self.assertEqual(api(a,"state")["history"][0]["calibrationMatch"],10)
                stop(p);p=start()
                self.assertEqual(api(a,"state")["ratings"][0]["elo"],800)
                self.assertEqual(api(a,"state")["user"]["login"],"alpha")
            finally: stop(p)
    def test_levels(self):
        for i,v in enumerate(server.LEVELS):
            self.assertEqual(server.level(v),i+1)
            if i: self.assertEqual(server.level(v-1),i)
        self.assertEqual(server.level(999999),20)

if __name__=="__main__": unittest.main()

