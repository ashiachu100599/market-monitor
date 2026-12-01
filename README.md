# 📈 Market Monitor (phone-controlled)

A live monitor for Indian stocks (NSE) that runs on a small cloud server and talks to you on **Telegram**.

- Checks your watchlist prices **every 5 seconds** during market hours (9:15–15:30 IST, Mon–Fri) using the Groww Trade API.
- Sends alerts when a stock:
  - hits your **stop-loss** or gets close to it, or hits your **target**
  - moves **±1.5% within 15 minutes**
  - crosses **±2%, ±3% or ±5%** for the day
  - breaks **today's high or low** (after 10:15)
  - moves **against the Nifty** (likely stock-specific news)
- Optional: **Claude explains why** the stock is moving, using the latest news.
- Morning "market open" message and an evening closing summary.

> ⚠️ **Monitoring only.** This program never places, modifies or cancels orders. It is a research tool, not investment advice.

---

## Telegram commands

| Command | What it does |
|---|---|
| `/status` | Live prices and today's % change |
| `/sl ICICIBANK 1300` | Set a stop-loss alert (`/sl ICICIBANK off` removes it) |
| `/target ICICIBANK 1450` | Set a target alert |
| `/levels` | Show your stop-loss and target levels |
| `/watch TATASTEEL` / `/unwatch TATASTEEL` | Add or remove a stock |
| `/why ICICIBANK` | Ask Claude why it's moving (needs the Anthropic key) |
| `/move 2` | Change the fast-move alert to 2% |
| `/pause` / `/resume` | Stop or start alerts |

Default watchlist: ICICIBANK, HDFCBANK, SBIN, MARUTI, M&M, NIFTYBEES (plus NIFTY for comparison).

---

## Setup — everything from your phone

### 1. Groww Trade API
1. Open **groww.in/trade-api** in your phone browser and log in.
2. Subscribe to the API plan.
3. On the **API keys** page, create a **TOTP** key. Save the **TOTP token** (API key) and the **TOTP secret** (the text behind the QR code) somewhere safe, such as your password manager.
   - With TOTP you don't need to approve access every day. (The other "API key + secret" type needs a daily approval in Groww.)

### 2. Telegram bot
1. In Telegram, open **@BotFather** → send `/newbot` → choose a name and a username ending in `bot`.
2. Copy the **bot token** it gives you.

### 3. Server (Railway — works fully from a phone browser)
1. Go to **railway.com**, sign in **with GitHub**.
2. **New Project → Deploy from GitHub repo →** choose this repo. Railway finds the `Dockerfile` and builds it.
3. Open the service → **Variables** → add:
   - `GROWW_TOTP_TOKEN`, `GROWW_TOTP_SECRET`
   - `TELEGRAM_BOT_TOKEN`
   - (optional) `ANTHROPIC_API_KEY`
4. (Recommended) **Settings → Volumes → add volume** mounted at `/data`, so your stop-losses and watchlist survive restarts.
5. Deploy. Railway's paid plan costs a few dollars a month; check the current price on their site. Any always-on server that runs Docker works too.

### 4. Connect your Telegram
1. Open your new bot in Telegram and send `/start`.
2. It replies with **your chat id**. Add it as `TELEGRAM_CHAT_ID` in Railway Variables. Railway redeploys automatically.
3. Send `/help`. You should see the command list. 🎉
4. Set your stop-loss: `/sl ICICIBANK <price>`.

Only your chat id can control the bot; messages from anyone else are ignored.

---

## Read-only status page (optional)
Lets Claude (or you) check live data from a browser link.
1. Railway → your service → **Settings → Networking → Generate Domain**.
2. Add the variable `STATUS_KEY` with a long random value.
3. Open `https://<your-domain>/status?key=<STATUS_KEY>`. It shows prices, day change, your levels and recent alerts as JSON.
It is read-only and never shows your Groww or Telegram keys. Anyone with the full link can read it, so keep it private.

## Files
- `monitor.py` — the whole program
- `test_rules.py` — offline tests for the alert rules (`python test_rules.py`)
- `.env.example` — list of settings
- `Dockerfile` — how the server runs it

## Good habits
- Real protection is a **stop-loss / GTT order inside Groww**. These alerts are a second pair of eyes.
- Don't react to every alert. Check the reason (`/why`) and stick to your plan.
