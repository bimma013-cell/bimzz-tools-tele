"""
Bot Telegram: Toko (jualan) + BIMZZ Tools (Nexa API)
Library: python-telegram-bot v20+, aiohttp

Environment variable (jangan ditulis di kode, simpan di GitHub Secrets / hosting):
  BOT_TOKEN       token dari @BotFather                  (wajib)
  ADMIN_ID        ID Telegram admin (angka)              (wajib untuk notif order)
  ADMIN_USERNAME  username admin tanpa @                 (opsional)
  NEXA_KEY        API key Nexa (untuk endpoint Suno dll) (opsional)
  PEMBAYARAN_TEXT teks cara bayar                        (opsional)
  PRODUK_JSON     daftar produk format JSON              (opsional)
"""
import asyncio
import html
import io
import json
import logging
import os
import re
import time
from datetime import datetime
from urllib.parse import urlparse

import aiohttp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)
ADMIN_USERNAME = (os.environ.get("ADMIN_USERNAME") or "username_admin").lstrip("@")
NEXA_KEY = os.environ.get("NEXA_KEY", "")
STORE_NAME = os.environ.get("STORE_NAME") or "BZ STORE"
BANNER_URL = os.environ.get("BANNER_URL", "").strip()          # link gambar banner (opsional)
ANIMATION_URL = os.environ.get("ANIMATION_URL", "").strip()    # link GIF/MP4 animasi (opsional)
EFFECT_ID = os.environ.get("EFFECT_ID") or "5046509860389126442"  # efek konfeti 🎉 (chat pribadi)

API = "https://api.nexadev.my.id"
COOLDOWN = 5            # detik jeda antar pemakaian tool per pengguna
TIMEOUT = 120           # detik, batas waktu request ke API
MAX_UPLOAD = 49 * 1024 * 1024  # batas upload bot Telegram (50 MB)

# ======================================================================
# BAGIAN TOKO
# Data toko dibaca dari environment variable / GitHub Secrets, supaya aman
# kalau repo public. Kalau tidak diisi, dipakai contoh di bawah.
#   PEMBAYARAN_TEXT : teks cara bayar (tulis \n untuk baris baru)
#   PRODUK_JSON     : {"p1":{"nama":"A","harga":25000,"desc":"..."}, ...}
# ======================================================================
_PRODUK_DEFAULT = {
    "p1": {"nama": "Produk A", "harga": 25000, "desc": "Deskripsi produk A"},
    "p2": {"nama": "Produk B", "harga": 50000, "desc": "Deskripsi produk B"},
}


def _load_produk():
    raw = os.environ.get("PRODUK_JSON", "").strip()
    if not raw:
        return _PRODUK_DEFAULT
    try:
        data = json.loads(raw)
        assert isinstance(data, dict) and data
        for k, p in data.items():
            p["harga"] = int(p["harga"])
            p.setdefault("desc", "")
        return data
    except Exception as e:
        log.error("PRODUK_JSON tidak valid (%s), pakai contoh", e)
        return _PRODUK_DEFAULT


PRODUK = _load_produk()

PEMBAYARAN = (
    os.environ.get("PEMBAYARAN_TEXT")
    or "Hubungi admin untuk info pembayaran: @" + ADMIN_USERNAME
).replace("\\n", "\n")
PEMBAYARAN = "💳 Cara Bayar\n" + PEMBAYARAN + f"\n\nSetelah transfer, kirim bukti ke admin: @{ADMIN_USERNAME}"


def rp(n):
    return "Rp" + f"{n:,}".replace(",", ".")


# ======================================================================
# BAGIAN TOOLS (diambil dari katalog BIMZZ Tools)
# T(kategori, path, field, jenis_output, deskripsi, **opsi)
#   out : img = gambar | media = gambar/video biner | json = respons JSON
#   field yang punya nilai bawaan boleh dikosongkan oleh pengguna
#   Input gambar harus berupa LINK gambar (https://...)
# ======================================================================
def _today():
    d = datetime.now()
    return f"{d.day:02d}/{d.month:02d}/{d.year}"


def _hm(sep):
    return lambda: datetime.now().strftime(f"%H{sep}%M")


def T(cat, path, fields, out, desc, **kw):
    return dict(cat=cat, path=path, fields=fields, out=out, desc=desc, **kw)


TOOLS = {
    # ---- Generator ----
    "fakeffsolo": T("Generator", "/fakeff", ["usn"], "img", "Fake FF Solo"),
    "fakeffduo": T("Generator", "/fakeffduo", ["nickname1", "nickname2"], "img", "Fake FF Duo"),
    "fakeff4": T("Generator", "/api/fakeff4/", ["nickname1", "nickname2", "nickname3", "nickname4"], "img", "Fake FF Lobby 4"),
    "fakeff5": T("Generator", "/api/fakeff5/", ["nickname1", "nickname2", "nickname3", "nickname4", "nickname5"], "img", "Fake FF Lobby 5"),
    "musiccard": T("Generator", "/api/musiccard/", ["lagu", "artis"], "media", "Music Card (video)"),
    "wmp1": T("Generator", "/wmp1", ["text"], "img", "WMP 1 (teks dipisah tanda /)", slash=True),
    "wmp2": T("Generator", "/wmp2", ["text"], "img", "WMP 2 (teks dipisah tanda /)", slash=True),
    "nokia": T("Generator", "/nokia", ["text", "from", "date", "time", "title"], "img", "Nokia",
               defaults={"from": lambda: "nexa", "date": _today, "time": _hm(":"), "title": lambda: "nexa"}),
    "iqc": T("Generator", "/api/canvas/iqc", ["text"], "img", "IQC"),
    "iqcdark": T("Generator", "/iqc-dark", ["text", "time", "url"], "img", "IQC Dark (url = link foto profil)",
                 defaults={"time": _hm(".")}),
    "ttqc": T("Generator", "/ttqc", ["url", "name", "text"], "img", "TTQC (url = link foto profil)"),
    "fakecall": T("Generator", "/fakecall", ["ppurl", "name", "duration"], "img", "Fake Call (ppurl = link foto profil)"),
    "igstory": T("Generator", "/igstory-img", ["photo", "avatar", "usn", "name"], "img", "Instagram Story (photo & avatar = link gambar)"),
    "toqr": T("Generator", "/tools/toqr", ["url"], "img", "Teks/URL jadi QR"),
    # ---- Downloader ----
    "tiktok": T("Downloader", "/api/snaptik/", ["url"], "json", "Download TikTok", kind="media"),
    "ig": T("Downloader", "/api/sanapsave", ["url"], "json", "Download Instagram", kind="media"),
    "capcut": T("Downloader", "/api/capcut", ["url"], "json", "Download CapCut", kind="media"),
    "spotify": T("Downloader", "/api/spotify", ["url"], "json", "Download Spotify", kind="media"),
    "applemusic": T("Downloader", "/api/applemusic", ["url"], "json", "Download Apple Music", kind="media"),
    "soundcloud": T("Downloader", "/api/soundcloud/", ["url"], "json", "Download SoundCloud", kind="media"),
    "mediafire": T("Downloader", "/api/mediafire", ["url"], "json", "Download MediaFire", kind="media"),
    "pinterest": T("Downloader", "/api/pin", ["url"], "json", "Download Pinterest", kind="media"),
    # ---- Stalker (info profil publik) ----
    "ff": T("Stalker", "/api/ff", ["id"], "json", "Info akun Free Fire (UID)", kind="profile"),
    "roblox": T("Stalker", "/api/roblox", ["username"], "json", "Info akun Roblox", kind="profile"),
    "igstalk": T("Stalker", "/api/instagramstalker", ["username"], "json", "Info akun Instagram", kind="profile"),
    # ---- Tools ----
    "removebg": T("Tools", "/tools/remove/", ["url"], "img", "Hapus background (url = link gambar)"),
    "pngtojpg": T("Tools", "/api/pngtojpg/", ["url"], "img", "PNG ke JPG (url = link gambar)"),
    "toascii": T("Tools", "/api/toascli/", ["url"], "media", "MP4 ke ASCII (url = link video)"),
    "fotoascii": T("Tools", "/api/pngtoascli/", ["url"], "media", "Foto ke ASCII (url = link foto)"),
    "fotolive": T("Tools", "/api/fotolive/", ["url"], "media", "Foto Live (url = link video MP4)"),
    "wink": T("Tools", "/api/wink", ["url"], "json", "Wink HD (url = link gambar)", kind="media"),
    "autotrace": T("Tools", "/api/autotrace/", ["url"], "json", "Auto Trace Alight Motion", kind="media"),
    "ampreset": T("Tools", "/api/ampreset", ["url"], "json", "AM Preset (link TikTok)", kind="media"),
    # ---- AI ----
    "ai": T("AI", "/ai/chatgptpro", ["q"], "json", "Tanya ChatGPT Pro", kind="chat"),
    "suno": T("AI", "/api/suno/", ["prompt", "title", "style", "instrument"], "json",
              "Buat lagu AI (butuh NEXA_KEY)", kind="media", needkey=True, timeout=300,
              defaults={"title": lambda: "lagu", "style": lambda: "pop", "instrument": lambda: "false"}),
    # ---- Islami ----
    "quran": T("Islami", "/api/quranaudio/", ["surah"], "json", "Quran audio (nomor surat 1-114)",
               kind="media", extra={"mode": "full"}, alias={"surah": "surat"}),
    # ---- Info ----
    "gempa": T("Info", "/tools/infogempa/", [], "json", "Info gempa terbaru", kind="gempa"),
    "detiknews": T("Info", "/api/detiknews", [], "json", "Berita Detik terbaru", kind="news"),
    "detik": T("Info", "/api/detik", ["query"], "json", "Cari berita Detik", kind="news"),
    "ffnews": T("Info", "/berita/ffnews/", [], "json", "Berita Free Fire", kind="news"),
    # ---- Hiburan ----
    "soundeffect": T("Hiburan", "/api/soundeffect", ["q"], "json", "Cari sound effect", kind="media"),
    "randompap": T("Hiburan", "/api/random/pap", [], "media", "Foto random"),
    "randomanime": T("Hiburan", "/api/random/anime", [], "media", "Anime random"),
}
CATS = ["Generator", "Downloader", "Stalker", "Tools", "AI", "Islami", "Info", "Hiburan"]

# ======================================================================
# Utilitas
# ======================================================================
_last_use = {}


def cooldown_ok(uid):
    now = time.monotonic()
    if now - _last_use.get(uid, 0) < COOLDOWN:
        return False
    _last_use[uid] = now
    return True


def usage(cmd):
    t = TOOLS[cmd]
    defs = t.get("defaults", {})
    if not t["fields"]:
        return f"/{cmd}"
    parts = [f"[{f}]" if f in defs else f"<{f}>" for f in t["fields"]]
    sep = " | " if len(parts) > 1 else " "
    return f"/{cmd} " + sep.join(parts)


def chunks(text, n=4000):
    for i in range(0, len(text), n):
        yield text[i:i + n]


def norm_input(field, value):
    value = value.strip()
    if field == "username":  # terima @username atau link profil Instagram
        if "instagram.com/" in value:
            value = re.sub(r"^https?://(www\.)?instagram\.com/", "", value)
            value = re.split(r"[/?#\s]", value)[0]
        value = value.lstrip("@").split()[0]
    return value


def parse_args(cmd, raw):
    """Kembalikan (params, error)."""
    t = TOOLS[cmd]
    fields = t["fields"]
    defs = t.get("defaults", {})
    if not fields:
        return {}, None
    if len(fields) == 1:
        parts = [raw.strip()]
    else:
        parts = [p.strip() for p in raw.split("|")]
    params = {}
    for i, f in enumerate(fields):
        v = parts[i] if i < len(parts) else ""
        if not v and f in defs:
            v = defs[f]()
        if not v:
            return None, f"Data kurang: <{f}> belum diisi.\nContoh:\n{usage(cmd)}"
        v = norm_input(f, v)
        if t.get("slash") and f == "text":
            v = v.replace("/", "|")
        params[f] = v
    for k, v in t.get("extra", {}).items():
        params[k] = v
    for k, a in t.get("alias", {}).items():
        if k in params:
            params[a] = params[k]
    if t.get("needkey"):
        if not NEXA_KEY:
            return None, "Fitur ini belum aktif (API key belum diisi admin)."
        params["key"] = NEXA_KEY
    return params, None


URL_RE = re.compile(r'https?://[^\s"\'<>\\]+')
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
VID_EXT = {".mp4", ".mov", ".webm", ".mkv"}
AUD_EXT = {".mp3", ".m4a", ".ogg", ".wav", ".aac"}


def classify(url, hint=""):
    path = urlparse(url).path.lower()
    ext = os.path.splitext(path)[1]
    h = hint.lower()
    if ext in IMG_EXT:
        return "image"
    if ext in VID_EXT:
        return "video"
    if ext in AUD_EXT:
        return "audio"
    if re.search(r"mp3|audio|m4a|sf=mp3", h + url.lower()):
        return "audio"
    if re.search(r"mp4|video", h):
        return "video"
    if re.search(r"image|photo|foto|jpg|png", h):
        return "image"
    return "file"


def collect_urls(obj, hint="", out=None, seen=None):
    """Telusuri JSON, kumpulkan semua URL beserta petunjuk jenisnya."""
    out = [] if out is None else out
    seen = set() if seen is None else seen
    if isinstance(obj, dict):
        h = " ".join(str(obj.get(k, "")) for k in ("type", "label", "name", "format", "quality") if isinstance(obj.get(k), str))
        for k, v in obj.items():
            collect_urls(v, f"{hint} {k} {h}", out, seen)
    elif isinstance(obj, list):
        for v in obj:
            collect_urls(v, hint, out, seen)
    elif isinstance(obj, str):
        for u in URL_RE.findall(obj):
            u = u.rstrip(".,)")
            if u not in seen:
                seen.add(u)
                out.append((u, classify(u, hint), hint))
    return out


async def http_get(url, params=None, timeout=TIMEOUT):
    async with aiohttp.ClientSession() as s:
        async with s.get(url, params=params, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
            body = await r.read()
            return r.status, ctype, body


async def download_bytes(url):
    async with aiohttp.ClientSession() as s:
        async with s.get(url, timeout=aiohttp.ClientTimeout(total=TIMEOUT),
                         headers={"User-Agent": "Mozilla/5.0"}) as r:
            r.raise_for_status()
            size = int(r.headers.get("Content-Length", 0) or 0)
            if size > MAX_UPLOAD:
                raise ValueError("file terlalu besar")
            data = await r.read()
            if len(data) > MAX_UPLOAD:
                raise ValueError("file terlalu besar")
            return data


async def send_media(update, kind, url, caption=None):
    """Kirim by URL; kalau gagal, unduh lalu upload; kalau gagal juga, kirim link."""
    msg = update.effective_message
    senders = {"image": msg.reply_photo, "video": msg.reply_video, "audio": msg.reply_audio}
    send = senders.get(kind, msg.reply_document)
    try:
        await send(url, caption=caption)
        return
    except Exception as e:
        log.info("kirim via URL gagal (%s), coba unduh", e)
    try:
        data = await download_bytes(url)
        name = os.path.basename(urlparse(url).path) or "file"
        await send(io.BytesIO(data), caption=caption, **({"filename": name} if send is msg.reply_document else {}))
        return
    except Exception as e:
        log.info("upload gagal (%s), kirim link", e)
    await msg.reply_text(f"{caption + chr(10) if caption else ''}🔗 {url}")


def flat_lines(obj, prefix="", depth=0, out=None):
    out = [] if out is None else out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                if depth < 2:
                    flat_lines(v, f"{prefix}{k}.", depth + 1, out)
            elif v not in (None, "", False) and not (isinstance(v, str) and v.startswith("http")):
                out.append(f"{prefix}{k}: {v}")
    elif isinstance(obj, list) and obj and not isinstance(obj[0], (dict, list)):
        out.append(f"{prefix.rstrip('.')}: {', '.join(map(str, obj[:10]))}")
    return out


def api_error(j):
    if isinstance(j, dict) and (j.get("status") is False or j.get("ok") is False):
        m = j.get("result") or j.get("message") or j.get("error") or j.get("msg")
        return m if isinstance(m, str) and m else "Permintaan gagal."
    return None


# ======================================================================
# Handler tools
# ======================================================================
async def tool_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    cmd = msg.text.split()[0][1:].split("@")[0].lower()
    t = TOOLS.get(cmd)
    if not t:
        return
    raw = " ".join(ctx.args)
    params, err = parse_args(cmd, raw)
    if err:
        await msg.reply_text(err)
        return
    uid = update.effective_user.id
    if not cooldown_ok(uid):
        await msg.reply_text(f"⏳ Tunggu {COOLDOWN} detik sebelum memakai tool lagi.")
        return

    wait = await msg.reply_text("⏳ Memproses...")
    try:
        status, ctype, body = await http_get(API + t["path"], params, t.get("timeout", TIMEOUT))

        # --- respons biner (gambar/video/audio langsung) ---
        if ctype.startswith(("image/", "video/", "audio/")):
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")
            kind = ctype.split("/")[0]
            if len(body) > MAX_UPLOAD:
                raise RuntimeError("hasil terlalu besar untuk dikirim")
            bio = io.BytesIO(body)
            if kind == "image" and ctype != "image/gif":
                await msg.reply_photo(bio)
            elif kind == "image":
                await msg.reply_animation(bio)
            elif kind == "video":
                await msg.reply_video(bio)
            else:
                await msg.reply_audio(bio)
            await wait.delete()
            return

        # --- respons teks/JSON ---
        text = body.decode("utf-8", "replace")
        try:
            j = json.loads(text)
        except ValueError:
            raise RuntimeError(f"Respons tidak valid (HTTP {status})")
        e = api_error(j)
        if e or status >= 400:
            raise RuntimeError(e or f"HTTP {status}")

        await wait.delete()
        await render_json(update, t, j)
    except Exception as e:
        log.warning("tool %s gagal: %s", cmd, e)
        try:
            await wait.edit_text(f"❌ Gagal: {e}")
        except Exception:
            pass


async def render_json(update, t, j):
    msg = update.effective_message
    kind = t.get("kind", "media")

    if kind == "chat":
        d = j.get("data")
        if isinstance(d, dict):
            d = d.get("message") or d.get("text") or d.get("answer") or d.get("result")
        ans = d or j.get("message") or j.get("result") or json.dumps(j, ensure_ascii=False)
        for c in chunks(str(ans)):
            await msg.reply_text(c)
        return

    if kind == "news":
        items = j.get("data") or j.get("result") or j.get("articles") or []
        if isinstance(items, dict):
            items = items.get("data") or []
        lines = []
        for x in items[:10]:
            if isinstance(x, dict):
                title = x.get("title") or x.get("alt") or ""
                link = x.get("url") or x.get("link") or ""
                if title and link:
                    lines.append(f"• {title}\n{link}")
        await msg.reply_text("\n\n".join(lines) if lines else "Tidak ada berita.",
                             disable_web_page_preview=True)
        return

    if kind == "gempa":
        e = j.get("earthquake") or j.get("gempa") or j.get("data") or j.get("result") or j
        if isinstance(e, list):
            e = e[0] if e else {}
        lines = flat_lines(e)[:25]
        await msg.reply_text("🌋 Info Gempa\n" + "\n".join(lines) if lines else "Data tidak tersedia.")
        return

    urls = collect_urls(j)

    if kind == "profile":
        lines = flat_lines(j.get("data") or j.get("result") or j.get("profile") or j)[:40]
        pic = next((u for u, k, h in urls if k == "image" and re.search(r"avatar|photo|pp|profile", h + u, re.I)), None) \
            or next((u for u, k, h in urls if k == "image"), None)
        text = "\n".join(lines) or "Data tidak ditemukan."
        if pic:
            try:
                await msg.reply_photo(pic, caption=text[:1000])
                if len(text) > 1000:
                    await msg.reply_text(text[1000:5000])
                return
            except Exception:
                pass
        for c in chunks(text):
            await msg.reply_text(c)
        return

    # default: kirim media dari link yang ditemukan di JSON
    if not urls:
        txt = json.dumps(j, ensure_ascii=False, indent=1)
        await msg.reply_text(txt[:3500])
        return
    media = [x for x in urls if x[1] in ("video", "audio", "image")]
    others = [x for x in urls if x[1] == "file"]
    sent = 0
    for u, k, _ in media[:3]:
        await send_media(update, k, u)
        sent += 1
    rest = media[3:] + others
    if rest:
        extra = "\n".join(f"🔗 {u}" for u, _, _ in rest[:8])
        await msg.reply_text(("Link lain:\n" if sent else "Hasil:\n") + extra,
                             disable_web_page_preview=True)


# ======================================================================
# Menu, toko, dan perintah umum
# ======================================================================
def btn(text, cb=None, url=None, style=None):
    """Tombol inline. style: primary (biru), success (hijau), danger (merah)."""
    if not style:
        return InlineKeyboardButton(text, callback_data=cb, url=url)
    try:
        return InlineKeyboardButton(text, callback_data=cb, url=url, style=style)
    except TypeError:  # python-telegram-bot lama: kirim lewat api_kwargs
        return InlineKeyboardButton(text, callback_data=cb, url=url, api_kwargs={"style": style})


def menu_utama():
    return InlineKeyboardMarkup([
        [btn("🛒 Katalog Toko", cb="katalog", style="success")],
        [btn("🧰 Tools", cb="tools", style="primary"),
         btn("💳 Cara Bayar", cb="bayar", style="primary")],
        [btn("📞 Hubungi Admin", url=f"https://t.me/{ADMIN_USERNAME}")],
    ])


def back(to="menu"):
    return [btn("⬅️ Kembali", cb=to)]


def welcome_text(name):
    st = html.escape(STORE_NAME)
    nm = html.escape(name)
    return (
        "<blockquote>"
        f"<b>👋 WELCOME TO {st}</b>\n\n"
        f"Halo, <b>{nm}</b>! Selamat datang di <b>{st}</b> 🛒\n\n"
        "Terima kasih telah menghubungi kami.\n\n"
        f"✨ {st} menyediakan berbagai produk digital dengan pelayanan terbaik.\n\n"
        "Silakan pilih menu atau ketik /menu untuk melihat daftar produk yang tersedia.\n\n"
        "📌 Order • Payment • Support\n\n"
        f"Terima kasih telah mempercayai {st}! ❤️"
        "</blockquote>"
    )


_here = os.path.dirname(os.path.abspath(__file__))
_media_cache = {}  # file_id banner supaya pengiriman berikutnya cepat


def banner_source():
    """Urutan: ANIMATION_URL, BANNER_URL, lalu file banner.* di folder bot."""
    if ANIMATION_URL:
        return "animation", ANIMATION_URL
    if BANNER_URL:
        return "photo", BANNER_URL
    for fn, kind in (("banner.mp4", "animation"), ("banner.gif", "animation"),
                     ("banner.jpg", "photo"), ("banner.jpeg", "photo"), ("banner.png", "photo")):
        p = os.path.join(_here, fn)
        if os.path.exists(p):
            return kind, p
    return None, None


async def animasi_memuat(msg):
    try:
        load = await msg.reply_text("▱▱▱▱▱  Memuat...")
        for frame in ("▰▱▱▱▱  Memuat...", "▰▰▰▱▱  Menyiapkan menu...", "▰▰▰▰▰  Siap! ✅"):
            await asyncio.sleep(0.5)
            await load.edit_text(frame)
        await asyncio.sleep(0.4)
        await load.delete()
    except Exception as e:
        log.info("animasi memuat dilewati: %s", e)


async def kirim_sambutan(update: Update):
    msg = update.effective_message
    text = welcome_text(update.effective_user.first_name or "Kak")
    kind, src = banner_source()

    async def kirim(pakai_efek):
        kw = {"parse_mode": "HTML"}
        if pakai_efek and EFFECT_ID and update.effective_chat.type == "private":
            kw["message_effect_id"] = EFFECT_ID
        if not kind:
            return await msg.reply_text(text, reply_markup=menu_utama(), **kw)
        sender = msg.reply_photo if kind == "photo" else msg.reply_animation
        cached = _media_cache.get((kind, src))
        if cached:
            m = await sender(cached, caption=text, **kw)
        elif os.path.exists(src):
            with open(src, "rb") as f:
                m = await sender(f, caption=text, **kw)
        else:
            m = await sender(src, caption=text, **kw)
        fid = m.photo[-1].file_id if kind == "photo" else m.animation.file_id
        _media_cache[(kind, src)] = fid
        return m

    sent = None
    for efek in (True, False):
        try:
            sent = await kirim(efek)
            break
        except Exception as e:
            log.warning("kirim sambutan (efek=%s) gagal: %s", efek, e)
    if sent is None:  # cadangan terakhir: teks saja
        await msg.reply_text(text, parse_mode="HTML", reply_markup=menu_utama())
    elif kind:
        await msg.reply_text("👇 Silakan pilih menu:", reply_markup=menu_utama())


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await animasi_memuat(update.message)
    await kirim_sambutan(update)


async def menu_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("📋 Silakan pilih menu:", reply_markup=menu_utama())


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start - menu utama\n/tools - daftar semua tools\n/help - bantuan\n\n"
        "Pakai tool: ketik perintahnya, contoh:\n/tiktok https://vt.tiktok.com/xxxx\n"
        "Tool dengan beberapa isian dipisah tanda |")


def daftar_kategori(cat):
    rows = [f"{usage(k)}\n   ↳ {v['desc']}" for k, v in TOOLS.items() if v["cat"] == cat]
    return f"🧰 {cat}\n\n" + "\n".join(rows)


async def tools_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    kb = [[btn(c, cb=f"cat:{c}", style="primary")] for c in CATS]
    await update.message.reply_text("🧰 Pilih kategori tools:", reply_markup=InlineKeyboardMarkup(kb))


async def tombol(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data

    if data == "menu":
        await q.edit_message_text("Silakan pilih menu:", reply_markup=menu_utama())

    elif data == "katalog":
        kb = [[btn(f"{p['nama']} - {rp(p['harga'])}", cb=f"lihat:{k}", style="primary")]
              for k, p in PRODUK.items()]
        kb.append(back())
        await q.edit_message_text("📦 Katalog Produk",
                                  reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("lihat:"):
        k = data.split(":", 1)[1]
        p = PRODUK.get(k)
        if not p:
            return
        kb = [[btn("✅ Beli Sekarang", cb=f"beli:{k}", style="success")], back("katalog")]
        await q.edit_message_text(f"{p['nama']}\nHarga: {rp(p['harga'])}\n\n{p['desc']}",
                                  reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("beli:"):
        k = data.split(":", 1)[1]
        p = PRODUK.get(k)
        if not p:
            return
        u = q.from_user
        await q.edit_message_text(
            f"🧾 Pesanan dibuat\n{p['nama']} - {rp(p['harga'])}\n\n{PEMBAYARAN}")
        if ADMIN_ID:
            await ctx.bot.send_message(
                ADMIN_ID,
                f"🔔 Order baru!\nProduk: {p['nama']} ({rp(p['harga'])})\n"
                f"Pembeli: {u.full_name} (@{u.username or '-'})\nID: {u.id}")

    elif data == "bayar":
        await q.edit_message_text(PEMBAYARAN,
                                  reply_markup=InlineKeyboardMarkup([back()]))

    elif data == "tools":
        kb = [[btn(c, cb=f"cat:{c}", style="primary")] for c in CATS]
        kb.append(back())
        await q.edit_message_text("🧰 Pilih kategori tools:", reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("cat:"):
        cat = data.split(":", 1)[1]
        await q.edit_message_text(daftar_kategori(cat)[:4000],
                                  reply_markup=InlineKeyboardMarkup([back("tools")]))


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Error: %s", ctx.error)


def main():
    app = ApplicationBuilder().token(TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("tools", tools_cmd))
    for name in TOOLS:
        app.add_handler(CommandHandler(name, tool_handler))
    app.add_handler(CallbackQueryHandler(tombol))
    app.add_error_handler(on_error)
    log.info("Bot berjalan...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
