"""ZestShop: a shop and an admin panel that use nearly every ZestDB command.

- The catalog is read from the replicas (role `read`), the cart, orders and accounts from the primary (role `write`).
- The checkout is a Lua function (`call checkout`), and triggers guard prices and discounts (see shop.lua).
- The admin panel (role `admin`) shows the replicas, runs commands on any node, measures how fast a write reaches the
  replicas, and manages products, orders, archives, settings, users and scripts.
"""
import hashlib
import itertools
import json
import os
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from zest import Zest, ZestError, quote, trace

PRIMARY = os.environ.get("ZEST_PRIMARY", "127.0.0.1:7321")
REPLICAS = [a for a in os.environ.get("ZEST_REPLICAS", "").split(",") if a]
GRAFANA_URL = os.environ.get("GRAFANA_URL", "http://localhost:3000")
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "http://localhost:9090")

SUCCESS, KEY_NOT_FOUND, KEY_EXISTS, VALUE_MISMATCH = 0, 200, 207, 208
SESSION_TTL = 1800  # seconds, renewed on every page
CART_TTL = 3600
USER = re.compile(r"[a-z0-9_]{3,20}")
PRODUCT = re.compile(r"[a-z0-9-]{1,24}")

shop = Zest("primary", PRIMARY, "shop", os.environ.get("ZEST_SHOP_PASSWORD", "shop-secret"))
replica_names = [f"replica{i + 1}" for i in range(len(REPLICAS))]
readers = [Zest(name, a, "reader", os.environ.get("ZEST_READER_PASSWORD", "reader-secret")) for name, a in zip(replica_names, REPLICAS)]
admins = {"primary": Zest("primary", PRIMARY, "admin", os.environ.get("ZEST_ADMIN_PASSWORD", "admin-secret"))}
admins.update({name: Zest(name, a, "admin", os.environ.get("ZEST_ADMIN_PASSWORD", "admin-secret")) for name, a in zip(replica_names, REPLICAS)})
next_reader = itertools.cycle(range(len(readers))) if readers else None
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
SCRIPT = (Path(__file__).parent / "shop.lua").read_text()

SEED = [
    ("espresso", "Espresso beans", "1 kg of dark roast", 1890, 40),
    ("grinder", "Hand grinder", "Ceramic burrs, 30 settings", 4900, 12),
    ("kettle", "Gooseneck kettle", "1 L, for pour-over", 3500, 8),
    ("mug", "Enamel mug", "350 ml", 1200, 100),
    ("filters", "Paper filters", "Pack of 100", 650, 250),
]


# --- helpers -------------------------------------------------------------------------------------------------------

def pairs(rows) -> dict:
    """The response of getby (a list of {key: value}) as one dict."""
    return {k: v for row in rows or [] for k, v in row.items()}


def as_json(value):
    """A stored JSON value: `get` returns it as an object, `getby` as a string."""
    return json.loads(value) if isinstance(value, str) else value


def suffix(key: str, prefix: str) -> str:
    return key[len(prefix):]


def reader() -> Zest:
    """The next replica that answers, or the primary if none does."""
    for _ in range(len(readers)):
        db = readers[next(next_reader)]
        try:
            db.run("exists ping")
            return db
        except (OSError, ConnectionError, ZestError):
            continue
    return shop


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_hex(16)
    return salt, hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 100_000).hex()


def redirect(path: str, msg: str = "", err: str = "") -> RedirectResponse:
    query = "&".join(f"{k}={v}" for k, v in (("msg", msg), ("err", err)) if v)
    return RedirectResponse(path + ("?" + query.replace(" ", "+") if query else ""), status_code=303)


def check(pattern: re.Pattern, value: str, what: str) -> str:
    if not pattern.fullmatch(value):
        raise HTTPException(422, f"invalid {what}")
    return value


def wait_for_primary() -> None:
    deadline = time.time() + 120
    while True:
        try:
            admins["primary"].run("info")
            return
        except (OSError, ConnectionError, ZestError):
            if time.time() > deadline:
                raise
            time.sleep(1)


def load_script() -> dict:
    return admins["primary"].run(f"script load shop {quote(SCRIPT)}")


def seed() -> None:
    if shop.value("count sw product:") != "0":
        return
    commands = []
    for pid, name, description, price, stock in SEED:
        commands += [f"setnx product:{pid} {quote(json.dumps({'name': name, 'description': description}))}",
                     f'set price:{pid} "{price}"', f'set stock:{pid} "{stock}"']
    commands.append(f'setex sale:mug {6 * 3600} "20"')
    shop.batch(commands)
    salt, digest = hash_password("admin")
    shop.run(f"setnx account:admin {quote(json.dumps({'salt': salt, 'hash': digest, 'admin': True}))}", ok=(0, KEY_EXISTS))


@asynccontextmanager
async def lifespan(_):
    wait_for_primary()
    load_script()
    seed()
    yield


app = FastAPI(title="ZestShop", lifespan=lifespan)


@app.middleware("http")
async def record_commands(request: Request, call_next):
    trace.set([])
    return await call_next(request)


@app.exception_handler(ZestError)
def zest_error(request: Request, error: ZestError):
    if request.url.path.startswith("/admin/api") or request.method == "GET":
        return JSONResponse({"detail": str(error)}, status_code=502)
    return redirect(urlparse(request.headers.get("referer", "/")).path or "/", err=str(error))


# --- accounts and sessions -----------------------------------------------------------------------------------------

def current_user(request: Request) -> dict | None:
    sid = request.cookies.get("sid", "")
    if not re.fullmatch(r"[0-9a-f]{32}", sid):
        return None
    name, _, ttl = shop.batch([f"get session:{sid}", f"expire session:{sid} {SESSION_TTL}", f"ttl session:{sid}"])
    if name["code"] != SUCCESS:
        return None
    account = shop.run(f"get account:{name['response']}", ok=(0, KEY_NOT_FOUND))
    if account["code"] != SUCCESS:
        return None
    return {"name": name["response"], "admin": as_json(account["response"]).get("admin", False), "session_ttl": int(ttl["response"])}


def require_user(request: Request) -> dict:
    user = current_user(request)
    if user is None:
        raise HTTPException(303, headers={"Location": "/login?err=Log+in+first"})
    return user


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if not user["admin"]:
        raise HTTPException(403, "admins only")
    return user


def render(request: Request, name: str, user: dict | None, **context) -> HTMLResponse:
    return templates.TemplateResponse(request, name, {
        "user": user, "msg": request.query_params.get("msg"), "err": request.query_params.get("err"),
        "commands": trace.get() or [], "grafana": GRAFANA_URL, "prometheus": PROMETHEUS_URL, **context})


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html", current_user(request))


@app.post("/login")
def login(name: str = Form(...), password: str = Form(...)):
    account = shop.run(f"get account:{check(USER, name, 'user name')}", ok=(0, KEY_NOT_FOUND))
    if account["code"] == SUCCESS:
        stored = as_json(account["response"])
        if secrets.compare_digest(hash_password(password, stored["salt"])[1], stored["hash"]):
            sid = secrets.token_hex(16)
            shop.run(f"setex session:{sid} {SESSION_TTL} {quote(name)}")
            response = redirect("/", msg=f"Welcome {name}")
            response.set_cookie("sid", sid, max_age=SESSION_TTL, httponly=True, samesite="lax")
            return response
    return redirect("/login", err="Wrong user name or password")


@app.post("/register")
def register(name: str = Form(...), password: str = Form(...)):
    check(USER, name, "user name (3 to 20 of a-z, 0-9, _)")
    salt, digest = hash_password(password)
    if shop.run(f"setnx account:{name} {quote(json.dumps({'salt': salt, 'hash': digest, 'admin': False}))}", ok=(0, KEY_EXISTS))["code"] == KEY_EXISTS:
        return redirect("/login", err="This name is taken")
    return login(name, password)


@app.post("/logout")
def logout(request: Request):
    sid = request.cookies.get("sid", "")
    if re.fullmatch(r"[0-9a-f]{32}", sid):
        shop.run(f"del session:{sid}", ok=(0, KEY_NOT_FOUND))
    response = redirect("/", msg="Logged out")
    response.delete_cookie("sid")
    return response


# --- shop ----------------------------------------------------------------------------------------------------------

def catalog() -> tuple[list[dict], str, float]:
    start = time.perf_counter()
    db = reader()
    products, prices, stocks, sales = db.batch(["gb sw product:", "gb sw price:", "gb sw stock:", "gb sw sale:"])
    sales = pairs(sales["response"])
    ttls = dict(zip(sales, (r["response"] for r in db.batch([f"ttl {k}" for k in sales])))) if sales else {}
    prices, stocks = pairs(prices["response"]), pairs(stocks["response"])
    items = []
    for key, value in sorted(pairs(products["response"]).items()):
        pid = suffix(key, "product:")
        price = int(prices.get(f"price:{pid}", 0))
        sale = int(sales.get(f"sale:{pid}", 0))
        items.append({"id": pid, **as_json(value), "price": price, "stock": int(stocks.get(f"stock:{pid}", 0)), "sale": sale,
                      "final": price - price * sale // 100, "sale_ttl": int(ttls.get(f"sale:{pid}", -2))})
    return items, db.node, (time.perf_counter() - start) * 1000


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    user = current_user(request)
    items, node, ms = catalog()
    return render(request, "shop.html", user, items=items, node=node, ms=ms)


@app.post("/cart/add")
def cart_add(pid: str = Form(...), user: dict = Depends(require_user)):
    key = f"cart:{user['name']}:{check(PRODUCT, pid, 'product')}"
    if shop.value(f"exists product:{pid}") != "true":
        return redirect("/", err="No such product")
    shop.run(f"incr {key}")  # run() raises on a refusal, readOnly for one
    shop.run(f"expire {key} {CART_TTL}")
    return redirect("/", msg="Added to the cart")


@app.get("/cart", response_class=HTMLResponse)
def cart(request: Request, user: dict = Depends(require_user)):
    prefix = f"cart:{user['name']}:"
    rows = []
    for key, qty in sorted(pairs(shop.value(f"gb sw {prefix}")).items()):
        pid = suffix(key, prefix)
        ttl, product = shop.batch([f"ttl {key}", f"get product:{pid}"])
        name = as_json(product["response"])["name"] if product["code"] == SUCCESS else "(removed)"
        rows.append({"id": pid, "qty": int(qty), "ttl": int(ttl["response"]), "name": name})
    total = int(shop.value(f"call cart_total {quote(user['name'])}") or 0)
    return render(request, "cart.html", user, rows=rows, total=total)


@app.post("/cart/change")
def cart_change(pid: str = Form(...), delta: int = Form(...), user: dict = Depends(require_user)):
    key = f"cart:{user['name']}:{check(PRODUCT, pid, 'product')}"
    left = int(shop.value(f"incr {key} {delta}" if delta > 0 else f"decr {key} {-delta}"))
    if left <= 0:
        shop.run(f"del {key}", ok=(0, KEY_NOT_FOUND))
    return redirect("/cart")


@app.post("/cart/keep")
def cart_keep(user: dict = Depends(require_user)):
    keys = list(pairs(shop.value(f"gb sw cart:{user['name']}:")))
    if keys:
        shop.batch([f"persist {k}" for k in keys])
    return redirect("/cart", msg="Your cart no longer expires")


@app.post("/cart/clear")
def cart_clear(user: dict = Depends(require_user)):
    shop.run(f"delby sw cart:{user['name']}:")
    return redirect("/cart", msg="Cart emptied")


@app.post("/checkout")
def checkout(user: dict = Depends(require_user)):
    reply = shop.run(f"call checkout {quote(user['name'])}", ok=(0, 600, 602, 603))
    if reply["code"] == 602:
        return redirect("/cart", err="The shop script is not loaded: an admin can load it from the Scripts tab")
    if reply["code"] != SUCCESS:  # the script refused: empty cart, missing stock...
        return redirect("/cart", err=reply["response"])
    return redirect("/orders", msg=f"Order {reply['response']} placed")


@app.get("/orders", response_class=HTMLResponse)
def orders(request: Request, user: dict = Depends(require_user)):
    name = user["name"]
    found = pairs(shop.value(f"gb sw order:{name}:"))
    statuses = pairs(shop.value(f"gb sw status:{name}:"))
    rows = [{**as_json(v), "status": statuses.get("status:" + suffix(k, "order:"), "?")} for k, v in sorted(found.items(), reverse=True)]
    return render(request, "orders.html", user, rows=rows, count=shop.value(f"count sw order:{name}:"))


# --- admin: pages and forms ----------------------------------------------------------------------------------------

@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, user: dict = Depends(require_admin)):
    db = admins["primary"]
    items, _, _ = catalog()
    found, statuses, audit = (r["response"] for r in db.batch(["gb sw order:", "gb sw status:", "gb sw audit:"]))
    statuses, audit = pairs(statuses), pairs(audit)
    all_orders = [{"key": k, **as_json(v), "status": statuses.get("status:" + suffix(k, "order:"), "?"),
                   "by": audit.get("audit:" + k, "?")} for k, v in sorted(pairs(found).items())]
    config, saves, users, scripts, info = (r["response"] for r in db.batch(["gcfg", "lsaves", "user ls", "script ls", "info"]))
    return render(request, "admin.html", user, items=items, orders=all_orders, config=config, saves=list(reversed(saves or [])),
                  users=users, scripts=scripts, info=info, nodes=list(admins), now_ms=int(time.time() * 1000))


@app.post("/admin/product")
def admin_product(pid: str = Form(...), name: str = Form(...), description: str = Form(""), price: int = Form(...),
                  stock: int = Form(...), _: dict = Depends(require_admin)):
    check(PRODUCT, pid, "product id (a-z, 0-9, -)")
    value = quote(json.dumps({"name": name, "description": description}))
    if shop.run(f"setnx product:{pid} {value}", ok=(0, KEY_EXISTS))["code"] == KEY_EXISTS:
        return redirect("/admin", err=f"{pid} exists already")
    replies = shop.batch([f'set price:{pid} "{price}"', f'set stock:{pid} "{stock}"'])
    if replies[0]["code"] != SUCCESS:  # the price_is_cents trigger refused it
        shop.run(f"del product:{pid}")
        return redirect("/admin", err=replies[0]["response"])
    return redirect("/admin", msg=f"{pid} added")


@app.post("/admin/price")
def admin_price(pid: str = Form(...), old: str = Form(...), new: str = Form(...), _: dict = Depends(require_admin)):
    reply = shop.run(f"cas price:{check(PRODUCT, pid, 'product')} {quote(old)} {quote(new)}", ok=(0, VALUE_MISMATCH, 603))
    if reply["code"] == VALUE_MISMATCH:
        return redirect("/admin", err=f"The price of {pid} changed meanwhile: reload and try again")
    if reply["code"] != SUCCESS:
        return redirect("/admin", err=reply["response"])
    return redirect("/admin", msg=f"Price of {pid} changed")


@app.post("/admin/restock")
def admin_restock(pid: str = Form(...), n: int = Form(...), _: dict = Depends(require_admin)):
    left = shop.value(f"incr stock:{check(PRODUCT, pid, 'product')} {n}")
    return redirect("/admin", msg=f"Stock of {pid}: {left}")


@app.post("/admin/sale")
def admin_sale(pid: str = Form(...), action: str = Form(...), percent: int = Form(10), minutes: int = Form(60),
               _: dict = Depends(require_admin)):
    key = f"sale:{check(PRODUCT, pid, 'product')}"
    until = int(time.time() * 1000) + minutes * 60_000
    command = {"start": f'setexat {key} {until} "{percent}"', "extend": f"expireat {key} {until}",
               "permanent": f"persist {key}", "end": f"del {key}"}.get(action)
    if command is None:
        raise HTTPException(422, "unknown action")
    reply = shop.run(command, ok=(0, KEY_NOT_FOUND, 603))
    if reply["code"] != SUCCESS:
        return redirect("/admin", err=reply["response"] or f"{pid} has no sale")
    return redirect("/admin", msg=f"Sale on {pid}: {action}")


@app.post("/admin/product/delete")
def admin_product_delete(pid: str = Form(...), _: dict = Depends(require_admin)):
    shop.run(f"del product:{check(PRODUCT, pid, 'product')}")  # the product_cascade trigger removes the rest
    return redirect("/admin", msg=f"{pid} deleted, with its price, stock and sale")


@app.post("/admin/orders")
def admin_orders(action: str = Form(...), _: dict = Depends(require_admin)):
    if action == "ship":
        n = shop.run('setby sw status: "shipped"')["affectedRows"]
        return redirect("/admin", msg=f"{n} orders marked shipped")
    if action == "purge":
        n = sum(r["affectedRows"] for r in shop.batch(["delby sw order:", "delby sw status:", "delby sw audit:"]))
        return redirect("/admin", msg=f"{n} keys deleted")
    raise HTTPException(422, "unknown action")


@app.post("/admin/db")
def admin_db(action: str = Form(...), archive: str = Form(""), _: dict = Depends(require_admin)):
    db = admins["primary"]
    if action == "restore":
        if not re.fullmatch(r"zestdb_archive_[0-9_.-]+\.zip", archive):
            raise HTTPException(422, "invalid archive name")
        db.run(f"restore {archive}")
        return redirect("/admin", msg=f"Restored {archive}: the replicas get a full sync")
    commands = {"save": "save", "flush": "flush", "reload": "reload", "readonly-on": "scfg readOnly true", "readonly-off": "scfg readOnly false"}
    if action not in commands:
        raise HTTPException(422, "unknown action")
    db.run(commands[action])
    return redirect("/admin", msg=f"{commands[action]}: done")


@app.post("/admin/users")
def admin_users(action: str = Form(...), name: str = Form(...), password: str = Form(""), role: str = Form("write"),
                _: dict = Depends(require_admin)):
    check(re.compile(r"[A-Za-z0-9_.-]{1,64}"), name, "user name")
    if role not in ("read", "write", "admin", "replica"):
        raise HTTPException(422, "invalid role")
    commands = {"add": f"user add {name} {quote(password)} {role}", "passwd": f"user passwd {name} {quote(password)}",
                "role": f"user role {name} {role}", "del": f"user del {name}"}
    if action not in commands:
        raise HTTPException(422, "unknown action")
    admins["primary"].run(commands[action])
    return redirect("/admin", msg=f"user {action} {name}: done")


@app.post("/admin/script")
def admin_script(action: str = Form(...), _: dict = Depends(require_admin)):
    if action == "load":
        load_script()
    elif action == "unload":
        admins["primary"].run("script del shop")
    else:
        raise HTTPException(422, "unknown action")
    return redirect("/admin", msg=f"script {action}: done")


# --- admin: JSON API for the live panels ---------------------------------------------------------------------------

class ConsoleCommand(BaseModel):
    node: str
    command: str = Field(min_length=1, max_length=100_000)


class ReplicationTest(BaseModel):
    writes: int = Field(default=1, ge=1, le=100_000)


@app.get("/admin/api/nodes")
def api_nodes(_: dict = Depends(require_admin)) -> list[dict]:
    nodes = []
    for name, db in admins.items():
        start = time.perf_counter()
        try:
            info = db.value("info")
            nodes.append({"node": name, "up": True, "ms": round((time.perf_counter() - start) * 1000, 2), **info["replication"],
                          "keys": info["keys"], "diskBytes": info["diskBytes"], "cacheHitRatio": info["cacheHitRatio"]})
        except (OSError, ConnectionError, ZestError) as e:
            nodes.append({"node": name, "up": False, "error": str(e)})
    primary = next((n for n in nodes if n["node"] == "primary" and n["up"]), None)
    for n in nodes:
        if n["up"] and n.get("role") == "replica" and primary:
            n["lag"] = primary["nextSeq"] - n["nextSeq"]
    return nodes


@app.post("/admin/api/console")
def api_console(body: ConsoleCommand, _: dict = Depends(require_admin)) -> dict:
    if body.node not in admins:
        raise HTTPException(422, "unknown node")
    start = time.perf_counter()
    reply = admins[body.node].batch([body.command])[0]
    return {**reply, "node": body.node, "ms": round((time.perf_counter() - start) * 1000, 2)}


@app.get("/admin/api/keys")
def api_keys(node: str, prefix: str = "", _: dict = Depends(require_admin)) -> dict:
    if node not in admins or not re.fullmatch(r"[A-Za-z0-9:_.-]{0,64}", prefix):
        raise HTTPException(422, "invalid node or prefix")
    db = admins[node]
    keys = db.value(f"keys sw {prefix} lim 200" if prefix else "keys lim 200")
    count = db.value(f"count sw {prefix}" if prefix else "count")
    details = db.batch([c for k in keys for c in (f"get {k}", f"ttl {k}")]) if keys else []
    value = lambda v: v if isinstance(v, str) else json.dumps(v)
    return {"count": int(count), "keys": [{"key": k, "value": value(details[2 * i]["response"]), "ttl": int(details[2 * i + 1]["response"])}
                                          for i, k in enumerate(keys)]}


def wait_on_replicas(start: float, done) -> dict:
    """Polls every replica in parallel until done(replica) is true: the milliseconds since `start`, or None after 10 s."""
    results = {}

    def poll(name: str) -> None:
        while time.perf_counter() - start < 10:
            try:
                if done(admins[name]):
                    results[name] = round((time.perf_counter() - start) * 1000, 2)
                    return
            except (OSError, ConnectionError, ZestError):
                time.sleep(0.05)
        results[name] = None

    threads = [threading.Thread(target=poll, args=(name,)) for name in replica_names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


@app.post("/admin/api/replication-test")
def api_replication_test(body: ReplicationTest, _: dict = Depends(require_admin)) -> dict:
    """Writes on the primary, then measures when each replica holds the writes."""
    primary = admins["primary"]
    token = secrets.token_hex(8)
    start = time.perf_counter()
    if body.writes == 1:
        primary.run(f"set repltest:last {quote(token)}")
        acked = (time.perf_counter() - start) * 1000
        replicas = wait_on_replicas(start, lambda db: db.run("get repltest:last", ok=(0, KEY_NOT_FOUND))["response"] == token)
    else:
        for i in range(0, body.writes, 1000):
            primary.batch([f"set repltest:{token}:{j} {quote(token)}" for j in range(i, min(i + 1000, body.writes))])
        acked = (time.perf_counter() - start) * 1000
        target = primary.value("info")["replication"]["nextSeq"]
        replicas = wait_on_replicas(start, lambda db: db.value("info")["replication"]["nextSeq"] >= target)
        primary.run("delby sw repltest:")
    # total_ms counts from the moment the write was sent; after_ack_ms from the primary's reply
    return {"writes": body.writes, "primary_ms": round(acked, 2),
            "replicas": {name: {"total_ms": ms, "after_ack_ms": None if ms is None else round(max(ms - acked, 0), 2)}
                         for name, ms in replicas.items()}}
