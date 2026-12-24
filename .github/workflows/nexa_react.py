"""
Module: Nexa React (API NexaDev) - Hemat Limit
Endpoint: /api/rch
Env: NEXA_API_KEY
"""
import os
import re
import time
import aiohttp
from datetime import date
from telegram import Update
from telegram.ext import ContextTypes, CommandHandler

NEXA_API_KEY = os.environ.get("NEXA_API_KEY", "").strip()
NEXA_API_BASE = os.environ.get("NEXA_API_BASE", "https://api.nexadev.my.id").rstrip("/")

COOLDOWN_NEXA = 30
MAX_PER_USER_DAY = 10
_cooldown = {}
_daily_usage = {}


def _cooldown_ok(uid, sec=COOLDOWN_NEXA):
    now = time.monotonic()
    if now - _cooldown.get(uid, 0) < sec:
        return False
    _cooldown[uid] = now
    return True


def _daily_ok(uid):
    today = date.today()
    rec = _daily_usage.get(uid)
    if not rec or rec["date"] != today:
        _daily_usage[uid] = {"date": today, "count": 0}
        rec = _daily_usage[uid]
    if rec["count"] >= MAX_PER_USER_DAY:
        return False, 0
    rec["count"] += 1
    return True, MAX_PER_USER_DAY - rec["count"]


def _parse_link(link):
    m = re.search(r"channel/([A-Za-z0-9]+)/(\d+)", link or "")
    if not m:
        return None
    return {"channel_id": m.group(1), "message_id": m.group(2)}


async def react_channel(link: str, emoji: str):
    params = {"key": NEXA_API_KEY, "url": link, "reaction": emoji}
    async with aiohttp.ClientSession() as s:
        async with s.get(f"{NEXA_API_BASE}/api/rch", params=params,
                         timeout=aiohttp.ClientTimeout(total=60)) as r:
            try:
                return await r.json(content_type=None)
            except Exception:
                text = await r.text()
                return {"result": {"success": False, "message": f"Invalid response: {text[:150]}"}}


def _parse_result(data):
    if not isinstance(data, dict):
        return False, "Response tidak valid", None
    res = data.get("result") or {}
    success = bool(res.get("success"))
    message = res.get("message") or data.get("message") or "Tidak ada pesan"
    reset = None
    m = re.search(r"Reset:\s*(\d+:\d+:\d+)", str(message))
    if m:
        reset = m.group(1)
    return success, message, reset


async def cmd_react(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    uid = update.effective_user.id

    if not NEXA_API_KEY:
        await msg.reply_text("⚠️ NEXA_API_KEY belum diset di environment.")
        return

    if not _cooldown_ok(uid):
        await msg.reply_text(f"⏳ Tunggu {COOLDOWN_NEXA} detik sebelum pakai lagi (biar limit awet).")
        return

    if len(ctx.args) < 2:
        await msg.reply_text(
            "❌ Format: `/react <link> <emoji>`\n"
            "Contoh: `/react https://whatsapp.com/channel/XXX/123 🔥`",
            parse_mode="Markdown"
        )
        return

    link = ctx.args[0]
    emoji = ctx.args[1]

    if not _parse_link(link):
        await msg.reply_text(
            "❌ Link salah! Harus ada ID channel + ID pesan.\n"
            "Contoh: `.../channel/XXXXXXXXXX/3959`",
            parse_mode="Markdown"
        )
        return

    allowed, sisa = _daily_ok(uid)
    if not allowed:
        await msg.reply_text(f"🚫 Kuota harian kamu habis ({MAX_PER_USER_DAY}/hari).\nCoba lagi besok ya!")
        return

    progress = await msg.reply_text("⏳ Memproses reaction...")

    try:
        data = await react_channel(link, emoji)
        success, message, reset = _parse_result(data)

        if success:
            rt = data.get("response_time", "-")
            await progress.edit_text(
                f"✅ REACTION BERHASIL!\n\n"
                f"📎 Link: {link}\n"
                f"🔥 Emoji: {emoji}\n"
                f"⚡ Response: {rt}\n"
                f"📊 Sisa kuota hari ini: {sisa}/{MAX_PER_USER_DAY}",
                parse_mode="Markdown"
            )
        elif reset:
            _daily_usage[uid]["count"] -= 1
            await progress.edit_text(
                f"⏰ LIMIT GLOBAL HABIS!\n\n"
                f"📊 {message}\n\n"
                f"Tunggu {reset} lagi, atau top up limit di dashboard Nexa API.",
                parse_mode="Markdown"
            )
        else:
            _daily_usage[uid]["count"] -= 1
            await progress.edit_text(f"❌ GAGAL!\n\n{message}", parse_mode="Markdown")
    except Exception as e:
        _daily_usage[uid]["count"] -= 1
        await progress.edit_text(f"⚠️ ERROR!\n\n{e}", parse_mode="Markdown")


async def cmd_nexastatus(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    uid = update.effective_user.id
    today = date.today()
    rec = _daily_usage.get(uid)
    used = rec["count"] if rec and rec["date"] == today else 0
    sisa = MAX_PER_USER_DAY - used
    masked = (NEXA_API_KEY[:5] + "***" + NEXA_API_KEY[-3:]) if len(NEXA_API_KEY) > 8 else "***"
    await msg.reply_text(
        f"👑 NEXA API STATUS\n\n"
        f"🌐 Base: {NEXA_API_BASE}\n"
        f"🔑 Key: {masked}\n"
        f"⏱ Cooldown: {COOLDOWN_NEXA} detik\n"
        f"📊 Kuota kamu hari ini: {used}/{MAX_PER_USER_DAY} (sisa {sisa})",
        parse_mode="Markdown"
    )


def register(app):
    app.add_handler(CommandHandler("react", cmd_react))
    app.add_handler(CommandHandler("nexastatus", cmd_nexastatus))
    print("[NEXA REACT] Module loaded: /react, /nexastatus (hemat limit)")
