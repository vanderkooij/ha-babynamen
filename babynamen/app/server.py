"""Babynamen swipe-app als Home Assistant add-on (Ingress).

HA Ingress geeft per verzoek door wie er ingelogd is via de headers
X-Remote-User-Id / X-Remote-User-Display-Name. Daardoor heeft elke
gebruiker automatisch een eigen stapel en eigen stemmen.
"""
import json
import os
import sqlite3
import threading
import time
import html as htmllib
import re
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", "/data/babynamen.db")
PORT = int(os.environ.get("PORT", "8099"))
SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN")
if not SUPERVISOR_TOKEN:  # s6-overlay bewaart de omgeving hier
    try:
        SUPERVISOR_TOKEN = open("/run/s6/container_environment/SUPERVISOR_TOKEN").read().strip()
    except OSError:
        pass
ALLOWED_IPS = {"172.30.32.2", "127.0.0.1"}  # Ingress-proxy van HA (+ lokaal testen)
DEV = os.environ.get("DEV") == "1"

lock = threading.Lock()
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, naam TEXT);
CREATE TABLE IF NOT EXISTS votes (
  user_id TEXT, naam TEXT, vote INTEGER, ts REAL,
  PRIMARY KEY (user_id, naam));
CREATE TABLE IF NOT EXISTS hearts (
  user_id TEXT, naam TEXT, n INTEGER DEFAULT 0, ts REAL,
  PRIMARY KEY (user_id, naam));
CREATE TABLE IF NOT EXISTS custom (
  naam TEXT PRIMARY KEY, g TEXT, door TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS verklaring (naam TEXT PRIMARY KEY, tekst TEXT, ts REAL);
""")
db.commit()

PARSER_VERSIE = "2"
if (db.execute("SELECT v FROM settings WHERE k='parser'").fetchone() or [None])[0] != PARSER_VERSIE:
    db.execute("DELETE FROM verklaring")
    db.execute("INSERT OR REPLACE INTO settings VALUES('parser', ?)", (PARSER_VERSIE,))
    db.commit()

with open(os.path.join(APP, "names.json"), encoding="utf-8") as f:
    BASE_NAMES = json.load(f)


def all_names():
    rows = db.execute("SELECT naam, g, door FROM custom").fetchall()
    base = {n["naam"] for n in BASE_NAMES}
    extra = [{"naam": n, "g": g, "tijd": "eigen", "piek": None, "rang": None, "eigen": True, "door": door}
             for n, g, door in rows if n not in base]
    # bestaande namen die iemand via "toevoegen" voorstelde: ook bij de ander vooraan
    voorgesteld = {n: door for n, g, door in rows if n in base}
    basis = [{**n, "door": voorgesteld[n["naam"]]} if n["naam"] in voorgesteld else n for n in BASE_NAMES]
    return basis + extra


def matches():
    """Match = minstens twee mensen zeiden ja en niemand zei nee."""
    rows = db.execute("""
      SELECT naam, SUM(vote = 1) AS ja, SUM(vote = -1) AS nee, MAX(ts) AS ts
      FROM votes GROUP BY naam HAVING ja >= 2 AND nee = 0""").fetchall()
    out = []
    for naam, ja, nee, ts in rows:
        h = db.execute("SELECT COALESCE(SUM(n),0) FROM hearts WHERE naam=?", (naam,)).fetchone()[0]
        out.append({"naam": naam, "hartjes": h, "ts": ts})
    out.sort(key=lambda m: (-m["hartjes"], -m["ts"]))
    return out


def verschil():
    """Namen waar de een ja en de ander nee op zei, met wie wat koos."""
    rows = db.execute("""
      SELECT v.naam, u.naam, v.vote, v.user_id FROM votes v JOIN users u ON u.id = v.user_id
      WHERE v.naam IN (SELECT naam FROM votes GROUP BY naam
                       HAVING SUM(vote = 1) >= 1 AND SUM(vote = -1) >= 1)
      ORDER BY v.ts DESC""").fetchall()
    out = {}
    for naam, wie, vote, uid in rows:
        e = out.setdefault(naam, {"naam": naam, "ja": [], "nee": [], "ja_ids": []})
        e["ja" if vote == 1 else "nee"].append(wie)
        if vote == 1:
            e["ja_ids"].append(uid)
    return list(out.values())


def verklaring_met_verwijzing(naam, diepte=0):
    """Volgt "Zie Lucas" door: eigen opmerking blijft staan, uitleg van Lucas komt erachter."""
    tekst = haal_verklaring(naam)
    m = re.match(r"Zie (?:ook )?([A-ZÀ-Ý][\wÀ-ÿ'-]+)\.?\s*", tekst)
    if not m or diepte >= 2 or m.group(1) == naam:
        return tekst
    doel, rest = m.group(1), tekst[m.end():].strip()
    verder = verklaring_met_verwijzing(doel, diepte + 1)
    if not verder:
        return tekst
    if rest:
        return f"{rest} Over {doel}: {verder}"
    return f"Vorm van {doel}. {verder}"


def haal_verklaring(naam):
    """Betekenis van een naam van de Nederlandse Voornamenbank (Meertens), met cache."""
    with lock:
        r = db.execute("SELECT tekst FROM verklaring WHERE naam=?", (naam,)).fetchone()
    if r:
        return r[0]
    url = "https://nvb.meertens.knaw.nl/verklaring/naam/" + urllib.parse.quote(naam)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 babynamen-ha"})
    page = urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "replace")
    tekst = ""
    m = re.search(r'<div class="title">Verklaring</div>(.*?)<div id="namestem"', page, re.S)
    if m:
        tekst = re.sub(r"</?(a|b|i|em|strong|span)\b[^>]*>", "", m.group(1))
        tekst = re.sub(r"<[^>]+>", " ", tekst)
        tekst = re.sub(r"\s+", " ", htmllib.unescape(tekst)).strip()
        tekst = re.sub(r"\s+([.,;:)])", r"\1", tekst)
    with lock:
        db.execute("INSERT OR REPLACE INTO verklaring VALUES(?,?,?)", (naam, tekst, time.time()))
        db.commit()
    return tekst


def push_ha(new_match=None):
    """Zet sensor.babynamen_matches in HA en vuur een event bij een nieuwe match."""
    if not SUPERVISOR_TOKEN:
        return
    m = matches()
    def call(path, body):
        try:
            req = urllib.request.Request(
                "http://supervisor/core/api/" + path, data=json.dumps(body).encode(),
                headers={"Authorization": "Bearer " + SUPERVISOR_TOKEN, "Content-Type": "application/json"},
                method="POST")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:  # HA even niet bereikbaar: app blijft gewoon werken
            print("HA-api fout:", e, flush=True)
    call("states/sensor.babynamen_matches", {
        "state": len(m),
        "attributes": {"friendly_name": "Babynamen matches", "icon": "mdi:baby-face-outline",
                       "top": [x["naam"] for x in m[:10]], "unit_of_measurement": "namen"}})
    if new_match:
        call("events/babynamen_match", {"naam": new_match})


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def user(self):
        uid = self.headers.get("X-Remote-User-Id")
        naam = self.headers.get("X-Remote-User-Display-Name") or self.headers.get("X-Remote-User-Name")
        if not uid and DEV:
            uid = self.headers.get("X-Dev-User", "dev1")
            naam = uid
        if not uid:
            return None
        with lock:
            db.execute("INSERT INTO users(id, naam) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET naam=excluded.naam",
                       (uid, naam or "?"))
            db.commit()
        return uid

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "html" in ctype else ""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def guard(self):
        if self.client_address[0] not in ALLOWED_IPS and not DEV:
            self.send(403, {"fout": "alleen via Home Assistant"})
            return None
        uid = self.user()
        if not uid:
            self.send(401, {"fout": "geen HA-gebruiker"})
        return uid

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        uid = self.guard()
        if not uid:
            return
        p = self.path.split("?")[0].rstrip("/")
        if p in ("", "/index.html"):
            with open(os.path.join(APP, "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html")
        if p == "/api/state":
            with lock:
                me = db.execute("SELECT naam FROM users WHERE id=?", (uid,)).fetchone()[0]
                votes = dict(db.execute("SELECT naam, vote FROM votes WHERE user_id=?", (uid,)).fetchall())
                hearts = dict(db.execute("SELECT naam, n FROM hearts WHERE user_id=?", (uid,)).fetchall())
                others = [{"naam": n, "gedaan": c} for n, c in db.execute(
                    "SELECT u.naam, COUNT(v.naam) FROM users u LEFT JOIN votes v ON v.user_id=u.id "
                    "WHERE u.id != ? GROUP BY u.id", (uid,)).fetchall()]
                settings = dict(db.execute("SELECT k, v FROM settings").fetchall())
                # Namen die een ander al zag (ja of nee, de keuze zelf blijft geheim)
                gezien = [r[0] for r in db.execute(
                    "SELECT DISTINCT naam FROM votes WHERE user_id != ?", (uid,)).fetchall()]
                return self.send(200, {"ik": me, "ikId": uid, "names": all_names(), "votes": votes, "hearts": hearts,
                                       "matches": matches(), "anderen": others, "settings": settings,
                                       "anderGezien": gezien, "verschil": verschil()})
        if p == "/api/diag":  # tijdelijk: wie voegde wat toe en wie stemde wat
            with lock:
                users = dict(db.execute("SELECT id, naam FROM users").fetchall())
                cust = db.execute("SELECT naam, door, ts FROM custom").fetchall()
                out = []
                for naam, door, ts in cust:
                    vs = db.execute("SELECT user_id, vote, ts FROM votes WHERE naam=?", (naam,)).fetchall()
                    out.append({"naam": naam, "door": users.get(door, door), "toegevoegd": ts,
                                "stemmen": [[users.get(u, u), v, t] for u, v, t in vs]})
            return self.send(200, out)
        if p == "/api/verklaring":
            naam = urllib.parse.unquote(self.path.split("naam=", 1)[-1])
            try:
                return self.send(200, {"naam": naam, "tekst": verklaring_met_verwijzing(naam)})
            except Exception as e:
                return self.send(502, {"fout": "Meertens niet bereikbaar"})
        self.send(404, {"fout": "niet gevonden"})

    def do_POST(self):
        uid = self.guard()
        if not uid:
            return
        p = self.path.split("?")[0].rstrip("/")
        b = self.body()
        new_match = None
        with lock:
            if p == "/api/vote":
                naam, vote = b["naam"], int(b["vote"])
                before = {m["naam"] for m in matches()}
                if vote == 0:
                    db.execute("DELETE FROM votes WHERE user_id=? AND naam=?", (uid, naam))
                else:
                    db.execute("INSERT INTO votes VALUES(?,?,?,?) ON CONFLICT(user_id, naam) "
                               "DO UPDATE SET vote=excluded.vote, ts=excluded.ts", (uid, naam, vote, time.time()))
                db.commit()
                after = {m["naam"] for m in matches()}
                if naam in after and naam not in before:
                    new_match = naam
                res = {"match": new_match is not None, "matches": matches(), "verschil": verschil()}
            elif p == "/api/heart":  # match nog een keer gezien en nog steeds leuk
                db.execute("INSERT INTO hearts VALUES(?,?,1,?) ON CONFLICT(user_id, naam) "
                           "DO UPDATE SET n=n+1, ts=excluded.ts", (uid, b["naam"], time.time()))
                db.commit()
                res = {"matches": matches()}
            elif p == "/api/custom":
                naam = b["naam"].strip()[:40]
                if not naam:
                    return self.send(400, {"fout": "lege naam"})
                naam = naam[0].upper() + naam[1:]
                bestaand = {n["naam"].lower(): n["naam"] for n in all_names()}
                bestond = naam.lower() in bestaand
                naam = bestaand.get(naam.lower(), naam)
                if True:  # ook bestaande namen bijhouden als voorstel
                    db.execute("INSERT OR IGNORE INTO custom VALUES(?,?,?,?)", (naam, b.get("g", "u"), uid, time.time()))
                # wie een naam toevoegt, vindt hem leuk
                before = {m["naam"] for m in matches()}
                db.execute("INSERT INTO votes VALUES(?,?,?,?) ON CONFLICT(user_id, naam) "
                           "DO UPDATE SET vote=excluded.vote, ts=excluded.ts", (uid, naam, 1, time.time()))
                db.commit()
                if naam in {m["naam"] for m in matches()} - before:
                    new_match = naam
                res = {"names": all_names(), "naam": naam, "bestond": bestond,
                       "matches": matches(), "verschil": verschil(), "match": new_match is not None}
            elif p == "/api/settings":
                for k, v in b.items():
                    db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
                db.commit()
                res = {"ok": True}
            else:
                return self.send(404, {"fout": "niet gevonden"})
        self.send(200, res)
        if p in ("/api/vote", "/api/heart", "/api/custom"):
            threading.Thread(target=push_ha, args=(new_match,), daemon=True).start()


if __name__ == "__main__":
    print(f"Babynamen draait op poort {PORT}, HA-koppeling: {'ja' if SUPERVISOR_TOKEN else 'nee'}", flush=True)
    threading.Thread(target=push_ha, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
