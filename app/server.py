#!/usr/bin/env python3
"""아이스브레이킹 백엔드. 파이썬 기본 기능만 사용 (추가 설치 없음).
  GET  /api/me              이 휴대폰에 연결된 사용자 정보
  POST /api/user            닉네임(기본키) + 설정 저장
  GET  /api/weather?region= 동 코드로 기상청 날씨 조회
  GET  /api/building        우리 건물 이웃 수와 진행 중인 동파 신고
  GET  /api/buildings       같은 동에 등록된 건물 이름 찾기
  POST /api/report          내 피해 상태 (damage 피해 / ok 괜찮음 / fixed 해결)
  POST /api/receipt         대표로 120 등에 접수했다고 표시
  GET  /api/posts, POST /api/post /api/post-delete /api/like /api/flag   동파 예방 인증
  GET  /api/config          지도 키 (카카오맵 JavaScript 키)
  GET  /api/nicknames       아직 아무도 안 쓰는 닉네임 추천 (Gemini, 안 되면 자체 조합)
  GET  /api/health          상태 확인 (?kma=1 기상청, ?gemini=1 Gemini 까지 확인)
키는 환경변수 KMA_KEY, GEMINI_API_KEY 로만 받고, 응답이나 로그에 남기지 않는다."""
import base64, datetime as dt, hashlib, json, os, random, re, sqlite3, sys, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("ICE_DB", "/var/lib/icebreaking/app.db")
KEY = os.environ.get("KMA_KEY", "").strip().strip("'\"")
GEM_KEY = os.environ.get("GEMINI_API_KEY", "").strip().strip("'\"")
MAP_KEY = os.environ.get("KAKAO_JS_KEY", "").strip().strip("'\"")     # 지도용 JavaScript 키. 브라우저에서 쓰는 키라 등록한 도메인에서만 동작한다
if not re.fullmatch(r"[A-Za-z0-9]{20,64}", MAP_KEY):
    MAP_KEY = ""
GEM_URL = os.environ.get("GEMINI_URL", "https://generativelanguage.googleapis.com/v1beta/models/")
GEM_MODELS = [m for m in (os.environ.get("GEMINI_MODEL", "").strip(), "gemini-3.5-flash-lite", "gemini-3.1-flash-lite") if m]
KST = dt.timezone(dt.timedelta(hours=9))
with open(os.path.join(HERE, "grid.json")) as f:
    GRID = json.load(f)
PORTAL = os.environ.get("KMA_PORTAL_URL", "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/")
HUB = os.environ.get("KMA_HUB_URL", "https://apihub.kma.go.kr/api/typ02/openApi/VilageFcstInfoService_2.0/")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ── 사용자 ────────────────────────────────────────────────
db_lock = threading.Lock()


def connect():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, check_same_thread=False, isolation_level=None)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS users(
        nick TEXT PRIMARY KEY COLLATE NOCASE, device TEXT NOT NULL UNIQUE,
        data TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL)""")
    have = {row[1] for row in c.execute("PRAGMA table_info(users)")}
    if "bkey" not in have:      # 예전 버전에서 올라온 경우 칸만 추가
        c.execute("ALTER TABLE users ADD COLUMN bkey TEXT")
    c.executescript("""
        CREATE INDEX IF NOT EXISTS users_bkey ON users(bkey);
        CREATE TABLE IF NOT EXISTS incidents(id INTEGER PRIMARY KEY, bkey TEXT NOT NULL, opened REAL NOT NULL,
            closed REAL, receipt_by TEXT, receipt_no TEXT, receipt_at REAL);
        CREATE INDEX IF NOT EXISTS incidents_bkey ON incidents(bkey, closed);
        CREATE TABLE IF NOT EXISTS reports(incident INTEGER NOT NULL, device TEXT NOT NULL, state TEXT NOT NULL,
            symptoms TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(incident, device));
        CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL UNIQUE, region TEXT NOT NULL,
            caption TEXT NOT NULL, photo BLOB NOT NULL, at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS likes(post TEXT NOT NULL, device TEXT NOT NULL, PRIMARY KEY(post, device));
        CREATE TABLE IF NOT EXISTS flags(post TEXT NOT NULL, device TEXT NOT NULL, PRIMARY KEY(post, device));
    """)
    return c


class Bad(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def device_id(headers):
    v = headers.get("X-Device", "")
    if not re.fullmatch(r"[A-Za-z0-9-]{20,64}", v):
        raise Bad(400, "device")
    return hashlib.sha256(v.encode()).hexdigest()


BLANK = re.compile("[\u115f\u1160\u3164\uffa0\u2800]")      # 글자로 치지만 화면에는 안 보이는 문자


def in_grid(v):
    return isinstance(v, str) and v in GRID


def clean_date(v):
    """실제로 있는 날짜이고 1950년부터 오늘까지일 때만 돌려준다."""
    try:
        d = dt.date.fromisoformat(v) if isinstance(v, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", v) else None
    except ValueError:
        d = None
    return v if d and dt.date(1950, 1, 1) <= d <= dt.datetime.now(KST).date() else None


def clean_nick(v):
    if not isinstance(v, str):
        raise Bad(400, "nick")
    v = re.sub(r"\s+", " ", BLANK.sub(" ", unicodedata.normalize("NFC", v))).strip()
    if not 1 <= len(v) <= 10 or any(unicodedata.category(c)[0] == "C" for c in v):
        raise Bad(400, "nick")
    return v


def clean_text(v, lo, hi, code):
    if not isinstance(v, str):
        raise Bad(400, code)
    v = re.sub(r"\s+", " ", BLANK.sub(" ", unicodedata.normalize("NFC", v))).strip()
    if not lo <= len(v) <= hi or any(unicodedata.category(c)[0] == "C" and c != "\u200d" for c in v):
        raise Bad(400, code)
    return v


def building_key(b):
    """띄어쓰기나 기호가 달라도 같은 건물로 묶는다. 예: 한빛아파트 101동 = 한빛 아파트101동"""
    if b.get("addr"):       # 지도에서 고른 건물: 이름이 아니라 주소(+동)로 묶는다. 12-3 과 123 은 다른 번지라 '-' 는 남긴다
        return "@" + re.sub(r"[^\w-]+", "", b["addr"].casefold()) + "#" + b.get("dong", "").casefold()
    return b["region"] + ":" + re.sub(r"[\W_]+", "", b["name"].casefold())


def clean_data(d):
    """허용한 항목만 저장한다."""
    if not isinstance(d, dict):
        raise Bad(400, "data")
    out = {}
    if in_grid(d.get("region")):
        out["region"] = d["region"]
    for k, allowed in {"type": ("house", "apt", "villa", "etc"), "boiler": ("out", "in"),
                       "pipe": ("1m", "3m", "6m", "1y", "never", "date")}.items():
        if d.get(k) in allowed:
            out[k] = d[k]
    if type(d.get("age")) is int and 0 <= d["age"] <= 3:
        out["age"] = d["age"]
    if out.get("pipe") == "date":       # 날짜가 없거나 이상하면 점검 정보를 비워서 다시 고르게 한다
        if clean_date(d.get("pipeDate")):
            out["pipeDate"] = d["pipeDate"]
        else:
            del out["pipe"]
    for k, names in {"checks": ("m1", "m2", "bo1", "bo2", "bo3", "bi1", "bi2", "p1", "p2", "f1", "f2"),
                     "sos": ("s1", "s2", "s3", "s4", "r1", "p1", "p2", "p3")}.items():
        if isinstance(d.get(k), dict):
            out[k] = {n: True for n in names if d[k].get(n) is True}
    b = d.get("building")
    if isinstance(b, dict) and in_grid(b.get("region")):
        n = {"name": clean_text(b.get("name"), 2, 40, "building"), "region": b["region"]}
        if b.get("addr"):
            n["addr"] = clean_text(b["addr"], 5, 80, "building")
            if len(re.sub(r"[\W_]+", "", n["addr"])) < 4:
                raise Bad(400, "building")
            if b.get("dong"):
                n["dong"] = re.sub(r"(?<=.)동$", "", clean_text(b["dong"], 1, 7, "building"))
                if not re.fullmatch(r"[0-9A-Za-z가-힣-]{1,6}", n["dong"]):
                    raise Bad(400, "building")
        elif len(building_key(n).split(":")[1]) < 2:
            raise Bad(400, "building")
        out["building"] = n
    for k in ("officeTel", "landlordTel"):
        if d.get(k):
            if not isinstance(d[k], str) or not re.fullmatch(r"0[0-9]{8,11}|1[0-9]{7}", d[k]):
                raise Bad(400, "tel")
            out[k] = d[k]
    w = d.get("water")
    if isinstance(w, dict) and isinstance(w.get("ok"), bool):
        out["water"] = {"ok": w["ok"], "at": w["at"] if re.fullmatch(r"[0-9T:.Z+-]{10,30}", str(w.get("at", ""))) else ""}
    return out


def get_me(dev):
    with db_lock:
        row = db.execute("SELECT nick, data FROM users WHERE device=?", (dev,)).fetchone()
    return {"user": {"nick": row[0], "data": json.loads(row[1])} if row else None}


def save_user(dev, body):
    nick, data = clean_nick(body.get("nick")), clean_data(body.get("data"))
    now = dt.datetime.now(KST).isoformat(timespec="seconds")
    bkey = building_key(data["building"]) if "building" in data else None
    try:
        with db_lock:
            if bkey and bkey[0] == "@":     # 같은 건물이면 먼저 등록한 이웃과 같은 이름·동네로 보이게 한다
                row = db.execute("SELECT data FROM users WHERE bkey=? AND device<>? ORDER BY created, rowid LIMIT 1", (bkey, dev)).fetchone()
                if row:
                    data["building"] = json.loads(row[0])["building"]
            text = json.dumps(data, ensure_ascii=False)
            n = db.execute("UPDATE users SET nick=?, data=?, updated=?, bkey=? WHERE device=?", (nick, text, now, bkey, dev)).rowcount
            if not n:
                db.execute("INSERT INTO users(nick,device,data,created,updated,bkey) VALUES(?,?,?,?,?,?)", (nick, dev, text, now, now, bkey))
            # 이사 등으로 건물이 바뀌면 예전 건물 신고에서 빠진다
            for (i,) in db.execute("SELECT i.id FROM incidents i JOIN reports r ON r.incident=i.id WHERE r.device=? AND i.closed IS NULL AND i.bkey IS NOT ?", (dev, bkey)).fetchall():
                db.execute("DELETE FROM reports WHERE incident=? AND device=?", (i, dev))
                settle(i)
    except sqlite3.IntegrityError:
        raise Bad(409, "nick_taken")
    return {"user": {"nick": nick, "data": data}}


# ── 닉네임 추천 ───────────────────────────────────────────
# Gemini 에는 주제만 보내고 사용자 정보는 보내지 않는다. 중복 검사는 서버 DB로 직접 한다.
class GemError(Exception):
    pass


THEMES = ("눈과 얼음", "따뜻한 물", "털목도리와 뜨개질", "겨울 동물", "포근한 집", "겨울 간식", "수도와 배관 지킴이", "햇살과 온기", "겨울밤 하늘", "숲속 겨울")
FRONT = ("포근한", "따끈한", "졸졸", "반짝", "든든한", "씩씩한", "몽글", "말랑", "뽀송", "느긋한", "살금", "도톰한", "다정한", "보들", "아늑한", "촉촉")
BACK = ("목도리", "털장갑", "물방울", "눈송이", "수달", "펭귄", "군고구마", "난로", "이불", "호빵", "눈사람", "다람쥐", "배관요정", "담요", "솜사탕", "북극곰")
pool, reserved, pool_lock = [], {}, threading.Lock()
refill_state = {"busy": False, "next": 0.0}


def ask_gemini():
    if not GEM_KEY:
        raise GemError("nokey")
    prompt = (f"겨울철 수도 동파 예방 앱 사용자가 쓸 한국어 닉네임 40개를 만들어줘. 이번 주제: {', '.join(random.sample(THEMES, 3))}. "
              "조건: 한글만 2~8글자, 띄어쓰기·숫자·기호 없음, 귀엽고 긍정적인 느낌, 서로 비슷하지 않게. "
              "실제 사람 이름, 상표, 유명 캐릭터 이름, 비속어, 정치·종교·성적 표현은 쓰지 마. "
              "다른 말 없이 JSON 문자열 배열만 출력해.")
    body, last = json.dumps({"contents": [{"role": "user", "parts": [{"text": prompt}]}]}).encode(), "response"
    for model in GEM_MODELS:
        q = urllib.request.Request(f"{GEM_URL}{urllib.parse.quote(model)}:generateContent", data=body,
                                   headers={"Content-Type": "application/json", "x-goog-api-key": GEM_KEY})
        try:
            with urllib.request.urlopen(q, timeout=20) as r:
                parts = json.load(r)["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            names = [n for n in dict.fromkeys(re.findall(r'"([^"]+)"', text)) if re.fullmatch(r"[가-힣]{2,8}", n)]
            if names:
                return names
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            if e.code in (401, 403) or "API_KEY_INVALID" in detail or "API key not valid" in detail:
                raise GemError("key") from None
            last = {404: "model", 429: "limit"}.get(e.code, "response")
        except (KeyError, IndexError, TypeError, ValueError):
            last = "response"
        except Exception:
            last = "network"
    raise GemError(last)


def refill():
    try:
        names = ask_gemini()
        with pool_lock:
            pool.extend(n for n in names if n not in pool)
        refill_state["next"] = time.time() + 20
    except GemError as e:
        log(f"gemini: {e}")
        refill_state["next"] = time.time() + 60
    finally:
        refill_state["busy"] = False


def start_refill():
    with pool_lock:
        if not GEM_KEY or refill_state["busy"] or len(pool) >= 16 or time.time() < refill_state["next"]:
            return
        refill_state["busy"] = True
    threading.Thread(target=refill, daemon=True).start()


def nicknames(dev):
    start_refill()
    until = time.time() + 6
    while len(pool) < 4 and refill_state["busy"] and time.time() < until:
        time.sleep(.15)
    out, by, now = [], "gemini", time.time()

    def usable(n):
        with db_lock:
            return n not in out and n not in reserved and not db.execute("SELECT 1 FROM users WHERE nick=?", (n,)).fetchone()
    with pool_lock:
        for n in [k for k, end in reserved.items() if end < now]:
            del reserved[n]
        while pool and len(out) < 4:
            n = pool.pop(random.randrange(len(pool)))
            if usable(n):
                out.append(n)
        if not out:
            by = "local"
        for i in range(400):    # 모자라면 자체 조합으로 채운다
            if len(out) >= 4:
                break
            n = random.choice(FRONT) + random.choice(BACK) + (str(random.randint(2, 99)) if i > 200 else "")
            if len(n) <= 10 and usable(n):
                out.append(n)
        for n in out:           # 잠시 동안 다른 사람에게는 같은 이름을 추천하지 않는다
            reserved[n] = now + 600
    start_refill()
    return {"names": out, "by": by}


def gemini_check():
    try:
        return {"ok": True, "sample": ask_gemini()[:3]}
    except GemError as e:
        return {"ok": False, "reason": str(e)}


# ── 우리 건물 함께 신고 ───────────────────────────────────
SYMPTOMS = ("nowater", "leak", "meter", "ice")
OPEN_HOURS = 72                 # 이 시간이 지나면 지난 신고로 본다


def me_row(dev):
    row = db.execute("SELECT nick, data, bkey FROM users WHERE device=?", (dev,)).fetchone()
    if not row:
        raise Bad(403, "no_user")
    return row


def settle(i):
    """남은 피해가 없으면 신고를 닫는다."""
    if not db.execute("SELECT 1 FROM reports WHERE incident=? AND state='damage'", (i,)).fetchone():
        db.execute("UPDATE incidents SET closed=? WHERE id=?", (time.time(), i))


def open_incident(bkey):
    return db.execute("SELECT id, opened, receipt_by, receipt_no, receipt_at FROM incidents WHERE bkey=? AND closed IS NULL AND opened>? ORDER BY id DESC LIMIT 1",
                      (bkey, time.time() - OPEN_HOURS * 3600)).fetchone()


def building_view(dev):
    _, data, bkey = me_row(dev)
    if not bkey:
        return {"building": None}
    members = db.execute("SELECT count(*) FROM users WHERE bkey=?", (bkey,)).fetchone()[0]
    out = {"building": json.loads(data)["building"], "members": members, "incident": None}
    inc = open_incident(bkey)
    if inc:
        rows = db.execute("SELECT device, state, symptoms FROM reports WHERE incident=?", (inc[0],)).fetchall()
        count = {s: 0 for s in SYMPTOMS}
        for _, state, sym in rows:
            if state == "damage":
                for s in json.loads(sym):
                    count[s] += 1
        mine = next(({"state": s, "symptoms": json.loads(y)} for d, s, y in rows if d == dev), None)
        n = {k: sum(1 for x in rows if x[1] == k) for k in ("damage", "ok", "fixed")}
        out["incident"] = {"id": inc[0], "opened": inc[1], **n, "pending": max(0, members - len(rows)), "symptoms": count, "mine": mine,
                           "receipt": {"at": inc[4], "no": inc[3], "mine": inc[2] == dev} if inc[4] else None}
    return out


def get_building(dev):
    with db_lock:
        return building_view(dev)


def find_buildings(dev, region, q):
    key = re.sub(r"[\W_]+", "", q.casefold())
    if region not in GRID or len(key) < 2:
        return {"names": []}
    with db_lock:
        rows = db.execute("SELECT data FROM users WHERE bkey LIKE ? ESCAPE '!' LIMIT 200",
                               (region + ":%" + re.sub(r"([!%_])", r"!\1", key) + "%",)).fetchall()
    return {"names": sorted({json.loads(d)["building"]["name"] for (d,) in rows})[:8]}


def report(dev, body):
    state = body.get("state")
    if state not in ("damage", "ok", "fixed"):
        raise Bad(400, "state")
    sym = [s for s in SYMPTOMS if isinstance(body.get("symptoms"), list) and s in body["symptoms"]] if state == "damage" else []
    if state == "damage" and not sym:
        raise Bad(400, "symptoms")
    with db_lock:
        _, _, bkey = me_row(dev)
        if not bkey:
            raise Bad(400, "building")
        inc = open_incident(bkey)
        if not inc:
            if state != "damage":
                raise Bad(409, "no_incident")
            db.execute("UPDATE incidents SET closed=? WHERE bkey=? AND closed IS NULL", (time.time(), bkey))
            i = db.execute("INSERT INTO incidents(bkey, opened) VALUES(?,?)", (bkey, time.time())).lastrowid
        else:
            i = inc[0]
        db.execute("INSERT OR REPLACE INTO reports VALUES(?,?,?,?,?)", (i, dev, state, json.dumps(sym), time.time()))
        settle(i)
        return building_view(dev)


def receipt(dev, body):
    no = clean_text(body.get("no") or "", 0, 30, "no")
    with db_lock:
        _, _, bkey = me_row(dev)
        inc = open_incident(bkey) if bkey else None
        if not inc:
            raise Bad(409, "no_incident")
        if inc[2] and inc[2] != dev:
            raise Bad(409, "already")
        if body.get("cancel") is True:
            db.execute("UPDATE incidents SET receipt_by=NULL, receipt_no=NULL, receipt_at=NULL WHERE id=?", (inc[0],))
        else:
            db.execute("UPDATE incidents SET receipt_by=?, receipt_no=?, receipt_at=? WHERE id=?", (dev, no, time.time(), inc[0]))
        return building_view(dev)


# ── 동파 예방 인증 지도 ───────────────────────────────────
HIDE_FLAGS = 3                  # 서로 다른 사람이 이만큼 신고하면 숨김


def list_posts(dev):
    with db_lock:
        rows = db.execute("""SELECT p.id, u.nick, p.region, p.caption, p.at, p.device=? FROM posts p JOIN users u ON u.device=p.device
            WHERE (SELECT count(*) FROM flags f WHERE f.post=p.id)<? AND NOT EXISTS(SELECT 1 FROM flags f WHERE f.post=p.id AND f.device=?)
            ORDER BY p.at DESC LIMIT 1000""", (dev, HIDE_FLAGS, dev)).fetchall()
        likes = dict(db.execute("SELECT post, count(*) FROM likes GROUP BY post").fetchall())
        mine = [x for (x,) in db.execute("SELECT post FROM likes WHERE device=?", (dev,))]
    return {"posts": [{"id": str(i), "nick": n, "region": g, "caption": c, "at": a, "mine": bool(m), "photo": f"/api/photo/{i}"}
                      for i, n, g, c, a, m in rows], "likes": likes, "liked": mine}


def add_post(dev, body):
    caption = clean_text(body.get("caption"), 1, 60, "caption")
    try:
        photo = base64.b64decode(body.get("photo") or "", validate=True)
    except (ValueError, TypeError):
        raise Bad(400, "photo")
    if not (1000 < len(photo) <= 600_000 and photo[:3] == b"\xff\xd8\xff" and photo[-2:] == b"\xff\xd9"):
        raise Bad(400, "photo")
    if not in_grid(body.get("region")):
        raise Bad(400, "region")
    with db_lock:
        me_row(dev)
        old = db.execute("SELECT id FROM posts WHERE device=?", (dev,)).fetchone()
        if old:                 # 한 사람이 하나씩, 새로 올리면 바뀐다
            remove_post(old[0])
        i = db.execute("INSERT INTO posts(device,region,caption,photo,at) VALUES(?,?,?,?,?)", (dev, body["region"], caption, photo, time.time())).lastrowid
    return {"id": str(i)}


def remove_post(i):
    db.execute("DELETE FROM posts WHERE id=?", (i,))
    db.execute("DELETE FROM likes WHERE post=?", (str(i),))
    db.execute("DELETE FROM flags WHERE post=?", (str(i),))


def delete_post(dev, body):
    with db_lock:
        row = db.execute("SELECT id FROM posts WHERE device=?", (dev,)).fetchone()
        if row:
            remove_post(row[0])
    return {"ok": True}


def mark(table):
    def go(dev, body):
        pid = str(body.get("id"))
        if not re.fullmatch(r"\d{1,12}|m\d{1,2}", pid) or (table == "flags" and pid[0] == "m"):
            raise Bad(400, "id")
        with db_lock:
            me_row(dev)
            if pid[0] != "m" and not db.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone():
                raise Bad(404, "id")
            if body.get("on") is False:
                db.execute(f"DELETE FROM {table} WHERE post=? AND device=?", (pid, dev))
            else:
                db.execute(f"INSERT OR IGNORE INTO {table} VALUES(?,?)", (pid, dev))
            n = db.execute(f"SELECT count(*) FROM {table} WHERE post=?", (pid,)).fetchone()[0]
        return {"count": n}
    return go


# ── 기상청 ────────────────────────────────────────────────
class KmaError(Exception):
    pass


hub_first = len(KEY) <= 30      # API허브 키는 짧고, 공공데이터포털 키는 길다
cache, locks, guard = {}, {}, threading.Lock()


def fetch(hub, op, params):
    key = KEY if "%" in KEY else urllib.parse.quote(KEY, safe="")
    url = f"{HUB if hub else PORTAL}{op}?{'authKey' if hub else 'serviceKey'}={key}&" + urllib.parse.urlencode(
        {"pageNo": 1, "dataType": "JSON", **params})
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            text = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        if e.code in (401, 403):
            raise KmaError("key") from None
    except Exception:           # 주소에 키가 들어 있으므로 원래 오류 내용은 남기지 않는다
        raise KmaError("network") from None
    try:
        res = json.loads(text)["response"]
        code = str(res["header"]["resultCode"])
    except (ValueError, KeyError, TypeError):
        if re.search(r"SERVICE.?KEY|NOT_REGISTERED|ACCESS_DENIED|인증키|활용신청|\"status\"\s*:\s*40[13]", text):
            raise KmaError("key") from None
        raise KmaError("limit" if "LIMITED" in text else "response") from None
    if code in ("00", "0"):
        return res["body"]["items"]["item"]
    raise KmaError({"03": "nodata", "3": "nodata", "22": "limit", "20": "key", "30": "key", "31": "key"}.get(code, "response"))


def call(op, **params):
    global hub_first
    if not KEY:
        raise KmaError("nokey")
    for i in range(3):
        try:
            return fetch(hub_first, op, params)
        except KmaError as e:
            if str(e) == "key" and i == 0:
                hub_first = not hub_first          # 다른 발급처의 키일 수 있으므로 한 번 바꿔서 시도
            elif str(e) == "network" and i < 1:
                time.sleep(.3)
            else:
                raise


def num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if -90 < v < 900 else None


def observed(t, nx, ny):
    items = call("getUltraSrtNcst", numOfRows=20, base_date=t.strftime("%Y%m%d"), base_time=t.strftime("%H00"), nx=nx, ny=ny)
    return {i["category"]: num(i["obsrValue"]) for i in items}


def daily(now, nx, ny):
    """오늘과 내일의 최저/최고. 오늘 최저가 들어 있는 02시(또는 전날 23시) 발표를 쓴다."""
    t = now if (now.hour, now.minute) >= (2, 15) else now - dt.timedelta(days=1)
    items = call("getVilageFcst", numOfRows=600, base_date=t.strftime("%Y%m%d"), base_time="0200" if t is now else "2300", nx=nx, ny=ny)
    return {(i["category"], i["fcstDate"]): num(i["fcstValue"]) for i in items if i["category"] in ("TMN", "TMX")}


def feels(t, wind):
    if t is None or wind is None or t > 10 or wind < 1.3:
        return t
    v = (wind * 3.6) ** .16
    return 13.12 + .6215 * t - 11.37 * v + .3965 * v * t


def build(nx, ny, now):
    base = now if now.minute >= 12 else now - dt.timedelta(hours=1)
    try:
        cur = observed(base, nx, ny)
    except KmaError as e:
        if str(e) != "nodata":
            raise
        base -= dt.timedelta(hours=1)
        cur = observed(base, nx, ny)
    if cur.get("T1H") is None:
        raise KmaError("nodata")
    out = {"temp": cur["T1H"], "feel": feels(cur["T1H"], cur.get("WSD")), "hum": cur.get("REH"), "wind": cur.get("WSD"),
           "at": base.strftime("%H:00"), "low": None, "high": None, "nextLow": None, "diff": None}
    today, tomorrow = now.strftime("%Y%m%d"), (now + dt.timedelta(days=1)).strftime("%Y%m%d")
    try:
        d = daily(now, nx, ny)
        out.update(low=d.get(("TMN", today)), high=d.get(("TMX", today)), nextLow=d.get(("TMN", tomorrow)))
    except KmaError as e:
        log(f"kma forecast: {e}")
    try:
        y = observed(base - dt.timedelta(days=1), nx, ny).get("T1H")
        out["diff"] = None if y is None else cur["T1H"] - y
    except KmaError:
        pass                    # 어제 관측값이 없으면 비교만 생략
    # 동파 위험 판단용: 지금 기온과 다가오는 아침 최저 중 낮은 쪽
    ahead = out["low"] if now.hour < 9 else out["nextLow"]
    out["riskLow"] = min(v for v in (cur["T1H"], ahead) if v is not None)
    out["riskWhen"] = "now" if ahead is None or out["riskLow"] == cur["T1H"] else ("today" if now.hour < 9 else "tomorrow")
    return {k: round(v, 1) if isinstance(v, float) else v for k, v in out.items()}


def weather(code):
    if code not in GRID:
        raise Bad(400, "region")
    k = tuple(GRID[code])
    with guard:
        lock = locks.setdefault(k, threading.Lock())
    with lock:                  # 같은 동네 요청이 몰려도 기상청은 한 번만 호출
        hit = cache.get(k)
        if hit and time.time() < hit[0]:
            if isinstance(hit[1], KmaError):
                raise hit[1]
            return hit[1]
        try:
            v = build(*k, dt.datetime.now(KST))
            cache[k] = (time.time() + 600, v)
            return v
        except KmaError as e:
            log(f"kma: {e}")
            if hit and isinstance(hit[1], dict) and time.time() < hit[0] + 7200:
                return hit[1]   # 잠깐 장애면 직전 값을 보여줌 (관측 시각이 함께 표시됨)
            cache[k] = (time.time() + 20, e)
            raise


# ── HTTP ─────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20

    def log_message(self, *a):
        pass

    def send(self, status, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def run(self, fn):
        try:
            self.send(200, fn())
        except Bad as e:
            self.send(e.status, {"error": e.code})
        except KmaError as e:
            self.send(503, {"error": "weather", "reason": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log(f"error: {type(e).__name__}")
            self.send(500, {"error": "server"})

    def photo(self, pid):
        with db_lock:
            row = db.execute("""SELECT photo FROM posts WHERE id=? AND (SELECT count(*) FROM flags f WHERE f.post=posts.id)<?""", (pid, HIDE_FLAGS)).fetchone()
        if not row:
            return self.send(404, {"error": "not_found"})
        self.send_response(200)
        for k, v in (("Content-Type", "image/jpeg"), ("Content-Length", str(len(row[0]))), ("Cache-Control", "private, max-age=300")):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(row[0])

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path == "/api/me":
            self.run(lambda: get_me(device_id(self.headers)))
        elif u.path == "/api/weather":
            self.run(lambda: weather(q.get("region", "")))
        elif u.path == "/api/building":
            self.run(lambda: get_building(device_id(self.headers)))
        elif u.path == "/api/buildings":
            self.run(lambda: find_buildings(device_id(self.headers), q.get("region", ""), q.get("q", "")))
        elif u.path == "/api/posts":
            self.run(lambda: list_posts(device_id(self.headers)))
        elif re.fullmatch(r"/api/photo/\d{1,12}", u.path):
            self.photo(int(u.path.rsplit("/", 1)[1]))
        elif u.path == "/api/config":
            self.send(200, {"map": MAP_KEY})
        elif u.path == "/api/nicknames":
            self.run(lambda: nicknames(device_id(self.headers)))
        elif u.path == "/api/health":
            self.run(lambda: {"ok": True, "key": bool(KEY), "gemini_key": bool(GEM_KEY), "map_key": bool(MAP_KEY), **({"kma": weather("1111053000")} if "kma" in q else {}),
                              **({"gemini": gemini_check()} if "gemini" in q and self.headers.get("X-Real-IP") is None else {})})
        else:
            self.send(404, {"error": "not_found"})

    def do_POST(self):
        def go():
            try:
                n = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise Bad(411, "length")
            fn = POSTS.get(self.path)
            if not 0 < n <= (900_000 if fn is add_post else 8192):
                self.close_connection = True
                raise Bad(413, "size")
            raw = self.rfile.read(n)
            if not fn:
                raise Bad(404, "not_found")
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                raise Bad(400, "json")
            if not isinstance(body, dict):
                raise Bad(400, "json")
            return fn(device_id(self.headers), body)
        self.run(go)


POSTS = {"/api/user": save_user, "/api/report": report, "/api/receipt": receipt, "/api/post": add_post,
         "/api/post-delete": delete_post, "/api/like": mark("likes"), "/api/flag": mark("flags")}


if __name__ == "__main__":
    db = connect()
    log(f"started, kma key {'set' if KEY else 'missing'}, gemini key {'set' if GEM_KEY else 'missing'}")
    start_refill()
    ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("ICE_PORT", "8000"))), Handler).serve_forever()
