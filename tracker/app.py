import os
import secrets
import threading
from functools import wraps

from flask import Flask, jsonify, request, session, redirect, send_from_directory, abort

from . import db, ledger, scanner
from .parser import parse_message, parse_parts

HERE = os.path.dirname(__file__)
app = Flask(__name__, static_folder=os.path.join(HERE, "static"), static_url_path="/static")
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("RENDER") is not None,
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
)
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")

db.init()
scanner.start_nightly()


@app.teardown_appcontext
def _td(exc):
    # end the request's transaction either way so no connection sits "idle in transaction"
    try:
        db.rollback() if exc else db.commit()
    except Exception:
        pass


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("ok"):
            if request.path.startswith("/api/"):
                return jsonify(error="login required"), 401
            return redirect("/login")
        return f(*a, **k)
    return w


def bad(msg, code=400):
    return jsonify(error=msg), code


# ---------------------------------------------------------------- pages

@app.get("/login")
def login_page():
    return send_from_directory(app.static_folder, "login.html")


@app.post("/login")
def login():
    pw = request.form.get("password") or ""
    if APP_PASSWORD and secrets.compare_digest(pw, APP_PASSWORD):
        session.permanent = True
        session["ok"] = True
        return redirect("/")
    return redirect("/login?bad=1")


@app.get("/logout")
def logout():
    session.clear()
    return redirect("/login")


@app.get("/")
@login_required
def home():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/s/<token>")
def share_page(token):
    if not db.one("SELECT id FROM shares WHERE token = ?", (token,)):
        abort(404)
    return send_from_directory(app.static_folder, "share.html")


@app.get("/healthz")
def health():
    return "ok"


# ---------------------------------------------------------------- read API

@app.get("/api/summary")
@login_required
def summary():
    return jsonify(
        stats=ledger.stats(),
        stages=ledger.items_by_stage(),
        on_hand=ledger.on_hand(),
        sales=ledger.sales(),
        last_scan=db.kv_get("last_scan_at"),
        scan=_scan_state,
    )


@app.get("/api/accounts")
@login_required
def accounts():
    rows = db.q("SELECT id, label, email, imap_host, imap_port, folder, last_scan_at, last_error FROM accounts ORDER BY id")
    return jsonify(rows)


@app.get("/api/shares")
@login_required
def shares():
    return jsonify(db.q("SELECT * FROM shares ORDER BY id DESC"))


@app.get("/api/public/<token>")
def public_inventory(token):
    sh = db.one("SELECT * FROM shares WHERE token = ?", (token,))
    if not sh:
        return bad("not found", 404)
    rows = ledger.on_hand()
    show = bool(sh["show_prices"])
    items = [
        {"name": r["name"], "image_url": r["image_url"], "qty": r["qty"], **({"avg_cost": r["avg_cost"], "value": r["value"]} if show else {})}
        for r in rows
    ]
    out = {"label": sh["label"], "show_prices": show, "items": items, "total_units": sum(r["qty"] for r in rows)}
    if show:
        out["inventory_value"] = round(sum(r["value"] for r in rows), 2)
    return jsonify(out)


# ---------------------------------------------------------------- email accounts + scanning

@app.post("/api/accounts")
@login_required
def add_account():
    d = request.json or {}
    email_addr = (d.get("email") or "").strip()
    pw = (d.get("password") or "").replace(" ", "")
    if "@" not in email_addr or not pw:
        return bad("Email and app password are required")
    host = (d.get("imap_host") or "").strip() or scanner.guess_host(email_addr)
    port = int(d.get("imap_port") or 993)
    folder = (d.get("folder") or "").strip() or "INBOX"
    if db.one("SELECT id FROM accounts WHERE lower(email) = lower(?) AND folder = ?", (email_addr, folder)):
        return bad("That inbox is already connected")
    try:
        scanner.test_login(host, port, email_addr, pw)
    except Exception as e:
        return bad(f"Couldn't log in to {host}: {e}")
    aid = db.ex(
        "INSERT INTO accounts (label, email, imap_host, imap_port, password_enc, folder, created_at) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (d.get("label") or email_addr, email_addr, host, port, scanner.encrypt(pw), folder, ledger.now()),
    )
    db.commit()
    return jsonify(id=aid)


@app.delete("/api/accounts/<int:aid>")
@login_required
def del_account(aid):
    db.ex("DELETE FROM accounts WHERE id = ?", (aid,))
    db.commit()
    return jsonify(ok=True)


_scan_state = {"running": False, "log": []}


def _run_scan(days):
    _scan_state.update(running=True, log=["Scanning…"])
    try:
        _scan_state["log"] = scanner.scan_all(days=days)
    except Exception as e:
        _scan_state["log"] = [f"Scan failed: {e}"]
    finally:
        _scan_state["running"] = False


@app.post("/api/scan")
@login_required
def scan():
    if _scan_state["running"]:
        return jsonify(_scan_state)
    days = (request.json or {}).get("days")
    threading.Thread(target=_run_scan, args=(days,), daemon=True).start()
    return jsonify(running=True, log=["Scanning…"])


@app.get("/api/scan")
@login_required
def scan_status():
    return jsonify(_scan_state)


@app.post("/api/import-email")
@login_required
def import_email():
    """Upload .eml files (or paste raw email source) for retailers outside the connected inboxes."""
    evs = []
    for f in request.files.getlist("files"):
        evs.append(parse_message(f.read()))
    raw = request.form.get("raw") if request.form else (request.get_json(silent=True) or {}).get("raw")
    if raw:
        if raw.lstrip().lower().startswith(("received:", "from:", "delivered-to:", "return-path:", "mime-version:", "date:", "subject:")):
            evs.append(parse_message(raw.encode()))
        else:
            d = request.form if request.form else (request.get_json(silent=True) or {})
            evs.append(parse_parts(d.get("sender") or "", d.get("subject") or "", None, html=raw if "<" in raw else None, text=raw))
    done = []
    for ev in evs:
        if ev:
            ledger.apply_event(ev)
            done.append({k: ev[k] for k in ("retailer", "kind", "order_number")} | {"items": len(ev["items"])})
    db.commit()
    if not done:
        return bad("Couldn't find an order in that email")
    return jsonify(imported=done)


# ---------------------------------------------------------------- manual edits

@app.post("/api/orders")
@login_required
def manual_order():
    d = request.json or {}
    items = [i for i in d.get("items", []) if (i.get("name") or "").strip()]
    if not items:
        return bad("Add at least one item")
    number = (d.get("order_number") or "").strip() or ("MANUAL-" + secrets.token_hex(3).upper())
    oid, _ = ledger.get_or_create_order(
        (d.get("retailer") or "Other").strip(), number, order_date=d.get("order_date") or ledger.now(), source="manual"
    )
    stage = d.get("stage", "ordered")
    for it in items:
        price = float(it["unit_price"]) if it.get("unit_price") not in (None, "") else None
        iid = ledger.add_item(oid, it["name"].strip(), int(it.get("qty") or 1), price, price, (it.get("image_url") or None))
        _set_stage(iid, stage)
    db.commit()
    return jsonify(id=oid)


def _set_stage(iid, stage):
    it = db.one("SELECT * FROM items WHERE id = ?", (iid,))
    if not it:
        return
    live = it["qty"]
    stamp = ledger.now()
    if stage == "ordered":
        db.ex("UPDATE items SET qty_shipped = 0, qty_delivered = 0, qty_cancelled = 0 WHERE id = ?", (iid,))
    elif stage == "shipped":
        db.ex("UPDATE items SET qty_shipped = ?, qty_delivered = 0, qty_cancelled = 0, shipped_at = COALESCE(shipped_at, ?) WHERE id = ?", (live, stamp, iid))
    elif stage == "delivered":
        db.ex("UPDATE items SET qty_shipped = ?, qty_delivered = ?, qty_cancelled = 0, delivered_at = COALESCE(delivered_at, ?) WHERE id = ?", (live, live, stamp, iid))
    elif stage == "cancelled":
        db.ex("UPDATE items SET qty_cancelled = qty - qty_delivered WHERE id = ?", (iid,))
    ledger.sync_stock(iid)


@app.post("/api/items/<int:iid>/stage")
@login_required
def item_stage(iid):
    stage = (request.json or {}).get("stage")
    if stage not in ("ordered", "shipped", "delivered", "cancelled"):
        return bad("bad stage")
    _set_stage(iid, stage)
    db.commit()
    return jsonify(ok=True)


@app.patch("/api/items/<int:iid>")
@login_required
def edit_item(iid):
    d = request.json or {}
    allowed = {"name": str, "qty": int, "unit_price": float, "unit_cost": float, "image_url": str}
    sets, vals = [], []
    for k, t in allowed.items():
        if k in d:
            v = d[k]
            v = None if v in ("", None) else t(v)
            sets.append(f"{k} = ?")
            vals.append(v)
    if not sets:
        return bad("nothing to change")
    db.ex(f"UPDATE items SET {', '.join(sets)} WHERE id = ?", (*vals, iid))
    it = db.one("SELECT * FROM items WHERE id = ?", (iid,))
    # keep quantities consistent if qty was lowered
    cap = it["qty"]
    db.ex(
        "UPDATE items SET qty_cancelled = MIN(qty_cancelled, ?), qty_shipped = MIN(qty_shipped, ?), qty_delivered = MIN(qty_delivered, ?) WHERE id = ?"
        if not db.IS_PG else
        "UPDATE items SET qty_cancelled = LEAST(qty_cancelled, %s), qty_shipped = LEAST(qty_shipped, %s), qty_delivered = LEAST(qty_delivered, %s) WHERE id = %s",
        (cap, cap, cap, iid),
    )
    ledger.sync_stock(iid)
    if "image_url" in d and d["image_url"]:
        ledger.get_or_create_product(it["name"], d["image_url"])
    db.commit()
    return jsonify(ok=True)


@app.delete("/api/orders/<int:oid>")
@login_required
def delete_order(oid):
    sold = db.one(
        "SELECT COUNT(*) AS n FROM lots l JOIN items i ON i.id = l.item_id WHERE i.order_id = ? AND l.qty_remaining < l.qty_in",
        (oid,),
    )
    if sold and sold["n"]:
        return bad("Some of this order's items were already sold. Delete those sales first.")
    db.ex("DELETE FROM lots WHERE item_id IN (SELECT id FROM items WHERE order_id = ?)", (oid,))
    db.ex("DELETE FROM items WHERE order_id = ?", (oid,))
    db.ex("DELETE FROM orders WHERE id = ?", (oid,))
    db.commit()
    return jsonify(ok=True)


@app.patch("/api/products/<int:pid>")
@login_required
def edit_product(pid):
    d = request.json or {}
    if "name" in d and d["name"].strip():
        db.ex("UPDATE products SET name = ? WHERE id = ?", (d["name"].strip(), pid))
    if "image_url" in d:
        db.ex("UPDATE products SET image_url = ? WHERE id = ?", (d["image_url"] or None, pid))
    db.commit()
    return jsonify(ok=True)


# ---------------------------------------------------------------- selling

@app.post("/api/sell")
@login_required
def sell():
    d = request.json or {}
    try:
        res = ledger.sell(d.get("entries", []), note=d.get("note"), sold_at=d.get("sold_at") or None)
    except (ValueError, KeyError, TypeError) as e:
        return bad(str(e))
    return jsonify(results=res)


@app.delete("/api/sales/<int:sid>")
@login_required
def del_sale(sid):
    ledger.delete_sale(sid)
    return jsonify(ok=True)


# ---------------------------------------------------------------- share links

@app.post("/api/shares")
@login_required
def new_share():
    d = request.json or {}
    tok = secrets.token_urlsafe(12)
    db.ex(
        "INSERT INTO shares (token, label, show_prices, created_at) VALUES (?, ?, ?, ?)",
        (tok, d.get("label") or "Inventory", 1 if d.get("show_prices") else 0, ledger.now()),
    )
    db.commit()
    return jsonify(token=tok, url=request.host_url.rstrip("/") + "/s/" + tok)


@app.delete("/api/shares/<int:sid>")
@login_required
def del_share(sid):
    db.ex("DELETE FROM shares WHERE id = ?", (sid,))
    db.commit()
    return jsonify(ok=True)
