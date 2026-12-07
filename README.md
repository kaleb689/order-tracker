# Order Tracker

Scans your inboxes for order emails (Target, Walmart, Pokémon Center, Best Buy, Costco, Amazon, Sam's Club, GameStop and any other store that sends an order number with line items), tracks every item through **Ordered → Shipped → Delivered → On hand**, lets you **sell** from on-hand stock, and shows **total inventory value** and **total profit**. Share read-only inventory links with other people.

## How it works

- **Inboxes**: add as many as you want under Settings → Email inboxes, using an *app password* (IMAP). Passwords are stored encrypted with `SECRET_KEY`.
- **Scanning**: the "Scan emails" button checks new mail since the last scan. A nightly scan runs at 3 AM Eastern (`NIGHTLY_SCAN_HOUR`). The first scan reads the last 120 days (`SCAN_DAYS`).
- **Matching**: confirmation emails create the order and items (name, qty, price, product image from the email). Shipping / delivery / cancellation emails are matched by order number and move items along. Delivered items become on-hand stock automatically.
- **What you paid**: each item's cost includes its share of the order's tax and shipping (order total ÷ subtotal). You can edit any price.
- **Selling**: pick one or more on-hand items → enter qty and price (per item or total). Cost is taken first-in-first-out from the units you bought, so profit uses what you actually paid for those units. "Undo" on the Sold tab puts items back.
- **Inventory value** = what you paid for everything currently on hand.
- **Sharing**: Settings → Share inventory creates a link. By default it shows items, images and quantities only; tick "include what I paid" to show costs. Delete the link to turn it off.
- **Fixes**: any item can be edited or moved between stages by hand, orders can be added by hand, and `.eml` files can be imported for inboxes you haven't connected.

## Deploy on Render

1. Create a new GitHub repo (e.g. `order-tracker`) and push this folder to it.
2. In Render: **New → Blueprint**, pick the repo. It creates the web service and a Postgres database from `render.yaml`.
3. When asked, set **`APP_PASSWORD`** — that's the password you'll log in with.
4. Open the service URL, log in, go to **Settings → Email inboxes** and connect each inbox.

Notes:
- `render.yaml` uses Render's **free** plans. The web service sleeps after 15 minutes without visitors (about a minute to wake up), so the nightly scan only runs if the app happens to be awake — use the Scan button. The **free database expires 30 days after it's created**; upgrade it in Render before then (there's a 14-day grace period) or the data is deleted.
- Don't change `SECRET_KEY` after inboxes are connected, or the stored app passwords can't be decrypted (just reconnect them if you do).

## App passwords

- **Gmail**: Google Account → Security → 2-Step Verification (must be on) → App passwords → create one → paste it in. Tip: folder `[Gmail]/All Mail` also scans archived mail.
- **Outlook / Hotmail**: account.microsoft.com → Security → Advanced security options → App passwords.
- **Yahoo**: Account security → Generate app password.
- **iCloud**: appleid.apple.com → Sign-In and Security → App-Specific Passwords.

## Run locally

```
pip install -r requirements.txt
APP_PASSWORD=test python -c "from tracker.app import app; app.run(port=5000)"
```
Without `DATABASE_URL` it uses a local SQLite file (`tracker.db`).
