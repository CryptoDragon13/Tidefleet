"""Run only with TEST_DATABASE_URL on a disposable PostgreSQL database."""
import os, urllib.parse, hmac, time, json, secrets
import bot

bot.DB = os.environ["TEST_DATABASE_URL"]
bot.TOKEN = "local-test"
bot.username = "test_bot"
bot.migrate()
bot.migrate()
client = bot.app.test_client()
assert client.get("/").status_code == 200
assert client.get("/health").status_code == 200
assert client.post("/game",json={"auth":"bad"}).status_code == 403
a = secrets.randbelow(10**12)+1
b = a+1
bot.register(a)
bot.register(b,a)
bot.register(b,a)

def run(user, action="read", version=0, n=None, status=200):
    fields = dict(user=json.dumps(dict(id=user)),auth_date=str(int(time.time())))
    message = "\n".join(k+"="+v for k,v in sorted(fields.items())).encode()
    secret = hmac.digest(b"WebAppData",bot.TOKEN.encode(),"sha256")
    fields["hash"] = hmac.digest(secret,message,"sha256").hex()
    result = client.post("/game",json=dict(auth=urllib.parse.urlencode(fields),action=action,n=n,method=1,version=version))
    assert result.status_code==status,(result.status_code,result.data)
    return result.json

assert run(b,"deposit",0,10)["bal"]==14.04
run(b,"deposit",0,10,409)
assert run(a)["ref"]==1.52
assert run(a,"collect",0)["bal"]==5.56
assert run(a,"collect",1)["bal"]==5.56
assert run(b,"gift",1)["bal"]==17.04
run(b,"gift",2,None,400)
assert run(b,"buy",2,2)["n"]==3
run(b,"withdraw",3,100,400)
assert run(b,"withdraw",3,3)["bal"]==9.04
assert len(run(b)["logs"])==2
assert run(b,"loot",4)["bal"]>=11.49
print("PostgreSQL game tests passed")

# Simulate the Vault view inside a transaction that is always rolled back.
from unittest.mock import patch
from contextlib import nullcontext
with bot.connect() as db, db.transaction(force_rollback=True), patch.object(bot, "connect", return_value=nullcontext(db)):
    db.execute("CREATE SCHEMA vault")
    db.execute("CREATE TABLE vault.decrypted_secrets(name text, decrypted_secret text)")
    assert bot.vault_token() == ""
    db.execute("INSERT INTO vault.decrypted_secrets VALUES ('OTHER','ignore'),('BOT_TOKEN',' fake-token ')")
    assert bot.vault_token() == "fake-token"
    bot.username = ""
    with patch.object(bot, "telegram", return_value={"username":"test_bot"}) as api, patch.object(bot, "listen") as poll, patch.object(bot.threading, "Thread") as worker:
        bot.start_bot()
        api.assert_called_once_with("getMe")
        poll.assert_called_once()
        worker.return_value.start.assert_called_once()
    assert b"fake-token" not in client.get("/health").data
    print("Vault simulation passed")

msg = {"chat":{"type":"private"}, "text":"/start", "from":{"id":a}}
with patch.object(bot, "telegram") as api, patch.object(bot, "URL", ""):
    bot.handle_message(msg)
    assert api.call_count == 1 and "reply_markup" not in api.call_args.kwargs
with patch.object(bot, "telegram") as api, patch.object(bot, "URL", "https://example.org"):
    bot.handle_message(dict(msg, text="/start@test_bot"))
    assert api.call_args.kwargs["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"] == bot.URL
    bot.handle_message(dict(msg, chat={"type":"group"}))
    assert api.call_count == 1
print("Telegram start tests passed with and without domain")

with patch.dict(os.environ, {"APP_URL": ""}), patch.object(bot, "DOMAIN", ""):
    assert bot.game_url() == "https://tidefleet-production.up.railway.app/"
with patch.object(bot, "telegram", side_effect=[True, {"type":"web_app", "web_app":{"url":bot.URL}}]) as api:
    bot.configure_menu()
    assert bot.menu_ready and client.get("/health").json["menu_ready"]
    assert api.call_args_list[0].kwargs["menu_button"]["web_app"]["url"] == bot.URL
with patch.object(bot, "telegram", side_effect=RuntimeError):
    bot.configure_menu()
    assert not bot.menu_ready

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import base64
key = Ed25519PrivateKey.generate()
def signed_launch(uid):
    fields = dict(user=json.dumps(dict(id=uid)),auth_date=str(int(time.time())))
    content = "\n".join(k+"="+v for k,v in sorted(fields.items()))
    sig = key.sign((bot.TOKEN.split(":")[0]+":WebAppData\n"+content).encode())
    fields["signature"] = base64.urlsafe_b64encode(sig).decode().rstrip("=")
    raw = "\n".join(k+"="+v for k,v in sorted(fields.items())).encode()
    fields["hash"] = hmac.digest(hmac.digest(b"WebAppData",bot.TOKEN.encode(),"sha256"),raw,"sha256").hex()
    return urllib.parse.urlencode(fields)

with bot.connect() as db:
    db.execute("INSERT INTO tidefleet.admins(player) VALUES (%s)", (a,))
first, other = signed_launch(a),signed_launch(b)
assert client.post("/admin",json=dict(auth=first)).status_code == 403
with patch.object(bot,"TELEGRAM_KEY",key.public_key()):
    assert client.post("/game",json=dict(auth=first,action="read")).json["admin"]
    assert not client.post("/game",json=dict(auth=other,action="read")).json["admin"]
    assert client.post("/admin",json=dict(auth=other,player=a)).status_code == 403
    assert client.post("/admin",json=dict(auth=first)).json["players"]>=2
    assert client.post("/admin",json=dict(auth=first,player=b)).json["profile"]["ships"]==3
    assert client.post("/admin",json=dict(auth=first,player=-1)).status_code==400
print("Admin access tests passed")

import binascii
raw = bytes([81,0])+secrets.token_bytes(32)
addr = base64.urlsafe_b64encode(raw+binascii.crc_hqx(raw,0).to_bytes(2,"big")).decode()
with patch.object(bot,"TELEGRAM_KEY",key.public_key()):
    def decide(auth,decision,rid=0,address=None):
        return client.post("/admin/review",json=dict(auth=auth,decision=decision,id=rid,address=address))
    assert decide(other,"wallet",address=addr).status_code==403
    assert decide(first,"wallet",address="invalid").status_code==400
    assert decide(first,"wallet",address=addr).status_code==200
    overview = client.post("/admin",json=dict(auth=first)).json
    assert overview["wallet"] == addr
    rid = next(x["id"] for x in overview["pending"] if x["player"]==b)
    before = run(b)
    assert decide(other,"approved",rid).status_code==403
    assert decide(first,"rejected",rid).status_code==200
    assert decide(first,"rejected",rid).status_code==409
    after = run(b)
    assert abs(after["bal"]-before["bal"]-3)<1e-7
    held = run(b,"withdraw",after["version"],3)
    rid = next(x["id"] for x in client.post("/admin",json=dict(auth=first)).json["pending"] if x["player"]==b)
    assert decide(first,"approved",rid).status_code==200
    assert decide(first,"rejected",rid).status_code==409
    assert run(b)["bal"]==held["bal"] and run(b)["logs"][0]["status"]=="approved"
print("Manual review and public address tests passed")

import sandbox
from unittest.mock import Mock
def np_call(action,auth=first,code="usdtton"):
    return client.post("/sandbox",json=dict(action=action,auth=auth,code=code,amount=50))
payment={}
def fake_provider(method,url,**kw):
    assert url.startswith("https://api-sandbox.nowpayments.io/v1/")
    assert not kw["allow_redirects"]
    if url.endswith("/currencies"):
        data=dict(currencies=["btc","ton","usdtton","usdterc20"])
    elif method=="POST":
        payment.update(kw["json"],payment_id=4567,payment_status="finished")
        data={"payment_id":4567}
    else:
        assert url.endswith("/payment/4567")
        data=payment
    return Mock(status_code=200,json=lambda:data)
with patch.object(bot,"TELEGRAM_KEY",key.public_key()), patch.object(sandbox,"key_from_vault",return_value="") as key_store, patch.object(sandbox.requests,"request",side_effect=fake_provider):
    assert np_call("list",other).status_code==403
    assert np_call("list").json["error"]=="missing"
    key_store.return_value="local-test"
    assert np_call("list").json["codes"]==["ton","usdtton","btc"]
    assert np_call("create",code="eth").status_code==400
    previous=run(a)["bal"]
    assert np_call("create").json["total"]==0
    assert np_call("create").status_code==429
    payment["price_amount"]=51
    assert np_call("check").json["error"]=="mismatch"
    payment.update(price_amount="50.00",payment_status="confirmed")
    assert np_call("check").json["total"]==0
    payment["payment_status"]="finished"
    assert np_call("check").json["total"]==50
    assert np_call("check").json["total"]==50 and run(a)["bal"]==previous
print("Sandbox deposit isolation, currency filter and duplicate checks passed")

def lookup(auth=first,pid="4567"):
    return client.post("/admin/payment-status",json=dict(auth=auth,payment_id=pid))

with patch.object(bot,"TELEGRAM_KEY",key.public_key()), patch.object(bot,"payment_key",return_value="") as store, patch.object(bot.requests,"get") as get:
    previous=run(a)["bal"]
    assert lookup(other).status_code==403
    assert lookup(pid="../payment").status_code==400
    store.assert_not_called()
    assert lookup().json["error"]=="missing"
    get.assert_not_called()
    store.return_value="mock-key"
    response=get.return_value
    response.status_code=200
    data=dict(payment_id=4567,payment_status="partially_paid",pay_currency="ton",pay_amount="2",actually_paid="0.25",pay_address="private")
    response.json.return_value=data
    result=lookup()
    get.assert_called_once_with("https://api.nowpayments.io/v1/payment/4567",headers={"x-api-key":"mock-key"},timeout=(4,10),allow_redirects=False)
    assert result.json==dict(payment_id="4567",status="partially_paid",currency="TON",pay_amount="2",actually_paid="0.25")
    assert result.headers["Cache-Control"]=="no-store"
    data.update(payment_status="finished",actually_paid="2")
    assert lookup().json["status"]=="finished"
    data.update(payment_id=789)
    assert lookup().status_code==502
    response.status_code=302
    assert lookup().status_code==502
    get.side_effect=bot.requests.Timeout()
    assert lookup().status_code==502 and run(a)["bal"]==previous
print("Read-only merchant payment lookup tests passed")
