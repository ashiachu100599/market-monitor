"""
Live Market Monitor for Indian stocks (NSE) using the Groww Trade API.

- Streams prices for your watchlist every few seconds during market hours.
- Sends alerts to Telegram: stop-loss / target hits, fast moves, big day moves,
  new day highs/lows, and stocks moving against the Nifty.
- Optional: asks Claude (Anthropic API) to explain WHY a stock is moving.
- Control everything from Telegram: /status, /watch, /sl, /target, /pause ...

MONITORING ONLY: this program never places, modifies or cancels orders.
"""

import hmac
import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests

try:
    from growwapi import GrowwAPI
except ImportError:  # allows running the unit tests without the SDK
    GrowwAPI = None

try:
    import pyotp
except ImportError:
    pyotp = None

# --------------------------------------------------------------------------- #
# Settings (from environment variables)
# --------------------------------------------------------------------------- #
IST = ZoneInfo("Asia/Kolkata")
MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 30)

GROWW_TOTP_TOKEN = os.getenv("GROWW_TOTP_TOKEN", "")      # TOTP-type API key
GROWW_TOTP_SECRET = os.getenv("GROWW_TOTP_SECRET", "")    # secret behind the QR code
GROWW_API_KEY = os.getenv("GROWW_API_KEY", "")            # approval-type key (alternative)
GROWW_API_SECRET = os.getenv("GROWW_API_SECRET", "")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

POLL_SECONDS = float(os.getenv("POLL_SECONDS", "5"))
QUOTE_SECONDS = float(os.getenv("QUOTE_SECONDS", "60"))
STATUS_KEY = os.getenv("STATUS_KEY", "")                  # enables the read-only /status page
PORT = int(os.getenv("PORT", "8080"))                     # Railway sets PORT automatically
DATA_DIR = os.getenv("DATA_DIR", "./data")
STATE_FILE = os.path.join(DATA_DIR, "state.json")

DEFAULT_STATE = {
    "watchlist": ["ICICIBANK", "HDFCBANK", "SBIN", "MARUTI", "M&M", "NIFTYBEES"],
    "index": "NIFTY",
    "levels": {},          # {"ICICIBANK": {"sl": 1300.0, "target": 1450.0}}
    "paused": False,
    "settings": {
        "fast_move_pct": 1.5,        # % move within fast_move_minutes
        "fast_move_minutes": 15,
        "day_move_steps": [2, 3, 5], # alert when day change crosses these %
        "near_sl_pct": 1.0,          # warn when price is within this % of stop-loss
        "breakout_after": "10:15",   # ignore day-high/low breaks before this time
        "divergence_pct": 1.5,       # stock vs Nifty gap that counts as divergence
        "ai_explain": True,
    },
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("monitor")


def now_ist() -> datetime:
    return datetime.now(IST)


def is_market_open(t: datetime) -> bool:
    return t.weekday() < 5 and MARKET_OPEN <= t.time() <= MARKET_CLOSE


# --------------------------------------------------------------------------- #
# State (watchlist, levels, settings) saved to disk
# --------------------------------------------------------------------------- #
class State:
    def __init__(self, path: str = STATE_FILE):
        self.path = path
        self.lock = threading.RLock()
        self.data = json.loads(json.dumps(DEFAULT_STATE))
        if os.path.exists(path):
            try:
                with open(path) as f:
                    saved = json.load(f)
                self.data.update({k: v for k, v in saved.items() if k != "settings"})
                self.data["settings"].update(saved.get("settings", {}))
            except Exception as e:  # corrupt file: keep defaults
                log.warning("Could not read state file: %s", e)

    def save(self):
        with self.lock:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f, indent=2)
            os.replace(tmp, self.path)

    def __getitem__(self, k):
        return self.data[k]


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id) if chat_id else ""
        self.base = f"https://api.telegram.org/bot{token}"
        self.offset = 0

    def send(self, text: str, chat_id: str = None):
        target = chat_id or self.chat_id
        if not self.token or not target:
            log.info("[telegram disabled] %s", text)
            return
        for chunk in [text[i:i + 3900] for i in range(0, len(text), 3900)]:
            try:
                requests.post(f"{self.base}/sendMessage",
                              json={"chat_id": target, "text": chunk,
                                    "disable_web_page_preview": True},
                              timeout=15)
            except Exception as e:
                log.warning("Telegram send failed: %s", e)

    def updates(self):
        if not self.token:
            time.sleep(5)
            return []
        try:
            r = requests.get(f"{self.base}/getUpdates",
                             params={"timeout": 30, "offset": self.offset}, timeout=40)
            items = r.json().get("result", [])
        except Exception as e:
            log.warning("Telegram poll failed: %s", e)
            time.sleep(5)
            return []
        if items:
            self.offset = items[-1]["update_id"] + 1
        return items


# --------------------------------------------------------------------------- #
# Groww data
# --------------------------------------------------------------------------- #
class Groww:
    def __init__(self):
        self.api = None
        self.login_day = None

    def login(self):
        if GrowwAPI is None:
            raise RuntimeError("growwapi is not installed")
        if GROWW_TOTP_TOKEN and GROWW_TOTP_SECRET:
            if pyotp is None:
                raise RuntimeError("pyotp is not installed")
            token = GrowwAPI.get_access_token(api_key=GROWW_TOTP_TOKEN,
                                              totp=pyotp.TOTP(GROWW_TOTP_SECRET).now())
        elif GROWW_API_KEY and GROWW_API_SECRET:
            token = GrowwAPI.get_access_token(api_key=GROWW_API_KEY, secret=GROWW_API_SECRET)
        else:
            raise RuntimeError("Set GROWW_TOTP_TOKEN + GROWW_TOTP_SECRET "
                               "(or GROWW_API_KEY + GROWW_API_SECRET)")
        self.api = GrowwAPI(token)
        self.login_day = now_ist().date()
        log.info("Logged in to Groww")

    def ensure(self):
        if self.api is None or self.login_day != now_ist().date():
            self.login()

    def ltp(self, symbols):
        """Returns {"ICICIBANK": 1342.5, ...}"""
        self.ensure()
        keys = tuple(f"NSE_{s}" for s in symbols)
        out = {}
        for i in range(0, len(keys), 50):
            res = self.api.get_ltp(exchange_trading_symbols=keys[i:i + 50],
                                   segment=self.api.SEGMENT_CASH)
            for k, v in res.items():
                if isinstance(v, dict):
                    v = v.get("ltp")
                if v is not None:
                    out[k.split("_", 1)[1]] = float(v)
        return out

    def quote(self, symbol):
        self.ensure()
        return self.api.get_quote(trading_symbol=symbol,
                                  exchange=self.api.EXCHANGE_NSE,
                                  segment=self.api.SEGMENT_CASH)


# --------------------------------------------------------------------------- #
# Claude explanations (optional)
# --------------------------------------------------------------------------- #
def ask_claude(question: str) -> str:
    if not ANTHROPIC_API_KEY:
        return ""
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": ANTHROPIC_API_KEY,
                     "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={
                "model": CLAUDE_MODEL,
                "max_tokens": 500,
                "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}],
                "system": ("You are a concise Indian stock market analyst helping a beginner "
                           "who holds small delivery positions. Use web search for today's news. "
                           "Answer in at most 4 short bullet points: the likely reason for the move "
                           "(company-specific, sector-wide or whole-market), and what to watch next. "
                           "Never recommend F&O, intraday or margin. If unsure, say so. "
                           "This is research, not investment advice."),
                "messages": [{"role": "user", "content": question}],
            },
            timeout=90,
        )
        data = r.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        return text.strip() or f"(Claude error: {data.get('error', {}).get('message', 'no answer')})"
    except Exception as e:
        log.warning("Claude call failed: %s", e)
        return ""


# --------------------------------------------------------------------------- #
# Alert rules
# --------------------------------------------------------------------------- #
class Rules:
    """Pure logic: feed prices in, get alert texts out. Easy to test."""

    def __init__(self, state: State):
        self.state = state
        self.hist = {}            # symbol -> deque[(ts, price)]
        self.quotes = {}          # symbol -> latest quote dict
        self.fired = {}           # (symbol, rule) -> last fire timestamp
        self.day = None

    def reset_if_new_day(self, t: datetime):
        if self.day != t.date():
            self.day = t.date()
            self.hist.clear()
            self.fired.clear()

    def _once(self, key, t: datetime, cooldown_min=None) -> bool:
        """True if this alert may fire now (once per day, or after cooldown)."""
        last = self.fired.get(key)
        if last is not None and (cooldown_min is None or
                                 (t - last).total_seconds() < cooldown_min * 60):
            return False
        self.fired[key] = t
        return True

    def day_change(self, sym):
        q = self.quotes.get(sym) or {}
        v = q.get("day_change_perc")
        return float(v) if v is not None else None

    def check(self, sym: str, price: float, t: datetime):
        s = self.state["settings"]
        alerts = []
        h = self.hist.setdefault(sym, deque())
        h.append((t, price))
        window = s["fast_move_minutes"] * 60
        while h and (t - h[0][0]).total_seconds() > window + 60:
            h.popleft()

        lv = self.state["levels"].get(sym, {})
        sl, tgt = lv.get("sl"), lv.get("target")

        # 1. Stop-loss / near stop-loss / target
        if sl:
            if price <= sl and self._once((sym, "sl"), t):
                alerts.append(f"🛑 {sym} hit your STOP-LOSS ₹{sl:g} — now ₹{price:,.2f}. "
                              f"Your plan says exit. Check Groww now.")
            elif price <= sl * (1 + s["near_sl_pct"] / 100) and self._once((sym, "near_sl"), t, 60):
                alerts.append(f"⚠️ {sym} is close to your stop-loss: ₹{price:,.2f} "
                              f"(SL ₹{sl:g}).")
        if tgt and price >= tgt and self._once((sym, "target"), t):
            alerts.append(f"🎯 {sym} reached your TARGET ₹{tgt:g} — now ₹{price:,.2f}. "
                          f"Consider booking some profit or raising your stop-loss.")

        # 2. Fast move within the window
        old = [p for (ts, p) in h if (t - ts).total_seconds() >= window - 30]
        if old:
            base = old[-1]
            move = (price / base - 1) * 100
            if abs(move) >= s["fast_move_pct"] and self._once((sym, "fast"), t, s["fast_move_minutes"]):
                arrow = "🚀" if move > 0 else "🔻"
                alerts.append(f"{arrow} {sym} moved {move:+.2f}% in {s['fast_move_minutes']} min "
                              f"(₹{base:,.2f} → ₹{price:,.2f}).")

        # 3. Day change crossing thresholds
        dc = self.day_change(sym)
        if dc is not None:
            for step in s["day_move_steps"]:
                if dc >= step and self._once((sym, f"up{step}"), t):
                    alerts.append(f"📈 {sym} is up {dc:+.2f}% today (₹{price:,.2f}).")
                if dc <= -step and self._once((sym, f"dn{step}"), t):
                    alerts.append(f"📉 {sym} is down {dc:+.2f}% today (₹{price:,.2f}).")

        # 4. New day high / low (after the noisy first hour)
        hh, mm = map(int, s["breakout_after"].split(":"))
        q = self.quotes.get(sym) or {}
        ohlc = q.get("ohlc") or {}
        if t.time() >= dtime(hh, mm) and ohlc:
            hi, lo = ohlc.get("high"), ohlc.get("low")
            if hi and price > float(hi) and self._once((sym, "hi"), t, 45):
                alerts.append(f"⬆️ {sym} broke today's high ₹{float(hi):,.2f} → ₹{price:,.2f}.")
            if lo and price < float(lo) and self._once((sym, "lo"), t, 45):
                alerts.append(f"⬇️ {sym} broke today's low ₹{float(lo):,.2f} → ₹{price:,.2f}.")

        # 5. Moving against the Nifty
        idx = self.state["index"]
        ndc = self.day_change(idx)
        if dc is not None and ndc is not None and sym != idx:
            gap = dc - ndc
            if abs(gap) >= s["divergence_pct"] and (dc * ndc < 0) and self._once((sym, "div"), t):
                alerts.append(f"🔀 {sym} {dc:+.2f}% while Nifty {ndc:+.2f}% — moving against "
                              f"the market, likely stock-specific news.")
        return alerts


# --------------------------------------------------------------------------- #
# Bot commands
# --------------------------------------------------------------------------- #
HELP = """Commands:
/status – live prices & today's change
/levels – your stop-loss and target levels
/sl ICICIBANK 1300 – set stop-loss (/sl ICICIBANK off to remove)
/target ICICIBANK 1450 – set target (/target ICICIBANK off)
/watch TATASTEEL – add to watchlist
/unwatch TATASTEEL – remove
/why ICICIBANK – ask Claude why it's moving
/move 2 – fast-move alert threshold in %
/pause, /resume – stop/start alerts
Monitoring only: I never place orders."""


class Monitor:
    def __init__(self):
        self.state = State()
        self.tg = Telegram(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
        self.groww = Groww()
        self.rules = Rules(self.state)
        self.prices = {}
        self.price_time = None
        self.last_quote = 0.0
        self.open_sent = None
        self.close_sent = None
        self.last_error = ""
        self.last_error_at = None
        self.alerts = deque(maxlen=50)   # recent alerts for the status page

    def note_error(self, e):
        self.last_error = str(e)
        self.last_error_at = now_ist()

    def snapshot(self):
        """Read-only data for the /status page. Never includes keys or tokens."""
        rows = []
        for s in self.symbols():
            q = self.rules.quotes.get(s) or {}
            o = q.get("ohlc") or {}
            lv = self.state["levels"].get(s, {})
            rows.append({
                "symbol": s,
                "ltp": self.prices.get(s),
                "day_change_perc": q.get("day_change_perc"),
                "open": o.get("open"), "high": o.get("high"), "low": o.get("low"),
                "prev_close": o.get("close"),
                "volume": q.get("volume"),
                "week_52_high": q.get("week_52_high"), "week_52_low": q.get("week_52_low"),
                "stop_loss": lv.get("sl"), "target": lv.get("target"),
            })
        t = now_ist()
        return {
            "time_ist": t.strftime("%Y-%m-%d %H:%M:%S"),
            "market_open": is_market_open(t),
            "prices_as_of_ist": self.price_time.strftime("%H:%M:%S") if self.price_time else None,
            "paused": self.state["paused"],
            "watchlist": rows,
            "recent_alerts": list(self.alerts)[-20:],
            "last_error": self.last_error or None,
            "last_error_at_ist": self.last_error_at.strftime("%H:%M:%S") if self.last_error_at else None,
            "settings": self.state["settings"],
            "note": "Read-only monitoring data. Not investment advice.",
        }

    def start_web(self):
        monitor = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code, body, ctype="application/json"):
                data = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype + "; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                u = urlparse(self.path)
                if u.path in ("/", "/health"):
                    return self._send(200, '{"ok": true}')
                if u.path == "/status":
                    key = (parse_qs(u.query).get("key") or [""])[0]
                    if not STATUS_KEY or not hmac.compare_digest(key, STATUS_KEY):
                        return self._send(403, '{"error": "forbidden"}')
                    try:
                        with monitor.state.lock:
                            body = json.dumps(monitor.snapshot(), indent=1, default=str)
                    except Exception as e:
                        return self._send(500, json.dumps({"error": str(e)}))
                    return self._send(200, body)
                self._send(404, '{"error": "not found"}')

            def log_message(self, *args):  # keep logs quiet (and keys out of logs)
                pass

        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("Status page listening on port %s (%s)", PORT,
                 "enabled" if STATUS_KEY else "disabled: set STATUS_KEY")

    # ---- helpers ----
    def symbols(self):
        with self.state.lock:
            return list(dict.fromkeys([self.state["index"]] + self.state["watchlist"]))

    def explain_async(self, sym, alert):
        if not (ANTHROPIC_API_KEY and self.state["settings"].get("ai_explain")):
            return

        def run():
            dc = self.rules.day_change(sym)
            ndc = self.rules.day_change(self.state["index"])
            q = (f"Alert on NSE stock {sym} at {now_ist():%d %b %Y %H:%M} IST: {alert} "
                 f"Stock day change: {dc}%, Nifty day change: {ndc}%. Why is it moving?")
            ans = ask_claude(q)
            if ans:
                self.tg.send(f"🤖 Why {sym} is moving:\n{ans}")
        threading.Thread(target=run, daemon=True).start()

    def status_text(self):
        lines = [f"📊 {now_ist():%d %b %H:%M} IST" + (" (paused)" if self.state["paused"] else "")]
        for s in self.symbols():
            p = self.prices.get(s)
            dc = self.rules.day_change(s)
            lv = self.state["levels"].get(s, {})
            extra = ""
            if lv.get("sl"):
                extra += f" SL {lv['sl']:g}"
            if lv.get("target"):
                extra += f" T {lv['target']:g}"
            ptxt = f"₹{p:,.2f}" if p else "—"
            dtxt = f"{dc:+.2f}%" if dc is not None else ""
            lines.append(f"{s}: {ptxt} {dtxt}{extra}")
        if not is_market_open(now_ist()):
            lines.append("Market is closed; prices are from the last session.")
        if self.last_error and not self.prices:
            lines.append(f"⚠️ Can't get prices from Groww: {self.last_error}")
        return "\n".join(lines)

    # ---- commands ----
    def handle(self, text: str, chat_id: str):
        if not self.tg.chat_id:
            self.tg.send(f"Your chat id is {chat_id}. Set TELEGRAM_CHAT_ID={chat_id} "
                         f"on your server and restart.", chat_id)
            return
        if chat_id != self.tg.chat_id:
            return  # ignore strangers
        parts = text.strip().split()
        if not parts:
            return
        cmd, args = parts[0].lower().split("@")[0], parts[1:]
        st = self.state
        try:
            if cmd in ("/start", "/help"):
                self.tg.send(HELP)
            elif cmd == "/status":
                self.refresh_quotes(force=True)
                self.tg.send(self.status_text())
            elif cmd == "/levels":
                lv = st["levels"]
                self.tg.send("\n".join(f"{k}: SL {v.get('sl', '-')}, target {v.get('target', '-')}"
                                       for k, v in lv.items()) or "No levels set. Try /sl ICICIBANK 1300")
            elif cmd in ("/sl", "/target") and len(args) == 2:
                sym, val = args[0].upper(), args[1].lower()
                key = "sl" if cmd == "/sl" else "target"
                with st.lock:
                    lv = st["levels"].setdefault(sym, {})
                    if val in ("off", "0", "none"):
                        lv.pop(key, None)
                        msg = f"Removed {key} for {sym}."
                    else:
                        lv[key] = float(val.replace(",", ""))
                        msg = f"{key.upper()} for {sym} set to ₹{lv[key]:g}."
                        if sym not in st["watchlist"]:
                            st["watchlist"].append(sym)
                    for k in ("sl", "near_sl", "target"):
                        self.rules.fired.pop((sym, k), None)
                    st.save()
                self.tg.send(msg)
            elif cmd == "/watch" and args:
                sym = args[0].upper()
                try:
                    p = self.groww.ltp([sym]).get(sym)
                except Exception:
                    p = None
                if not p:
                    self.tg.send(f"Couldn't find NSE symbol {sym}. Use the NSE trading symbol, e.g. TATASTEEL.")
                    return
                with st.lock:
                    if sym not in st["watchlist"]:
                        st["watchlist"].append(sym)
                    st.save()
                self.tg.send(f"Watching {sym} (₹{p:,.2f}).")
            elif cmd == "/unwatch" and args:
                sym = args[0].upper()
                with st.lock:
                    if sym in st["watchlist"]:
                        st["watchlist"].remove(sym)
                    st.save()
                self.tg.send(f"Stopped watching {sym}.")
            elif cmd == "/why" and args:
                sym = args[0].upper()
                if not ANTHROPIC_API_KEY:
                    self.tg.send("Add ANTHROPIC_API_KEY on the server to enable explanations.")
                    return
                self.tg.send(f"Looking into {sym}…")
                self.explain_async(sym, f"User asked about {sym}, price ₹{self.prices.get(sym)}.")
            elif cmd == "/move" and args:
                with st.lock:
                    st["settings"]["fast_move_pct"] = float(args[0])
                    st.save()
                self.tg.send(f"Fast-move alert set to {float(args[0]):g}% in "
                             f"{st['settings']['fast_move_minutes']} min.")
            elif cmd == "/pause":
                with st.lock:
                    st.data["paused"] = True
                    st.save()
                self.tg.send("⏸ Alerts paused. /resume to restart.")
            elif cmd == "/resume":
                with st.lock:
                    st.data["paused"] = False
                    st.save()
                self.tg.send("▶️ Alerts resumed.")
            else:
                self.tg.send("Unknown command.\n\n" + HELP)
        except ValueError:
            self.tg.send("That number didn't look right. Example: /sl ICICIBANK 1300")

    def bot_loop(self):
        while True:
            for u in self.tg.updates():
                msg = u.get("message") or {}
                text = msg.get("text")
                if text:
                    self.handle(text, str(msg.get("chat", {}).get("id")))

    # ---- market loop ----
    def refresh_quotes(self, force=False):
        if not force and time.time() - self.last_quote < QUOTE_SECONDS:
            return
        self.last_quote = time.time()
        for s in self.symbols():
            try:
                self.rules.quotes[s] = self.groww.quote(s)
                lp = self.rules.quotes[s].get("last_price")
                if lp:
                    self.prices.setdefault(s, float(lp))
            except Exception as e:
                log.warning("quote %s failed: %s", s, e)
                self.note_error(e)

    def tick(self):
        t = now_ist()
        self.rules.reset_if_new_day(t)
        self.refresh_quotes()
        prices = self.groww.ltp(self.symbols())
        self.prices.update(prices)
        if prices:
            self.price_time = t
            self.last_error = ""
        if self.state["paused"]:
            return
        for sym, p in prices.items():
            for a in self.rules.check(sym, p, t):
                log.info("ALERT %s", a)
                self.alerts.append({"time_ist": t.strftime("%Y-%m-%d %H:%M"), "symbol": sym, "text": a})
                self.tg.send(a)
                self.explain_async(sym, a)

    def run(self):
        self.start_web()
        threading.Thread(target=self.bot_loop, daemon=True).start()
        self.tg.send("✅ Market monitor started. Send /help for commands.")
        errors = 0
        while True:
            t = now_ist()
            try:
                if is_market_open(t):
                    if self.open_sent != t.date():
                        self.open_sent = t.date()
                        self.tg.send("🔔 Market open — monitoring "
                                     + ", ".join(self.state["watchlist"]) + ".")
                    self.tick()
                    errors = 0
                    time.sleep(POLL_SECONDS)
                else:
                    if (t.weekday() < 5 and t.time() > MARKET_CLOSE
                            and self.close_sent != t.date() and self.open_sent == t.date()):
                        self.close_sent = t.date()
                        self.refresh_quotes(force=True)
                        self.tg.send("🔕 Market closed.\n" + self.status_text())
                    time.sleep(20)
            except Exception as e:
                errors += 1
                self.note_error(e)
                log.warning("loop error (%d): %s", errors, e)
                if errors % 10 == 1:
                    self.groww.api = None  # re-login now and then, not on every error
                if errors in (3, 30):
                    self.tg.send(f"⚠️ Monitor is having trouble getting data: {e}")
                time.sleep(min(60, 5 * errors))


if __name__ == "__main__":
    Monitor().run()
