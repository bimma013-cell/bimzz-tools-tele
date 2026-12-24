"""
Bot Telegram: BIMZZ Tools (Nexa API) dengan sistem saldo + Admin Panel
Library: python-telegram-bot >= 22.7, aiohttp

Environment variable (simpan di GitHub Secrets / hosting, jangan di kode):
  BOT_TOKEN                  token dari @BotFather                       (wajib)
  ADMIN_ID                   ID Telegram pemilik (owner) bot, angka      (wajib)
  ADMIN_USERNAME             username admin tanpa @ (untuk tombol)       (disarankan)
  UPSTASH_REDIS_REST_URL     URL database Upstash Redis                  (wajib di GitHub Actions)
  UPSTASH_REDIS_REST_TOKEN   token database Upstash Redis                (wajib di GitHub Actions)
  NEXA_KEY                   API key Nexa (untuk /suno)                  (opsional)
  BIAYA_TOOL                 saldo per pemakaian tool, bawaan 1          (opsional)
  ADMIN_GRATIS               admin bebas saldo, bawaan true              (opsional)
  STORE_NAME, BANNER_URL, ANIMATION_URL, EFFECT_ID                       (opsional)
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
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.ext import (
    ApplicationBuilder, ApplicationHandlerStop, CallbackQueryHandler,
    ChatMemberHandler, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

_here = os.path.dirname(os.path.abspath(__file__))

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID") or 0)  # owner bot
if not ADMIN_ID:
    raise SystemExit("ADMIN_ID wajib diisi (ID Telegram pemilik bot).")
ADMIN_USERNAME = (os.environ.get("ADMIN_USERNAME") or "username_admin").lstrip("@")
NEXA_KEY = os.environ.get("NEXA_KEY", "")
STORE_NAME = os.environ.get("STORE_NAME") or "BZ STORE"
BANNER_URL = os.environ.get("BANNER_URL", "").strip()          # link gambar banner (opsional)
ANIMATION_URL = os.environ.get("ANIMATION_URL", "").strip()    # link GIF/MP4 animasi (opsional)
EFFECT_ID = os.environ.get("EFFECT_ID") or "5046509860389126442"  # efek konfeti 🎉 (chat pribadi)
UPSTASH_URL = (os.environ.get("UPSTASH_REDIS_REST_URL") or "").strip().rstrip("/")
UPSTASH_TOKEN = (os.environ.get("UPSTASH_REDIS_REST_TOKEN") or "").strip()
BIAYA_TOOL = max(0, int(os.environ.get("BIAYA_TOOL") or 1))
ADMIN_GRATIS = (os.environ.get("ADMIN_GRATIS") or "true").strip().lower() in ("1", "true", "ya", "yes")

API = "https://api.nexadev.my.id"
COOLDOWN = 5            # detik jeda antar pemakaian tool per pengguna
TIMEOUT = 120           # detik, batas waktu request ke API
MAX_UPLOAD = 49 * 1024 * 1024  # batas upload bot Telegram (50 MB)


# ======================================================================
# PENYIMPANAN DATA (user, admin, saldo)
#   - Upstash Redis (REST): data permanen, wajib kalau bot dijalankan di GitHub Actions
#   - File lokal data.json: hanya untuk uji coba / hosting dengan disk permanen
# ======================================================================
K_USERS, K_ADMINS, K_SALDO, K_INFO = "bz:users", "bz:admins", "bz:saldo", "bz:info"
K_SUBS = "bz:subs"  # semua yang pernah menekan /start (penerima promosi)
K_PINNED = "bz:pinned"  # id pesan promosi yang tersemat di chat tiap penerima
K_GROUPS = "bz:groups"  # id grup/channel tempat bot jadi anggota (penerima promosi grup)
K_LAGU = "bz:lagu"      # lagu pembuka dari Admin Panel (file_id, judul, artis)


class RedisStore:
    name = "Upstash Redis"

    def __init__(self, url, token):
        self.url, self.token = url, token
        self._session = None

    async def cmd(self, *args):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=aiohttp.ClientTimeout(total=15))
        async with self._session.post(self.url, json=[str(a) for a in args]) as r:
            data = await r.json(content_type=None)
        if not isinstance(data, dict):
            raise RuntimeError("respons database tidak valid")
        if data.get("error"):
            raise RuntimeError(data["error"])
        return data.get("result")

    async def sismember(self, k, m):
        return bool(await self.cmd("SISMEMBER", k, m))

    async def sadd(self, k, m):
        await self.cmd("SADD", k, m)

    async def srem(self, k, m):
        await self.cmd("SREM", k, m)

    async def smembers(self, k):
        return set(await self.cmd("SMEMBERS", k) or [])

    async def hget(self, k, f):
        return await self.cmd("HGET", k, f)

    async def hset(self, k, f, v):
        await self.cmd("HSET", k, f, v)

    async def hincrby(self, k, f, n):
        return int(await self.cmd("HINCRBY", k, f, n))

    async def hgetall(self, k):
        flat = await self.cmd("HGETALL", k) or []
        return dict(zip(flat[::2], flat[1::2]))

    async def hdel(self, k, f):
        await self.cmd("HDEL", k, f)


class LocalStore:
    name = "File lokal (data.json)"

    def __init__(self, path):
        self.path = path
        self.sets, self.hashes = {}, {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                self.sets = {k: set(v) for k, v in d.get("sets", {}).items()}
                self.hashes = d.get("hashes", {})
            except Exception as e:
                log.error("gagal membaca %s: %s", path, e)

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"sets": {k: sorted(v) for k, v in self.sets.items()},
                       "hashes": self.hashes}, f)
        os.replace(tmp, self.path)

    async def sismember(self, k, m):
        return str(m) in self.sets.get(k, set())

    async def sadd(self, k, m):
        self.sets.setdefault(k, set()).add(str(m))
        self._save()

    async def srem(self, k, m):
        self.sets.setdefault(k, set()).discard(str(m))
        self._save()

    async def smembers(self, k):
        return set(self.sets.get(k, set()))

    async def hget(self, k, f):
        return self.hashes.get(k, {}).get(str(f))

    async def hset(self, k, f, v):
        self.hashes.setdefault(k, {})[str(f)] = str(v)
        self._save()

    async def hincrby(self, k, f, n):
        h = self.hashes.setdefault(k, {})
        v = int(h.get(str(f), 0)) + int(n)
        h[str(f)] = str(v)
        self._save()
        return v

    async def hgetall(self, k):
        return dict(self.hashes.get(k, {}))

    async def hdel(self, k, f):
        self.hashes.get(k, {}).pop(str(f), None)
        self._save()


class Store:
    def __init__(self, backend):
        self.b = backend
        self._cache = {}
        self._seen = {}
        self._subs_seen = set()

    async def _memo(self, kind, uid, fn):
        now = time.monotonic()
        hit = self._cache.get((kind, uid))
        if hit and hit[0] > now:
            return hit[1]
        val = await fn()
        self._cache[(kind, uid)] = (now + 30, val)
        return val

    # --- akses ---
    async def is_admin(self, uid):
        if uid == ADMIN_ID:
            return True
        return await self._memo("a", uid, lambda: self.b.sismember(K_ADMINS, uid))

    async def is_user(self, uid):
        return await self._memo("u", uid, lambda: self.b.sismember(K_USERS, uid))

    async def allowed(self, uid):
        return await self.is_admin(uid) or await self.is_user(uid)

    async def add_user(self, uid, saldo=0):
        await self.b.sadd(K_USERS, uid)
        if saldo:
            await self.b.hincrby(K_SALDO, uid, saldo)
        self._cache.clear()

    async def del_user(self, uid):
        await self.b.srem(K_USERS, uid)
        self._cache.clear()

    async def add_admin(self, uid):
        await self.b.sadd(K_ADMINS, uid)
        await self.b.sadd(K_USERS, uid)
        self._cache.clear()

    async def del_admin(self, uid):
        await self.b.srem(K_ADMINS, uid)
        self._cache.clear()

    # --- saldo ---
    async def saldo(self, uid):
        return int(await self.b.hget(K_SALDO, uid) or 0)

    async def add_saldo(self, uid, n):
        r = await self.b.hincrby(K_SALDO, uid, n)
        if r < 0:  # saldo tidak boleh minus
            await self.b.hset(K_SALDO, uid, 0)
            r = 0
        return r

    async def charge(self, uid, n):
        """Potong saldo secara atomik. False kalau saldo tidak cukup."""
        if n <= 0:
            return True
        r = await self.b.hincrby(K_SALDO, uid, -n)
        if r < 0:
            await self.b.hincrby(K_SALDO, uid, n)
            return False
        return True

    async def refund(self, uid, n):
        if n > 0:
            await self.b.hincrby(K_SALDO, uid, n)

    # --- info & daftar ---
    async def touch(self, user):
        val = (user.full_name or "", user.username or "")
        if self._seen.get(user.id) != val:
            await self.b.hset(K_INFO, user.id, json.dumps({"n": val[0], "u": val[1]}, ensure_ascii=False))
            self._seen[user.id] = val

    async def add_sub(self, uid):
        if uid in self._subs_seen:
            return
        await self.b.sadd(K_SUBS, uid)
        self._subs_seen.add(uid)

    async def rem_sub(self, uid):
        await self.b.srem(K_SUBS, uid)
        self._subs_seen.discard(uid)

    async def add_group(self, gid):
        await self.b.sadd(K_GROUPS, gid)

    async def rem_group(self, gid):
        await self.b.srem(K_GROUPS, gid)

    async def list_groups(self):
        return sorted((int(i) for i in await self.b.smembers(K_GROUPS)), reverse=True)

    async def get_lagu(self):
        return await self.b.hgetall(K_LAGU)

    async def set_lagu(self, fid, title, performer, kind):
        for f, v in (("file_id", fid), ("title", title), ("performer", performer), ("kind", kind)):
            await self.b.hset(K_LAGU, f, v)

    async def clear_lagu(self):
        for f in ("file_id", "title", "performer", "kind"):
            await self.b.hdel(K_LAGU, f)

    async def get_pinned(self):
        return await self.b.hgetall(K_PINNED)

    async def set_pinned(self, uid, mid):
        await self.b.hset(K_PINNED, uid, mid)

    async def clear_pinned(self, uid):
        await self.b.hdel(K_PINNED, uid)

    async def kelompok(self, kecuali=0):
        """(semua yang pernah /start, semua user+admin+owner), tanpa admin pengirim."""
        subs = await self.b.smembers(K_SUBS)
        reg = (await self.b.smembers(K_USERS)) | (await self.b.smembers(K_ADMINS)) | {str(ADMIN_ID)}
        subs.discard(str(kecuali))
        reg.discard(str(kecuali))
        return subs, reg

    async def counts(self):
        return len(await self.b.smembers(K_USERS)), len(await self.b.smembers(K_ADMINS))

    async def list_users(self):
        users = await self.b.smembers(K_USERS)
        admins = await self.b.smembers(K_ADMINS)
        ids = users | admins | {str(ADMIN_ID)}
        info = await self.b.hgetall(K_INFO)
        sal = await self.b.hgetall(K_SALDO)
        rows = []
        for i in sorted(ids, key=int):
            try:
                d = json.loads(info.get(i) or "{}")
            except ValueError:
                d = {}
            rows.append((int(i), d.get("n", ""), d.get("u", ""),
                         int(sal.get(i) or 0), (i in admins) or int(i) == ADMIN_ID))
        return rows


def make_store():
    if UPSTASH_URL and UPSTASH_TOKEN:
        return Store(RedisStore(UPSTASH_URL, UPSTASH_TOKEN))
    path = os.environ.get("DATA_FILE") or os.path.join(_here, "data.json")
    return Store(LocalStore(path))


store = make_store()


# ======================================================================
# Semua balasan bot tampil dalam kotak kutipan (blockquote) berwarna
# ======================================================================
def _kutip(text):
    text = str(text)
    if not text.strip():
        return text
    isi = html.escape(text)
    # judul berawalan emoji (baris pertama pendek + baris kosong) dicetak tebal
    if ord(text[0]) > 0x2000 and "\n\n" in text:
        head, rest = text.split("\n\n", 1)
        if "\n" not in head and len(head) <= 60:
            isi = f"<b>{html.escape(head)}</b>\n\n{html.escape(rest)}"
    tag = "blockquote expandable" if len(text) > 1500 else "blockquote"
    return f"<{tag}>{isi}</{tag}>"


async def reply(target, text, **kw):
    """Balas pesan dalam kotak kutipan (kecuali parse_mode ditentukan sendiri)."""
    if "parse_mode" not in kw:
        text, kw["parse_mode"] = _kutip(text), "HTML"
    return await target.reply_text(text, **kw)


async def edit(target, text, **kw):
    """Ubah pesan (CallbackQuery atau Message) dalam kotak kutipan."""
    if "parse_mode" not in kw:
        text, kw["parse_mode"] = _kutip(text), "HTML"
    fn = getattr(target, "edit_message_text", None) or target.edit_text
    return await fn(text, **kw)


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
    "qcwa": T("Generator", "/qcwa", ["usn", "phone", "pp", "text", "mode", "tag", "img"], "img",
              "QC WhatsApp (pp/img = link gambar, mode = light/dark, img boleh dikosongkan)", opt={"img"}),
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
    "sholatprov": T("Islami", "/jadwalsholat/provinsi", [], "json",
                    "Daftar provinsi (untuk /sholat & /sholatkota)", kind="daftar"),
    "sholatkota": T("Islami", "/jadwalsholat/kabkota", ["provinsi"], "json",
                    "Daftar kab/kota di satu provinsi (lihat /sholatprov)", kind="daftar"),
    "sholat": T("Islami", "/jadwalsholat/jadwal", ["provinsi", "kabkota"], "json",
                "Jadwal sholat hari ini (provinsi | kabkota, lihat /sholatprov & /sholatkota)",
                kind="sholat", extra={"bulan": lambda: datetime.now().month, "tahun": lambda: datetime.now().year}),
    # ---- Komik ----
    "komik": T("Komik", "/komiku/search", ["judul"], "json",
               "Cari judul komik (hasil berupa judul & link ke sumbernya)", kind="komik", alias={"judul": "q"}),
    # ---- Info ----
    "gempa": T("Info", "/tools/infogempa/", [], "json", "Info gempa terbaru", kind="gempa"),
    "detiknews": T("Info", "/api/detiknews", [], "json", "Berita Detik terbaru", kind="news"),
    "detik": T("Info", "/api/detik", ["query"], "json", "Cari berita Detik", kind="news"),
    "ffnews": T("Info", "/berita/ffnews/", [], "json", "Berita Free Fire", kind="news"),
    # ---- Hiburan ----
    "soundeffect": T("Hiburan", "/api/soundeffect", ["q"], "json", "Cari sound effect", kind="media"),
    "randompap": T("Hiburan", "/api/random/pap", [], "media", "Foto random"),
    "randomanime": T("Hiburan", "/api/random/anime", [], "media", "Anime random"),
    "lahelu": T("Hiburan", "/api/lahelu", ["query"], "json", "Cari meme Lahelu"),
}
CATS = ["Generator", "Downloader", "Stalker", "Tools", "AI", "Islami", "Info", "Hiburan", "Komik"]

# ======================================================================
# Utilitas
# ======================================================================
_last_use = {}


def cooldown_ok(uid):
    now = time.monotonic()
    if now - _last_use.get(uid, float("-inf")) < COOLDOWN:
        return False
    _last_use[uid] = now
    return True


def usage(cmd):
    t = TOOLS[cmd]
    defs = t.get("defaults", {})
    opt = t.get("opt", ())
    if not t["fields"]:
        return f"/{cmd}"
    parts = [f"[{f}]" if (f in defs or f in opt) else f"<{f}>" for f in t["fields"]]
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
    opt = t.get("opt", ())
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
        if not v and f in opt:
            continue  # field opsional yang dikosongkan: tidak dikirim ke API
        if not v:
            return None, f"Data kurang: <{f}> belum diisi.\nContoh:\n{usage(cmd)}"
        v = norm_input(f, v)
        if t.get("slash") and f == "text":
            v = v.replace("/", "|")
        params[f] = v
    for k, v in t.get("extra", {}).items():
        params[k] = v() if callable(v) else v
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
    await reply(msg, f"{caption + chr(10) if caption else ''}🔗 {url}")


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
# Uploader (kirim berkas -> dapat link publik)
# ======================================================================
UPLOAD_URL = "https://clooud.my.id/uploder/"
UPLOAD_MAX = 20 * 1024 * 1024  # batas unduh berkas Telegram lewat Bot API biasa


async def upload_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not cooldown_ok(uid):
        await reply(update.message, f"⏳ Tunggu {COOLDOWN} detik sebelum memakai tool lagi.")
        return
    ctx.user_data["aksi"] = "upload_tunggu"
    await reply(update.message,
        "📤 Kirim berkasnya sekarang (gambar/video/audio/dokumen), maks 20 MB.\n"
        "Nanti dibalas berupa link publik yang bisa dibagikan.")


async def upload_terima(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("aksi", None)
    msg = update.message
    f, fname = None, "file"
    if msg.document:
        f, fname = msg.document, msg.document.file_name or "file"
    elif msg.photo:
        f, fname = msg.photo[-1], "foto.jpg"
    elif msg.video:
        f, fname = msg.video, msg.video.file_name or "video.mp4"
    elif msg.audio:
        f, fname = msg.audio, msg.audio.file_name or "audio.mp3"
    elif msg.voice:
        f, fname = msg.voice, "voice.ogg"
    else:
        await reply(msg, "Itu bukan berkas. Kirim gambar/video/audio/dokumen, atau ketik /upload lagi untuk batal.")
        return
    if (f.file_size or 0) > UPLOAD_MAX:
        await reply(msg, "❌ Berkas melebihi 20 MB.")
        return
    wait = await reply(msg, "⏳ Mengunggah...")
    try:
        tgfile = await f.get_file()
        data = bytes(await tgfile.download_as_bytearray())
        form = aiohttp.FormData()
        form.add_field("files[]", data, filename=fname)
        async with aiohttp.ClientSession() as s:
            async with s.post(UPLOAD_URL, data=form, timeout=aiohttp.ClientTimeout(total=120)) as r:
                j = await r.json(content_type=None)
        fo = (j.get("files") or [{}])[0] if isinstance(j, dict) else {}
        if not isinstance(j, dict) or not j.get("success") or not fo.get("url"):
            raise RuntimeError((isinstance(j, dict) and (j.get("error") or j.get("message"))) or "Upload gagal")
        await edit(wait, f"✅ Berhasil diunggah!\n🔗 {fo['url']}")
    except Exception as e:
        log.warning("upload gagal: %s", e)
        await edit(wait, f"❌ Gagal mengunggah: {e}")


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
        await reply(msg, err)
        return
    uid = update.effective_user.id
    if not cooldown_ok(uid):
        await reply(msg, f"⏳ Tunggu {COOLDOWN} detik sebelum memakai tool lagi.")
        return

    # --- saldo: admin bebas biaya (ADMIN_GRATIS), user biasa dipotong BIAYA_TOOL ---
    try:
        biaya = 0 if (ADMIN_GRATIS and await store.is_admin(uid)) else BIAYA_TOOL
        if biaya and not await store.charge(uid, biaya):
            sisa = await store.saldo(uid)
            await reply(msg, 
                f"❌ Saldo tidak cukup (sisa: {sisa}, butuh: {biaya}).\n"
                f"Hubungi @{ADMIN_USERNAME} untuk isi saldo.")
            return
    except Exception as e:
        log.error("saldo error: %s", e)
        await reply(msg, "⚠️ Database sedang gangguan, coba lagi sebentar.")
        return

    wait = await reply(msg, "⏳ Memproses...")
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
            await sisa_info(msg, uid, biaya)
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
        await sisa_info(msg, uid, biaya)
    except Exception as e:
        log.warning("tool %s gagal: %s", cmd, e)
        try:
            await store.refund(uid, biaya)  # gagal = saldo dikembalikan
        except Exception as e2:
            log.error("refund gagal: %s", e2)
        try:
            await edit(wait, f"❌ Gagal: {e}" + ("\n💰 Saldo dikembalikan." if biaya else ""))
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
            await reply(msg, c)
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
        await reply(msg, "\n\n".join(lines) if lines else "Tidak ada berita.",
                             link_preview_options=LinkPreviewOptions(is_disabled=True))
        return

    if kind == "daftar":
        items = j.get("data") or j.get("result") or j.get("list") or []
        if isinstance(items, dict):
            items = items.get("data") or items.get("list") or []
        teks = [x if isinstance(x, str) else (x.get("name") or x.get("title") or x.get("nama") or "")
                for x in items if isinstance(x, (str, dict))]
        teks = [t2 for t2 in teks if t2]
        await reply(msg, "\n".join(f"• {t2}" for t2 in teks[:150]) if teks else "Data tidak ditemukan.")
        return

    if kind == "sholat":
        d = j.get("data") if isinstance(j.get("data"), dict) else j
        jadwal = d.get("jadwal") or d.get("data") or []
        if not isinstance(jadwal, list) or not jadwal:
            await reply(msg, "Jadwal tidak ditemukan. Cek ejaan provinsi/kabkota lewat /sholatprov & /sholatkota.")
            return
        today = datetime.now()
        key = today.strftime("%Y-%m-%d")
        row = next((r for r in jadwal if isinstance(r, dict) and
                    (r.get("tanggal_lengkap") == key or str(r.get("tanggal", "")).strip() == str(today.day))), None)
        row = row or (jadwal[min(today.day, len(jadwal)) - 1] if isinstance(jadwal[0], dict) else None)
        if not row:
            await reply(msg, "Jadwal tidak ditemukan untuk tanggal ini.")
            return
        waktu = [("imsak", "Imsak"), ("subuh", "Subuh"), ("terbit", "Terbit"), ("dhuha", "Dhuha"),
                 ("dzuhur", "Dzuhur"), ("ashar", "Ashar"), ("maghrib", "Maghrib"), ("isya", "Isya")]
        lokasi = f"{d.get('kabkota', '')}, {d.get('provinsi', '')}".strip(", ")
        lines = [f"{label}: {row.get(k, '-')}" for k, label in waktu]
        await reply(msg,
            f"🕌 Jadwal Sholat — {lokasi}\n{row.get('hari', '')}, {row.get('tanggal', '')} "
            f"{d.get('bulan_nama', '')} {d.get('tahun', '')}\n\n" + "\n".join(lines))
        return

    if kind == "komik":
        items = j.get("data") if isinstance(j.get("data"), list) else (j.get("results") or j.get("result") or [])
        if isinstance(items, dict):
            items = items.get("data") or items.get("list") or []
        items = [x for x in items if isinstance(x, dict) and (x.get("title") or x.get("name"))] if isinstance(items, list) else []
        if not items:
            await reply(msg, "Tidak ada komik ditemukan untuk judul itu.")
            return
        lines = []
        for x in items[:10]:
            judul = x.get("title") or x.get("name")
            link = x.get("link") or x.get("url") or x.get("href") or ""
            latest = x.get("latestChapter") or x.get("latest_chapter") or x.get("chapter") or ""
            baris = f"• {judul}" + (f" ({latest})" if latest else "")
            if link:
                baris += f"\n  {link}"
            lines.append(baris)
        await reply(msg, "📚 Hasil pencarian komik:\n\n" + "\n".join(lines),
                             link_preview_options=LinkPreviewOptions(is_disabled=True))
        return

    if kind == "gempa":
        e = j.get("earthquake") or j.get("gempa") or j.get("data") or j.get("result") or j
        if isinstance(e, list):
            e = e[0] if e else {}
        lines = flat_lines(e)[:25]
        await reply(msg, "🌋 Info Gempa\n" + "\n".join(lines) if lines else "Data tidak tersedia.")
        return

    urls = collect_urls(j)

    if kind == "profile":
        lines = flat_lines(j.get("data") or j.get("result") or j.get("profile") or j)[:40]
        pic = next((u for u, k, h in urls if k == "image" and re.search(r"avatar|photo|pp|profile", h + u, re.I)), None) \
            or next((u for u, k, h in urls if k == "image"), None)
        text = "\n".join(lines) or "Data tidak ditemukan."
        if pic:
            try:
                await msg.reply_photo(pic, caption=_kutip(text[:900]), parse_mode="HTML")
                if len(text) > 1000:
                    await reply(msg, text[1000:5000])
                return
            except Exception:
                pass
        for c in chunks(text):
            await reply(msg, c)
        return

    # default: kirim media dari link yang ditemukan di JSON
    if not urls:
        txt = json.dumps(j, ensure_ascii=False, indent=1)
        await reply(msg, txt[:3500])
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
        await reply(msg, ("Link lain:\n" if sent else "Hasil:\n") + extra,
                             link_preview_options=LinkPreviewOptions(is_disabled=True))


# ======================================================================
# Tampilan: tombol, menu, sambutan
# ======================================================================
def btn(text, cb=None, url=None, style=None):
    """Tombol inline. style: primary (biru), success (hijau), danger (merah)."""
    if not style:
        return InlineKeyboardButton(text, callback_data=cb, url=url)
    try:
        return InlineKeyboardButton(text, callback_data=cb, url=url, style=style)
    except TypeError:  # python-telegram-bot lama: kirim lewat api_kwargs
        return InlineKeyboardButton(text, callback_data=cb, url=url, api_kwargs={"style": style})


def back(to="menu"):
    return [btn("⬅️   KEMBALI", cb=to)]


def menu_utama(is_admin=False):
    # satu tombol per baris = tombol selebar layar (paling besar yang diizinkan Telegram)
    rows = [
        [btn("🧰   TOOLS", cb="tools", style="primary")],
        [btn("💰   SALDO SAYA", cb="saldo", style="success")],
        [btn("📖   CARA PAKAI", cb="bantuan", style="primary")],
    ]
    if is_admin:
        rows.append([btn("🛡   ADMIN PANEL", cb="adm:panel", style="primary")])
    rows.append([btn("📞   HUBUNGI ADMIN", url=f"https://t.me/{ADMIN_USERNAME}")])
    return InlineKeyboardMarkup(rows)


async def saldo_teks(uid, admin):
    if admin and ADMIN_GRATIS:
        return "tanpa batas (admin)"
    return str(await store.saldo(uid))


async def teks_menu(uid, admin):
    return f"💰 Saldo: {await saldo_teks(uid, admin)}\n\n👇 Silakan pilih menu:"


async def sisa_info(msg, uid, biaya):
    """Kabari sisa saldo setelah tool berhasil dipakai."""
    if not biaya:
        return
    try:
        await reply(msg, f"💰 Sisa saldo: {await store.saldo(uid)}")
    except Exception:
        pass


def welcome_text(name):
    st = html.escape(STORE_NAME)
    nm = html.escape(name)
    return (
        "<blockquote>"
        f"<b>👋 WELCOME TO {st}</b>\n\n"
        f"Halo, <b>{nm}</b>! Selamat datang di <b>{st}</b> 🛠️\n\n"
        "Terima kasih telah menghubungi kami.\n\n"
        f"✨ {st} menyediakan berbagai tools praktis dengan pelayanan terbaik.\n\n"
        "Silakan pilih menu atau ketik /menu untuk melihat daftar menu yang tersedia.\n\n"
        "📌 Tools • Saldo • Support\n\n"
        f"Terima kasih telah mempercayai {st}! ❤️"
        "</blockquote>"
    )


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
        load = await reply(msg, "▱▱▱▱▱  Memuat...")
        for frame in ("▰▱▱▱▱  Memuat...", "▰▰▰▱▱  Menyiapkan menu...", "▰▰▰▰▰  Siap! ✅"):
            await asyncio.sleep(0.5)
            await edit(load, frame)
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
            return await reply(msg, text, **kw)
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
        await reply(msg, text, parse_mode="HTML")


# ======================================================================
# LAGU PEMBUKA: diputar di awal /start supaya bot tidak sunyi
#   Sumber (urutan): lagu yang diunggah lewat Admin Panel > Lagu (disimpan di database),
#   lalu env LAGU_URL, lalu file lagu.mp3 di repo.
# ======================================================================
LAGU_URL = os.environ.get("LAGU_URL", "").strip()
LAGU_JUDUL = os.environ.get("LAGU_JUDUL") or "Breakbeat"
LAGU_ARTIS = os.environ.get("LAGU_ARTIS") or ""
_lagu_cache = {}


def _file_lagu():
    for fn in ("lagu.mp3", "lagu.m4a", "lagu.ogg", "lagu.wav"):
        p = os.path.join(_here, fn)
        if os.path.exists(p):
            return p
    return None


async def kirim_lagu(msg):
    """Putar lagu pembuka. Kembalikan True kalau terkirim."""
    try:
        d = await store.get_lagu()
    except Exception as e:
        log.info("baca lagu dari database gagal: %s", e)
        d = {}
    judul = d.get("title") or LAGU_JUDUL
    artis = d.get("performer") or LAGU_ARTIS
    cap = _kutip(f"🎧 {judul}" + (f"\n{artis}" if artis else ""))
    kw = {"title": judul, "performer": artis or None, "caption": cap, "parse_mode": "HTML"}
    try:
        if d.get("file_id"):
            try:
                await msg.reply_audio(d["file_id"], **kw)
            except Exception:
                if d.get("kind") != "document":
                    raise
                await msg.reply_document(d["file_id"], caption=cap, parse_mode="HTML")
            return True
        if LAGU_URL:
            await msg.reply_audio(LAGU_URL, **kw)
            return True
        p = _file_lagu()
        if p:
            if p in _lagu_cache:
                await msg.reply_audio(_lagu_cache[p], **kw)
            else:
                with open(p, "rb") as f:
                    m = await msg.reply_audio(f, **kw)
                if getattr(m, "audio", None):
                    _lagu_cache[p] = m.audio.file_id
            return True
    except Exception as e:
        log.warning("kirim lagu gagal: %s", e)
    return False


def kb_lagu():
    return InlineKeyboardMarkup([
        [btn("🎧   TES LAGU", cb="adm:lagu_tes", style="success")],
        [btn("🗑   HAPUS LAGU", cb="adm:lagu_hapus", style="danger")],
        [btn("❌   BATAL", cb="adm:panel", style="danger")],
    ])


async def lagu_menu(q, ctx):
    try:
        d = await store.get_lagu()
    except Exception:
        d = {}
    if d.get("file_id"):
        status = f"✅ Lagu aktif: {d.get('title') or 'tanpa judul'}"
    elif LAGU_URL or _file_lagu():
        status = "✅ Memakai lagu dari repo / LAGU_URL"
    else:
        status = "⚠️ Belum ada lagu."
    ctx.user_data["aksi"] = "lagu_isi"
    await edit(q, "🎵 Lagu Pembuka\n\n" + status + "\n\n"
               "Lagu ini diputar otomatis di awal /start supaya bot tidak sunyi.\n\n"
               "Untuk memasang atau mengganti: kirim file lagu (MP3) ke sini sebagai Audio/Music. "
               "Judul dan nama artis diambil dari tag MP3.",
               reply_markup=kb_lagu())


async def lagu_terima(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = update.message
    a = m.audio
    doc = m.document if (m.document and (m.document.mime_type or "").startswith("audio")) else None
    if not a and not doc:
        await reply(m, "⚠️ Itu bukan file audio. Kirim lagu (MP3) sebagai Audio/Music.",
                    reply_markup=kb_lagu())
        return
    ctx.user_data.pop("aksi", None)
    src = a or doc
    nama = os.path.splitext(getattr(src, "file_name", None) or "")[0]
    judul = (getattr(a, "title", None) if a else None) or nama or LAGU_JUDUL
    artis = (getattr(a, "performer", None) if a else None) or ""
    await store.set_lagu(src.file_id, judul, artis, "audio" if a else "document")
    kb = InlineKeyboardMarkup([
        [btn("🎧   TES LAGU", cb="adm:lagu_tes", style="success")],
        [btn("🛡   KEMBALI KE PANEL", cb="adm:panel", style="primary")],
    ])
    await reply(m, f"✅ Lagu disimpan\n\n🎧 {judul}" + (f"\n👤 {artis}" if artis else "")
                + "\n\nMulai sekarang lagu ini diputar di awal /start.", reply_markup=kb)


async def kirim_menu(msg, uid):
    adm = await store.is_admin(uid)
    await reply(msg, await teks_menu(uid, adm), reply_markup=menu_utama(adm))


# ======================================================================
# Perintah umum
# ======================================================================
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await animasi_memuat(update.message)
    await kirim_lagu(update.message)
    await kirim_sambutan(update)
    await kirim_menu(update.message, update.effective_user.id)


async def menu_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await kirim_menu(update.message, update.effective_user.id)


async def saldo_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    adm = await store.is_admin(uid)
    await reply(update.message, 
        f"💰 Saldo kamu: {await saldo_teks(uid, adm)}\n"
        f"Setiap pemakaian tool memakai {BIAYA_TOOL} saldo.\n"
        f"Isi saldo: hubungi @{ADMIN_USERNAME}")


async def id_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await reply(update.message, f"🆔 ID Telegram kamu: {update.effective_user.id}")


def bantuan_text(uid, admin):
    t = (
        "📖 Cara Pakai\n\n"
        "/start - menu utama\n/menu - tampilkan menu\n/saldo - cek saldo\n"
        "/tools - daftar tools\n/upload - unggah berkas, dapat link publik (maks 20 MB)\n"
        "/id - lihat ID Telegram kamu\n\n"
        f"Setiap tool memakai {BIAYA_TOOL} saldo. Kalau tool gagal, saldo dikembalikan otomatis.\n\n"
        "Contoh:\n/tiktok https://vt.tiktok.com/xxxx\n"
        "Tool dengan beberapa isian dipisah tanda |"
    )
    if admin:
        t += ("\n\n🛡 Perintah admin:\n/admin - panel admin\n/addsaldo ID JUMLAH\n"
              "/adduser ID [SALDO]\n/deluser ID\n/listuser")
        if uid == ADMIN_ID:
            t += "\n/addadmin ID\n/deladmin ID"
    return t


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    await reply(update.message, bantuan_text(uid, await store.is_admin(uid)))


def daftar_kategori(cat):
    rows = [f"{usage(k)}\n   ↳ {v['desc']}" for k, v in TOOLS.items() if v["cat"] == cat]
    if cat == "Tools":
        rows.append("/upload\n   ↳ Unggah berkas (gambar/video/audio/dokumen), dapat link publik (maks 20 MB)")
    return f"🧰 {cat}\n\n" + "\n".join(rows)


ICON = {"Generator": "🎨", "Downloader": "📥", "Stalker": "🔎", "Tools": "🧰",
        "AI": "🤖", "Islami": "🕌", "Info": "📰", "Hiburan": "🎉", "Komik": "📚"}


def kb_kategori(with_back=False):
    kb = [[btn(f"{ICON.get(c, '🧰')}   {c.upper()}", cb=f"cat:{c}", style="primary")] for c in CATS]
    if with_back:
        kb.append(back())
    return InlineKeyboardMarkup(kb)


async def tools_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await reply(update.message, "🧰 Pilih kategori tools:", reply_markup=kb_kategori())


# ======================================================================
# ADMIN PANEL
# ======================================================================
ADMIN_AKSI = {
    "saldo": ("➕ Tambah Saldo",
              "Kirim ID user dan jumlah saldo, satu user per baris.\n\nContoh:\n123456789 50\n987654321 10\n\n"
              "Jumlah negatif untuk mengurangi (contoh: 123456789 -5)."),
    "adduser": ("👤 Add User",
                "Kirim ID user yang mau dibuka aksesnya, boleh sekalian saldo awal. Satu user per baris.\n\n"
                "Contoh:\n123456789\n987654321 20"),
    "deluser": ("🗑 Delete User",
                "Kirim ID user yang mau diblokir, satu user per baris.\n\nContoh:\n123456789"),
    "addadmin": ("🛡 Add Admin",
                 "Kirim ID user yang mau dijadikan admin (khusus owner).\n\nContoh:\n123456789"),
    "deladmin": ("🚫 Hapus Admin",
                 "Kirim ID admin yang mau dicopot (khusus owner).\n\nContoh:\n123456789"),
}
OWNER_ONLY = {"addadmin", "deladmin"}


def panel_kb(owner):
    rows = [
        [btn("➕   TAMBAH SALDO", cb="adm:saldo", style="success")],
        [btn("👤   ADD USER", cb="adm:adduser", style="success")],
        [btn("🗑   DELETE USER", cb="adm:deluser", style="danger")],
        [btn("📋   DAFTAR USER", cb="adm:list", style="primary")],
        [btn("📣   PROMOSI", cb="adm:promo", style="success")],
        [btn("🎵   LAGU PEMBUKA", cb="adm:lagu", style="primary")],
    ]
    if owner:
        rows.append([btn("🛡   ADD ADMIN", cb="adm:addadmin", style="primary")])
        rows.append([btn("🚫   HAPUS ADMIN", cb="adm:deladmin", style="danger")])
    rows.append(back())
    return InlineKeyboardMarkup(rows)


async def panel_text():
    nu, na = await store.counts()
    ns = len(await store.b.smembers(K_SUBS))
    ng = len(await store.list_groups())
    t = (f"🛡 Admin Panel\n\n👥 User terdaftar: {nu}\n🛡 Admin tambahan: {na}\n"
         f"📣 Penerima promosi (sudah /start): {ns}\n👥 Grup terhubung: {ng}\n"
         f"💾 Penyimpanan: {store.b.name}")
    if isinstance(store.b, LocalStore) and os.environ.get("GITHUB_ACTIONS"):
        t += ("\n\n⚠️ Bot berjalan di GitHub Actions tanpa database. Data saldo dan user "
              "akan hilang saat bot restart. Pasang Upstash Redis (lihat README).")
    return t + "\n\nPilih aksi:"


async def daftar_user_text():
    rows = await store.list_users()
    if not rows:
        return "Belum ada user."
    lines = []
    for uid, nama, uname, sal, adm in rows:
        who = (nama or "-") + (f" @{uname}" if uname else "")
        lines.append(f"{'🛡' if adm else '👤'} {uid} | {who} | 💰 {sal}")
    teks = f"📋 Daftar User ({len(rows)})\n\n"
    out, total = [], len(teks)
    for ln in lines:
        if total + len(ln) > 3800:
            out.append(f"... dan {len(lines) - len(out)} user lainnya")
            break
        out.append(ln)
        total += len(ln) + 1
    return teks + "\n".join(out)


async def notif(ctx, uid, teks):
    try:
        await ctx.bot.send_message(uid, _kutip(teks), parse_mode="HTML")
    except Exception as e:
        log.info("notif ke %s gagal: %s", uid, e)


async def jalankan_aksi(ctx, aksi, uid, extra, owner):
    """Jalankan satu aksi admin, kembalikan teks hasil."""
    if uid <= 0:
        return f"⚠️ {uid}: ID tidak valid"
    try:
        if aksi in OWNER_ONLY and not owner:
            return "⛔ Aksi ini khusus owner."

        if aksi == "saldo":
            if not extra or not re.fullmatch(r"-?\d+", extra[0]):
                return f"⚠️ {uid}: jumlah saldo harus angka (contoh: {uid} 50)"
            n = int(extra[0])
            baru = await store.add_saldo(uid, n)
            cat = "" if await store.allowed(uid) else " (user belum di-add, belum bisa memakai bot)"
            if n > 0:
                await notif(ctx, uid, f"💰 Saldo kamu bertambah {n}. Saldo sekarang: {baru}")
            return f"✅ {uid}: saldo {n:+d} → sekarang {baru}{cat}"

        if aksi == "adduser":
            n = 0
            if extra:
                if not re.fullmatch(r"\d+", extra[0]):
                    return f"⚠️ {uid}: saldo awal harus angka positif"
                n = int(extra[0])
            sudah = await store.is_user(uid)
            await store.add_user(uid, n)
            pesan = "✅ Akses kamu sudah dibuka. Ketik /start untuk memulai."
            if n:
                pesan += f"\n💰 Saldo awal: {n}"
            await notif(ctx, uid, pesan)
            return (f"✅ {uid}: " + ("sudah terdaftar" if sudah else "ditambahkan")
                    + (f", saldo +{n}" if n else ""))

        if aksi == "deluser":
            if uid == ADMIN_ID:
                return f"⛔ {uid}: owner tidak bisa dihapus"
            if await store.is_admin(uid):
                return f"⚠️ {uid}: masih admin, copot dulu lewat Hapus Admin (owner)"
            if not await store.is_user(uid):
                return f"ℹ️ {uid}: memang belum terdaftar"
            await store.del_user(uid)
            return f"🗑 {uid}: diblokir, tidak bisa lagi memakai bot"

        if aksi == "addadmin":
            await store.add_admin(uid)
            await notif(ctx, uid, "🛡 Kamu sekarang admin bot. Ketik /admin untuk membuka panel.")
            return f"✅ {uid}: dijadikan admin"

        if aksi == "deladmin":
            if uid == ADMIN_ID:
                return f"⛔ {uid}: owner tidak bisa dicopot"
            if not await store.is_admin(uid):
                return f"ℹ️ {uid}: bukan admin"
            await store.del_admin(uid)
            return f"✅ {uid}: dicopot dari admin (tetap user biasa)"
    except Exception as e:
        log.error("aksi %s gagal: %s", aksi, e)
        return f"❌ {uid}: gagal diproses ({e})"
    return "⚠️ Aksi tidak dikenal"


async def admin_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Menerima balasan admin setelah menekan tombol di panel."""
    aksi = ctx.user_data.get("aksi")
    if not aksi:
        return
    uid = update.effective_user.id
    if not await store.is_admin(uid):
        ctx.user_data.pop("aksi", None)
        return
    ctx.user_data.pop("aksi", None)
    owner = uid == ADMIN_ID
    hasil = []
    baris = [l.strip() for l in (update.message.text or "").splitlines() if l.strip()]
    for line in baris[:30]:
        parts = line.split()
        if not re.fullmatch(r"\d+", parts[0]):
            hasil.append(f"⚠️ \"{line}\": ID harus angka")
            continue
        hasil.append(await jalankan_aksi(ctx, aksi, int(parts[0]), parts[1:], owner))
    if len(baris) > 30:
        hasil.append("ℹ️ Hanya 30 baris pertama yang diproses.")
    kb = InlineKeyboardMarkup([[btn("🛡   KEMBALI KE PANEL", cb="adm:panel", style="primary")]])
    await reply(update.message, "\n".join(hasil) or "Tidak ada data.", reply_markup=kb)


async def admin_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not await store.is_admin(uid):
        await reply(update.message, "⛔ Khusus admin.")
        return
    ctx.user_data.pop("aksi", None)
    await reply(update.message, await panel_text(), reply_markup=panel_kb(uid == ADMIN_ID))


def cmd_aksi(aksi, contoh):
    async def h(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        uid = update.effective_user.id
        if not await store.is_admin(uid):
            await reply(update.message, "⛔ Khusus admin.")
            return
        if not ctx.args or not re.fullmatch(r"\d+", ctx.args[0]):
            await reply(update.message, f"Contoh: {contoh}")
            return
        await reply(update.message, 
            await jalankan_aksi(ctx, aksi, int(ctx.args[0]), ctx.args[1:], uid == ADMIN_ID))
    return h


async def listuser_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await store.is_admin(update.effective_user.id):
        await reply(update.message, "⛔ Khusus admin.")
        return
    await reply(update.message, await daftar_user_text())


# ======================================================================
# PROMOSI (broadcast ke pengguna yang sudah /start)
# ======================================================================
PROMO_TARGET = {
    "semua": "📣 Semua (terdaftar dan belum terdaftar)",
    "terdaftar": "✅ Hanya user terdaftar",
    "belum": "🕓 Hanya yang belum terdaftar",
    "grup": "👥 Grup tempat bot jadi anggota",
}
_promo_jalan = False
_tasks = set()


async def penerima(target, kecuali):
    if target == "grup":
        return await store.list_groups()
    subs, reg = await store.kelompok(kecuali)
    if target == "terdaftar":
        ids = reg
    elif target == "belum":
        ids = subs - reg
    else:
        ids = subs | reg
    return sorted(int(i) for i in ids)


def promo_markup():
    return InlineKeyboardMarkup([[btn("📞   HUBUNGI ADMIN", url=f"https://t.me/{ADMIN_USERNAME}")]])


async def promo_menu(q, uid):
    subs, reg = await store.kelompok(uid)
    grup = await store.list_groups()
    teks = (
        "📣 Promosi\n\n"
        "Kirim satu pesan promosi (teks, foto, video, GIF, dokumen, atau forward) ke pengguna bot atau "
        "ke grup/channel tempat bot jadi anggota. Untuk user, hanya yang pernah menekan /start yang bisa menerima.\n\n"
        f"📣 Semua user: {len(subs | reg)}\n✅ Terdaftar: {len(reg)}\n🕓 Belum terdaftar: {len(subs - reg)}\n"
        f"👥 Grup: {len(grup)}\n\n"
        "Pilih target:")
    kb = InlineKeyboardMarkup([
        [btn("📣   SEMUA USER", cb="adm:pt:semua", style="success")],
        [btn("✅   USER TERDAFTAR", cb="adm:pt:terdaftar", style="primary")],
        [btn("🕓   BELUM TERDAFTAR", cb="adm:pt:belum", style="primary")],
        [btn("👥   GRUP", cb="adm:pt:grup", style="primary")],
        [btn("📌   LEPAS SEMATAN PROMOSI", cb="adm:promo_unpin", style="danger")],
        back("adm:panel"),
    ])
    await edit(q, teks, reply_markup=kb)


async def promo_terima(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Admin mengirim pesan promosi -> tampilkan preview dan minta konfirmasi."""
    m = update.message
    ctx.user_data.pop("aksi", None)
    target = ctx.user_data.get("promo_target", "semua")
    uid = update.effective_user.id
    kb_back = InlineKeyboardMarkup([back("adm:promo")])
    ids = await penerima(target, uid)
    if not ids:
        await reply(m, "ℹ️ Tidak ada penerima untuk target ini.", reply_markup=kb_back)
        return
    try:  # preview persis seperti yang akan diterima
        await ctx.bot.copy_message(chat_id=uid, from_chat_id=m.chat_id,
                                   message_id=m.message_id, reply_markup=promo_markup())
    except Exception as e:
        await reply(m, f"❌ Pesan ini tidak bisa dipromosikan ({e}). Coba jenis pesan lain.",
                    reply_markup=kb_back)
        return
    ctx.user_data["promo_msg"] = (m.chat_id, m.message_id)
    kb = InlineKeyboardMarkup([
        [btn("✅   KIRIM SEKARANG", cb="adm:promo_kirim", style="success")],
        [btn("📌   KIRIM + SEMATKAN", cb="adm:promo_pin", style="primary")],
        [btn("❌   BATAL", cb="adm:panel", style="danger")],
    ])
    await reply(m, f"📣 Promosi siap dikirim\n\nTarget: {PROMO_TARGET[target]}\n"
                   f"Penerima: {len(ids)} orang\n\nPreview ada di atas. Kirim sekarang?\n"
                   "📌 \"Sematkan\" juga menyematkannya di chat tiap penerima.",
                reply_markup=kb)


async def _kirim_satu(bot, uid, src, markup):
    """Kembalikan (status, message_id). status: ok | blok | gagal."""
    for _ in range(3):
        try:
            m = await bot.copy_message(chat_id=uid, from_chat_id=src[0], message_id=src[1],
                                       reply_markup=markup)
            return "ok", getattr(m, "message_id", None)
        except RetryAfter as e:
            ra = e.retry_after
            ra = ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)
            await asyncio.sleep(ra + 1)
        except Forbidden:
            return "blok", None
        except BadRequest as e:
            return ("blok" if "chat not found" in str(e).lower() else "gagal"), None
        except Exception as e:
            log.info("promosi ke %s gagal: %s", uid, e)
            return "gagal", None
    return "gagal", None


async def _sematkan(bot, uid, mid, lama):
    """Sematkan pesan promosi di chat penerima; sematan promosi sebelumnya dilepas."""
    try:
        if lama.get(str(uid)):
            try:
                await bot.unpin_chat_message(uid, message_id=int(lama[str(uid)]))
            except Exception:
                pass
        await bot.pin_chat_message(uid, mid, disable_notification=True)
        await store.set_pinned(uid, mid)
        return True
    except Exception as e:
        log.info("sematkan ke %s gagal: %s", uid, e)
        return False


async def kirim_promosi(bot, status, src, ids, label, sematkan=False):
    global _promo_jalan
    ok = blok = gagal = tersemat = 0
    total = len(ids)
    markup = promo_markup()
    try:
        lama = await store.get_pinned() if sematkan else {}
        for i, uid in enumerate(ids, 1):
            hasil, mid = await _kirim_satu(bot, uid, src, markup)
            if hasil == "ok":
                ok += 1
                if sematkan and mid and await _sematkan(bot, uid, mid, lama):
                    tersemat += 1
            elif hasil == "blok":
                blok += 1
                try:
                    if uid < 0:  # id grup/channel selalu negatif
                        await store.rem_group(uid)
                    else:
                        await store.rem_sub(uid)
                except Exception:
                    pass
            else:
                gagal += 1
            await asyncio.sleep(0.05)  # patuhi batas kecepatan Telegram
            if i % 25 == 0 and i != total:
                try:
                    await edit(status, f"🚀 Mengirim promosi... {i}/{total}\n✅ {ok}   🚫 {blok}   ❌ {gagal}")
                except Exception:
                    pass
    except Exception as e:
        log.error("promosi terhenti: %s", e)
    finally:
        _promo_jalan = False
    teks = (f"✅ Promosi selesai\n\nTarget: {label}\n📤 Terkirim: {ok}\n"
            f"🚫 Tidak bisa dikirim (memblokir bot / belum start): {blok}\n❌ Gagal lainnya: {gagal}")
    if sematkan:
        teks += f"\n📌 Tersemat: {tersemat}"
    try:
        await edit(status, teks, reply_markup=InlineKeyboardMarkup([back("adm:panel")]))
    except Exception as e:
        log.info("laporan promosi gagal ditampilkan: %s", e)


async def lepas_sematan(bot, status):
    """Lepas semua sematan promosi yang pernah dipasang bot."""
    global _promo_jalan
    ok = gagal = 0
    try:
        for uid, mid in list((await store.get_pinned()).items()):
            try:
                await bot.unpin_chat_message(int(uid), message_id=int(mid))
                ok += 1
            except Exception as e:
                gagal += 1
                log.info("lepas sematan %s gagal: %s", uid, e)
            try:
                await store.clear_pinned(uid)
            except Exception:
                pass
            await asyncio.sleep(0.05)
    except Exception as e:
        log.error("lepas sematan terhenti: %s", e)
    finally:
        _promo_jalan = False
    try:
        await edit(status, f"✅ Sematan promosi dilepas\n\n📌 Dilepas: {ok}\n❌ Gagal: {gagal}",
                   reply_markup=InlineKeyboardMarkup([back("adm:panel")]))
    except Exception as e:
        log.info("laporan lepas sematan gagal ditampilkan: %s", e)


def _jalankan(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def promo_mulai(q, ctx, sematkan=False):
    global _promo_jalan
    uid = q.from_user.id
    kb = InlineKeyboardMarkup([back("adm:panel")])
    src = ctx.user_data.pop("promo_msg", None)
    target = ctx.user_data.get("promo_target", "semua")
    if not src:
        await edit(q, "⚠️ Tidak ada pesan promosi. Ulangi dari menu Promosi.", reply_markup=kb)
        return
    if _promo_jalan:
        await edit(q, "⏳ Masih ada promosi yang sedang dikirim, tunggu sampai selesai.", reply_markup=kb)
        return
    ids = await penerima(target, uid)
    _promo_jalan = True
    await edit(q, f"🚀 Mengirim promosi ke {len(ids)} orang...")
    _jalankan(kirim_promosi(ctx.bot, q.message, src, ids, PROMO_TARGET.get(target, target), sematkan))


async def promo_lepas(q, ctx):
    global _promo_jalan
    kb = InlineKeyboardMarkup([back("adm:panel")])
    if _promo_jalan:
        await edit(q, "⏳ Masih ada proses promosi yang berjalan, tunggu sampai selesai.", reply_markup=kb)
        return
    _promo_jalan = True
    await edit(q, "⏳ Melepas sematan promosi...")
    _jalankan(lepas_sematan(ctx.bot, q.message))


async def pesan_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Pesan non-perintah dari admin yang sedang menunggu input (aksi panel / isi promosi)."""
    if update.message is None:
        return
    aksi = ctx.user_data.get("aksi")
    if aksi == "promo_isi":
        if await store.is_admin(update.effective_user.id):
            await promo_terima(update, ctx)
        else:
            ctx.user_data.pop("aksi", None)
    elif aksi == "lagu_isi":
        if await store.is_admin(update.effective_user.id):
            await lagu_terima(update, ctx)
        else:
            ctx.user_data.pop("aksi", None)
    elif aksi == "upload_tunggu":
        await upload_terima(update, ctx)
    elif aksi:
        await admin_input(update, ctx)


# ======================================================================
# Gerbang akses: hanya user terdaftar yang dilayani
# ======================================================================
_denied_last = {}


def _is_start(update):
    m = update.effective_message
    teks = (getattr(m, "text", None) or "").split()
    return bool(teks) and teks[0].split("@")[0] == "/start"


async def gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user is None:
        raise ApplicationHandlerStop
    uid = user.id
    try:
        ok = await store.allowed(uid)
    except Exception as e:
        log.error("database gangguan: %s", e)
        try:
            if update.callback_query:
                await update.callback_query.answer("⚠️ Database gangguan, coba lagi.", show_alert=True)
            elif update.effective_message:
                await reply(update.effective_message, "⚠️ Database sedang gangguan, coba lagi sebentar.")
        except Exception:
            pass
        raise ApplicationHandlerStop
    if ok:
        try:
            await store.touch(user)
            await store.add_sub(uid)
        except Exception as e:
            log.info("simpan info user gagal: %s", e)
        return
    # belum terdaftar: kalau dia menekan /start, catat sebagai penerima promosi
    if _is_start(update):
        try:
            await store.add_sub(uid)
        except Exception as e:
            log.info("catat penerima promosi gagal: %s", e)
    try:
        if update.callback_query:
            await update.callback_query.answer("⛔ Access Denied", show_alert=True)
        elif update.effective_message:
            now = time.monotonic()
            if now - _denied_last.get(uid, float("-inf")) > 30:  # jangan spam balasan
                _denied_last[uid] = now
                await reply(update.effective_message, 
                    "⛔ Access Denied\n\nKamu belum terdaftar di bot ini.\n"
                    "Kirim ID kamu ke admin supaya aksesnya dibuka:\n\n"
                    f"🆔 {uid}\n📞 @{ADMIN_USERNAME}")
    except Exception as e:
        log.info("balasan akses ditolak gagal: %s", e)
    raise ApplicationHandlerStop


# ======================================================================
# Tombol (callback)
# ======================================================================
async def tombol(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    data = q.data
    adm = await store.is_admin(uid)
    owner = uid == ADMIN_ID

    if data.startswith("adm:") and not adm:
        await q.answer("⛔ Khusus admin.", show_alert=True)
        return
    await q.answer()

    if data == "menu":
        ctx.user_data.pop("aksi", None)
        await edit(q, await teks_menu(uid, adm), reply_markup=menu_utama(adm))

    elif data == "saldo":
        await edit(q, 
            f"💰 Saldo kamu: {await saldo_teks(uid, adm)}\n"
            f"Setiap pemakaian tool memakai {BIAYA_TOOL} saldo.\n"
            f"Isi saldo: hubungi @{ADMIN_USERNAME}",
            reply_markup=InlineKeyboardMarkup([back()]))

    elif data == "bantuan":
        await edit(q, bantuan_text(uid, adm), reply_markup=InlineKeyboardMarkup([back()]))

    elif data == "tools":
        await edit(q, "🧰 Pilih kategori tools:", reply_markup=kb_kategori(True))

    elif data.startswith("cat:"):
        cat = data.split(":", 1)[1]
        await edit(q, daftar_kategori(cat)[:4000],
                                  reply_markup=InlineKeyboardMarkup([back("tools")]))

    elif data == "adm:panel":
        ctx.user_data.pop("aksi", None)
        ctx.user_data.pop("promo_msg", None)
        await edit(q, await panel_text(), reply_markup=panel_kb(owner))

    elif data == "adm:promo":
        ctx.user_data.pop("aksi", None)
        await promo_menu(q, uid)

    elif data.startswith("adm:pt:"):
        target = data.split(":", 2)[2]
        if target not in PROMO_TARGET:
            return
        ctx.user_data.update(aksi="promo_isi", promo_target=target)
        ctx.user_data.pop("promo_msg", None)
        await edit(q, f"📣 Promosi\n\nTarget: {PROMO_TARGET[target]}\n\n"
                      "Sekarang kirim (atau forward) pesan promosinya ke sini. Bisa teks, foto, video, "
                      "GIF, atau dokumen dengan caption. Satu pesan saja (album tidak didukung).",
                   reply_markup=InlineKeyboardMarkup([[btn("❌   BATAL", cb="adm:panel", style="danger")]]))

    elif data == "adm:promo_kirim":
        await promo_mulai(q, ctx)

    elif data == "adm:promo_pin":
        await promo_mulai(q, ctx, sematkan=True)

    elif data == "adm:promo_unpin":
        await promo_lepas(q, ctx)

    elif data == "adm:lagu":
        await lagu_menu(q, ctx)

    elif data == "adm:lagu_tes":
        if not await kirim_lagu(q.message):
            await reply(q.message, "⚠️ Belum ada lagu, atau lagu gagal diputar.")

    elif data == "adm:lagu_hapus":
        ctx.user_data.pop("aksi", None)
        await store.clear_lagu()
        await edit(q, "🗑 Lagu dari Admin Panel dihapus.",
                   reply_markup=InlineKeyboardMarkup([back("adm:panel")]))

    elif data == "adm:list":
        await edit(q, await daftar_user_text(),
                                  reply_markup=InlineKeyboardMarkup([back("adm:panel")]))

    elif data.startswith("adm:"):
        aksi = data[4:]
        if aksi not in ADMIN_AKSI:
            return
        if aksi in OWNER_ONLY and not owner:
            await reply(q.message, "⛔ Khusus owner.")
            return
        ctx.user_data["aksi"] = aksi
        judul, petunjuk = ADMIN_AKSI[aksi]
        await edit(q, 
            f"{judul}\n\n{petunjuk}\n\nKetik balasan sekarang.",
            reply_markup=InlineKeyboardMarkup([[btn("❌   BATAL", cb="adm:panel", style="danger")]]))


async def my_chat_member_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Catat grup/channel saat bot ditambahkan, dan lepas catatannya saat bot dikeluarkan/diblokir."""
    cmu = update.my_chat_member
    chat = cmu.chat
    if chat.type not in ("group", "supergroup", "channel"):
        return
    status = cmu.new_chat_member.status
    if status in ("member", "administrator"):
        try:
            await store.add_group(chat.id)
        except Exception as e:
            log.info("catat grup %s gagal: %s", chat.id, e)
    elif status in ("left", "kicked", "banned"):
        try:
            await store.rem_group(chat.id)
        except Exception as e:
            log.info("hapus catatan grup %s gagal: %s", chat.id, e)


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Error: %s", ctx.error)


def main():
    log.info("Penyimpanan data: %s", store.b.name)
    if isinstance(store.b, LocalStore) and os.environ.get("GITHUB_ACTIONS"):
        log.warning("Tanpa database: saldo & user hilang tiap bot restart. Pasang Upstash Redis.")
    app = ApplicationBuilder().token(TOKEN).concurrent_updates(True).build()
    app.add_handler(TypeHandler(Update, gate), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("saldo", saldo_cmd))
    app.add_handler(CommandHandler("id", id_cmd))
    app.add_handler(CommandHandler("tools", tools_cmd))
    app.add_handler(CommandHandler("upload", upload_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("addsaldo", cmd_aksi("saldo", "/addsaldo 123456789 50")))
    app.add_handler(CommandHandler("adduser", cmd_aksi("adduser", "/adduser 123456789 20")))
    app.add_handler(CommandHandler("deluser", cmd_aksi("deluser", "/deluser 123456789")))
    app.add_handler(CommandHandler("addadmin", cmd_aksi("addadmin", "/addadmin 123456789")))
    app.add_handler(CommandHandler("deladmin", cmd_aksi("deladmin", "/deladmin 123456789")))
    app.add_handler(CommandHandler("listuser", listuser_cmd))
    for name in TOOLS:
        app.add_handler(CommandHandler(name, tool_handler))
    app.add_handler(CallbackQueryHandler(tombol))
    app.add_handler(ChatMemberHandler(my_chat_member_update, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & ~filters.COMMAND, pesan_admin))
    app.add_error_handler(on_error)
    log.info("Bot berjalan...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
