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
