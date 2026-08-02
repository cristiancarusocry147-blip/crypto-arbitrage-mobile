import asyncio
import json
import logging
import random
import re
import ssl
import threading
import time
import traceback

import aiohttp

# Imports Kivy
from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.graphics import Color, Rectangle
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput

# Impostazioni colore sfondo app
Window.clearcolor = (0.07, 0.09, 0.13, 1)  # #131722

# ---------------- CONFIG & STORAGE ----------------
CONFIG_FILE = "config.json"
POLL_INTERVAL = 1
PAIR_REFRESH_INTERVAL = 600
ALERT_COOLDOWN = 300
TOP_ROWS = 50  # Limitato a 50 per prestazioni ed ergonomia mobile

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

def load_config():
    try:
        with open(CONFIG_FILE, "r") as f:
            data = json.load(f)
            data.setdefault("SPREAD_THRESHOLD", 5.0)
            data.setdefault("BLACKLIST", [])
            return data
    except FileNotFoundError:
        example = {
            "TELEGRAM_TOKEN": "8471152392:AAHHYjhIcaGV1DVherO5sVYKO8OZubgY4r0",
            "CHAT_ID": "721323324",
            "SPREAD_THRESHOLD": 5.0,
            "BLACKLIST": []
        }
        with open(CONFIG_FILE, "w") as f:
            json.dump(example, f, indent=4)
        return example

def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w") as f:
            json.dump(cfg, f, indent=4)
    except Exception as e:
        logging.error(f"Errore salvataggio config: {e}")

CONFIG = load_config()
TELEGRAM_TOKEN = CONFIG.get("TELEGRAM_TOKEN", "")
CHAT_ID = CONFIG.get("CHAT_ID", "")
current_threshold = float(CONFIG.get("SPREAD_THRESHOLD", 5.0))
blacklist_set = set(CONFIG.get("BLACKLIST", []))

# ---------------- GLOBAL STATE ----------------
prices = {"MEXC": {}, "LBANK": {}}
funding_rates = {"MEXC": {}, "LBANK": {}}
lbank_futures_cache = {}
last_alert_time = {}
monitored_pairs = []
displayed_pairs = []
initialized = False
active_filter = "ALL"
data_lock = threading.Lock()
next_refresh_ts = time.time() + PAIR_REFRESH_INTERVAL

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Mobile Safari/537.36",
    "Accept": "application/json"
}

def extract_base(s):
    if not s:
        return ""
    s = str(s).upper().replace("\\", "/").replace("_", "/").replace("-", "/")
    s = re.sub(r"\.P$", "", s)
    m = re.search(r"^(.+?)[/_:]?USDT(:USDT)?$", s, flags=re.IGNORECASE)
    if m:
        return m.group(1).upper()
    tmp = re.sub(r"[:_/-]", "/", s).upper().replace("USDT", "")
    return tmp.strip("/")

# ---------------- TELEGRAM ----------------
async def send_telegram_message(session, text):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": text, "parse_mode": "Markdown"}
    try:
        async with session.post(url, data=payload, timeout=5) as resp:
            pass
    except Exception as e:
        logging.error(f"Errore Telegram: {e}")

# ---------------- REST & WS FETCHING ----------------
async def fetch_mexc_tickers(session):
    url = "https://contract.mexc.com/api/v1/contract/ticker"
    try:
        async with session.get(url, headers=HEADERS, timeout=6) as resp:
            if resp.status == 200:
                data = await resp.json()
                tickers, rates = {}, {}
                if data.get("success") and "data" in data:
                    for item in data["data"]:
                        sym = item.get("symbol", "").upper()
                        price = float(item.get("ask1", 0) or item.get("lastPrice", 0) or 0)
                        funding = float(item.get("fundingRate", 0) or 0) * 100
                        if sym and price > 0:
                            tickers[sym] = price
                            rates[sym] = funding
                funding_rates["MEXC"].update(rates)
                return tickers
    except Exception:
        pass
    return {}

async def fetch_lbank_spot_tickers(session):
    url = "https://api.lbank.info/v2/ticker/24hr.do?symbol=all"
    try:
        async with session.get(url, headers=HEADERS, timeout=5) as resp:
            if resp.status == 200:
                data = await resp.json()
                tickers = {}
                for item in data.get("data", []):
                    symbol = item.get("symbol", "").upper().replace("_", "/")
                    ticker_info = item.get("ticker", {})
                    price = float(ticker_info.get("latest", 0) or 0)
                    if symbol and price > 0:
                        tickers[symbol] = price
                return tickers
    except Exception:
        pass
    return {}

async def fetch_lbank_futures_rest(session):
    urls = [
        "https://lbkswap.lbank.com/cfd/openApi/v1/pub/marketData",
        "https://api.lbank.com/v2/cfd/openApi/v1/pub/marketData.do"
    ]
    for url in urls:
        try:
            async with session.get(url, headers=HEADERS, timeout=5) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    tickers, rates = {}, {}
                    raw_data = data.get("data") or data.get("result") or []
                    if isinstance(raw_data, list):
                        for item in raw_data:
                            raw_sym = item.get("symbol") or item.get("instrument_id") or ""
                            if not raw_sym:
                                continue
                            symbol = raw_sym.upper().replace("_", "/").replace("-", "/")
                            if "USDT" not in symbol:
                                symbol = f"{symbol}/USDT"
                            price = float(item.get("lastPrice") or item.get("closePrice") or 0)
                            funding = float(item.get("fundingRate") or 0) * 100
                            if price > 0:
                                tickers[symbol] = price
                                rates[symbol] = funding
                        funding_rates["LBANK"].update(rates)
                        return tickers
        except Exception:
            continue
    return {}

async def fetch_all_lbank(session):
    spot, rest_fut = await asyncio.gather(
        fetch_lbank_spot_tickers(session),
        fetch_lbank_futures_rest(session)
    )
    futures = dict(rest_fut)
    futures.update(lbank_futures_cache)
    return spot, futures

async def build_pairs(mexc_tickers, lbank_spot, lbank_futures):
    try:
        mexc_bases = {extract_base(s): s for s in mexc_tickers.keys() if "USDT" in s}
        lb_spot_bases = {extract_base(s): s for s in lbank_spot.keys() if "USDT" in s}
        lb_fut_bases = {extract_base(s): s for s in lbank_futures.keys() if "USDT" in s}

        commons = []
        for base, mx_symbol in mexc_bases.items():
            if base in blacklist_set:
                continue

            if base in lb_spot_bases:
                commons.append({
                    "base": f"{base} SPOT",
                    "raw_base": base,
                    "mexc": mx_symbol,
                    "lbank": lb_spot_bases[base],
                    "market_type": "Spot",
                    "spread": 0.0
                })

            if base in lb_fut_bases:
                commons.append({
                    "base": f"{base} FUT",
                    "raw_base": base,
                    "mexc": mx_symbol,
                    "lbank": lb_fut_bases[base],
                    "market_type": "Futures",
                    "spread": 0.0
                })
        return commons
    except Exception as e:
        logging.error(f"Errore build_pairs: {e}")
        return []

# ---------------- POLLING LOOP ----------------
async def poll_loop():
    global monitored_pairs, initialized, next_refresh_ts

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    connector = aiohttp.TCPConnector(ssl=ssl_ctx)
    timeout = aiohttp.ClientTimeout(total=8)
    
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        while True:
            mexc_tickers = await fetch_mexc_tickers(session)
            lbank_spot, lbank_futures = await fetch_all_lbank(session)

            if mexc_tickers and (lbank_spot or lbank_futures):
                all_pairs = await build_pairs(mexc_tickers, lbank_spot, lbank_futures)
                with data_lock:
                    monitored_pairs = random.sample(all_pairs, min(TOP_ROWS, len(all_pairs))) if all_pairs else []
                    initialized = True
                break
            await asyncio.sleep(3)

        last_refresh = time.time()

        while True:
            try:
                mexc_tickers = await fetch_mexc_tickers(session)
                lbank_spot, lbank_futures = await fetch_all_lbank(session)

                if mexc_tickers:
                    with data_lock:
                        current_pairs = list(monitored_pairs)

                    now = time.time()
                    for p in current_pairs:
                        if p["raw_base"] in blacklist_set:
                            continue

                        mx_price = mexc_tickers.get(p["mexc"])
                        lb_price = lbank_spot.get(p["lbank"]) if p["market_type"] == "Spot" else lbank_futures.get(p["lbank"])

                        if mx_price and lb_price and mx_price > 0:
                            spread = (lb_price - mx_price) / mx_price * 100
                            if abs(spread) <= 60:
                                p["spread"] = spread
                                prices["MEXC"][p["mexc"]] = mx_price
                                prices["LBANK"][p["lbank"]] = lb_price

                                last_sent = last_alert_time.get(p["base"], 0)
                                if abs(spread) >= current_threshold and (now - last_sent > ALERT_COOLDOWN):
                                    direction = "🚀" if spread > 0 else "🔻"
                                    action = "Long MEXC / Short LB" if spread > 0 else "Short MEXC / Long LB"
                                    msg = (
                                        f"{direction} *{p['base']}* | Spread: `{spread:+.2f}%`\n"
                                        f"Strategy: {action}\n"
                                        f"MEXC: `{mx_price:.5f}` | LB: `{lb_price:.5f}`"
                                    )
                                    asyncio.create_task(send_telegram_message(session, msg))
                                    last_alert_time[p["base"]] = now

                now = time.time()
                if now - last_refresh > PAIR_REFRESH_INTERVAL:
                    all_pairs = await build_pairs(mexc_tickers, lbank_spot, lbank_futures)
                    if all_pairs:
                        with data_lock:
                            monitored_pairs = random.sample(all_pairs, min(TOP_ROWS, len(all_pairs)))
                    last_refresh = now
                    next_refresh_ts = now + PAIR_REFRESH_INTERVAL

            except Exception as e:
                logging.error(f"Errore polling: {e}")

            await asyncio.sleep(POLL_INTERVAL)

# ---------------- INTERFACCIA GRAFICA KIVY (ANDROID UI) ----------------
class ArbitrageApp(App):

    def build(self):
        self.title = "PRO ARBITRAGE MOBILE"
        
        # Layout Principale Verticale
        main_layout = BoxLayout(orientation='vertical', padding=10, spacing=8)
        
        # --- HEADER CON SOGLIA E FILTRI ---
        header = BoxLayout(orientation='horizontal', size_hint_y=None, height=50, spacing=5)
        
        # Input Soglia Alert
        self.thresh_input = TextInput(
            text=str(current_threshold), 
            multiline=False, 
            numeric=True,
            size_hint_x=0.25, 
            background_color=(0.11, 0.13, 0.18, 1),
            foreground_color=(1, 1, 1, 1),
            halign="center"
        )
        btn_set_thresh = Button(text="SET", size_hint_x=0.2, background_color=(0.16, 0.38, 1, 1))
        btn_set_thresh.bind(on_press=self.update_threshold)
        
        header.add_widget(Label(text="Soglia %:", size_hint_x=0.25, color=(0.7, 0.7, 0.7, 1)))
        header.add_widget(self.thresh_input)
        header.add_widget(btn_set_thresh)

        # Pulsanti Filtro Mercado
        btn_all = Button(text="ALL", size_hint_x=0.15)
        btn_all.bind(on_press=lambda x: self.set_filter("ALL"))
        btn_fut = Button(text="FUT", size_hint_x=0.15)
        btn_fut.bind(on_press=lambda x: self.set_filter("Futures"))
        
        header.add_widget(btn_all)
        header.add_widget(btn_fut)
        
        main_layout.add_widget(header)

        # --- INTESTAZIONE TABELLA ---
        table_header = GridLayout(cols=4, size_hint_y=None, height=35, spacing=2)
        table_header.add_widget(Label(text="PAIR", bold=True, color=(0.5, 0.5, 0.6, 1), size_hint_x=0.3))
        table_header.add_widget(Label(text="MEXC", bold=True, color=(0.5, 0.5, 0.6, 1), size_hint_x=0.25))
        table_header.add_widget(Label(text="LBANK", bold=True, color=(0.5, 0.5, 0.6, 1), size_hint_x=0.25))
        table_header.add_widget(Label(text="SPREAD", bold=True, color=(0.5, 0.5, 0.6, 1), size_hint_x=0.2))
        main_layout.add_widget(table_header)

        # --- SCROLLVIEW LISTA PREZZI ---
        self.scroll_view = ScrollView(size_hint=(1, 1))
        self.rows_container = GridLayout(cols=1, spacing=4, size_hint_y=None)
        self.rows_container.bind(minimum_height=self.rows_container.setter('height'))
        
        self.scroll_view.add_widget(self.rows_container)
        main_layout.add_widget(self.scroll_view)

        # Avvio Loop di aggiornamento della UI (Ogni secondo)
        Clock.schedule_interval(self.update_ui, 1.0)

        # Avvio del thread di Polling prezzi in background
        t = threading.Thread(target=lambda: asyncio.run(poll_loop()), daemon=True)
        t.start()

        return main_layout

    def set_filter(self, filter_type):
        global active_filter
        active_filter = filter_type

    def update_threshold(self, instance):
        global current_threshold
        try:
            val = float(self.thresh_input.text)
            current_threshold = val
            CONFIG["SPREAD_THRESHOLD"] = val
            save_config(CONFIG)
        except ValueError:
            pass

    def update_ui(self, dt):
        if not initialized:
            return

        with data_lock:
            local_pairs = [
                p for p in monitored_pairs 
                if p["raw_base"] not in blacklist_set and 
                (active_filter == "ALL" or p["market_type"] == active_filter)
            ]

        sorted_pairs = sorted(local_pairs, key=lambda x: abs(x.get("spread", 0)), reverse=True)

        self.rows_container.clear_widgets()

        for p in sorted_pairs[:TOP_ROWS]:
            spread_val = p.get("spread", 0.0)
            mx_val = prices['MEXC'].get(p['mexc'], 0)
            lb_val = prices['LBANK'].get(p['lbank'], 0)

            # Row container
            row = GridLayout(cols=4, size_hint_y=None, height=40, spacing=2)

            # Impostazione dei colori per lo Spread
            if spread_val > 1.0:
                spread_color = (0.03, 0.6, 0.5, 1)  # Verde
            elif spread_val < -1.0:
                spread_color = (0.95, 0.2, 0.27, 1)  # Rosso
            else:
                spread_color = (0.8, 0.8, 0.8, 1)

            type_color = (0.67, 0.27, 0.73, 1) if p["market_type"] == "Futures" else (0.0, 0.73, 0.83, 1)

            row.add_widget(Label(text=f"{p['raw_base']}", color=type_color, size_hint_x=0.3, font_size=13, bold=True))
            row.add_widget(Label(text=f"{mx_val:.4f}" if mx_val else "--", color=(0.9, 0.9, 0.9, 1), size_hint_x=0.25, font_size=12))
            row.add_widget(Label(text=f"{lb_val:.4f}" if lb_val else "--", color=(0.9, 0.9, 0.9, 1), size_hint_x=0.25, font_size=12))
            
            sign = "+" if spread_val > 0 else ""
            row.add_widget(Label(text=f"{sign}{spread_val:.2f}%", color=spread_color, size_hint_x=0.2, font_size=12, bold=True))

            self.rows_container.add_widget(row)

if __name__ == "__main__":
    ArbitrageApp().run()