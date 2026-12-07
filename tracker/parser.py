"""Turns retailer emails into structured order events.

parse_message(raw_bytes) / parse_parts(...) return a dict:
  {retailer, kind: ordered|shipped|delivered|cancelled, order_number, order_date,
   items: [{name, qty, unit_price, unit_cost, image_url}], subtotal, total,
   recipient, subject, message_id}
or None if the email isn't an order email.
"""
import email
import email.policy
import html as htmllib
import re
from datetime import datetime, timezone
from difflib import SequenceMatcher
from email.utils import parseaddr, parsedate_to_datetime, getaddresses

from bs4 import BeautifulSoup

# sender domain -> retailer name. Matched as a suffix, so oe1.target.com -> Target.
RETAILERS = {
    "target.com": "Target",
    "walmart.com": "Walmart",
    "pokemoncenter.com": "Pokémon Center",
    "pokemon.com": "Pokémon Center",
    "bestbuy.com": "Best Buy",
    "costco.com": "Costco",
    "samsclub.com": "Sam's Club",
    "amazon.com": "Amazon",
    "gamestop.com": "GameStop",
    "walgreens.com": "Walgreens",
    "barnesandnoble.com": "Barnes & Noble",
    "bjs.com": "BJ's",
    "meijer.com": "Meijer",
    "kohls.com": "Kohl's",
    "dickssportinggoods.com": "Dick's",
    "ebay.com": "eBay",
    "tcgplayer.com": "TCGplayer",
}

LINE_TOTAL_RETAILERS = {"Walmart", "Sam's Club"}

KIND_PATTERNS = [
    ("cancelled", r"cancel+ed|cancellation|unable to fulfill|couldn.t fulfill|could not fulfill|order was canceled"),
    ("delivered", r"\bdelivered\b|has arrived|have arrived|item arrived|was picked up|been picked up|you picked up|thanks for picking up"),
    ("shipped", r"\bshipped\b|has shipped|on (its|the) way|out for delivery|arrives today|arriving today|ready for pick ?up|is ready|in transit|tracking (number|info)"),
    ("ordered", r"thanks? (you )?for (shopping|your order|your purchase)|order confirm|confirmation|order (received|placed)|we.ve (got|received) your order|we got your order|order #|order number|your order"),
]

# Shipped emails often *mention* delivery ("arrives by", "track your delivery"), and
# confirmations mention shipping, so the subject decides first.
SUBJECT_ONLY_ORDERED = r"thanks? (you )?for (shopping|your order|your purchase)|order confirm|order (received|placed)|we.ve (got|received) your order|we got your order"

ORDER_NO_RE = re.compile(
    r"order\s*(?:number|no\.?|num|#|id)?\s*[:#]*\s*#?\s*:?\s*([A-Z0-9][A-Z0-9-]{5,})",
    re.I,
)
QTY_RE = re.compile(r"\b(?:qty|quantity)\b\.?\s*[:x]?\s*(\d{1,3})\b", re.I)
PRICE_RE = re.compile(r"\$\s?([\d,]+\.\d{2})")
EACH_RE = re.compile(r"\$\s?([\d,]+\.\d{2})\s*(?:/\s*ea\b|each\b|ea\.)", re.I)
SKIP_NAME_RE = re.compile(
    r"^(item|items)\s+(delivered|shipped|arrived|canceled|cancelled)|^arrives|^arriving|^delivered|^shipped|"
    r"^sold by|^shipped by|^fulfilled by|^colou?r\b|^size\b|^style\b|^sku\b|^model\b|^item\s*#|^dpci|^upc|"
    r"^condition|^rate & review|^write a review|^price\b|^total\b|^subtotal|^each\b|^estimated|^return|"
    r"^\$|^qty|^quantity|^status|^tracking|^ship to|^delivers to|^pick ?up|^order\b",
    re.I,
)
BAD_IMG_ALT = re.compile(r"logo|icon|arrow|banner|circle|app|shopper|guest holding|footer|button|facebook|instagram|twitter|youtube|tiktok|pinterest|spacer", re.I)


def _clean_lines(text):
    text = htmllib.unescape(text or "")
    text = re.sub(r"[ ͏ ​‌‍­﻿]", " ", text)
    out = []
    for ln in text.splitlines():
        ln = re.sub(r"https?://\S+", "", ln)
        ln = re.sub(r"\s+", " ", ln).strip()
        if ln and not re.fullmatch(r"[\W_]+", ln):
            out.append(ln)
    return out


def html_to_lines(html):
    soup = BeautifulSoup(html, "lxml")
    for t in soup(["style", "script", "head", "title"]):
        t.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    return _clean_lines(soup.get_text("\n")), soup


def _retailer_for(sender_addr, display_name):
    domain = sender_addr.split("@")[-1].lower().strip(">")
    for dom, name in RETAILERS.items():
        if domain == dom or domain.endswith("." + dom):
            return name, True
    # Unknown retailer: use the display name, else the domain's main part.
    if display_name and len(display_name) < 40:
        return display_name.strip().strip('"'), False
    parts = domain.split(".")
    base = parts[-2] if len(parts) >= 2 else domain
    return base.capitalize(), False


def classify(subject, body_lines):
    s = subject.lower()
    for kind, pat in KIND_PATTERNS[:3]:
        if re.search(pat, s):
            return kind
    if re.search(SUBJECT_ONLY_ORDERED, s):
        return "ordered"
    head = " ".join(body_lines[:40]).lower()
    for kind, pat in KIND_PATTERNS:
        if re.search(pat, head):
            return kind
    return None


def find_order_number(subject, lines):
    for src in [subject] + lines[:80]:
        for m in ORDER_NO_RE.finditer(src):
            val = m.group(1).strip("-")
            if sum(ch.isdigit() for ch in val) >= 5:
                return val
    return None


def _money(s):
    try:
        return float(s.replace(",", ""))
    except Exception:
        return None


def _find_total(lines, label_re):
    for i, ln in enumerate(lines):
        if re.search(label_re, ln, re.I):
            m = PRICE_RE.search(ln)
            if m:
                return _money(m.group(1))
            for nxt in lines[i + 1 : i + 4]:
                m = PRICE_RE.search(nxt)
                if m:
                    return _money(m.group(1))
    return None


def extract_items(lines):
    items = []
    for i, ln in enumerate(lines):
        m = QTY_RE.search(ln)
        if not m:
            continue
        qty = int(m.group(1))
        if qty <= 0 or qty > 500:
            continue
        # Name: text before "Qty" on the same line, else walk back to the nearest real line.
        name = ln[: m.start()].strip(" -|•·,")
        if len(name) < 6 or SKIP_NAME_RE.search(name):
            name = None
            for j in range(i - 1, max(i - 6, -1), -1):
                cand = lines[j]
                if len(cand) >= 6 and not SKIP_NAME_RE.search(cand) and not PRICE_RE.fullmatch(cand.strip()):
                    name = cand
                    break
        if not name:
            continue
        name = PRICE_RE.sub("", name).strip(" -|•·,")
        window = lines[max(i - 2, 0) : i + 4]
        joined = " ".join(window)
        each = EACH_RE.search(joined)
        unit = None
        ambiguous = False
        if each:
            unit = _money(each.group(1))
        else:
            prices = [_money(p) for p in PRICE_RE.findall(joined)]
            prices = [p for p in prices if p]
            if prices:
                unit = prices[0]
                if qty > 1:
                    pair = next((p for p in prices for t in prices if abs(p * qty - t) < 0.02 and t != p), None)
                    if pair:
                        unit = pair
                    else:
                        ambiguous = True  # one price shown: could be each or line total
        items.append({"name": name, "qty": qty, "unit_price": unit, "image_url": None, "ambiguous": ambiguous})
    # merge duplicates within one email
    merged = {}
    for it in items:
        k = norm_key(it["name"])
        if k in merged:
            merged[k]["qty"] += it["qty"]
        else:
            merged[k] = it
    return list(merged.values())


def attach_images(items, soup):
    if soup is None:
        return
    imgs = []
    for im in soup.find_all("img"):
        src = im.get("src") or ""
        alt = (im.get("alt") or "").strip()
        w = im.get("width")
        try:
            if w and int(str(w).replace("px", "")) < 40:
                continue
        except ValueError:
            pass
        if not src.startswith("http") or "open.aspx" in src or "/r.html" in src:
            continue
        imgs.append((alt, src, im))
    for it in items:
        best, score = None, 0.0
        nk = it["name"].lower()
        for alt, src, _ in imgs:
            if not alt or BAD_IMG_ALT.search(alt) and SequenceMatcher(None, alt.lower(), nk).ratio() < 0.9:
                continue
            a = alt.lower().rstrip(".… ")
            r = SequenceMatcher(None, a, nk).ratio()
            if a and (nk.startswith(a) or a.startswith(nk[:30])):
                r = max(r, 0.95)
            if r > score:
                best, score = src, r
        if best and score >= 0.6:
            it["image_url"] = best
            continue
        # Fallback: an image in the same table row as the product name.
        node = soup.find(string=lambda s: s and it["name"][:25].lower() in s.lower())
        hops = 0
        while node is not None and hops < 8:
            node = node.parent
            hops += 1
            if node is not None and node.name in ("tr", "table"):
                for im in node.find_all("img"):
                    src = im.get("src") or ""
                    alt = im.get("alt") or ""
                    if src.startswith("http") and not BAD_IMG_ALT.search(alt) and "open.aspx" not in src:
                        it["image_url"] = src
                        break
                if it["image_url"]:
                    break


def norm_key(name):
    s = name.lower()
    s = s.replace("pokémon", "pokemon").replace("—", " ").replace("–", " ")
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\b(the|a|an)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def mentioned_names(lines, names):
    """Which of the given item names appear in this email's text."""
    text = norm_key(" ".join(lines))
    found = []
    for n in names:
        k = norm_key(n)
        if k and (k in text or k[:40] in text):
            found.append(n)
    return found


def parse_parts(sender, subject, date, html=None, text=None, to=None, message_id=None, require_known=False):
    addr_name, addr = parseaddr(sender or "")
    if "@" not in addr:
        return None
    retailer, known = _retailer_for(addr, addr_name)
    if require_known and not known:
        return None
    soup = None
    if html:
        lines, soup = html_to_lines(html)
        if not lines and text:
            lines = _clean_lines(text)
    else:
        lines = _clean_lines(text or "")
    subject = (subject or "").strip()
    kind = classify(subject, lines)
    if not kind:
        return None
    order_no = find_order_number(subject, lines)
    if not order_no:
        return None
    if not known and kind == "ordered" and not QTY_RE.search(" ".join(lines)):
        # unknown sender + no line items -> probably marketing, skip
        return None
    items = extract_items(lines)
    attach_images(items, soup)
    subtotal = _find_total(lines, r"^subtotal")
    total = _find_total(lines, r"^(order total|grand total|total charged|total)\b")
    # A lone price next to "Qty 2" can be per-item or the line total. Pick whichever
    # reading matches the email's subtotal; without one, only Walmart-style line totals divide.
    amb = [it for it in items if it.pop("ambiguous", False)]
    if amb:
        as_each = sum((it["unit_price"] or 0) * it["qty"] for it in items)
        as_line = as_each - sum(it["unit_price"] * (it["qty"] - 1) for it in amb)
        check = subtotal
        if check:
            use_line = abs(as_line - check) < abs(as_each - check)
        else:
            use_line = retailer in LINE_TOTAL_RETAILERS
        if use_line:
            for it in amb:
                it["unit_price"] = round(it["unit_price"] / it["qty"], 2)
    items_sum = sum((it["unit_price"] or 0) * it["qty"] for it in items)
    base = subtotal or items_sum
    ratio = (total / base) if (total and base) else 1.0
    if not (0.5 <= ratio <= 1.6):
        ratio = 1.0
    for it in items:
        it["unit_cost"] = round(it["unit_price"] * ratio, 2) if it["unit_price"] is not None else None
    if isinstance(date, datetime):
        dt = date
    else:
        try:
            dt = parsedate_to_datetime(date) if date else None
        except Exception:
            try:
                dt = datetime.fromisoformat(str(date).replace("Z", "+00:00"))
            except Exception:
                dt = None
    if dt is None:
        dt = datetime.now(timezone.utc)
    return {
        "retailer": retailer,
        "kind": kind,
        "order_number": order_no,
        "order_date": dt.astimezone(timezone.utc).isoformat(),
        "items": items,
        "subtotal": subtotal,
        "total": total,
        "recipient": to,
        "subject": subject,
        "message_id": message_id,
        "lines": lines,
    }


def parse_message(raw_bytes, require_known=False):
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    html = text = None
    for part in msg.walk():
        ct = part.get_content_type()
        if part.get_content_disposition() == "attachment":
            continue
        try:
            if ct == "text/html" and html is None:
                html = part.get_content()
            elif ct == "text/plain" and text is None:
                text = part.get_content()
        except Exception:
            continue
    tos = getaddresses(msg.get_all("to", []) or [])
    to = tos[0][1] if tos else None
    return parse_parts(
        str(msg.get("from", "")),
        str(msg.get("subject", "")),
        msg.get("date"),
        html=html,
        text=text,
        to=to,
        message_id=str(msg.get("message-id", "")).strip() or None,
        require_known=require_known,
    )
