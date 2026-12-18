#!/usr/bin/env python3
"""
SLJ Mining Telegram Bot + Mini App server
- User নিজে বাটন চেপে Monetag rewarded ad দেখে পয়েন্ট পায়
- পয়েন্ট দিয়ে মাইনিং অ্যাক্টিভ হয়, লাইভ কাউন্টার বাড়ে, Claim করা যায়
- অটো অ্যাড লুপ নেই (অ্যাড নেটওয়ার্কের নিয়ম অনুযায়ী)

Token কোডে নেই — .env ফাইল থেকে আসে।
চালানো:  pip install -r requirements.txt && python bot.py
"""
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import urllib.parse
from datetime import date

import requests
from flask import Flask, jsonify, request, send_from_directory

# ---------- .env লোড (python-dotenv ছাড়াই চলবে) ----------
def load_env(path=".env"):
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

load_env(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "")          # https://your-domain.example
PORT = int(os.environ.get("PORT", "8080"))

# অ্যাডমিন সেটিংস (.env থেকে বদলানো যায়)
POINTS_PER_AD = int(os.environ.get("POINTS_PER_AD", "10"))
POINTS_TO_ACTIVATE = int(os.environ.get("POINTS_TO_ACTIVATE", "10"))
MINING_MINUTES = int(os.environ.get("MINING_MINUTES", "1440"))   # একবার অ্যাক্টিভে কত মিনিট
DAILY_RATE = float(os.environ.get("DAILY_RATE", "10"))           # দিনে কত SLJ
MAX_ADS_PER_DAY = int(os.environ.get("MAX_ADS_PER_DAY", "20"))
AD_COOLDOWN_SEC = int(os.environ.get("AD_COOLDOWN_SEC", "30"))

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "slj_bot.db")
app = Flask(__name__)


# ---------- ডাটাবেস ----------
def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    con = db()
    con.execute("""CREATE TABLE IF NOT EXISTS users(
        telegram_id INTEGER PRIMARY KEY,
        name TEXT, points INTEGER DEFAULT 0, balance REAL DEFAULT 0,
        session_start REAL DEFAULT 0, session_minutes INTEGER DEFAULT 0,
        session_total REAL DEFAULT 0,
        ads_today INTEGER DEFAULT 0, ad_date TEXT DEFAULT '',
        last_ad REAL DEFAULT 0)""")
    con.commit(); con.close()

def get_user(tid, name=""):
    con = db()
    row = con.execute("SELECT * FROM users WHERE telegram_id=?", (tid,)).fetchone()
    if not row:
        con.execute("INSERT INTO users(telegram_id,name) VALUES(?,?)", (tid, name))
        con.commit()
        row = con.execute("SELECT * FROM users WHERE telegram_id=?", (tid,)).fetchone()
    con.close()
    return dict(row)

def update_user(tid, **fields):
    con = db()
    sets = ", ".join(f"{k}=?" for k in fields)
    con.execute(f"UPDATE users SET {sets} WHERE telegram_id=?",
                (*fields.values(), tid))
    con.commit(); con.close()


# ---------- Telegram initData যাচাই (নকল ইউজার আটকানো) ----------
def verify_init_data(init_data: str):
    """সঠিক হলে user dict, না হলে None"""
    if not init_data or not BOT_TOKEN:
        return None
    parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", "")
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, received_hash):
        return None
    try:
        return json.loads(parsed.get("user", "{}"))
    except Exception:
        return None

def auth_user():
    user = verify_init_data(request.headers.get("X-Init-Data", ""))
    if not user or not user.get("id"):
        return None
    return get_user(int(user["id"]), user.get("first_name", ""))


# ---------- মাইনিং হিসাব ----------
def mining_state(u):
    if not u["session_start"]:
        return {"active": False, "accrued": 0, "total": 0, "remaining_sec": 0}
    elapsed = time.time() - u["session_start"]
    duration = u["session_minutes"] * 60
    frac = min(elapsed / duration, 1.0) if duration else 1.0
    return {
        "active": True,
        "accrued": round(u["session_total"] * frac, 6),
        "total": u["session_total"],
        "remaining_sec": max(int(duration - elapsed), 0),
        "percent": round(frac * 100, 2),
    }

def state_payload(u):
    today = date.today().isoformat()
    ads_today = u["ads_today"] if u["ad_date"] == today else 0
    return {
        "name": u["name"], "points": u["points"],
        "balance": round(u["balance"], 6),
        "ads_today": ads_today, "max_ads": MAX_ADS_PER_DAY,
        "points_per_ad": POINTS_PER_AD,
        "points_to_activate": POINTS_TO_ACTIVATE,
        "mining_minutes": MINING_MINUTES, "daily_rate": DAILY_RATE,
        "mining": mining_state(u),
    }


# ---------- Mini App পেজ + API ----------
@app.route("/")
def index():
    return send_from_directory(BASE, "index.html")

@app.route("/api/state")
def api_state():
    u = auth_user()
    return (jsonify(state_payload(u)) if u
            else (jsonify(error="Unauthorized"), 401))

@app.route("/api/ad-reward", methods=["POST"])
def api_ad_reward():
    """ইউজার অ্যাড দেখা শেষ করলে Mini App এখানে ডাকে।"""
    u = auth_user()
    if not u:
        return jsonify(error="Unauthorized"), 401
    now = time.time()
    if now - u["last_ad"] < AD_COOLDOWN_SEC:
        return jsonify(error="একটু অপেক্ষা করুন, তারপর আবার অ্যাড দেখুন।"), 429
    today = date.today().isoformat()
    ads_today = u["ads_today"] if u["ad_date"] == today else 0
    if ads_today >= MAX_ADS_PER_DAY:
        return jsonify(error="আজকের অ্যাড দেখার সীমা শেষ। কাল আবার আসুন।"), 429
    update_user(u["telegram_id"], points=u["points"] + POINTS_PER_AD,
                ads_today=ads_today + 1, ad_date=today, last_ad=now)
    return jsonify(state_payload(get_user(u["telegram_id"])))

@app.route("/api/activate", methods=["POST"])
def api_activate():
    u = auth_user()
    if not u:
        return jsonify(error="Unauthorized"), 401
    if u["session_start"] and mining_state(u)["remaining_sec"] > 0:
        return jsonify(error="মাইনিং ইতিমধ্যে চলছে।"), 400
    if u["points"] < POINTS_TO_ACTIVATE:
        return jsonify(error=f"মাইনিং চালু করতে {POINTS_TO_ACTIVATE} পয়েন্ট লাগবে। আগে অ্যাড দেখুন।"), 400
    total = DAILY_RATE * MINING_MINUTES / 1440
    update_user(u["telegram_id"], points=u["points"] - POINTS_TO_ACTIVATE,
                session_start=time.time(), session_minutes=MINING_MINUTES,
                session_total=total)
    return jsonify(state_payload(get_user(u["telegram_id"])))

@app.route("/api/claim", methods=["POST"])
def api_claim():
    u = auth_user()
    if not u:
        return jsonify(error="Unauthorized"), 401
    m = mining_state(u)
    if not m["active"] or m["accrued"] <= 0:
        return jsonify(error="ক্লেইম করার মতো কিছু নেই। আগে মাইনিং চালু করুন।"), 400
    # ক্লেইমে সেশন শেষ — আবার অ্যাক্টিভ না করলে আর ক্লেইম হবে না
    update_user(u["telegram_id"], balance=u["balance"] + m["accrued"],
                session_start=0, session_minutes=0, session_total=0)
    return jsonify(state_payload(get_user(u["telegram_id"])))


# ---------- বট (polling) ----------
def tg(method, **params):
    return requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                         json=params, timeout=35).json()

def bot_loop():
    offset = 0
    while True:
        try:
            res = tg("getUpdates", offset=offset, timeout=30)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id")
                if not chat_id:
                    continue
                text = (msg.get("text") or "").strip()
                if text.startswith("/start") or text.startswith("/mine"):
                    kb = {"inline_keyboard": [[{
                        "text": "⛏️ SLJ Mining খুলুন",
                        "web_app": {"url": WEBAPP_URL}}]]} if WEBAPP_URL else None
                    tg("sendMessage", chat_id=chat_id,
                       text=("🪙 *SLJ Mining*-এ স্বাগতম!\n\n"
                             "নিচের বাটনে চাপ দিয়ে অ্যাপ খুলুন, অ্যাড দেখে "
                             "পয়েন্ট নিন, মাইনিং চালু করুন আর SLJ কয়েন জমান।"),
                       parse_mode="Markdown", reply_markup=kb)
                elif text.startswith("/balance"):
                    u = get_user(chat_id)
                    m = mining_state(u)
                    tg("sendMessage", chat_id=chat_id,
                       text=(f"💰 ব্যালেন্স: {u['balance']:.6f} SLJ\n"
                             f"⭐ পয়েন্ট: {u['points']}\n"
                             f"⛏️ মাইনিং: {'চলছে, জমেছে ' + format(m['accrued'], '.6f') + ' SLJ' if m['active'] else 'বন্ধ'}"))
                else:
                    tg("sendMessage", chat_id=chat_id,
                       text="শুরু করতে /start লিখুন।")
        except Exception as e:
            print("Bot error:", e)
            time.sleep(5)


if __name__ == "__main__":
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN নেই! .env ফাইলে BOT_TOKEN বসান (গাইড দেখুন)।")
    if not WEBAPP_URL:
        print("সতর্কতা: WEBAPP_URL সেট করা নেই — Mini App বাটন আসবে না।")
    init_db()
    threading.Thread(target=bot_loop, daemon=True).start()
    print(f"SLJ Mining bot চলছে — Mini App: http://0.0.0.0:{PORT}")
    app.run(host="0.0.0.0", port=PORT)
