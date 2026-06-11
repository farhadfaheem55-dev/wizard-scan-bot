import os
import re
import json
import time
import logging
import requests
import asyncio
from datetime import datetime
from collections import defaultdict
from bs4 import BeautifulSoup
from telegram import (
    Bot, Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters,
)
from telegram.error import TelegramError

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ─── Config ───────────────────────────────────────────────────────────────────
BOT_TOKEN  = os.environ.get("BOT_TOKEN", "")
OWNER_ID   = int(os.environ.get("OWNER_ID", "0"))

OWNER_API_ID   = int(os.environ.get("OWNER_API_ID", "0"))
OWNER_API_HASH = os.environ.get("OWNER_API_HASH", "")
OWNER_PHONE    = os.environ.get("OWNER_PHONE", "+923173600801")

TARGET_CHANNEL  = "@WizardScan"
TG_CHANNEL_LINK = "https://t.me/WizardScan"
BOT_LINK        = "https://t.me/WIZARD_SCAN_BOT"

USERS_FILE           = "users.json"
CHANNELS_FILE        = "channels.json"
BOT_CONFIG_FILE      = "bot_config.json"
USERBOT_SESSION_FILE = "userbot_session.txt"

X_MILESTONES = [
    2, 3, 4, 5,
    10, 15, 20, 25, 30, 40, 50,
    100,
    150, 200, 250, 300, 350, 400, 450, 500,
    600, 700, 800, 900, 1000,
    1500, 2000, 2500, 3000, 3500, 4000, 5000,
    10000, 50000, 100000,
]

def get_milestones() -> list:
    """Load from config if customised, else default X_MILESTONES."""
    stored = load_config().get("custom_milestones")
    if stored:
        try:
            return sorted(set(int(x) for x in stored))
        except Exception:
            pass
    return X_MILESTONES

SUPPORTED_CHAINS = {
    "ethereum": "ETH",
    "bsc":      "BNB",
    "base":     "BASE",
    "solana":   "SOL",
}

IMG_COMMAND   = "attached_assets/IMG_20260605_071524_631_1780625749888.jpg"
IMG_PROMO     = "attached_assets/IMG_20260605_071508_452_1780625749951.jpg"
IMG_CONTACT   = "attached_assets/IMG_20260605_071512_338_1780625749928.jpg"
IMG_FASTTRACK = "attached_assets/IMG_20260605_071503_665_1780625749970.jpg"
VID_START     = "attached_assets/VID_20260605_071529_340_1780625749832.mp4"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# ─── Persistence files ────────────────────────────────────────────────────────
TRACKED_FILE    = "tracked_calls.json"
MILESTONES_FILE = "sent_milestones.json"
SEEN_FILE       = "seen_messages.json"

def _load_tracked():
    try:
        with open(TRACKED_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def _save_tracked():
    try:
        with open(TRACKED_FILE, "w") as f:
            json.dump(tracked_calls, f, ensure_ascii=False)
    except Exception:
        pass

def _load_milestones():
    try:
        with open(MILESTONES_FILE) as f:
            raw = json.load(f)
            return defaultdict(set, {k: set(v) for k, v in raw.items()})
    except Exception:
        return defaultdict(set)

def _save_milestones():
    try:
        with open(MILESTONES_FILE, "w") as f:
            json.dump({k: list(v) for k, v in sent_milestones.items()}, f)
    except Exception:
        pass

def _load_seen():
    try:
        with open(SEEN_FILE) as f:
            raw = json.load(f)
            return defaultdict(set, {k: set(v) for k, v in raw.items()})
    except Exception:
        return defaultdict(set)

def _save_seen():
    try:
        with open(SEEN_FILE, "w") as f:
            json.dump({k: list(v) for k, v in seen_message_ids.items()}, f)
    except Exception:
        pass

# ─── In-memory state ──────────────────────────────────────────────────────────
seen_message_ids  = _load_seen()
tracked_calls     = _load_tracked()
sent_milestones   = _load_milestones()
owner_edit_state  = {}
user_img_state    = {}
_userbot_login    = {}   # separate dict ONLY for userbot login — never overwritten by other states

# States
ST_NONE           = None
ST_TEMPLATE       = "edit_template"
ST_MILESTONE_TMPL = "edit_milestone_tmpl"
ST_SET_MEDIA      = "set_media"
ST_EDIT_BTN       = "edit_button"
ST_EDIT_START     = "edit_start"
ST_EDIT_CMD       = "edit_command_text"
ST_ADD_CMD2       = "add_command_response"
ST_USERBOT_OTP    = "userbot_otp"
ST_USERBOT_2FA    = "userbot_2fa"
ST_BTN_ASK        = "btn_ask"       # ask if owner wants buttons after template/media save
ST_BTN_NAME       = "btn_name"      # ask for button label
ST_BTN_URL        = "btn_url"       # ask for button URL
ST_BTN_MORE       = "btn_more"      # ask if another button needed
IMG_WAITING       = "waiting_prompt"

ETH_CA_PATTERN = re.compile(r'0x[a-fA-F0-9]{40}')
SOL_CA_PATTERN = re.compile(r'\b[1-9A-HJ-NP-Za-km-z]{32,44}\b')

# ─── Userbot (Telethon) ───────────────────────────────────────────────────────
userbot_client = None
_login_client  = None   # temporary client during login flow

def load_userbot_session() -> str:
    """Load session string from file."""
    try:
        with open(USERBOT_SESSION_FILE) as f:
            s = f.read().strip()
            return s if s else ""
    except Exception:
        return ""

def save_userbot_session(session_string: str):
    """Save session string to file."""
    with open(USERBOT_SESSION_FILE, "w") as f:
        f.write(session_string)

async def init_userbot():
    """Initialize the owner account client (Telethon) using saved session or SESSION_STRING env var."""
    global userbot_client
    # Try env var first, then file
    session_str = os.environ.get("SESSION_STRING", "").strip() or load_userbot_session()
    if not session_str:
        logger.warning("⚠️ Userbot session not found. Run: python gen_session.py in Shell.")
        return
    if not OWNER_API_ID or not OWNER_API_HASH:
        logger.warning("⚠️ OWNER_API_ID or OWNER_API_HASH not set.")
        return
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        userbot_client = TelegramClient(StringSession(session_str), OWNER_API_ID, OWNER_API_HASH)
        await userbot_client.connect()
        if not await userbot_client.is_user_authorized():
            logger.warning("⚠️ Userbot session expired. Use /userbotlogin again.")
            userbot_client = None
            return
        me = await userbot_client.get_me()
        logger.info(f"✅ Userbot connected: @{me.username} (ID: {me.id})")
    except Exception as e:
        logger.error(f"❌ Userbot init failed: {e}")
        userbot_client = None

async def userbot_post(text: str):
    """Owner account posts to TARGET_CHANNEL."""
    if not userbot_client:
        return
    try:
        await userbot_client.send_message(TARGET_CHANNEL, text, parse_mode="html")
        logger.info("✅ Userbot posted to channel")
    except Exception as e:
        logger.error(f"❌ Userbot post failed: {e}")

# ─── Persistence ──────────────────────────────────────────────────────────────
def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default

def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def load_users():     return load_json(USERS_FILE, [])
def save_users(u):    save_json(USERS_FILE, u)
def load_channels():  return load_json(CHANNELS_FILE, [])
def save_channels(c): save_json(CHANNELS_FILE, c)
def load_config():    return load_json(BOT_CONFIG_FILE, {})
def save_config(c):   save_json(BOT_CONFIG_FILE, c)

def add_user(uid: int):
    users = load_users()
    if uid not in users:
        users.append(uid)
        save_users(users)

def cfg_get(key, default=None):
    return load_config().get(key, default)

def cfg_set(key, value):
    c = load_config()
    c[key] = value
    save_config(c)

# ─── Template formatting (case-insensitive, supports ${VAR} style) ─────────────
def safe_format(template: str, **kwargs) -> str:
    lower_kwargs = {k.lower(): v for k, v in kwargs.items()}
    def replacer(m):
        key = m.group(1).lower()
        return str(lower_kwargs[key]) if key in lower_kwargs else m.group(0)
    return re.sub(r'\{([A-Za-z_][A-Za-z0-9_]*)\}', replacer, template)

# ─── DexScreener ─────────────────────────────────────────────────────────────
def _fetch_dexscreener_sync(ca: str, retries: int = 3) -> dict:
    for attempt in range(retries):
        try:
            url  = f"https://api.dexscreener.com/latest/dex/tokens/{ca}"
            resp = requests.get(url, timeout=12, headers=HEADERS)
            if resp.status_code != 200:
                time.sleep(2)
                continue
            pairs     = resp.json().get("pairs") or []
            supported = [
                p for p in pairs
                if p.get("chainId", "").lower() in SUPPORTED_CHAINS
                and (p.get("liquidity", {}).get("usd") or 0) > 500
            ]
            if not supported:
                return {}
            best   = sorted(supported, key=lambda p: p.get("liquidity", {}).get("usd", 0) or 0, reverse=True)[0]
            chain  = SUPPORTED_CHAINS[best.get("chainId", "").lower()]
            mc_raw = best.get("marketCap") or best.get("fdv") or 0
            mc     = float(mc_raw)
            if mc <= 0:
                return {}
            symbol = best.get("baseToken", {}).get("symbol", "")
            return {"chain": chain, "mcap": mc, "mcap_fmt": fmt_mc(mc), "symbol": symbol}
        except Exception as e:
            logger.warning(f"DexScreener attempt {attempt+1}: {e}")
            time.sleep(2)
    return {}

async def fetch_dexscreener(ca: str) -> dict:
    return await asyncio.to_thread(_fetch_dexscreener_sync, ca)

def fmt_mc(value: float) -> str:
    if not value:
        return "N/A"
    if value >= 1_000_000_000:
        return f"${value/1_000_000_000:.2f}B"
    elif value >= 1_000_000:
        return f"${value/1_000_000:.2f}M"
    elif value >= 1_000:
        return f"${value/1_000:.1f}K"
    return f"${value:.0f}"

# ─── Channel scraping ─────────────────────────────────────────────────────────
def _fetch_posts_sync(channel: str) -> list:
    try:
        resp = requests.get(f"https://t.me/s/{channel}", headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return []
        soup  = BeautifulSoup(resp.text, "html.parser")
        posts = []
        for div in soup.find_all("div", class_="tgme_widget_message"):
            attr   = div.get("data-post", "")
            msg_id = attr.split("/")[-1] if "/" in attr else attr
            td     = div.find("div", class_="tgme_widget_message_text")
            text   = td.get_text(separator="\n") if td else ""
            posts.append({"id": msg_id, "text": text})
        return posts
    except Exception as e:
        logger.error(f"Fetch {channel}: {e}")
        return []

async def fetch_channel_posts(channel: str) -> list:
    return await asyncio.to_thread(_fetch_posts_sync, channel)

def extract_ca(text: str):
    eth = ETH_CA_PATTERN.findall(text)
    if eth:
        return ("EVM", eth[0].lower())
    for s in SOL_CA_PATTERN.findall(text):
        if not s.startswith("0x") and 32 <= len(s) <= 44:
            return ("SOL", s)
    return None

def is_call_message(text: str) -> bool:
    if not text or len(text) < 10:
        return False
    tl  = text.lower()
    kw  = ["buy","long","entry","target","tp ","gem"," call","launch","listed",
           "mcap","market cap","ca:","contract","bullish","ape","snipe","early",
           "presale","stealth","kol","dexscreener","dextools","birdeye",
           "pump.fun","bullx","photon"]
    has_kw  = any(k in tl for k in kw)
    has_evm = bool(ETH_CA_PATTERN.search(text))
    has_sol = any(32 <= len(s) <= 44 for s in SOL_CA_PATTERN.findall(text) if not s.startswith("0x"))
    return has_kw or has_evm or has_sol

# ─── Alert builder ────────────────────────────────────────────────────────────
DEFAULT_TEMPLATE = (
    "<b>🔮 @{channel} KOL Hit {x}X+</b>\n\n"
    "(${symbol}) {chain} play called at {entry} market cap. "
    "Current Market Cap stands at {current}. "
    "Clean execution. Tracking for the next move.\n\n"
    "Ca: <code>{ca}</code>\n\n"
    "<b>🔮 {entry}    ➤➤    {current}</b>\n\n"
    '<a href="{kol_link}">➤ KOL</a>\n'
    '<a href="{tg_link}">➤ TG</a>\n'
    '<a href="{bot_link}">➤ BOT</a>'
)

def build_alert(channel, msg_id, x_val, chain, entry_fmt, current_fmt, ca, symbol):
    kol_link     = f"https://t.me/{channel}/{msg_id}" if msg_id else f"https://t.me/{channel}"
    config       = load_config()
    ms_templates = config.get("milestone_templates", {})
    template     = ms_templates.get(str(x_val)) or config.get("alert_template") or DEFAULT_TEMPLATE
    fmt_vars     = dict(
        channel=channel, x=x_val, symbol=(symbol or "TOKEN").upper(), chain=chain,
        entry=entry_fmt, current=current_fmt, ca=ca,
        kol_link=kol_link, tg_link=TG_CHANNEL_LINK, bot_link=BOT_LINK
    )
    try:
        return safe_format(template, **fmt_vars)
    except Exception as e:
        logger.warning(f"Template format error: {e}")
        return safe_format(DEFAULT_TEMPLATE, **fmt_vars)

def build_milestone_keyboard(x_val) -> InlineKeyboardMarkup | None:
    """Build inline keyboard from per-milestone custom buttons saved in config."""
    config  = load_config()
    buttons = config.get("milestone_buttons", {}).get(str(x_val), [])
    if not buttons:
        return None
    rows = [[InlineKeyboardButton(b["text"], url=b["url"])] for b in buttons if b.get("text") and b.get("url")]
    return InlineKeyboardMarkup(rows) if rows else None

async def send_alert(bot: Bot, channel, msg_id, x_val, chain, entry_fmt, current_fmt, ca, symbol):
    text       = build_alert(channel, msg_id, x_val, chain, entry_fmt, current_fmt, ca, symbol)
    config     = load_config()
    milestone_media = config.get("milestone_media", {})
    media_info = milestone_media.get(str(x_val)) or milestone_media.get("global")
    keyboard   = build_milestone_keyboard(x_val)

    # ── If media is set → bot posts with photo/video (ONE post) ──────────────
    if media_info and media_info.get("file_id"):
        fid, ftype = media_info["file_id"], media_info.get("type", "photo")
        try:
            if ftype == "photo":
                await bot.send_photo(chat_id=TARGET_CHANNEL, photo=fid, caption=text,
                                     parse_mode="HTML", reply_markup=keyboard)
            else:
                await bot.send_video(chat_id=TARGET_CHANNEL, video=fid, caption=text,
                                     parse_mode="HTML", reply_markup=keyboard)
            logger.info(f"✅ Bot (media) {x_val}X alert → @{channel}")
            return
        except TelegramError as e:
            logger.error(f"❌ Bot media alert failed: {e}")

    # ── No media: try userbot first (posts as @Thomass876) ────────────────────
    if userbot_client:
        try:
            await userbot_client.send_message(TARGET_CHANNEL, text, parse_mode="html",
                                              link_preview=False)
            logger.info(f"✅ Userbot {x_val}X alert → @{channel}")
            return
        except Exception as e:
            logger.error(f"❌ Userbot post failed: {e}")

    # ── Final fallback: bot sends plain text ──────────────────────────────────
    try:
        await bot.send_message(chat_id=TARGET_CHANNEL, text=text,
                               parse_mode="HTML", disable_web_page_preview=True,
                               reply_markup=keyboard)
        logger.info(f"✅ Bot (fallback) {x_val}X alert → @{channel}")
    except Exception as e:
        logger.error(f"❌ All posting methods failed: {e}")

# ─── Monitoring job ───────────────────────────────────────────────────────────
async def monitoring_job(context: ContextTypes.DEFAULT_TYPE):
    try:
        bot      = context.bot
        channels = load_channels()

        for channel in channels:
            try:
                posts = await fetch_channel_posts(channel)
                logger.info(f"@{channel}: {len(posts)} posts fetched")
                for post in posts:
                    msg_id = post["id"]
                    text   = post["text"]
                    if msg_id in seen_message_ids[channel]:
                        continue
                    seen_message_ids[channel].add(msg_id)
                    if not is_call_message(text):
                        continue
                    result = extract_ca(text)
                    if not result:
                        continue
                    _, ca    = result
                    call_key = f"{channel}_{ca}"
                    if call_key in tracked_calls:
                        continue
                    dex = await fetch_dexscreener(ca)
                    if not dex or not dex.get("mcap"):
                        continue
                    tracked_calls[call_key] = {
                        "channel": channel, "msg_id": msg_id, "ca": ca,
                        "chain": dex["chain"], "entry_mc": dex["mcap"],
                        "entry_fmt": dex["mcap_fmt"], "symbol": dex.get("symbol", ""),
                        "tracked_since": datetime.utcnow().isoformat(),
                    }
                    logger.info(f"📌 {dex.get('symbol','?')} ({ca[:10]}...) @{channel} {dex['chain']} {dex['mcap_fmt']}")
                    _save_tracked()
                    _save_seen()
            except Exception as e:
                logger.error(f"Channel scan error @{channel}: {e}")
            await asyncio.sleep(1)

        # ── Concurrent milestone check ─────────────────────────────────────────
        logger.info(f"Milestone check ({len(tracked_calls)} tracked)...")
        items = list(tracked_calls.items())

        async def check_one(call_key, call):
            try:
                dex = await fetch_dexscreener(call["ca"])
                cur = dex.get("mcap", 0) if dex else 0
                if not cur or not call["entry_mc"]:
                    return []
                ratio   = cur / call["entry_mc"]
                cur_fmt = fmt_mc(cur)
                hits = []
                for ms in get_milestones():
                    if ratio >= ms and ms not in sent_milestones[call_key]:
                        hits.append((call_key, call, ms, cur_fmt))
                return hits
            except Exception as e:
                logger.error(f"Milestone check error {call_key}: {e}")
                return []

        # Batch in groups of 10 to avoid rate-limiting
        all_hits = []
        for i in range(0, len(items), 10):
            batch   = items[i:i+10]
            results = await asyncio.gather(*[check_one(k, v) for k, v in batch])
            for hits in results:
                all_hits.extend(hits)
            if i + 10 < len(items):
                await asyncio.sleep(0.5)

        for call_key, call, ms, cur_fmt in all_hits:
            sent_milestones[call_key].add(ms)
            _save_milestones()
            logger.info(f"🚀 {call.get('symbol','?')} @{call['channel']} {ms}X!")
            await send_alert(bot, call["channel"], call["msg_id"], ms,
                             call["chain"], call["entry_fmt"], cur_fmt,
                             call["ca"], call["symbol"])
            await asyncio.sleep(0.5)

    except Exception as e:
        logger.error(f"monitoring_job crash: {e}")

# ─── Owner-only decorator ─────────────────────────────────────────────────────
def owner_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user or update.effective_user.id != OWNER_ID:
            await update.message.reply_text("⛔ Owner only command.")
            return
        return await func(update, context)
    wrapper.__name__ = func.__name__
    return wrapper

# ─── Userbot Login commands (owner only) ─────────────────────────────────────
@owner_only
async def cmd_userbotlogin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start the userbot login flow — sends OTP immediately (or reminds if already pending)."""
    global _login_client, _userbot_login
    if not OWNER_API_ID or not OWNER_API_HASH:
        await update.message.reply_text(
            "❌ <b>OWNER_API_ID or OWNER_API_HASH not set.</b>\n\n"
            "Please set these in Replit Secrets:\n"
            "• <code>OWNER_API_ID</code> — from my.telegram.org\n"
            "• <code>OWNER_API_HASH</code> — from my.telegram.org",
            parse_mode="HTML"
        )
        return

    if userbot_client:
        try:
            me = await userbot_client.get_me()
            await update.message.reply_text(
                f"✅ <b>Userbot already connected!</b>\n\n"
                f"Account: @{me.username} (ID: <code>{me.id}</code>)\n\n"
                f"Use /userbotlogout to disconnect first.",
                parse_mode="HTML"
            )
            return
        except Exception:
            pass

    # If OTP already sent and still pending, remind instead of resending
    if _userbot_login.get("state") == ST_USERBOT_OTP:
        phone = _userbot_login.get("phone", OWNER_PHONE)
        await update.message.reply_text(
            f"⏳ <b>OTP already bheja hua hai</b> <code>{phone}</code> par\n\n"
            "Woh code abhi yahan send karein.\n"
            "Naya code chahiye? /userbotresend likhein.",
            parse_mode="HTML"
        )
        return

    # Determine phone (from args or default)
    phone = OWNER_PHONE
    if context.args:
        phone = context.args[0].strip()

    await _send_otp_now(update, phone)

@owner_only
async def cmd_userbotresend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Resend OTP — creates a fresh code, invalidating the old one."""
    phone = OWNER_PHONE
    if context.args:
        phone = context.args[0].strip()
    elif _userbot_login.get("phone"):
        phone = _userbot_login["phone"]
    _userbot_login.clear()
    await _send_otp_now(update, phone)

@owner_only
async def cmd_userbotlogout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Disconnect the userbot."""
    global userbot_client
    if not userbot_client:
        await update.message.reply_text("⚠️ Userbot is not connected.")
        return
    try:
        await userbot_client.disconnect()
        userbot_client = None
        # Remove saved session
        try:
            os.remove(USERBOT_SESSION_FILE)
        except Exception:
            pass
        await update.message.reply_text("✅ Userbot disconnected and session removed.")
    except Exception as e:
        await update.message.reply_text(f"❌ Logout error: {e}")

@owner_only
async def cmd_userbotcheck(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Check userbot connection status."""
    if not userbot_client:
        session_exists = bool(load_userbot_session())
        await update.message.reply_text(
            "❌ <b>Userbot not connected.</b>\n\n"
            f"{'Session file found but failed to connect. Try /userbotlogin again.' if session_exists else 'No session saved. Use /userbotlogin to connect.'}\n\n"
            "API configured: " + ("✅" if OWNER_API_ID and OWNER_API_HASH else "❌ Missing OWNER_API_ID or OWNER_API_HASH"),
            parse_mode="HTML"
        )
        return
    try:
        me = await userbot_client.get_me()
        await update.message.reply_text(
            f"✅ <b>Userbot Connected!</b>\n\n"
            f"👤 Name: <b>{me.first_name}</b>\n"
            f"📛 Username: @{me.username}\n"
            f"🆔 ID: <code>{me.id}</code>\n\n"
            f"Auto-posting to: {TARGET_CHANNEL}",
            parse_mode="HTML"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ Userbot error: {e}")

# ─── OTP send helper (shared by /userbotlogin and /userbotresend) ─────────────
async def _send_otp_now(update: Update, phone: str):
    """Connect a fresh Telethon client and send OTP to phone."""
    global _login_client, _userbot_login
    await update.message.reply_text(
        f"📨 <b>OTP bhej raha hoon</b> <code>{phone}</code> par...",
        parse_mode="HTML"
    )
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        if _login_client:
            try:
                await _login_client.disconnect()
            except Exception:
                pass
        _login_client = TelegramClient(StringSession(), OWNER_API_ID, OWNER_API_HASH)
        await _login_client.connect()
        result = await _login_client.send_code_request(phone)
    except Exception as e:
        _userbot_login.clear()
        await update.message.reply_text(
            f"❌ OTP bhejna fail hua:\n<code>{e}</code>\n\nDobara /userbotlogin try karein.",
            parse_mode="HTML"
        )
        return

    _userbot_login["state"]           = ST_USERBOT_OTP
    _userbot_login["phone"]           = phone
    _userbot_login["phone_code_hash"] = result.phone_code_hash

    await update.message.reply_text(
        "✅ <b>OTP bhej diya!</b>\n\n"
        f"<code>{phone}</code> ke Telegram app mein (ya Saved Messages mein) ek code aaya hoga.\n\n"
        "⚡ <b>Woh code ABHI yahan send karein:</b>\n"
        "<i>(sirf digits, jaise: 12345)</i>\n\n"
        "⚠️ Dobara /userbotlogin mat likhein — code expire ho jayega!\n"
        "Naya code chahiye? /userbotresend likhein.",
        parse_mode="HTML"
    )

# ─── Handle userbot OTP / 2FA flow ────────────────────────────────────────────
async def _handle_userbot_login_flow(update: Update, msg_text: str):
    """Handle multi-step userbot login flow in owner's DM."""
    global userbot_client, _login_client, _userbot_login
    state = _userbot_login.get("state")

    if state == ST_USERBOT_OTP:
        otp             = msg_text.strip().replace(" ", "")
        phone           = _userbot_login.get("phone", OWNER_PHONE)
        phone_code_hash = _userbot_login.get("phone_code_hash", "")
        try:
            await _login_client.sign_in(phone=phone, code=otp, phone_code_hash=phone_code_hash)
            session_str    = _login_client.session.save()
            save_userbot_session(session_str)
            userbot_client = _login_client
            _login_client  = None
            _userbot_login.clear()
            me = await userbot_client.get_me()
            await update.message.reply_text(
                f"🎉 <b>Userbot Login Successful!</b>\n\n"
                f"👤 Account: <b>{me.first_name}</b> (@{me.username})\n"
                f"🆔 ID: <code>{me.id}</code>\n\n"
                f"✅ Ab yeh account <b>{TARGET_CHANNEL}</b> mein auto-post karega\n"
                f"jab bhi koi token 2X+ ho!\n\n"
                f"<i>Session save ho gaya — restart ke baad bhi kaam karega.</i>",
                parse_mode="HTML"
            )
        except Exception as e:
            err_str = str(e)
            if "SessionPasswordNeeded" in err_str or "two-step" in err_str.lower() or "2FA" in err_str:
                _userbot_login["state"] = ST_USERBOT_2FA
                await update.message.reply_text(
                    "🔐 <b>2-Step Verification enabled hai.</b>\n\n"
                    "Apna Telegram cloud password yahan send karein:",
                    parse_mode="HTML"
                )
            elif "PHONE_CODE_EXPIRED" in err_str or "expired" in err_str.lower():
                _userbot_login.clear()
                await update.message.reply_text(
                    "⏰ <b>Code expire ho gaya.</b>\n\n"
                    "Naya code lene ke liye /userbotresend likhein.",
                    parse_mode="HTML"
                )
            elif "PHONE_CODE_INVALID" in err_str or "invalid" in err_str.lower():
                await update.message.reply_text(
                    "❌ <b>Code galat hai.</b>\n\n"
                    "Sahi code dobara send karein (sirf digits).\n"
                    "Naya code chahiye? /userbotresend likhein.",
                    parse_mode="HTML"
                )
            else:
                _userbot_login.clear()
                await update.message.reply_text(
                    f"❌ Error: <code>{e}</code>\n\nDobara /userbotlogin try karein.",
                    parse_mode="HTML"
                )

    elif state == ST_USERBOT_2FA:
        password = msg_text.strip()
        try:
            await _login_client.sign_in(password=password)
            session_str    = _login_client.session.save()
            save_userbot_session(session_str)
            userbot_client = _login_client
            _login_client  = None
            _userbot_login.clear()
            me = await userbot_client.get_me()
            await update.message.reply_text(
                f"🎉 <b>Login Successful!</b>\n\n"
                f"👤 @{me.username} — ab {TARGET_CHANNEL} par auto-posting active!",
                parse_mode="HTML"
            )
        except Exception as e:
            _userbot_login.clear()
            await update.message.reply_text(
                f"❌ 2FA error: <code>{e}</code>\n\nDobara /userbotlogin try karein.",
                parse_mode="HTML"
            )

# ─── AI Image Generation ──────────────────────────────────────────────────────
HORDE_API = "https://stablehorde.net/api/v2"
HORDE_KEY = "0000000000"

def _generate_image_sync(prompt: str) -> bytes | None:
    try:
        headers = {
            "apikey": HORDE_KEY,
            "Content-Type": "application/json",
            "Client-Agent": "WizardScanBot:1.0:telegram",
        }
        payload = {
            "prompt": prompt,
            "params": {"width": 512, "height": 512, "steps": 25, "n": 1, "sampler_name": "k_euler_a"},
            "models": ["stable_diffusion"],
            "shared": True,
        }
        r = requests.post(f"{HORDE_API}/generate/async", json=payload, headers=headers, timeout=20)
        if r.status_code != 202:
            logger.error(f"Horde submit failed: {r.status_code} {r.text[:200]}")
            return None
        job_id = r.json().get("id")
        if not job_id:
            return None
        for _ in range(48):
            time.sleep(5)
            check = requests.get(f"{HORDE_API}/generate/check/{job_id}", headers=headers, timeout=10)
            if check.status_code == 200 and check.json().get("done"):
                break
        else:
            return None
        result = requests.get(f"{HORDE_API}/generate/status/{job_id}", headers=headers, timeout=15)
        if result.status_code != 200:
            return None
        generations = result.json().get("generations", [])
        if not generations:
            return None
        img_url = generations[0].get("img", "")
        if not img_url:
            return None
        if img_url.startswith("http"):
            img_resp = requests.get(img_url, timeout=30)
            return img_resp.content if img_resp.status_code == 200 else None
        else:
            import base64
            return base64.b64decode(img_url)
    except Exception as e:
        logger.error(f"Image gen error: {e}")
        return None

async def generate_image(prompt: str) -> bytes | None:
    return await asyncio.to_thread(_generate_image_sync, prompt)

async def cmd_imagine(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if context.args:
        await _do_generate(update, user.id, " ".join(context.args))
        return
    user_img_state[user.id] = {"state": IMG_WAITING}
    await update.message.reply_text(
        "🎨 <b>AI Image Generator</b>\n\n"
        "Describe the image you want to create.\n"
        "You can write in <b>any language</b> — Urdu, English, Arabic, Hindi etc.\n\n"
        "<i>Example: A wizard standing on a mountain with glowing crystals at night</i>\n\n"
        "⏳ Generation takes <b>30-90 seconds</b>. Please be patient.\n\n"
        "Send your description now:",
        parse_mode="HTML"
    )

async def _do_generate(update: Update, uid: int, prompt: str):
    wait_msg = await update.message.reply_text(
        "🔮 <b>Generating your image...</b>\n\n⏳ This takes 30–90 seconds. Please wait...",
        parse_mode="HTML"
    )
    img_bytes = await generate_image(prompt)
    try:
        await wait_msg.delete()
    except Exception:
        pass
    if img_bytes:
        user_img_state[uid] = {"state": IMG_WAITING}
        await update.message.reply_photo(
            photo=img_bytes,
            caption="✅ <b>Here's your image!</b>\n\n🔮 Send another description to generate a new one.\nSend /start or /command to exit image mode.",
            parse_mode="HTML"
        )
    else:
        await update.message.reply_text("❌ Image generation failed. Please try again.")

# ─── /start ───────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    add_user(user.id)
    user_img_state.pop(user.id, None)
    welcome_text = cfg_get("start_text", "🔮 Welcome to <b><u>WIZARD SCAN</u></b>")
    # Check for saved media (uploaded via /editstart) first
    start_media = cfg_get("start_media")
    if start_media and start_media.get("file_id"):
        fid, ftype = start_media["file_id"], start_media.get("type", "video")
        try:
            if ftype == "photo":
                await update.message.reply_photo(photo=fid, caption=welcome_text, parse_mode="HTML")
            else:
                await update.message.reply_video(video=fid, caption=welcome_text, parse_mode="HTML")
            return
        except Exception as e:
            logger.error(f"Start media (config) failed: {e}")
    # Fallback to hardcoded file
    try:
        with open(VID_START, "rb") as v:
            await update.message.reply_video(video=v, caption=welcome_text, parse_mode="HTML")
    except Exception as e:
        logger.error(f"Video failed: {e}")
        await update.message.reply_text(welcome_text, parse_mode="HTML")

# ─── /command ─────────────────────────────────────────────────────────────────
def build_command_keyboard():
    config = load_config()
    labels = config.get("button_labels", {})
    def lbl(k, d): return labels.get(k, d)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(lbl("kol_request",  "🔮 Request your KOL 🔮"), callback_data="kol_request")],
        [InlineKeyboardButton(lbl("promo_hub",    "🔮 Promotion HUB 🔮"),    callback_data="promo_hub")],
        [InlineKeyboardButton(lbl("tracked_kols", "🔮 Tracked KOLs 🔮"),     callback_data="tracked_kols")],
        [InlineKeyboardButton(lbl("leaderboard",  "🔮 Leaderboard 🔮"),      callback_data="leaderboard")],
        [InlineKeyboardButton(lbl("fast_track",   "🔮 Fast Track 🔮"),       callback_data="fast_track")],
        [InlineKeyboardButton(lbl("chat_us",      "🔮  Chat With Us  🔮"),   callback_data="chat_us")],
    ])

async def cmd_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_img_state.pop(update.effective_user.id, None)
    caption      = cfg_get("command_text", "🔮 <b>Wizard Scan Command Center</b>")
    keyboard     = build_command_keyboard()
    command_media = cfg_get("command_media")
    sent_msg     = None
    # Use saved media from config if available
    if command_media and command_media.get("file_id"):
        fid, ftype = command_media["file_id"], command_media.get("type", "photo")
        try:
            if ftype == "photo":
                sent_msg = await update.message.reply_photo(photo=fid, caption=caption,
                                                            parse_mode="HTML", reply_markup=keyboard)
            else:
                sent_msg = await update.message.reply_video(video=fid, caption=caption,
                                                            parse_mode="HTML", reply_markup=keyboard)
        except Exception as e:
            logger.error(f"Command media (config) failed: {e}")
    if not sent_msg:
        try:
            with open(IMG_COMMAND, "rb") as img:
                sent_msg = await update.message.reply_photo(photo=img, caption=caption,
                                                            parse_mode="HTML", reply_markup=keyboard)
        except Exception:
            sent_msg = await update.message.reply_text(caption, parse_mode="HTML", reply_markup=keyboard)
    if sent_msg:
        try:
            await context.bot.pin_chat_message(chat_id=update.effective_chat.id,
                                               message_id=sent_msg.message_id,
                                               disable_notification=True)
        except Exception:
            pass

# ─── Contact buttons ──────────────────────────────────────────────────────────
CONTACT_BUTTONS = InlineKeyboardMarkup([
    [InlineKeyboardButton("Owner",   url="https://t.me/W_S_CEO")],
    [InlineKeyboardButton("Admin",   url="https://t.me/Wizard_Scan")],
    [InlineKeyboardButton("Channel", url="https://t.me/WizardScan")],
])

# ─── Callbacks ────────────────────────────────────────────────────────────────
async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query  = update.callback_query
    await query.answer()
    data   = query.data
    btexts = cfg_get("button_texts", {})

    if data == "kol_request":
        text = btexts.get("kol_request", "🔮 <b>Request Your KOL Tracking</b>\n\nContact our team:")
        await query.message.reply_text(text, parse_mode="HTML", reply_markup=CONTACT_BUTTONS)

    elif data == "promo_hub":
        cap = btexts.get("promo_hub", "🔮 <b>ADVERTISE WITH US</b>")
        try:
            with open(IMG_PROMO, "rb") as img:
                await query.message.reply_photo(photo=img, caption=cap,
                                                parse_mode="HTML", reply_markup=CONTACT_BUTTONS)
        except Exception:
            await query.message.reply_text(cap, parse_mode="HTML", reply_markup=CONTACT_BUTTONS)

    elif data == "tracked_kols":
        channels = load_channels()
        if channels:
            lines = [f"🔮 @{c}" for c in channels]
            text  = "📡 <b>Tracked KOL Channels:</b>\n\n" + "\n".join(lines)
        else:
            text = "No channels tracked yet."
        await query.message.reply_text(text, parse_mode="HTML")

    elif data == "leaderboard":
        text = btexts.get("leaderboard", "🏆 <b>KOL Leaderboard</b>\n\nComing soon...")
        await query.message.reply_text(text, parse_mode="HTML")

    elif data == "fast_track":
        cap = btexts.get("fast_track", "⚡ <b>FAST TRACK</b>")
        try:
            with open(IMG_FASTTRACK, "rb") as img:
                await query.message.reply_photo(photo=img, caption=cap,
                                                parse_mode="HTML", reply_markup=CONTACT_BUTTONS)
        except Exception:
            await query.message.reply_text(cap, parse_mode="HTML", reply_markup=CONTACT_BUTTONS)

    elif data == "chat_us":
        cap = btexts.get("chat_us", "💬 <b>CHAT WITH US</b>")
        try:
            with open(IMG_CONTACT, "rb") as img:
                await query.message.reply_photo(photo=img, caption=cap,
                                                parse_mode="HTML", reply_markup=CONTACT_BUTTONS)
        except Exception:
            await query.message.reply_text(cap, parse_mode="HTML", reply_markup=CONTACT_BUTTONS)

# ─── Owner commands ───────────────────────────────────────────────────────────
@owner_only
async def cmd_mychannels(update: Update, context: ContextTypes.DEFAULT_TYPE):
    channels = load_channels()
    if not channels:
        await update.message.reply_text("No channels tracked.")
        return
    lines = [f"{i+1}. @{c}" for i, c in enumerate(channels)]
    await update.message.reply_text("📡 <b>Tracked Channels:</b>\n\n" + "\n".join(lines), parse_mode="HTML")

@owner_only
async def cmd_addchannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /addchannel username")
        return
    ch       = context.args[0].lstrip("@")
    channels = load_channels()
    if ch in channels:
        await update.message.reply_text(f"@{ch} already tracked.")
        return
    channels.append(ch)
    save_channels(channels)
    await update.message.reply_text(f"✅ @{ch} added.")

@owner_only
async def cmd_removechannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /removechannel username")
        return
    ch       = context.args[0].lstrip("@")
    channels = load_channels()
    if ch not in channels:
        await update.message.reply_text(f"@{ch} not found.")
        return
    channels.remove(ch)
    save_channels(channels)
    await update.message.reply_text(f"✅ @{ch} removed.")

@owner_only
async def cmd_myusers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    users = load_users()
    await update.message.reply_text(f"👥 Total users: <b>{len(users)}</b>", parse_mode="HTML")

@owner_only
async def cmd_mystats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    channels = load_channels()
    users    = load_users()
    ub_status = "❌ Not connected"
    if userbot_client:
        try:
            me        = await userbot_client.get_me()
            ub_status = f"✅ @{me.username}"
        except Exception:
            ub_status = "⚠️ Error"
    await update.message.reply_text(
        f"📊 <b>Bot Stats</b>\n\n"
        f"👥 Users: <b>{len(users)}</b>\n"
        f"📡 Tracked channels: <b>{len(channels)}</b>\n"
        f"🎯 Active calls: <b>{len(tracked_calls)}</b>\n"
        f"🔔 Milestones fired: <b>{sum(len(v) for v in sent_milestones.values())}</b>\n"
        f"🤖 Userbot: <b>{ub_status}</b>",
        parse_mode="HTML"
    )

@owner_only
async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /broadcast <message>")
        return
    text  = " ".join(context.args)
    users = load_users()
    ok, fail = 0, 0
    for uid in users:
        try:
            await context.bot.send_message(uid, text, parse_mode="HTML")
            ok += 1
        except Exception:
            fail += 1
    await update.message.reply_text(f"✅ Sent: {ok} | ❌ Failed: {fail}")

@owner_only
async def cmd_edittemplate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cur = cfg_get("alert_template", DEFAULT_TEMPLATE)
    owner_edit_state[OWNER_ID] = {"state": ST_TEMPLATE}
    await update.message.reply_text(
        "✏️ <b>Edit Global Alert Template</b>\n\n"
        "Available variables:\n"
        "<code>{channel}</code> — KOL channel\n"
        "<code>{x}</code> — multiplier (2, 5, 10…)\n"
        "<code>{symbol}</code> or <code>${symbol}</code> — token symbol\n"
        "<code>{chain}</code> — blockchain (ETH, SOL, BNB, BASE)\n"
        "<code>{entry}</code> — entry market cap\n"
        "<code>{current}</code> — current market cap\n"
        "<code>{ca}</code> — contract address\n"
        "<code>{kol_link}</code> — original KOL post link\n"
        "<code>{tg_link}</code> — channel link\n"
        "<code>{bot_link}</code> — bot link\n\n"
        f"Current:\n<pre>{cur[:800]}</pre>\n\nSend new template:",
        parse_mode="HTML"
    )

@owner_only
async def cmd_editmilestone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /editmilestone <X>  e.g. /editmilestone 2")
        return
    ms  = context.args[0].strip()
    cur = load_config().get("milestone_templates", {}).get(ms, "(using global template)")
    owner_edit_state[OWNER_ID] = {"state": ST_MILESTONE_TMPL, "milestone": ms}
    await update.message.reply_text(
        f"✏️ <b>Edit {ms}X Template</b>\n\nCurrent:\n<pre>{cur[:600]}</pre>\n\nSend new template:",
        parse_mode="HTML"
    )

@owner_only
async def cmd_clearmilestone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /clearmilestone <X>")
        return
    ms = context.args[0].strip()
    c  = load_config()
    mt = c.get("milestone_templates", {})
    if ms in mt:
        del mt[ms]
        c["milestone_templates"] = mt
        save_config(c)
        await update.message.reply_text(f"✅ Custom {ms}X template removed.")
    else:
        await update.message.reply_text(f"No custom template for {ms}X.")

@owner_only
async def cmd_listmilestones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    config       = load_config()
    ms_templates = config.get("milestone_templates", {})
    lines        = []
    for ms in get_milestones():
        key = str(ms)
        lines.append(f"{'✅' if key in ms_templates else '⬜'} <b>{ms}X</b> — {'custom' if key in ms_templates else 'global template'}")
    await update.message.reply_text("📋 <b>Milestones:</b>\n\n" + "\n".join(lines), parse_mode="HTML")

@owner_only
async def cmd_setmilestones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        current = get_milestones()
        await update.message.reply_text(
            "📊 <b>Current Milestones:</b>\n"
            f"<code>{', '.join(str(x) for x in current)}</code>\n\n"
            "Naye milestones set karne ke liye:\n"
            "<code>/setmilestones 2,3,4,5,10,50,100,500,1000</code>\n\n"
            "Default reset karne ke liye:\n"
            "<code>/setmilestones default</code>",
            parse_mode="HTML"
        )
        return
    raw = " ".join(context.args).strip()
    if raw.lower() == "default":
        c = load_config()
        c.pop("custom_milestones", None)
        save_config(c)
        await update.message.reply_text(
            f"✅ Default milestones restore ho gaye!\n"
            f"<code>{', '.join(str(x) for x in X_MILESTONES)}</code>",
            parse_mode="HTML"
        )
        return
    try:
        milestones = sorted(set(int(x.strip()) for x in raw.replace(",", " ").split() if x.strip()))
        if not milestones:
            raise ValueError
        cfg_set("custom_milestones", milestones)
        await update.message.reply_text(
            f"✅ <b>Milestones update ho gaye:</b>\n"
            f"<code>{', '.join(str(x) for x in milestones)}</code>",
            parse_mode="HTML"
        )
    except ValueError:
        await update.message.reply_text(
            "⚠️ Galat format. Example:\n"
            "<code>/setmilestones 2,3,5,10,50,100,500,1000</code>",
            parse_mode="HTML"
        )

@owner_only
async def cmd_setmedia(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /setmedia <X>  e.g. /setmedia 2")
        return
    ms = context.args[0].strip()
    owner_edit_state[OWNER_ID] = {"state": ST_SET_MEDIA, "milestone": ms}
    await update.message.reply_text(f"📸 Send photo or video for {ms}X alerts:")

@owner_only
async def cmd_clearmedia(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /clearmedia <X>")
        return
    ms    = context.args[0].strip()
    c     = load_config()
    media = c.get("milestone_media", {})
    if ms in media:
        del media[ms]
        c["milestone_media"] = media
        save_config(c)
        await update.message.reply_text(f"✅ Media for {ms}X removed.")
    else:
        await update.message.reply_text(f"No media for {ms}X.")

@owner_only
async def cmd_listmedia(update: Update, context: ContextTypes.DEFAULT_TYPE):
    media = cfg_get("milestone_media", {})
    if not media:
        await update.message.reply_text("No media set. Use /setmedia <X>")
        return
    lines = [f"✅ <b>{k}X</b> — {v.get('type','photo')}" for k, v in sorted(media.items(), key=lambda x: int(x[0]))]
    await update.message.reply_text("🖼️ <b>Milestone Media:</b>\n\n" + "\n".join(lines), parse_mode="HTML")

@owner_only
async def cmd_editbutton(update: Update, context: ContextTypes.DEFAULT_TYPE):
    valid = {"kol_request", "promo_hub", "fast_track", "chat_us"}
    if not context.args or context.args[0] not in valid:
        opts = "\n".join([f"• <code>{b}</code>" for b in valid])
        await update.message.reply_text(f"Usage: /editbutton <button_id>\n\nAvailable:\n{opts}", parse_mode="HTML")
        return
    btn = context.args[0]
    cur = cfg_get("button_texts", {}).get(btn, "(not set)")
    owner_edit_state[OWNER_ID] = {"state": ST_EDIT_BTN, "button": btn}
    await update.message.reply_text(
        f"✏️ <b>Edit '{btn}' text</b>\n\nCurrent:\n<pre>{cur[:600]}</pre>\n\nSend new text:",
        parse_mode="HTML"
    )

@owner_only
async def cmd_editbtnlabel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text(
            "Usage: /editbtnlabel <button_id> <new label>\n"
            "IDs: kol_request promo_hub tracked_kols leaderboard fast_track chat_us"
        )
        return
    btn, label = context.args[0], " ".join(context.args[1:])
    c          = load_config()
    lbls       = c.get("button_labels", {})
    lbls[btn]  = label
    c["button_labels"] = lbls
    save_config(c)
    await update.message.reply_text(f"✅ Label updated: {btn} → {label}")

@owner_only
async def cmd_editstart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cur = cfg_get("start_text", "")
    owner_edit_state[OWNER_ID] = {"state": ST_EDIT_START}
    await update.message.reply_text(
        f"✏️ <b>Edit /start text</b>\n\nCurrent:\n<pre>{cur[:600]}</pre>\n\nSend new text:",
        parse_mode="HTML"
    )

@owner_only
async def cmd_editcommandtext(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cur = cfg_get("command_text", "")
    owner_edit_state[OWNER_ID] = {"state": ST_EDIT_CMD}
    await update.message.reply_text(
        f"✏️ <b>Edit /command text</b>\n\nCurrent:\n<pre>{cur}</pre>\n\nSend new text:",
        parse_mode="HTML"
    )

@owner_only
async def cmd_addcmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /addcmd <name>  then send response text")
        return
    name = context.args[0].lstrip("/").lower()
    owner_edit_state[OWNER_ID] = {"state": ST_ADD_CMD2, "cmd_name": name}
    await update.message.reply_text(f"Send response text for <code>/{name}</code>:", parse_mode="HTML")

@owner_only
async def cmd_removecmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /removecmd <name>")
        return
    name = context.args[0].lstrip("/").lower()
    c    = load_config()
    cmds = c.get("custom_commands", {})
    if name in cmds:
        del cmds[name]
        c["custom_commands"] = cmds
        save_config(c)
        await update.message.reply_text(f"✅ /{name} removed.")
    else:
        await update.message.reply_text(f"/{name} not found.")

@owner_only
async def cmd_listcmds(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cmds = cfg_get("custom_commands", {})
    if not cmds:
        await update.message.reply_text("No custom commands. Use /addcmd")
        return
    lines = [f"• <code>/{k}</code>" for k in cmds]
    await update.message.reply_text("📋 <b>Custom Commands:</b>\n\n" + "\n".join(lines), parse_mode="HTML")

@owner_only
async def cmd_testalert(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Force-send a test alert to the channel to verify posting works."""
    ms = int(context.args[0]) if context.args else 2
    await update.message.reply_text(f"📤 Test alert ({ms}X) bhej raha hoon {TARGET_CHANNEL} par...")
    try:
        await send_alert(
            update.get_bot(), "TestChannel", 1, ms,
            "SOL", "$10K", "$20K", "TestCA123456789", "TEST"
        )
        await update.message.reply_text(
            f"✅ <b>Test alert {TARGET_CHANNEL} par pohonch gaya!</b>\n\n"
            f"Agar channel mein nahi dikha to bot ko channel ka admin banana hoga.",
            parse_mode="HTML"
        )
    except Exception as e:
        await update.message.reply_text(
            f"❌ <b>Test alert fail hua!</b>\n\n"
            f"Error: <code>{e}</code>\n\n"
            f"Bot ko <b>{TARGET_CHANNEL}</b> mein admin banana hoga (post karne ki permission chahiye).",
            parse_mode="HTML"
        )

@owner_only
async def cmd_tutorial(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 <b>WIZARD SCAN — OWNER TUTORIAL</b>\n\n"

        "━━━━━━━━━━━━━━━━━━━━━\n"
        "📝 <b>1. TEMPLATE EDIT KARNA</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "Send: <code>/edittemplate</code>\n"
        "Phir apna template text bhejein.\n\n"
        "<b>Bold text:</b> <code>&lt;b&gt;text&lt;/b&gt;</code>\n"
        "<b>Monospace (CA):</b> <code>&lt;code&gt;text&lt;/code&gt;</code>\n"
        "<b>Link:</b> <code>&lt;a href=\"URL\"&gt;text&lt;/a&gt;</code>\n\n"
        "<b>Variables jo use kar sakte hain:</b>\n"
        "<code>{channel}</code> — KOL channel ka naam\n"
        "<code>{x}</code> — multiplier (2, 5, 10…)\n"
        "<code>{symbol}</code> — token symbol (CAPS)\n"
        "<code>{chain}</code> — chain (SOL, ETH…)\n"
        "<code>{entry}</code> — entry market cap\n"
        "<code>{current}</code> — current market cap\n"
        "<code>{ca}</code> — contract address\n"
        "<code>{kol_link}</code> — tracked post ka link\n"
        "<code>{tg_link}</code> — main channel link\n"
        "<code>{bot_link}</code> — bot link\n\n"

        "━━━━━━━━━━━━━━━━━━━━━\n"
        "🖼️ <b>2. MEDIA ADD KARNA (Photo/Video)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Sab milestones ke liye:</b>\n"
        "Send: <code>/edittemplate</code>\n"
        "Phir photo ya video bhejein (caption optional)\n\n"
        "<b>Specific milestone ke liye (e.g. 2X):</b>\n"
        "Send: <code>/setmedia 2</code>\n"
        "Phir photo ya video bhejein\n\n"
        "<b>Caption = template text</b>\n"
        "Agar photo ke saath caption bhejoge, woh\n"
        "us milestone ka template bhi ban jaayega.\n\n"

        "━━━━━━━━━━━━━━━━━━━━━\n"
        "🎯 <b>3. MILESTONE-WISE ALAG TEMPLATE</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<code>/editmilestone 2</code> — sirf 2X ke liye\n"
        "<code>/editmilestone 5</code> — sirf 5X ke liye\n"
        "Phir template text bhejein\n\n"
        "Ya template + photo ek saath bhej sakte hain!\n\n"

        "━━━━━━━━━━━━━━━━━━━━━\n"
        "✅ <b>4. EXAMPLE TEMPLATE</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<pre>&lt;b&gt;🔮 @{channel} KOL Hit {x}X+&lt;/b&gt;\n\n"
        "({symbol}) {chain} called at {entry}.\n"
        "Now at {current}.\n\n"
        "Ca: &lt;code&gt;{ca}&lt;/code&gt;\n\n"
        "&lt;b&gt;🔮 {entry} ➤➤ {current}&lt;/b&gt;\n\n"
        "&lt;a href=\"{kol_link}\"&gt;➤ KOL&lt;/a&gt;\n"
        "&lt;a href=\"{tg_link}\"&gt;➤ TG&lt;/a&gt;\n"
        "&lt;a href=\"{bot_link}\"&gt;➤ BOT&lt;/a&gt;</pre>\n\n"

        "━━━━━━━━━━━━━━━━━━━━━\n"
        "📋 <b>QUICK COMMANDS</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "/ownerhelp — sab commands\n"
        "/testalert — test post karo\n"
        "/listmedia — set media dekho\n"
        "/listmilestones — milestone status",
        parse_mode="HTML"
    )

async def cmd_ownerhelp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or update.effective_user.id != OWNER_ID:
        await update.message.reply_text("⛔ Owner only.")
        return
    await update.message.reply_text(
        "🔮 <b>OWNER COMMANDS</b>\n\n"

        "✏️ <b>Alert Template</b>\n"
        "/edittemplate — global template (sab X ke liye)\n"
        "/editmilestone 2 — sirf 2X ke liye alag template\n"
        "/clearmilestone 2 — milestone template hatao\n"
        "/listmilestones — sab milestones ka status\n"
        "/setmilestones 2,5,10,50 — milestone list change karo\n\n"

        "🖼️ <b>Milestone Media (Photo/Video)</b>\n"
        "/setmedia 2 — 2X alert ke saath photo ya video lagao\n"
        "/clearmedia 2 — media hatao\n"
        "/listmedia — sab set media dekho\n\n"

        "📡 <b>Channels (Tracking)</b>\n"
        "/mychannels — tracked channels list\n"
        "/addchannel username — channel add karo\n"
        "/removechannel username — channel hatao\n\n"

        "🤖 <b>Userbot (Auto-Post as @Thomass876)</b>\n"
        "/userbotlogin — apny account se login karo\n"
        "/userbotcheck — connection status\n"
        "/userbotlogout — disconnect\n\n"

        "👥 <b>Users &amp; Stats</b>\n"
        "/myusers — bot users list\n"
        "/mystats — bot statistics\n"
        "/broadcast — sab users ko message\n\n"

        "🎛️ <b>Bot Texts &amp; Buttons</b>\n"
        "/editstart — /start ka welcome text\n"
        "/editcommandtext — /command center ka text\n"
        "/editbutton promo_hub — button link edit\n"
        "/editbtnlabel promo_hub New Label — button label\n\n"

        "⚡ <b>Custom Commands</b>\n"
        "/addcmd name — naya command add\n"
        "/removecmd name — command hatao\n"
        "/listcmds — sab custom commands\n\n"

        "🔧 <b>Other</b>\n"
        "/testalert — test post @WizardScan mein bhejo\n"
        "/ownerhelp — yeh list",
        parse_mode="HTML"
    )

# ─── Message handler ──────────────────────────────────────────────────────────
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id if update.effective_user else None
    msg = update.message
    if not msg or not uid:
        return

    # Custom command triggers
    if msg.text and msg.text.startswith("/"):
        cmd_name    = msg.text.split()[0].lstrip("/").split("@")[0].lower()
        custom_cmds = cfg_get("custom_commands", {})
        if cmd_name in custom_cmds:
            await msg.reply_text(custom_cmds[cmd_name], parse_mode="HTML")
            return

    # ── Userbot login flow (checked FIRST, separate from edit state) ──
    if uid == OWNER_ID and _userbot_login.get("state") in (ST_USERBOT_OTP, ST_USERBOT_2FA):
        if msg.text:
            await _handle_userbot_login_flow(update, msg.text)
        return

    # Owner editing state
    if uid == OWNER_ID and uid in owner_edit_state and owner_edit_state[uid].get("state"):
        state_info = owner_edit_state[uid]
        state      = state_info["state"]

        # ── Other owner states ──
        if state == ST_TEMPLATE:
            # Accept: plain text OR photo/video with caption
            text_val = msg.text or msg.caption
            if text_val:
                cfg_set("alert_template", text_val)
            # If media sent alongside, save it as "global" media too
            if msg.photo or msg.video:
                fid   = msg.photo[-1].file_id if msg.photo else msg.video.file_id
                ftype = "photo" if msg.photo else "video"
                c     = load_config()
                media = c.get("milestone_media", {})
                media["global"] = {"type": ftype, "file_id": fid}
                c["milestone_media"] = media
                save_config(c)
            if not text_val and not (msg.photo or msg.video):
                await msg.reply_text("⚠️ Template text ya photo/video bhejein.")
                return
            owner_edit_state[uid] = {"state": ST_NONE}
            saved_parts = []
            if text_val:
                saved_parts.append("template")
            if msg.photo or msg.video:
                saved_parts.append("media")
            await msg.reply_text(
                f"✅ <b>{' + '.join(saved_parts)} save ho gaya!</b>",
                parse_mode="HTML"
            )
            return

        elif state == ST_MILESTONE_TMPL:
            ms = state_info["milestone"]
            # Accept: plain text OR photo/video with caption
            text_val = msg.text or msg.caption
            if text_val:
                c  = load_config()
                mt = c.get("milestone_templates", {})
                mt[ms] = text_val
                c["milestone_templates"] = mt
                save_config(c)
            # If media sent alongside, save it for this milestone
            if msg.photo or msg.video:
                fid   = msg.photo[-1].file_id if msg.photo else msg.video.file_id
                ftype = "photo" if msg.photo else "video"
                c     = load_config()
                media = c.get("milestone_media", {})
                media[ms] = {"type": ftype, "file_id": fid}
                c["milestone_media"] = media
                save_config(c)
            if not text_val and not (msg.photo or msg.video):
                await msg.reply_text("⚠️ Template text ya photo/video bhejein.")
                return
            owner_edit_state[uid] = {"state": ST_NONE}
            saved_parts = []
            if text_val:
                saved_parts.append("template")
            if msg.photo or msg.video:
                saved_parts.append("media")
            await msg.reply_text(
                f"✅ <b>{ms}X {' + '.join(saved_parts)} save ho gaya!</b>",
                parse_mode="HTML"
            )
            return

        elif state == ST_SET_MEDIA:
            ms = state_info["milestone"]
            text_val = msg.caption  # caption saved as template if provided
            if msg.photo:
                fid, ftype = msg.photo[-1].file_id, "photo"
            elif msg.video:
                fid, ftype = msg.video.file_id, "video"
            else:
                await msg.reply_text("⚠️ Photo ya video bhejein.")
                return
            c                    = load_config()
            media                = c.get("milestone_media", {})
            media[ms]            = {"type": ftype, "file_id": fid}
            c["milestone_media"] = media
            if text_val:
                mt = c.get("milestone_templates", {})
                mt[ms] = text_val
                c["milestone_templates"] = mt
            save_config(c)
            owner_edit_state[uid] = {"state": ST_NONE}
            saved_extra = " + template text" if text_val else ""
            await msg.reply_text(
                f"✅ <b>{ftype.capitalize()} save ho gaya{saved_extra} — {ms}X alerts ke liye!</b>",
                parse_mode="HTML"
            )
            return

        elif state == ST_BTN_ASK:
            ms = state_info.get("milestone", "global")
            ans = msg.text.strip().lower() if msg.text else ""
            if ans in ("yes", "y", "ha", "haan", "han", "ok"):
                owner_edit_state[uid]["state"] = ST_BTN_NAME
                await msg.reply_text(
                    "🔤 <b>Button ka naam/label likhein:</b>\n"
                    "<i>Example: 📊 Chart dekhein</i>",
                    parse_mode="HTML"
                )
            else:
                owner_edit_state[uid] = {"state": ST_NONE}
                await msg.reply_text("✅ Theek hai, koi button nahi.")
            return

        elif state == ST_BTN_NAME:
            if msg.text:
                owner_edit_state[uid]["current_btn_name"] = msg.text.strip()
                owner_edit_state[uid]["state"] = ST_BTN_URL
                await msg.reply_text(
                    f"🔗 <b>Button '{msg.text.strip()}' ka URL/link likhein:</b>\n"
                    "<i>Example: https://t.me/WizardScan</i>",
                    parse_mode="HTML"
                )
            return

        elif state == ST_BTN_URL:
            if msg.text:
                url  = msg.text.strip()
                name = state_info.get("current_btn_name", "Button")
                if not url.startswith("http"):
                    await msg.reply_text("⚠️ URL https:// se shuru hona chahiye.")
                    return
                state_info["buttons"].append({"text": name, "url": url})
                owner_edit_state[uid]["state"] = ST_BTN_MORE
                await msg.reply_text(
                    f"✅ <b>Button add ho gaya:</b> <code>{name}</code> → <code>{url}</code>\n\n"
                    "🔘 <b>Aur ek button add karna hai?</b>\n"
                    "Reply: <b>yes</b> ya <b>no</b>",
                    parse_mode="HTML"
                )
            return

        elif state == ST_BTN_MORE:
            ms  = state_info.get("milestone", "global")
            ans = msg.text.strip().lower() if msg.text else ""
            if ans in ("yes", "y", "ha", "haan", "han", "ok"):
                owner_edit_state[uid]["state"] = ST_BTN_NAME
                await msg.reply_text(
                    "🔤 <b>Agla button ka naam likhein:</b>",
                    parse_mode="HTML"
                )
            else:
                # Save all collected buttons to config
                buttons = state_info.get("buttons", [])
                c = load_config()
                mb = c.get("milestone_buttons", {})
                mb[ms] = buttons
                c["milestone_buttons"] = mb
                save_config(c)
                owner_edit_state[uid] = {"state": ST_NONE}
                btn_list = "\n".join(f"• {b['text']} → {b['url']}" for b in buttons)
                await msg.reply_text(
                    f"✅ <b>{len(buttons)} button(s) save ho gaye {ms}X alert ke liye!</b>\n\n"
                    f"{btn_list}\n\n"
                    f"Ab is milestone ka alert aane par yeh buttons dikhenge.",
                    parse_mode="HTML"
                )
            return

        elif state == ST_EDIT_BTN:
            btn = state_info["button"]
            if msg.text:
                c      = load_config()
                bt     = c.get("button_texts", {})
                bt[btn] = msg.text
                c["button_texts"] = bt
                save_config(c)
                owner_edit_state[uid] = {"state": ST_NONE}
                await msg.reply_text(f"✅ Button '{btn}' text updated!")
            return

        elif state == ST_EDIT_START:
            text_val = msg.text or msg.caption
            c = load_config()
            saved = []
            if text_val:
                c["start_text"] = text_val
                saved.append("text")
            if msg.photo or msg.video:
                fid   = msg.photo[-1].file_id if msg.photo else msg.video.file_id
                ftype = "photo" if msg.photo else "video"
                c["start_media"] = {"type": ftype, "file_id": fid}
                saved.append(ftype)
            if not saved:
                await msg.reply_text("⚠️ Text ya photo/video bhejein.")
                return
            save_config(c)
            owner_edit_state[uid] = {"state": ST_NONE}
            await msg.reply_text(f"✅ /start {' + '.join(saved)} save ho gaya!", parse_mode="HTML")
            return

        elif state == ST_EDIT_CMD:
            text_val = msg.text or msg.caption
            c = load_config()
            saved = []
            if text_val:
                c["command_text"] = text_val
                saved.append("text")
            if msg.photo or msg.video:
                fid   = msg.photo[-1].file_id if msg.photo else msg.video.file_id
                ftype = "photo" if msg.photo else "video"
                c["command_media"] = {"type": ftype, "file_id": fid}
                saved.append(ftype)
            if not saved:
                await msg.reply_text("⚠️ Text ya photo/video bhejein.")
                return
            save_config(c)
            owner_edit_state[uid] = {"state": ST_NONE}
            await msg.reply_text(f"✅ /command {' + '.join(saved)} save ho gaya!", parse_mode="HTML")
            return

        elif state == ST_ADD_CMD2:
            name = state_info["cmd_name"]
            if msg.text:
                c    = load_config()
                cmds = c.get("custom_commands", {})
                cmds[name] = msg.text
                c["custom_commands"] = cmds
                save_config(c)
                owner_edit_state[uid] = {"state": ST_NONE}
                await msg.reply_text(f"✅ Command <code>/{name}</code> added!", parse_mode="HTML")
            return

    # AI image generation
    if uid in user_img_state and user_img_state[uid].get("state") == IMG_WAITING:
        if msg.text and not msg.text.startswith("/"):
            await _do_generate(update, uid, msg.text)
            return

# ─── Register Telegram menu commands ──────────────────────────────────────────
async def post_init(application: Application):
    await application.bot.set_my_commands([
        BotCommand("start",   "Welcome & Bot Info"),
        BotCommand("command", "Command Center"),
        BotCommand("imagine", "Generate AI image"),
    ])
    asyncio.create_task(init_userbot())
    logger.info("✅ Bot commands menu set")

# ─── Main ─────────────────────────────────────────────────────────────────────
def main():
    if not BOT_TOKEN:
        logger.error("❌ BOT_TOKEN not set!")
        return

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    # Public
    app.add_handler(CommandHandler("start",   cmd_start))
    app.add_handler(CommandHandler("command", cmd_command))
    app.add_handler(CallbackQueryHandler(button_callback))

    # Owner — userbot
    app.add_handler(CommandHandler("userbotlogin",  cmd_userbotlogin))
    app.add_handler(CommandHandler("userbotresend", cmd_userbotresend))
    app.add_handler(CommandHandler("userbotlogout", cmd_userbotlogout))
    app.add_handler(CommandHandler("userbotcheck",  cmd_userbotcheck))

    # Owner — channels
    app.add_handler(CommandHandler("mychannels",    cmd_mychannels))
    app.add_handler(CommandHandler("addchannel",    cmd_addchannel))
    app.add_handler(CommandHandler("removechannel", cmd_removechannel))

    # Owner — users
    app.add_handler(CommandHandler("myusers",   cmd_myusers))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("mystats",   cmd_mystats))

    # Owner — templates
    app.add_handler(CommandHandler("edittemplate",    cmd_edittemplate))
    app.add_handler(CommandHandler("editmilestone",   cmd_editmilestone))
    app.add_handler(CommandHandler("clearmilestone",  cmd_clearmilestone))
    app.add_handler(CommandHandler("listmilestones",  cmd_listmilestones))

    # Owner — test
    app.add_handler(CommandHandler("testalert",  cmd_testalert))

    # Owner — media
    app.add_handler(CommandHandler("setmedia",   cmd_setmedia))
    app.add_handler(CommandHandler("clearmedia", cmd_clearmedia))
    app.add_handler(CommandHandler("listmedia",  cmd_listmedia))

    # Owner — texts & buttons
    app.add_handler(CommandHandler("editbutton",      cmd_editbutton))
    app.add_handler(CommandHandler("editbtnlabel",    cmd_editbtnlabel))
    app.add_handler(CommandHandler("editstart",       cmd_editstart))
    app.add_handler(CommandHandler("editcommandtext", cmd_editcommandtext))

    # Owner — custom commands
    app.add_handler(CommandHandler("addcmd",    cmd_addcmd))
    app.add_handler(CommandHandler("removecmd", cmd_removecmd))
    app.add_handler(CommandHandler("listcmds",  cmd_listcmds))

    # Owner help
    app.add_handler(CommandHandler("ownerhelp",      cmd_ownerhelp))
    app.add_handler(CommandHandler("tutorial",       cmd_tutorial))
    app.add_handler(CommandHandler("setmilestones",  cmd_setmilestones))

    # General message handler
    app.add_handler(MessageHandler(filters.TEXT | filters.PHOTO | filters.VIDEO, handle_message))

    # Monitoring every 60 seconds
    app.job_queue.run_repeating(monitoring_job, interval=60, first=30)

    logger.info(f"✅ WIZARD SCAN Bot starting — Owner: {OWNER_ID}")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == "__main__":
    main()
