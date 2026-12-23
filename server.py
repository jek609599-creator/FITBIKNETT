"""FITBIKNETT server. Python 3.10+, no third-party dependencies."""
from contextlib import closing
import argparse, hashlib, hmac, json, os, re, secrets, sqlite3, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("FITBIK_DB", ROOT / "fitbiknett.sqlite3"))
SECURE = os.environ.get("FITBIK_SECURE_COOKIE") == "1"
DATABASE_URL = os.environ.get("DATABASE_URL")
INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
if DATABASE_URL:
    import pg_backend
    INTEGRITY_ERRORS += (pg_backend.psycopg.IntegrityError,)
LEVELS = [0,101,251,501,751,1251,1751,2251,2751,3251,4301,5401,6501,7601,8701,10001,13001,16001,20001,25001]
ELO = {1:[(100,50)],3:[(100,50),(75,30),(50,15)],5:[(100,100),(90,90),(70,60),(50,50),(20,25)],10:[(100,500),(100,450),(100,400),(100,350),(100,250),(95,200),(80,200),(50,100),(25,50),(5,20)]}
CLIENTS = ["Steam","MRX","KRX","Void","DD.CFF","SASH","SQClient","Zyro","TClient V3+","Rockstar","Orion"]
KITS = ["Aim","Avoid","Quick"]
SCHEMA = """
CREATE TABLE IF NOT EXISTS players(id INTEGER PRIMARY KEY, login TEXT NOT NULL UNIQUE, nickname TEXT NOT NULL, salt TEXT NOT NULL, password TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, player INTEGER NOT NULL REFERENCES players(id), expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ratings(player INTEGER REFERENCES players(id), map TEXT, client TEXT, kit TEXT, elo INTEGER NOT NULL DEFAULT 0 CHECK(elo>=0), wins INTEGER NOT NULL DEFAULT 0, games INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(player,map,client,kit));
CREATE TABLE IF NOT EXISTS queue(player INTEGER PRIMARY KEY REFERENCES players(id), map TEXT, client TEXT, kit TEXT, rounds INTEGER, created INTEGER);
CREATE TABLE IF NOT EXISTS matches(id INTEGER PRIMARY KEY, p1 INTEGER REFERENCES players(id), p2 INTEGER REFERENCES players(id), map TEXT, client TEXT, kit TEXT, rounds INTEGER, status TEXT NOT NULL, a1 INTEGER DEFAULT 0,a2 INTEGER DEFAULT 0,r1 TEXT,r2 TEXT,c1 INTEGER DEFAULT 0,c2 INTEGER DEFAULT 0, created INTEGER, ended INTEGER, CHECK(p1<>p2));
CREATE TABLE IF NOT EXISTS history(match_id INTEGER REFERENCES matches(id), player INTEGER REFERENCES players(id), opponent INTEGER REFERENCES players(id), my_score INTEGER, opponent_score INTEGER, delta INTEGER, elo INTEGER, calibration INTEGER, PRIMARY KEY(match_id,player));
CREATE INDEX IF NOT EXISTS rating_ladder ON ratings(map,client,kit,elo DESC);
CREATE INDEX IF NOT EXISTS match_p1 ON matches(p1,status);
CREATE INDEX IF NOT EXISTS match_p2 ON matches(p2,status);
"""
class Problem(Exception):
    def __init__(self,msg,status=400): self.msg,self.status=msg,status

def db():
    if DATABASE_URL: return pg_backend.Connection(DATABASE_URL)
    c=sqlite3.connect(DB,timeout=10,isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c

def init():
    with closing(db()) as c:
        if DATABASE_URL:
            c.init(SCHEMA)
            return
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)

def level(e): return sum(e>=v for v in LEVELS)
def digest(s): return hashlib.sha256(s.encode()).hexdigest()
def password_hash(p,salt): return hashlib.scrypt(p.encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1).hex()
def public(p): return {"id":p["id"],"nickname":p["nickname"],"login":p["login"]}
def settings(d, with_rounds=True):
    m,c,k=d.get("map"),d.get("client"),d.get("kit")
    if m not in ("Linear","CLB") or not isinstance(c,str) or not re.fullmatch(r"[\w .+\-]{1,24}",c.strip()) or not isinstance(k,str): raise Problem("Некорректные настройки")
    c=c.strip()
    c=next((x for x in CLIENTS if x.casefold()==c.casefold()),c.casefold())
    if c=="Steam":
        if k!="Без чита": raise Problem("Steam — без кита")
    else:
        ks=k.split()
        if not ks or len(set(ks))!=len(ks) or any(x not in KITS for x in ks): raise Problem("Выбери корректный кит")
        k=" ".join([ks[0]]+[x for x in KITS if x!=ks[0] and x in ks])
    if not with_rounds: return m,c,k
    n=d.get("rounds")
    if type(n)!=int or n not in ELO: raise Problem("Некорректный формат")
    return m,c,k,n

def cleanup(c):
    now=int(time.time())
    c.execute("DELETE FROM queue WHERE created<?",(now-900,))
    c.execute("UPDATE matches SET status='cancelled', ended=? WHERE (status='found' AND created<?) OR (status='accepted' AND created<?)",(now,now-120,now-7200))

def active(c,p):
    return c.execute("SELECT * FROM matches WHERE (p1=? OR p2=?) AND ((status='found' AND created>=?) OR (status='accepted' AND created>=?)) ORDER BY id DESC LIMIT 1",(p,p,int(time.time())-120,int(time.time())-7200)).fetchone()

def status(c,p):
    m=active(c,p)
    if m:
        i=1 if m["p1"]==p else 2
        j=3-i
        opponent=c.execute("SELECT nickname FROM players WHERE id=?",(m[f"p{j}"],)).fetchone()[0]
        return {"phase":m["status"],"match":{"id":m["id"],"settings":{k:m[k] for k in ("map","client","kit","rounds")},"opponent":opponent,"accepted":bool(m[f"a{i}"]),"otherAccepted":bool(m[f"a{j}"]),"submitted":bool(m[f"r{i}"]),"otherSubmitted":bool(m[f"r{j}"]),"cancelRequested":bool(m[f"c{i}"]),"otherCancelRequested":bool(m[f"c{j}"]),"conflict":bool(m["r1"] and m["r2"] and m["r1"]!=m["r2"])}}
    q=c.execute("SELECT * FROM queue WHERE player=? AND created>=?",(p,int(time.time())-900)).fetchone()
    if q: return {"phase":"searching","started":q["created"]*1000,"match":{"settings":{k:q[k] for k in ("map","client","kit","rounds")}}}
    return {"phase":"idle","match":None}

def snapshot(c,p):
    player=c.execute("SELECT * FROM players WHERE id=?",(p,)).fetchone()
    ratings=[dict(x) for x in c.execute("SELECT map,client,kit,elo,wins,games FROM ratings WHERE player=?",(p,))]
    hs=c.execute("""SELECT h.*,m.map,m.client,m.kit,m.rounds,m.ended,p.nickname AS opp
      FROM history h JOIN matches m ON m.id=h.match_id JOIN players p ON p.id=h.opponent WHERE h.player=? ORDER BY m.id DESC""",(p,))
    history=[dict(map=h["map"],client=h["client"],kit=h["kit"],rounds=h["rounds"],opponent=h["opp"],win=h["my_score"]>h["opponent_score"],myScore=h["my_score"],opponentScore=h["opponent_score"],delta=h["delta"],elo=h["elo"],calibrationMatch=h["calibration"],date=h["ended"]) for h in hs]
    return {"user":public(player),"ratings":ratings,"history":history,**status(c,p)}

def settle(c,m,score):
    x,y=score
    s=(m["map"],m["client"],m["kit"])
    gain,loss=ELO[m["rounds"]][min(x,y)]
    for p,o,a,b in [(m["p1"],m["p2"],x,y),(m["p2"],m["p1"],y,x)]:
        c.execute("INSERT OR IGNORE INTO ratings(player,map,client,kit) VALUES(?,?,?,?)",(p,*s))
        old=c.execute("SELECT elo,games,wins FROM ratings WHERE player=? AND map=? AND client=? AND kit=?",(p,*s)).fetchone()
        won=a>b
        delta=gain if won else -min(loss,old["elo"])
        games=old["games"]+1
        c.execute("UPDATE ratings SET elo=?,games=?,wins=? WHERE player=? AND map=? AND client=? AND kit=?",(old["elo"]+delta,games,old["wins"]+won,p,*s))
        c.execute("INSERT INTO history VALUES(?,?,?,?,?,?,?,?)",(m["id"],p,o,a,b,delta,old["elo"]+delta,games if games<=10 else None))
    c.execute("UPDATE matches SET status='completed',ended=? WHERE id=?",(int(time.time()),m["id"]))

class Handler(BaseHTTPRequestHandler):
    def respond(self,obj,status=200,cookie=None):
        data=json.dumps(obj,ensure_ascii=False).encode()
        self.send_response(status);self.send_header("Content-Type","application/json; charset=utf-8");self.send_header("Content-Length",str(len(data)));self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff")
        if cookie is not None: self.send_header("Set-Cookie",f"fitbik={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age={604800 if cookie else 0}"+("; Secure" if SECURE else ""))
        self.end_headers();self.wfile.write(data)
    def do_GET(self):
        if urlsplit(self.path).path=="/":
            data=(ROOT/"index.html").read_bytes()
            self.send_response(200);self.send_header("Content-Type","text/html; charset=utf-8");self.send_header("Content-Length",str(len(data)));self.send_header("X-Content-Type-Options","nosniff");self.send_header("X-Frame-Options","DENY");self.end_headers();self.wfile.write(data)
        else: self.handle_api("GET")
    def do_POST(self): self.handle_api("POST")
    def handle_api(self,method):
        try:
            path=urlsplit(self.path).path
            if not path.startswith("/api/"): raise Problem("Не найдено",404)
            d={}
            if method=="POST":
                if self.headers.get("Sec-Fetch-Site")=="cross-site": raise Problem("Запрещённый запрос",403)
                if self.headers.get_content_type()!="application/json": raise Problem("Требуется JSON",415)
                try:
                    n=int(self.headers.get("Content-Length","0"))
                    if not 0<n<=16384: raise ValueError()
                    d=json.loads(self.rfile.read(n))
                    if not isinstance(d,dict): raise ValueError()
                except (ValueError,TypeError): raise Problem("Некорректный запрос")
            with closing(db()) as c:
                write = method=="POST" and path!="/api/ladder"
                c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if write: cleanup(c)
                cookies=SimpleCookie(self.headers.get("Cookie",""))
                token=cookies["fitbik"].value if "fitbik" in cookies else ""
                row=c.execute("SELECT player FROM sessions WHERE token=? AND expires>?",(digest(token),int(time.time()))).fetchone()
                p=row[0] if row else None
                cookie=None
                if path in ("/api/register","/api/login") and method=="POST":
                    login,pw=d.get("login"),d.get("password")
                    if not isinstance(login,str) or not re.fullmatch(r"[A-Za-z0-9_]{3,24}",login) or not isinstance(pw,str) or not 8<=len(pw)<=128: raise Problem("Логин: 3–24 латинских символа/цифры/_. Пароль: 8–128 символов.")
                    login=login.lower()
                    if path.endswith("register"):
                        nick=d.get("nickname",login)
                        if not isinstance(nick,str) or not 1<=len(nick.strip())<=20 or any(ord(x)<32 for x in nick): raise Problem("Ник: 1–20 символов")
                        salt=secrets.token_hex(16)
                        try: p=c.execute("INSERT INTO players(login,nickname,salt,password,created) VALUES(?,?,?,?,?)",(login,nick.strip(),salt,password_hash(pw,salt),int(time.time()))).lastrowid
                        except INTEGRITY_ERRORS: raise Problem("Логин уже занят",409)
                    else:
                        u=c.execute("SELECT * FROM players WHERE login=?",(login,)).fetchone()
                        check=password_hash(pw,u["salt"] if u else "0"*32)
                        if not u or not hmac.compare_digest(check,u["password"]): raise Problem("Неверный логин или пароль",401)
                        p=u["id"]
                    if token: c.execute("DELETE FROM sessions WHERE token=?",(digest(token),))
                    c.execute("DELETE FROM sessions WHERE expires<=?",(int(time.time()),))
                    cookie=secrets.token_urlsafe(32)
                    c.execute("INSERT INTO sessions VALUES(?,?,?)",(digest(cookie),p,int(time.time())+604800))
                    result=snapshot(c,p)
                elif path=="/api/state" and method=="GET": result=snapshot(c,p) if p else {"user":None,"ratings":[],"history":[],"phase":"idle","match":None}
                elif path=="/api/ladder" and method=="POST":
                    s=settings(d,False)
                    rows=c.execute("""SELECT p.id,p.nickname,r.elo,r.wins,r.games FROM ratings r JOIN players p ON p.id=r.player WHERE map=? AND client=? AND kit=? AND games>=10 ORDER BY elo DESC,wins DESC,p.id ASC""",s)
                    result={"entries":[dict(id=r["id"],n=r["nickname"],elo=r["elo"],w=r["wins"],wr=round(r["wins"]*100/r["games"]),level=level(r["elo"])) for r in rows]}
                else:
                    if not p: raise Problem("Войди в аккаунт",401)
                    if method!="POST": raise Problem("Не найдено",404)
                    if path=="/api/logout":
                        c.execute("DELETE FROM sessions WHERE token=?",(digest(token),));c.execute("DELETE FROM queue WHERE player=?",(p,));cookie="";result={"ok":True}
                    elif path=="/api/profile":
                        nick=d.get("nickname")
                        if not isinstance(nick,str) or not 1<=len(nick.strip())<=20 or any(ord(x)<32 for x in nick): raise Problem("Ник: 1–20 символов")
                        c.execute("UPDATE players SET nickname=? WHERE id=?",(nick.strip(),p));result=snapshot(c,p)
                    elif path=="/api/queue":
                        if active(c,p): raise Problem("Уже есть активный матч",409)
                        s=settings(d)
                        old=c.execute("SELECT * FROM queue WHERE player=?",(p,)).fetchone()
                        if old: raise Problem("Ты уже в очереди",409)
                        q=c.execute("SELECT * FROM queue WHERE map=? AND client=? AND kit=? AND rounds=? AND player<>? ORDER BY created,player LIMIT 1",(*s,p)).fetchone()
                        now=int(time.time())
                        if q:
                            c.execute("DELETE FROM queue WHERE player=?",(q["player"],))
                            c.execute("INSERT INTO matches(p1,p2,map,client,kit,rounds,status,created) VALUES(?,?,?,?,?,?,'found',?)",(q["player"],p,*s,now))
                        else: c.execute("INSERT INTO queue VALUES(?,?,?,?,?,?)",(p,*s,now))
                        result=snapshot(c,p)
                    elif path in ("/api/accept","/api/cancel","/api/score"):
                        m=active(c,p)
                        if path=="/api/cancel" and not m:
                            c.execute("DELETE FROM queue WHERE player=?",(p,));result=snapshot(c,p)
                        else:
                            if not m or d.get("id")!=m["id"]: raise Problem("Матч уже завершён или не найден",409)
                            i=1 if p==m["p1"] else 2
                            if path=="/api/cancel":
                                if m["status"]=="accepted":
                                    c.execute(f"UPDATE matches SET c{i}=1 WHERE id=?",(m["id"],))
                                if m["status"]=="found" or m[f"c{3-i}"]:
                                    c.execute("UPDATE matches SET status='cancelled',ended=? WHERE id=?",(int(time.time()),m["id"]))
                            elif path=="/api/accept":
                                if m["status"]!="found": raise Problem("Матч уже принят",409)
                                c.execute(f"UPDATE matches SET a{i}=1 WHERE id=?",(m["id"],))
                                if m[f"a{3-i}"]: c.execute("UPDATE matches SET status='accepted' WHERE id=?",(m["id"],))
                            else:
                                if m["status"]!="accepted": raise Problem("Оба игрока должны принять матч",409)
                                a,b=d.get("myScore"),d.get("opponentScore")
                                n=m["rounds"]
                                if type(a)!=int or type(b)!=int or max(a,b)!=n or not 0<=min(a,b)<n: raise Problem("Неверный итоговый счёт")
                                score=[a,b] if i==1 else [b,a]
                                value=json.dumps(score)
                                c.execute(f"UPDATE matches SET r{i}=? WHERE id=?",(value,m["id"]))
                                if m[f"r{3-i}"]==value: settle(c,m,score)
                            result=snapshot(c,p)
                    else: raise Problem("Не найдено",404)
                c.commit()
            self.respond(result,cookie=cookie)
        except Problem as e: self.respond({"error":e.msg},e.status)
        except Exception as e:
            print("Server error:",type(e).__name__,flush=True);self.respond({"error":"Внутренняя ошибка сервера"},500)

if __name__=="__main__":
    ap=argparse.ArgumentParser();ap.add_argument("--host",default="127.0.0.1");ap.add_argument("--port",default=8000,type=int);args=ap.parse_args()
    init();print(f"FITBIKNETT: http://{args.host}:{args.port}",flush=True)
    ThreadingHTTPServer((args.host,args.port),Handler).serve_forever()

