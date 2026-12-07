"""Order / inventory / sales logic on top of db.py."""
from datetime import datetime, timezone
from difflib import SequenceMatcher

from . import db
from .parser import norm_key, mentioned_names


def now():
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- orders

def get_or_create_order(retailer, order_number, **fields):
    o = db.one("SELECT * FROM orders WHERE retailer = ? AND order_number = ?", (retailer, order_number))
    if o:
        updates = {k: v for k, v in fields.items() if v is not None and not o.get(k)}
        if updates:
            sets = ", ".join(f"{k} = ?" for k in updates)
            db.ex(f"UPDATE orders SET {sets} WHERE id = ?", (*updates.values(), o["id"]))
        return o["id"], False
    oid = db.ex(
        "INSERT INTO orders (retailer, order_number, order_date, account_email, recipient, subtotal, total, source, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (
            retailer,
            order_number,
            fields.get("order_date"),
            fields.get("account_email"),
            fields.get("recipient"),
            fields.get("subtotal"),
            fields.get("total"),
            fields.get("source", "email"),
            now(),
        ),
    )
    return oid, True


def add_item(order_id, name, qty, unit_price=None, unit_cost=None, image_url=None):
    return db.ex(
        "INSERT INTO items (order_id, name, qty, unit_price, unit_cost, image_url, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (order_id, name, qty, unit_price, unit_cost if unit_cost is not None else unit_price, image_url, now()),
    )


def _match(existing, name):
    k = norm_key(name)
    best, score = None, 0.0
    for it in existing:
        ek = norm_key(it["name"])
        r = 1.0 if ek == k else SequenceMatcher(None, ek, k).ratio()
        if ek.startswith(k[:30]) or k.startswith(ek[:30]):
            r = max(r, 0.9)
        if r > score:
            best, score = it, r
    return best if score >= 0.75 else None


def apply_event(ev, account_email=None):
    """Apply one parsed email to the database. Returns order id."""
    oid, _ = get_or_create_order(
        ev["retailer"],
        ev["order_number"],
        order_date=ev.get("order_date"),
        account_email=account_email,
        recipient=ev.get("recipient"),
        subtotal=ev.get("subtotal"),
        total=ev.get("total"),
    )
    existing = db.q("SELECT * FROM items WHERE order_id = ?", (oid,))
    kind = ev["kind"]
    stamp = ev.get("order_date") or now()

    targets = []  # (item_row, qty or None)
    for it in ev.get("items", []):
        row = _match(existing, it["name"])
        if row:
            fix = {}
            if row["unit_price"] is None and it.get("unit_price") is not None:
                fix["unit_price"] = it["unit_price"]
                fix["unit_cost"] = it.get("unit_cost") or it["unit_price"]
            if not row["image_url"] and it.get("image_url"):
                fix["image_url"] = it["image_url"]
            if kind == "ordered" and it["qty"] > row["qty"]:
                fix["qty"] = it["qty"]
            if fix:
                db.ex(f"UPDATE items SET {', '.join(k + ' = ?' for k in fix)} WHERE id = ?", (*fix.values(), row["id"]))
                row.update(fix)
        else:
            iid = add_item(oid, it["name"], it["qty"], it.get("unit_price"), it.get("unit_cost"), it.get("image_url"))
            row = db.one("SELECT * FROM items WHERE id = ?", (iid,))
            existing.append(row)
        targets.append((row, it["qty"]))

    if kind != "ordered":
        if not targets:
            names = mentioned_names(ev.get("lines", []), [r["name"] for r in existing])
            rows = [r for r in existing if r["name"] in names] or existing
            targets = [(r, None) for r in rows]
        for row, q in targets:
            row = db.one("SELECT * FROM items WHERE id = ?", (row["id"],))
            live = row["qty"] - row["qty_cancelled"]
            q = min(q, live) if q is not None else live
            if kind == "shipped":
                db.ex(
                    "UPDATE items SET qty_shipped = ?, shipped_at = COALESCE(shipped_at, ?) WHERE id = ?",
                    (max(row["qty_shipped"], q), stamp, row["id"]),
                )
            elif kind == "delivered":
                d = max(row["qty_delivered"], q)
                db.ex(
                    "UPDATE items SET qty_delivered = ?, qty_shipped = ?, delivered_at = ?, shipped_at = COALESCE(shipped_at, ?) WHERE id = ?",
                    (d, max(row["qty_shipped"], d), stamp, stamp, row["id"]),
                )
            elif kind == "cancelled":
                c = min(row["qty"] - row["qty_delivered"], max(row["qty_cancelled"], q if q else row["qty"]))
                db.ex("UPDATE items SET qty_cancelled = ? WHERE id = ?", (c, row["id"]))
            sync_stock(row["id"])
    return oid


# ---------------------------------------------------------------- stock

def get_or_create_product(name, image_url=None):
    key = norm_key(name)
    p = db.one("SELECT * FROM products WHERE pkey = ?", (key,))
    if p:
        if image_url and not p["image_url"]:
            db.ex("UPDATE products SET image_url = ? WHERE id = ?", (image_url, p["id"]))
        return p["id"]
    return db.ex(
        "INSERT INTO products (pkey, name, image_url, created_at) VALUES (?, ?, ?, ?) RETURNING id",
        (key, name, image_url, now()),
    )


def sync_stock(item_id):
    """Delivered units become on-hand stock (one lot per item)."""
    it = db.one(
        "SELECT i.*, o.retailer FROM items i JOIN orders o ON o.id = i.order_id WHERE i.id = ?", (item_id,)
    )
    if not it:
        return
    delta = it["qty_delivered"] - it["qty_stocked"]
    cost = it["unit_cost"] if it["unit_cost"] is not None else (it["unit_price"] or 0)
    if delta > 0:
        pid = get_or_create_product(it["name"], it["image_url"])
        db.ex(
            "INSERT INTO lots (product_id, item_id, qty_in, qty_remaining, unit_cost, retailer, acquired_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (pid, item_id, delta, delta, cost, it["retailer"], it["delivered_at"] or now()),
        )
    elif delta < 0:
        remove = -delta
        for lot in db.q("SELECT * FROM lots WHERE item_id = ? AND qty_remaining > 0 ORDER BY id DESC", (item_id,)):
            take = min(remove, lot["qty_remaining"])
            db.ex(
                "UPDATE lots SET qty_remaining = qty_remaining - ?, qty_in = qty_in - ? WHERE id = ?",
                (take, take, lot["id"]),
            )
            remove -= take
            if remove == 0:
                break
        delta = delta + remove  # anything already sold can't be un-stocked
    db.ex("UPDATE items SET qty_stocked = qty_stocked + ? WHERE id = ?", (delta, item_id))
    # keep lot cost in step with the item's cost (user may edit price later)
    db.ex("UPDATE lots SET unit_cost = ? WHERE item_id = ?", (cost, item_id))


def on_hand():
    rows = db.q(
        "SELECT p.id, p.name, p.image_url, SUM(l.qty_remaining) AS qty,"
        " SUM(l.qty_remaining * l.unit_cost) AS value"
        " FROM products p JOIN lots l ON l.product_id = p.id"
        " GROUP BY p.id, p.name, p.image_url HAVING SUM(l.qty_remaining) > 0 ORDER BY p.name"
    )
    for r in rows:
        r["qty"] = int(r["qty"] or 0)
        r["value"] = round(float(r["value"] or 0), 2)
        r["avg_cost"] = round(r["value"] / r["qty"], 2) if r["qty"] else 0
        r["missing_cost"] = bool(db.one(
            "SELECT 1 AS x FROM lots WHERE product_id = ? AND qty_remaining > 0 AND unit_cost = 0", (r["id"],)))
        r["retailers"] = sorted(
            {x["retailer"] for x in db.q("SELECT DISTINCT retailer FROM lots WHERE product_id = ? AND qty_remaining > 0", (r["id"],)) if x["retailer"]}
        )
    return rows


def sell(entries, note=None, sold_at=None):
    """entries: [{product_id, qty, price, mode: 'unit'|'total'}]. FIFO cost basis."""
    results = []
    sold_at = sold_at or now()
    for e in entries:
        pid, qty = int(e["product_id"]), int(e["qty"])
        price = float(e["price"])
        sale_total = price * qty if e.get("mode", "unit") == "unit" else price
        lots = db.q(
            "SELECT * FROM lots WHERE product_id = ? AND qty_remaining > 0 ORDER BY acquired_at, id", (pid,)
        )
        avail = sum(l["qty_remaining"] for l in lots)
        if qty <= 0 or qty > avail:
            db.rollback()
            raise ValueError(f"Only {avail} on hand for that item")
        cost, need, used = 0.0, qty, []
        for l in lots:
            take = min(need, l["qty_remaining"])
            cost += take * float(l["unit_cost"] or 0)
            used.append((l["id"], take))
            need -= take
            if need == 0:
                break
        sid = db.ex(
            "INSERT INTO sales (product_id, qty, sale_total, cost_total, note, sold_at) VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
            (pid, qty, round(sale_total, 2), round(cost, 2), note, sold_at),
        )
        for lot_id, take in used:
            db.ex("UPDATE lots SET qty_remaining = qty_remaining - ? WHERE id = ?", (take, lot_id))
            db.ex("INSERT INTO sale_lots (sale_id, lot_id, qty) VALUES (?, ?, ?)", (sid, lot_id, take))
        results.append({"sale_id": sid, "sale_total": round(sale_total, 2), "cost_total": round(cost, 2), "profit": round(sale_total - cost, 2)})
    db.commit()
    return results


def delete_sale(sale_id):
    for sl in db.q("SELECT * FROM sale_lots WHERE sale_id = ?", (sale_id,)):
        db.ex("UPDATE lots SET qty_remaining = qty_remaining + ? WHERE id = ?", (sl["qty"], sl["lot_id"]))
    db.ex("DELETE FROM sale_lots WHERE sale_id = ?", (sale_id,))
    db.ex("DELETE FROM sales WHERE id = ?", (sale_id,))
    db.commit()


def sales():
    rows = db.q(
        "SELECT s.*, p.name, p.image_url FROM sales s JOIN products p ON p.id = s.product_id ORDER BY s.sold_at DESC, s.id DESC"
    )
    for r in rows:
        r["profit"] = round(float(r["sale_total"]) - float(r["cost_total"]), 2)
        r["margin"] = round(100 * r["profit"] / float(r["sale_total"]), 1) if float(r["sale_total"]) else None
    return rows


# ---------------------------------------------------------------- views

def items_by_stage():
    rows = db.q(
        "SELECT i.*, o.retailer, o.order_number, o.order_date, o.recipient, o.account_email"
        " FROM items i JOIN orders o ON o.id = i.order_id ORDER BY o.order_date DESC, i.id"
    )
    out = {"ordered": [], "shipped": [], "delivered": [], "cancelled": []}
    for r in rows:
        stages = {
            "ordered": r["qty"] - r["qty_cancelled"] - r["qty_shipped"],
            "shipped": r["qty_shipped"] - r["qty_delivered"],
            "delivered": r["qty_delivered"],
            "cancelled": r["qty_cancelled"],
        }
        for st, n in stages.items():
            if n > 0:
                out[st].append({**r, "stage_qty": n})
    return out


def stats():
    st = items_by_stage()
    oh = on_hand()
    s = db.one("SELECT COALESCE(SUM(sale_total),0) AS rev, COALESCE(SUM(cost_total),0) AS cost, COALESCE(SUM(qty),0) AS units FROM sales")
    rev, cost = float(s["rev"]), float(s["cost"])

    def units(k):
        return sum(r["stage_qty"] for r in st[k])

    def val(k):
        return round(sum(r["stage_qty"] * float(r["unit_cost"] if r["unit_cost"] is not None else (r["unit_price"] or 0)) for r in st[k]), 2)

    return {
        "ordered_units": units("ordered"),
        "ordered_value": val("ordered"),
        "shipped_units": units("shipped"),
        "shipped_value": val("shipped"),
        "delivered_units": units("delivered"),
        "on_hand_units": sum(r["qty"] for r in oh),
        "on_hand_products": len(oh),
        "inventory_value": round(sum(r["value"] for r in oh), 2),
        "revenue": round(rev, 2),
        "cost_of_sold": round(cost, 2),
        "total_profit": round(rev - cost, 2),
        "units_sold": int(s["units"]),
        "margin_pct": round(100 * (rev - cost) / rev, 1) if rev else None,
    }
