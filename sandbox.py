"""NOWPayments sandbox only. No payout addresses, live payments or game credits."""
import re
import uuid
from decimal import Decimal, InvalidOperation
import requests
from flask import request
import psycopg

ROOT = "https://api-sandbox.nowpayments.io/v1/"
CODES = ("ton", "gram", "usdtton", "btc", "eth", "ltc")
FINAL = ("finished", "failed", "refunded", "expired")
STATES = FINAL + ("waiting", "confirming", "confirmed", "sending", "partially_paid")

class GatewayError(Exception):
    pass

def key_from_vault(db):
    row = db.execute("""SELECT decrypted_secret FROM vault.decrypted_secrets
                        WHERE name='NOWPAYMENTS_SANDBOX_API_KEY'""").fetchone()
    return row[0].strip() if row else ""

def gateway(key, path, payload=None):
    try:
        res = requests.request("POST" if payload else "GET", ROOT + path,
            headers={"x-api-key":key}, json=payload, timeout=(4,10), allow_redirects=False)
        if not 200 <= res.status_code < 300:
            raise GatewayError("key" if res.status_code in (401,403) else "provider")
        data = res.json()
        if not isinstance(data, dict):
            raise GatewayError("provider")
        return data
    except (requests.RequestException, ValueError):
        raise GatewayError("provider") from None

def available(key):
    currencies = gateway(key,"currencies").get("currencies")
    if not isinstance(currencies,list):
        raise GatewayError("provider")
    found = {c.lower() for c in currencies if isinstance(c,str)}
    return [code for code in CODES if code in found]

def refresh(connect,key,row):
    order,pid,code,amount = row
    if not re.fullmatch("[0-9]{1,40}",pid):
        raise GatewayError("mismatch")
    data = gateway(key, "payment/"+pid)
    status = data.get("payment_status")
    try:
        valid = (str(data.get("payment_id")) == pid and data.get("order_id")==str(order)
            and str(data.get("pay_currency")).lower()==code
            and str(data.get("price_currency")).lower()=="usd"
            and Decimal(str(data.get("price_amount"))) == amount and status in STATES)
    except InvalidOperation:
        valid=False
    if not valid:
        raise GatewayError("mismatch")
    with connect() as db:
        db.execute("""UPDATE tidefleet.sandbox_payments SET status=%s WHERE order_id=%s
            AND status NOT IN ('finished','failed','refunded','expired')""",(status,order))

def summary(db,uid):
    rows=db.execute("""SELECT currency,amount,status,created_at FROM tidefleet.sandbox_payments
        WHERE player=%s ORDER BY created_at DESC LIMIT 15""",(uid,)).fetchall()
    total=db.execute("""SELECT coalesce(sum(amount),0) FROM tidefleet.sandbox_payments
        WHERE player=%s AND status='finished'""",(uid,)).fetchone()[0]
    return dict(total=float(total),orders=[dict(code=c,amount=float(n),status=s,date=d.isoformat())
                                          for c,n,s,d in rows])

def install(app, connect, identify, can_view_admin, ready):
    @app.post("/sandbox")
    def sandbox():
        body = request.get_json(silent=True)
        if not ready() or not isinstance(body,dict) or not isinstance(body.get("auth"),str):
            return {},403
        try:
            uid = identify(body["auth"])
        except (ValueError,KeyError,TypeError):
            return {},403
        action = body.get("action","list")
        if action not in ("list","create","check"):
            return {},400
        try:
            with connect() as db:
                if not can_view_admin(db,uid,body["auth"]):
                    return {},403
                key=key_from_vault(db)
                if not key:
                    return {"error":"missing"},503
            codes = available(key) if action != "check" else None
            if action == "create":
                code,n=body.get("code"),body.get("amount")
                if code not in codes or type(n) not in (float,int) or not 1<=n<=10000 or round(n,2)!=n:
                    return {},400
                order=uuid.uuid4()
                with connect() as db:
                    db.execute("SELECT id FROM tidefleet.players WHERE id=%s FOR UPDATE",(uid,))
                    if db.execute("""SELECT 1 FROM tidefleet.sandbox_payments WHERE player=%s
                          AND created_at>now()-interval '20 seconds'""",(uid,)).fetchone():
                        return {"error":"slow"},429
                    db.execute("""INSERT INTO tidefleet.sandbox_payments(order_id,player,currency,amount)
                                  VALUES (%s,%s,%s,%s)""",(order,uid,code,n))
                try:
                    response=gateway(key,"payment",dict(price_amount=n,price_currency="usd",
                        pay_currency=code,order_id=str(order),order_description="Tidefleet Sandbox",case="success"))
                    pid=str(response.get("payment_id"))
                    if not re.fullmatch("[0-9]{1,40}",pid):
                        raise GatewayError("provider")
                    with connect() as db:
                        db.execute("UPDATE tidefleet.sandbox_payments SET payment_id=%s,status='waiting' WHERE order_id=%s",(pid,order))
                except (GatewayError,psycopg.IntegrityError):
                    with connect() as db:
                        db.execute("UPDATE tidefleet.sandbox_payments SET status='failed' WHERE order_id=%s",(order,))
                    raise
            if action == "check":
                with connect() as db:
                    rows=db.execute("""SELECT order_id,payment_id,currency,amount FROM tidefleet.sandbox_payments
                        WHERE player=%s AND payment_id IS NOT NULL AND status NOT IN ('finished','expired','failed','refunded')
                        ORDER BY created_at DESC LIMIT 3""",(uid,)).fetchall()
                for row in rows:
                    refresh(connect,key,row)
            with connect() as db:
                return {**summary(db,uid),"codes":codes},200,{"Cache-Control":"no-store"}
        except GatewayError as err:
            return {"error":str(err)},502
        except psycopg.Error:
            return {"error":"storage"},503
