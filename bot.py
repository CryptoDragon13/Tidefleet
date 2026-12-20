"""Telegram game. All balances are simulation only."""
import os, time, json, threading, hmac
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
import psycopg
from psycopg.types.json import Jsonb
import requests
import base64
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from flask import Flask, request

app = Flask(__name__, static_folder="dist", static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = 16384
TOKEN = ""
DOMAIN = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
def game_url():
    for candidate in (os.getenv("APP_URL", "").strip(), "https://" + DOMAIN.strip()):
        try:
            parsed = urlsplit(candidate)
            if parsed.scheme == "https" and parsed.hostname and not parsed.username and not any(c.isspace() for c in candidate):
                return candidate
        except ValueError:
            continue
    return "https://tidefleet-production.up.railway.app/"

URL = game_url()
menu_ready = False
DB = os.getenv("DATABASE_URL")
username = ""
PRICES = [1,3,5,10,25,50,75,100,250,500,750,1000]
DAILY = [.1,.36,.7,1.6,4.5,10,16.5,24,65,140,225,320]

def connect():
    return psycopg.connect(DB, connect_timeout=8, prepare_threshold=None)

def migrate():
    with connect() as db:
        db.execute(Path(__file__).with_name("schema.sql").read_text())

@app.get("/")
def index():
    return app.send_static_file("index.html")

@app.get("/health")
def health():
    if DB:
        try:
            with connect() as db:
                db.execute("SELECT 1 FROM tidefleet.players LIMIT 1")
        except psycopg.Error:
            return dict(status="database unavailable"), 503
    return dict(status="ok", mode="telegram" if username else "demo", menu_ready=menu_ready, deposit_test="sandbox", payment_lookup="read_only")

def register(uid, parent=None):
    with connect() as db:
        if parent == uid or not db.execute("SELECT 1 FROM tidefleet.players WHERE id=%s", (parent,)).fetchone():
            parent = None
        new = db.execute("INSERT INTO tidefleet.players(id,parent) VALUES (%s,%s) ON CONFLICT DO NOTHING", (uid,parent))
        if parent and new.rowcount:
            db.execute("UPDATE tidefleet.players SET rewards=rewards+.02 WHERE id=%s", (parent,))

def identify(auth):
    data = dict(parse_qsl(auth))
    signature = data.pop("hash")
    check = "\n".join(f"{k}={v}" for k,v in sorted(data.items()))
    key = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
    digest = hmac.digest(key, check.encode(), "sha256").hex()
    if not hmac.compare_digest(digest, signature) or not -30 <= time.time()-int(data["auth_date"]) <= 86400:
        raise ValueError()
    return int(json.loads(data["user"])["id"])

TELEGRAM_KEY = Ed25519PublicKey.from_public_bytes(bytes.fromhex(
    "e7bf03a2fa4602af4580703d88dda5bb59f32ed8b02a56c187fe7d34caed242d"
))

def can_view_admin(db, uid, auth):
    if not db.execute("SELECT 1 FROM tidefleet.admins WHERE player=%s", (uid,)).fetchone():
        return False
    try:
        fields = dict(parse_qsl(auth))
        fields.pop("hash")
        signature = base64.urlsafe_b64decode(fields.pop("signature") + "==")
        check = TOKEN.split(":")[0] + ":WebAppData\n" + "\n".join(
            f"{k}={v}" for k,v in sorted(fields.items()))
        TELEGRAM_KEY.verify(signature, check.encode())
        return True
    except (InvalidSignature, KeyError, ValueError, TypeError):
        return False

def valid_address(value):
    import binascii
    import re
    if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9_-]{48}",value):
        return False
    raw = base64.urlsafe_b64decode(value)
    return (raw[0] in (17,81) and raw[1]==0 and
            binascii.crc_hqx(raw[:-2],0)==int.from_bytes(raw[-2:],"big"))


def payment_key(db):
    row = db.execute("SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name='NOWPAYMENTS_API_KEY'").fetchone()
    return row[0].strip() if row else ""

@app.post("/admin/payment-status")
def payment_status():
    import re
    from decimal import Decimal
    body = request.get_json(silent=True)
    if not (TOKEN and DB and username and isinstance(body,dict) and isinstance(body.get("auth"),str)):
        return {},403
    try:
        uid = identify(body["auth"])
    except (ValueError,KeyError,TypeError):
        return {},403
    pid = body.get("payment_id")
    try:
        with connect() as db:
            db.execute("SET TRANSACTION READ ONLY")
            if not can_view_admin(db,uid,body["auth"]):
                return {},403
            if not isinstance(pid,str) or not re.fullmatch("[1-9][0-9]{0,39}",pid):
                return {},400
            secret = payment_key(db)
    except psycopg.Error:
        return dict(error="storage"),503
    if not secret:
        return dict(error="missing"),503
    try:
        r = requests.get("https://api.nowpayments.io/v1/payment/"+pid,
                         headers={"x-api-key":secret},timeout=(4,10),allow_redirects=False)
        if r.status_code in (401,403):
            return dict(error="key"),502
        if r.status_code in (404,429):
            return {},r.status_code
        if r.status_code != 200:
            return {},502
        data = r.json(parse_float=Decimal)
        if not isinstance(data,dict) or str(data.get("payment_id")) != pid:
            return {},502
        status = data.get("payment_status")
        if status not in ("waiting","confirming","confirmed","sending","partially_paid","finished","failed","refunded","expired"):
            return {},502
        currency = data.get("pay_currency")
        if not isinstance(currency,str) or not re.fullmatch("[a-zA-Z0-9_-]{1,32}",currency):
            return {},502
        result = dict(payment_id=pid,status=status,currency=currency.upper())
        for field in ("pay_amount","actually_paid"):
            value = data.get(field)
            if value is None and field=="actually_paid":
                result[field] = None
                continue
            if isinstance(value,Decimal) and value.is_finite() and -40 <= value.as_tuple().exponent <= 40:
                value = format(value,"f")
            if not re.fullmatch(r"[0-9]{1,40}(?:\.[0-9]{1,40})?",str(value)):
                return {},502
            result[field] = str(value)
        return result,200,{"Cache-Control":"no-store"}
    except (requests.RequestException,ValueError):
        return {},502

@app.post("/admin/review")
def review():
    body = request.get_json(silent=True)
    if not (TOKEN and DB and username and isinstance(body,dict) and isinstance(body.get("auth"),str)):
        return {},403
    try:
        uid = identify(body["auth"])
    except (ValueError,KeyError,TypeError):
        return {},403
    with connect() as db:
        if not can_view_admin(db,uid,body["auth"]):
            return {},403
        decision = body.get("decision")
        if decision == "wallet":
            address = body.get("address")
            if not valid_address(address):
                return {},400
            db.execute("""INSERT INTO tidefleet.wallet_settings(address,updated_by) VALUES(%s,%s)
                          ON CONFLICT(singleton) DO UPDATE SET address=excluded.address,
                          updated_by=excluded.updated_by,updated_at=now()""",(address,uid))
            return {"saved":True}
        rid = body.get("id")
        if decision not in ("approved","rejected") or type(rid) is not int or not 0<rid<2**53:
            return {},400
        row = db.execute("""UPDATE tidefleet.transfers
            SET status=%s,reviewed_by=%s,reviewed_at=now()
            WHERE id=%s AND kind=2 AND status='pending' RETURNING player,amount""",
            (decision,uid,rid)).fetchone()
        if not row:
            return {},409
        if decision == "rejected":
            player,amount = row
            state = db.execute("SELECT state FROM tidefleet.players WHERE id=%s FOR UPDATE",(player,)).fetchone()[0]
            state["bal"] = round(state["bal"]+float(amount),8)
            state["version"] += 1
            db.execute("UPDATE tidefleet.players SET state=%s WHERE id=%s",(Jsonb(state),player))
        return {"status":decision}

@app.post("/admin")
def admin():
    body = request.get_json(silent=True)
    if not (TOKEN and DB and username and isinstance(body,dict) and isinstance(body.get("auth"),str)):
        return {},403
    try:
        uid = identify(body["auth"])
    except (ValueError,KeyError,TypeError):
        return {},403
    with connect() as db:
        db.execute("SET TRANSACTION READ ONLY")
        if not can_view_admin(db,uid,body["auth"]):
            return {},403
        target = body.get("player")
        if target is not None and (type(target) is not int or not 0 < target < 2**53):
            return {},400
        count, invited = db.execute("SELECT count(*),count(parent) FROM tidefleet.players").fetchone()
        sums = db.execute("SELECT kind,sum(amount) FROM tidefleet.transfers WHERE status IN ('recorded','approved') GROUP BY kind").fetchall()
        totals = {k:float(n) for k,n in sums}
        profile = None
        if target:
            row = db.execute("""SELECT joined,state,rewards,
                (SELECT count(*) FROM tidefleet.players WHERE parent=p.id)
                FROM tidefleet.players p WHERE id=%s""",(target,)).fetchone()
            if not row:
                return {},404
            joined,state,rewards,refs = row
            profile = dict(id=target,joined=joined.isoformat(),balance=state.get("bal",4.04),
                           ships=state.get("n",2),rewards=float(rewards),refs=refs)
        query = "SELECT player,at_ms,kind,method,amount,status FROM tidefleet.transfers"
        if target:
            query += " WHERE player=%s"
        rows = db.execute(query+" ORDER BY id DESC LIMIT 20",(target,) if target else ()).fetchall()
        logs = [dict(player=i,at=a,kind=k,method=m,amount=float(n),status=status) for i,a,k,m,n,status in rows]
        wallet = db.execute("SELECT address FROM tidefleet.wallet_settings").fetchone()
        queue = db.execute("""SELECT id,player,at_ms,method,amount FROM tidefleet.transfers
            WHERE status='pending' AND kind=2 ORDER BY id LIMIT 50""").fetchall()
        pending = [dict(id=i,player=p,at=a,method=m,amount=float(n)) for i,p,a,m,n in queue]
        return dict(wallet=wallet[0] if wallet else "",pending=pending,players=count,invited=invited,deposits=totals.get(1,0),
                    withdrawals=totals.get(2,0),profile=profile,logs=logs),200,{"Cache-Control":"no-store"}

@app.post("/game")
def game():
    if not (TOKEN and DB and username):
        return {},503
    body = request.get_json()
    try:
        if not isinstance(body["auth"],str):
            return {},403
        uid = identify(body["auth"])
    except (ValueError,KeyError,TypeError):
        return {},403
    action = body.get("action")
    n = body.get("n")
    with connect() as db:
        db.execute("INSERT INTO tidefleet.players(id) VALUES (%s) ON CONFLICT DO NOTHING",(uid,))
        st,ref,parent = db.execute("SELECT state,rewards,parent FROM tidefleet.players WHERE id=%s FOR UPDATE",(uid,)).fetchone()
        now = int(time.time()*1000)
        today = datetime.now(timezone.utc).date().isoformat()
        if not st:
            st = dict(n=2,bal=4.04,pool=2.45,at=now,day="",version=0)
        if action != "read" and body.get("version") != st["version"]:
            return {},409
        st["pool"] += max(0,now-st["at"])*sum(DAILY[:st["n"]])/86400000
        st["at"] = now
        if action == "gift" and st["day"] != today:
            st["day"] = today
            st["bal"] += 3
        elif action == "loot":
            st["bal"] += st["pool"]
            st["pool"] = 0
        elif action == "buy" and type(n) is int and n==st["n"] and n<len(PRICES) and st["bal"]>=PRICES[n]:
            st["n"] += 1
            st["bal"] -= PRICES[n]
        elif action == "collect":
            st["bal"] += float(ref)
            ref = 0
        elif action in ("deposit","withdraw"):
            deposit = action=="deposit"
            method = body.get("method")
            if type(method) is not int or method not in (0,1) or type(n) not in (int,float) or not (1 if deposit else 3)<=n<=10000 or round(n,2)!=n:
                return {},400
            if not deposit and n>st["bal"]:
                return {},400
            st["bal"] += n if deposit else -n
            db.execute("INSERT INTO tidefleet.transfers(player,at_ms,kind,method,amount,status) VALUES(%s,%s,%s,%s,%s,%s)",(uid,now,1 if deposit else 2,method,n,"recorded" if deposit else "pending"))
            if deposit:
                db.execute("UPDATE tidefleet.players SET deposits=deposits+%s WHERE id=%s",(n,uid))
                if parent:
                    db.execute("UPDATE tidefleet.players SET rewards=rewards+%s*0.15 WHERE id=%s",(n,parent))
        elif action!="read":
            return {},400
        st["bal"]=round(st["bal"],8)
        st["version"] += int(action!="read")
        db.execute("UPDATE tidefleet.players SET state=%s,rewards=%s WHERE id=%s",(Jsonb(st),ref,uid))
        friends=[dict(id=i,date=d.isoformat(),n=float(v)) for i,(d,v) in enumerate(db.execute("SELECT joined,deposits FROM tidefleet.players WHERE parent=%s ORDER BY joined,id",(uid,)),1)]
        logs=[dict(at=a,tab=k,i=m,n=float(v),status=status) for a,k,m,v,status in db.execute("SELECT at_ms,kind,method,amount,status FROM tidefleet.transfers WHERE player=%s ORDER BY id DESC LIMIT 100",(uid,))]
        return dict(**st,admin=can_view_admin(db,uid,body["auth"]),bot=username,ref=float(ref),friends=friends,logs=logs)

def telegram(method, **kwargs):
    response = requests.post("https://api.telegram.org/bot"+TOKEN+"/"+method,json=kwargs,timeout=40)
    if not response.ok:
        print(f"Telegram {method} HTTP {response.status_code}", flush=True)
        raise RuntimeError("Telegram returned HTTP "+str(response.status_code))
    return response.json()["result"]

def handle_message(msg):
    parts = (msg.get("text") or "").split()
    if not parts or parts[0].lower() not in ("/start", "/start@" + username.lower()) or msg["chat"]["type"] != "private":
        return
    uid = msg["from"]["id"]
    parent = int(parts[1]) if len(parts)==2 and parts[1].isdecimal() and len(parts[1])<=16 else None
    try:
        register(uid, parent)
    except psycopg.Error:
        print("Player registration failed", flush=True)
        telegram("sendMessage", chat_id=uid, text="تعذّر تسجيل حسابك مؤقتًا. جرّب /start بعد دقيقة.")
        return
    if URL:
        key = dict(text="⚓ افتح التطبيق", web_app=dict(url=URL))
        telegram("sendMessage", chat_id=uid, text="أهلًا يا قبطان! اجمع الغنائم وطوّر أسطولك بعملات اللعبة.", reply_markup={"inline_keyboard":[[key]]})
    else:
        telegram("sendMessage", chat_id=uid, text="أهلًا يا قبطان! اتسجل حسابك. رابط اللعبة لسه قيد التجهيز، جرّب /start لاحقًا.")
    print("Telegram start reply sent", flush=True)


def listen():
    offset = 0
    print("Telegram polling started", flush=True)
    while True:
        try:
            for u in telegram("getUpdates",offset=offset,timeout=25,allowed_updates=["message"]):
                offset = u["update_id"]+1
                handle_message(u.get("message",{}))
        except Exception as error:
            print("Polling error",type(error).__name__,flush=True)
            time.sleep(5)

def vault_token():
    with connect() as db:
        row = db.execute(
            "SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name=%s",
            ("BOT_TOKEN",),
        ).fetchone()
    return (row[0] or "").strip() if row else ""


def configure_menu():
    global menu_ready
    button = dict(type="web_app", text="افتح التطبيق", web_app=dict(url=URL))
    try:
        telegram("setChatMenuButton", menu_button=button)
        current = telegram("getChatMenuButton")
        menu_ready = (current.get("type") == "web_app" and
                      current.get("web_app", {}).get("url", "").rstrip("/") == URL.rstrip("/"))
    except Exception:
        menu_ready = False
    print("Telegram menu verified" if menu_ready else "Telegram menu unavailable; retrying", flush=True)


def menu_worker():
    while not menu_ready:
        configure_menu()
        if not menu_ready:
            time.sleep(120)


def start_bot():
    global TOKEN, username
    while not username:
        try:
            TOKEN = vault_token()
            if TOKEN:
                username = telegram("getMe")["username"]
                break
            print("Waiting for BOT_TOKEN in Supabase Vault", flush=True)
        except psycopg.Error:
            print("Cannot read Supabase Vault. Check database permissions.", flush=True)
        except Exception:
            # Telegram request errors may include a URL containing the token.
            print("Telegram initialization failed. Check Vault and connectivity.", flush=True)
        time.sleep(30)
    threading.Thread(target=menu_worker, daemon=True).start()
    listen()


import sandbox
sandbox.install(app, connect, identify, can_view_admin, lambda: bool(TOKEN and username and DB))

if __name__ == "__main__":
    from waitress import serve
    if DB:
        migrate()
        threading.Thread(target=start_bot,daemon=True).start()
    serve(app,host="0.0.0.0",port=int(os.getenv("PORT","8080")))
