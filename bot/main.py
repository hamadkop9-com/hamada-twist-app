from typing import Optional
import asyncio
import hmac
import json
import logging
import re
import time as _time
from datetime import datetime, timedelta, timezone
from html import escape

from telegram import (
    BotCommand,
    ChatMember,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    KeyboardButton,
    MenuButtonCommands,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    InlineQueryHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from config.settings import ADMIN_ID, ADMIN_PASSWORD, BOT_TOKEN
from bot.database import db as _db
from bot.database.db import (
    get_admin_accounts,
    get_admin_stats,
    get_all_user_ids,
    get_recent_users,
    get_twist_account,
    get_twist_session,
    init_db,
    logout_user_accounts,
    register_user,
)
from bot.handlers.login import (
    OTP,
    PHONE,
    cancel_login,
    receive_otp,
    receive_phone,
    start_login,
)
from bot.services.twist_api import (
    close_client,
    close_clients,
    execute_twist_task,
    get_balance,
    get_twist_history,
    get_twist_profile,
    probe_endpoint,
    get_twist_rewards,
    get_twist_tasks,
    redeem_twist_reward,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Optional helpers if defined elsewhere in the project
_fetch_consumptions_with_auto_refresh = getattr(_db, "fetch_consumptions_with_auto_refresh", None)
find_depleted_consumption_items = getattr(_db, "find_depleted_consumption_items", None)

TEMP_BAN_SECONDS = 30
AUTO_LOGOUT_SECONDS = 600
ADMIN_PASS_STATE = 11
BROADCAST_MSG = 10

FORCE_SUB_CHANNEL = "@hamadi011i"
FORCE_SUB_URL = "https://t.me/hamadi011i"

URL_PATTERN = re.compile(
    r"(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|\b[a-z0-9-]+\.(?:com|net|org|me|gg|xyz|info|biz|co|eg)\b(?:/\S*)?)",
    re.IGNORECASE,
)
PROFANITY_WORDS = {
    "شرموط", "متناك", "خول", "عرص", "معرص", "قحبه", "قحبة", "كلب", "حيوان", "يلعن",
    "كسختك", "كسمك", "كسم", "طيز", "زب", "احا", "يا ابن", "يا كلب", "يا حيوان",
}


_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_PROFANITY_PATTERN = re.compile(
    r"(?<!\w)(?:ال)?(?:"
    + "|".join(sorted((re.escape(w) for w in PROFANITY_WORDS), key=len, reverse=True))
    + r")(?!\w)",
    re.IGNORECASE,
)


def _row_get(row, key: str, default=None):
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key] if key in row.keys() else default
    except Exception:
        return default


def _ar_db_call(name: str, *args, default=None, **kwargs):
    fn = getattr(_db, name, None)
    if callable(fn):
        return fn(*args, **kwargs)
    return default


def _contains_profanity(text: str) -> bool:
    norm = re.sub(r"[^\w\s]+", " ", (text or "").lower())
    return bool(_PROFANITY_PATTERN.search(norm))


def _contains_link(text: str) -> bool:
    return bool(URL_PATTERN.search(text or ""))


async def moderate_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or user.is_bot:
        return
    if chat.type not in ("group", "supergroup"):
        return
    if msg.sender_chat and msg.sender_chat.id == chat.id:
        return

    content = (msg.text or msg.caption or "").strip()
    if not content:
        return

    has_link = _contains_link(content)
    has_bad_word = _contains_profanity(content)
    if not (has_link or has_bad_word):
        return

    try:
        admins = await context.bot.get_chat_administrators(chat.id)
        if any(getattr(a.user, "id", None) == user.id for a in admins):
            return
    except Exception:
        pass

    reason = "نشر رابط" if has_link else "السب أو الإساءة"
    try:
        await msg.delete()
    except Exception:
        logger.exception("Failed deleting offending message in chat %s", chat.id)

    until_dt = datetime.now(timezone.utc) + timedelta(seconds=TEMP_BAN_SECONDS)
    try:
        await context.bot.restrict_chat_member(
            chat_id=chat.id,
            user_id=user.id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=until_dt,
        )
    except Exception:
        logger.exception("Failed restricting user %s in chat %s", user.id, chat.id)

    mention = f"@{user.username}" if user.username else (user.first_name or "مستخدم")
    try:
        await context.bot.send_message(
            chat_id=chat.id,
            text=f"🚫 تم حذف رسالة {mention} بسبب ({reason}) وحظره مؤقتاً لمدة {TEMP_BAN_SECONDS} ثانية.",
        )
    except Exception:
        pass


def _force_sub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 الاشتراك في القناة", url=FORCE_SUB_URL)],
        [InlineKeyboardButton("✅ تحقق من الاشتراك", callback_data="check_force_sub")],
    ])


async def is_user_subscribed(bot, user_id: int) -> bool:
    if not FORCE_SUB_CHANNEL:
        return True
    try:
        member = await bot.get_chat_member(chat_id=FORCE_SUB_CHANNEL, user_id=user_id)
        status = getattr(member, "status", None)
        if status in {ChatMember.MEMBER, ChatMember.ADMINISTRATOR, ChatMember.OWNER}:
            return True
        if status == ChatMember.RESTRICTED and getattr(member, "is_member", False):
            return True
        return False
    except Exception:
        logger.exception("Failed checking channel subscription for user %s", user_id)
        return False


async def enforce_channel_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not FORCE_SUB_CHANNEL:
        return
    chat = update.effective_chat
    # Enforce in private chats only so group moderation keeps working
    if chat and chat.type != "private":
        return

    user = update.effective_user
    if not user or user.is_bot:
        return
    if ADMIN_ID and user.id == ADMIN_ID:
        return

    if update.callback_query and update.callback_query.data == "check_force_sub":
        query = update.callback_query
        if await is_user_subscribed(context.bot, user.id):
            await query.answer("✅ تم تأكيد اشتراكك في القناة!", show_alert=False)
            try:
                if query.message:
                    await query.message.delete()
            except Exception:
                pass
            context.user_data["_force_send_new"] = True
            try:
                await start(update, context)
            finally:
                context.user_data.pop("_force_send_new", None)
            raise ApplicationHandlerStop()
        await query.answer("⚠️ لم يتم رصد اشتراكك بعد. اشترك أولاً ثم اضغط تحقق.", show_alert=True)
        raise ApplicationHandlerStop()

    if await is_user_subscribed(context.bot, user.id):
        return

    msg_text = (
        "🔒 اشتراك القناة مطلوب\n\n"
        "لاستخدام البوت وتنفيذ المهام، يرجى الاشتراك في القناة أولاً ثم الضغط على تحقق من الاشتراك."
    )
    if update.callback_query:
        q = update.callback_query
        await q.answer("🔒 اشترك في القناة أولاً للمتابعة.", show_alert=True)
        if q.message:
            await q.message.reply_text(msg_text, reply_markup=_force_sub_keyboard())
    elif update.message:
        await update.message.reply_text(msg_text, reply_markup=_force_sub_keyboard())
    raise ApplicationHandlerStop()


async def send_animated_emoji(chat_id: int, bot, emoji: str = "🔥", effect_id: str | None = None, context=None):
    try:
        if context is not None and getattr(context, "user_data", None) is not None:
            old_id = context.user_data.get("last_emoji_msg_id")
            if old_id:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=old_id)
                except Exception:
                    pass
        kwargs = {}
        if effect_id:
            kwargs["message_effect_id"] = effect_id
        msg = await bot.send_message(chat_id=chat_id, text=emoji, **kwargs)
        if context is not None and getattr(context, "user_data", None) is not None and msg:
            context.user_data["last_emoji_msg_id"] = msg.message_id
    except Exception:
        pass


try:
    from bot.etisalat_core import (
        load_db as _et_load_db,
        save_db as _et_save_db,
        send_otp as _et_send_otp,
        verify_otp as _et_verify_otp,
        refresh_token as _et_refresh_token,
        get_consumption as _et_get_consumption,
        check_minutes_zero as _et_check_minutes_zero,
    )
    _ETISALAT_CORE_READY = True
except Exception:
    _ETISALAT_CORE_READY = False
    def _et_load_db(): return {}
    def _et_save_db(data): return None
    def _et_send_otp(msisdn): return (False, "etisalat_core غير متاح")
    def _et_verify_otp(msisdn, otp, cookies=None): return (False, "etisalat_core غير متاح")
    def _et_refresh_token(uid, force=False): return None
    def _et_get_consumption(uid): return "❌ وحدة اتصالات غير مفعلة."
    def _et_check_minutes_zero(uid): return (False, None, None)

ETISALAT_REPLY_MENU = ReplyKeyboardMarkup(
    [
        [KeyboardButton("📊 الاستهلاك والرصيد"), KeyboardButton("⚡ تبديل تلقائي للدقائق")],
        [KeyboardButton("🔑 تسجيل دخول"), KeyboardButton("🚪 تسجيل خروج")],
        [KeyboardButton("🎵 رجوع لتويست")],
    ],
    resize_keyboard=True,
    is_persistent=True,
)

def _et_run_sync(fn, *args, **kwargs):
    try:
        return True, fn(*args, **kwargs)
    except Exception as exc:
        return False, str(exc)

async def _et_call(fn, *args, **kwargs):
    return await asyncio.to_thread(_et_run_sync, fn, *args, **kwargs)

async def handle_etisalat_mode(update: Update, context: ContextTypes.DEFAULT_TYPE, txt: str) -> bool:
    if not update or not update.effective_user or not update.message:
        return False
    uid_int = int(update.effective_user.id)
    uid_str = str(uid_int)
    step = context.user_data.get("etisalat_step")

    if txt in ("🎵 رجوع لتويست", "/twist"):
        context.user_data["etisalat_mode"] = False
        context.user_data.pop("etisalat_step", None)
        context.user_data.pop("etisalat_pending_msisdn", None)
        context.user_data.pop("etisalat_pending_cookies", None)
        await update.message.reply_text("🎵 تم الرجوع إلى واجهة Twist.", reply_markup=main_menu())
        return True

    if txt == "📊 الاستهلاك والرصيد":
        context.user_data.pop("etisalat_step", None)
        ok_ref, tok = await _et_call(_et_refresh_token, uid_str, False)
        if not ok_ref or not tok:
            ok_ref, tok = await _et_call(_et_refresh_token, uid_str, True)
        # نحاول جلب الاستهلاك حتى لو refresh رجّع None لأن التوكن الحالي قد يكون صالحاً
        ok_cons, res = await _et_call(_et_get_consumption, uid_str)
        if not ok_cons:
            await update.message.reply_text(
                f"❌ تعذر جلب الاستهلاك:\n<code>{escape(str(res))}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=ETISALAT_REPLY_MENU,
            )
            return True
        if isinstance(res, str) and ("انتهت صلاحية الجلسة" in res or "انتهت الجلسة" in res or "401" in res or "403" in res) and not tok:
            await update.message.reply_text(
                "❌ انتهت الجلسة، أرسل رقمك 11 رقم لتسجيل الدخول مجدداً:",
                reply_markup=ETISALAT_REPLY_MENU,
            )
            context.user_data["etisalat_step"] = "wait_phone"
            return True
        try:
            await update.message.reply_text(str(res), parse_mode=ParseMode.HTML, reply_markup=ETISALAT_REPLY_MENU)
        except Exception:
            await update.message.reply_text(str(res), reply_markup=ETISALAT_REPLY_MENU)
        return True

    if txt == "⚡ تبديل تلقائي للدقائق":
        context.user_data.pop("etisalat_step", None)
        ok_db, db = await _et_call(_et_load_db)
        db = db if (ok_db and isinstance(db, dict)) else {}
        u_rec = db.get(uid_str) if isinstance(db.get(uid_str), dict) else {}
        if not u_rec.get("msisdn"):
            await update.message.reply_text("⚠️ اربط رقم اتصالات أولاً ثم فعّل الميزة.", reply_markup=ETISALAT_REPLY_MENU)
            return True
        cfg = u_rec.get("auto_minutes_redeem") if isinstance(u_rec.get("auto_minutes_redeem"), dict) else {}
        cur_enabled = bool(cfg.get("enabled", False))
        if not cur_enabled:
            cur_pkg = cfg.get("package_id") or "غير محدد"
            pkg_lines = []
            pkg_map = {}
            try:
                t_acc = get_twist_account(uid_int)
                t_sess = (
                    get_twist_session(uid_int, t_acc["id"])
                    if t_acc and _row_get(t_acc, "status") == "active"
                    else None
                )
                if t_sess:
                    rdata = await get_twist_rewards(uid_int, t_sess)
                    items = (rdata.get("items") or []) if isinstance(rdata, dict) else []
                    for idx, it in enumerate(items[:14], 1):
                        pid = str(it.get("id") or "").strip()
                        pname = str(it.get("name") or "باقة").replace("&e", "").strip()
                        pcost = int(it.get("cost") or 0)
                        if pid:
                            pkg_map[str(idx)] = pid
                            pkg_lines.append(f"{idx}. <b>{escape(pname)}</b> — <code>{pcost:,} Coins</code>")
            except Exception:
                logger.exception("Failed loading Twist rewards for auto-minutes menu uid=%s", uid_int)
            context.user_data["auto_pkg_by_num"] = pkg_map
            context.user_data["etisalat_step"] = "wait_auto_pkg"
            if pkg_lines:
                body_txt = (
                    "اختر <b>رقم الباقة</b> من القائمة لإرسالها واستبدالها تلقائياً عند وصول الدقائق إلى <code>2</code>:"
                    + "\n\n" + "\n".join(pkg_lines)
                )
            else:
                body_txt = "أرسل <b>Package ID</b> باقة Twist المطلوب استبدالها عند وصول الدقائق إلى <code>2</code>:"
            await update.message.reply_text(
                f"⚡ <b>تفعيل التبديل التلقائي للدقائق</b>\n"
                f"الباقة الحالية: <code>{escape(str(cur_pkg))}</code>\n━━━━━━━━━━━━━━\n{body_txt}",
                parse_mode=ParseMode.HTML,
                reply_markup=ETISALAT_REPLY_MENU,
            )
            return True
        cfg["enabled"] = False
        u_rec["auto_minutes_redeem"] = cfg
        db[uid_str] = u_rec
        await _et_call(_et_save_db, db)
        await update.message.reply_text("🔕 تم إيقاف التبديل التلقائي للدقائق.", reply_markup=ETISALAT_REPLY_MENU)
        return True

    if step == "wait_auto_pkg":
        raw_in = txt.strip().translate(_AR_DIGITS)
        pkg_map = context.user_data.pop("auto_pkg_by_num", None) or {}
        context.user_data.pop("etisalat_step", None)
        pkg_val = pkg_map.get(raw_in, txt.strip())
        if not pkg_val:
            await update.message.reply_text("⚠️ لم يتم إدخال Package ID صالح.", reply_markup=ETISALAT_REPLY_MENU)
            return True
        ok_db, db = await _et_call(_et_load_db)
        db = db if (ok_db and isinstance(db, dict)) else {}
        u_rec = db.get(uid_str) if isinstance(db.get(uid_str), dict) else {}
        cfg = u_rec.get("auto_minutes_redeem") if isinstance(u_rec.get("auto_minutes_redeem"), dict) else {}
        cfg["enabled"] = True
        cfg["package_id"] = pkg_val
        cfg.pop("last_depleted_sig", None)
        u_rec["auto_minutes_redeem"] = cfg
        db[uid_str] = u_rec
        await _et_call(_et_save_db, db)
        await update.message.reply_text(
            f"✅ تم تفعيل التبديل التلقائي للدقائق عند 2 دقيقة!\nالباقة: <code>{escape(pkg_val)}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=ETISALAT_REPLY_MENU,
        )
        return True

    if txt == "🔑 تسجيل دخول":
        for k in ("etisalat_step", "etisalat_pending_msisdn", "etisalat_pending_cookies", "auto_pkg_by_num"):
            context.user_data.pop(k, None)
        context.user_data["etisalat_step"] = "wait_phone"
        logger.info("Etisalat login triggered for uid=%s", uid_int)
        await update.message.reply_text(
            "🔑 <b>تسجيل دخول اتصالات</b>\nأرسل رقم الهاتف (مثال: <code>011xxxxxxxx</code>) لإرسال رمز التحقق:",
            parse_mode=ParseMode.HTML,
            reply_markup=ETISALAT_REPLY_MENU,
        )
        return True

    if txt == "🚪 تسجيل خروج":
        for k in ("etisalat_step", "etisalat_pending_msisdn", "etisalat_pending_cookies", "auto_pkg_by_num"):
            context.user_data.pop(k, None)
        ok_db, db = await _et_call(_et_load_db)
        if ok_db and isinstance(db, dict) and isinstance(db.get(uid_str), dict):
            db[uid_str].pop("access", None)
            db[uid_str].pop("refresh", None)
            db[uid_str].pop("cookies", None)
            db[uid_str].pop("_sdp_retried", None)
            db[uid_str].pop("sdp_1_seen", None)
            await _et_call(_et_save_db, db)
        await update.message.reply_text("👋 تم تسجيل الخروج من اتصالات.", reply_markup=ETISALAT_REPLY_MENU)
        return True

    if step == "wait_phone":
        p = re.sub(r"[\s+\-]", "", txt.strip().translate(_AR_DIGITS))
        if p.startswith("201") and len(p) == 12:
            p = p[1:]
        if p.isascii() and p.startswith("01") and len(p) == 11 and p.isdigit():
            await update.message.reply_text("⏳ جاري إرسال كود التحقق...", reply_markup=ETISALAT_REPLY_MENU)
            ok_otp, resp = await _et_call(_et_send_otp, p[1:])
            if ok_otp and isinstance(resp, tuple) and len(resp) == 2 and resp[0]:
                context.user_data["etisalat_step"] = "wait_otp"
                context.user_data["etisalat_pending_msisdn"] = p[1:]
                context.user_data["etisalat_pending_cookies"] = resp[1]
                await update.message.reply_text("📩 أرسل كود الـ SMS:", reply_markup=ETISALAT_REPLY_MENU)
            else:
                context.user_data.pop("etisalat_step", None)
                err_msg = resp[1] if isinstance(resp, tuple) and len(resp) == 2 else resp
                await update.message.reply_text(
                    f"❌ فشل:\n<code>{escape(str(err_msg))}</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=ETISALAT_REPLY_MENU,
                )
        else:
            await update.message.reply_text("⚠️ رقم غلط، ابعته تاني (11 رقم يبدأ بـ 01):", reply_markup=ETISALAT_REPLY_MENU)
        return True

    if step == "wait_otp":
        code = txt.strip().translate(_AR_DIGITS)
        msisdn = context.user_data.get("etisalat_pending_msisdn")
        cookies = context.user_data.get("etisalat_pending_cookies")
        if not msisdn:
            context.user_data.pop("etisalat_step", None)
            await update.message.reply_text(
                "⚠️ انتهت جلسة تسجيل الدخول. اضغط «🔑 تسجيل دخول» وأعد المحاولة.",
                reply_markup=ETISALAT_REPLY_MENU,
            )
            return True
        if not (code.isascii() and code.isdigit() and 4 <= len(code) <= 8):
            await update.message.reply_text("⚠️ الكود غير صالح، أرسل كود الـ SMS (أرقام فقط):", reply_markup=ETISALAT_REPLY_MENU)
            return True
        ok_v, res = await _et_call(_et_verify_otp, msisdn, code, cookies)
        context.user_data.pop("etisalat_step", None)
        context.user_data.pop("etisalat_pending_msisdn", None)
        context.user_data.pop("etisalat_pending_cookies", None)
        if ok_v and isinstance(res, tuple) and len(res) == 2 and res[0] and isinstance(res[1], dict):
            ok_db, db = await _et_call(_et_load_db)
            db = db if (ok_db and isinstance(db, dict)) else {}
            old = db.get(uid_str) if isinstance(db.get(uid_str), dict) else {}
            merged = {**old, "msisdn": msisdn, **res[1]}
            merged.pop("_sdp_retried", None)
            merged.pop("sdp_1_seen", None)
            merged.pop("needs_relogin", None)
            db[uid_str] = merged
            await _et_call(_et_save_db, db)
            await update.message.reply_text("✅ تم الدخول إلى اتصالات بنجاح!", reply_markup=ETISALAT_REPLY_MENU)
        else:
            err_msg = res[1] if isinstance(res, tuple) and len(res) == 2 else res
            await update.message.reply_text(
                f"❌ كود غلط:\n<code>{escape(str(err_msg))}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=ETISALAT_REPLY_MENU,
            )
        return True

    await update.message.reply_text("اختر من قائمة اتصالات أو اضغط «🎵 رجوع لتويست».", reply_markup=ETISALAT_REPLY_MENU)
    return True


def main_menu() -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton("📋 نسخ المعرّف"), KeyboardButton("🟢 تسجيل الدخول / ربط")],
        [KeyboardButton("📋 المهام"), KeyboardButton("⚡ تنفيذ المهام")],
        [KeyboardButton("🎧 بث الأغاني تلقائي")],
        [KeyboardButton("🎁 استبدال وحدات"), KeyboardButton("📊 ملفي")],
        [KeyboardButton("📖 المساعدة"), KeyboardButton("🧹 مسح")],
        [KeyboardButton("📱 اتصالات")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, is_persistent=True)


def progress_bar(progress, total, width=10) -> str:
    try:
        progress = max(0.0, float(progress))
        total = float(total)
        if total <= 0:
            return "⬜" * width + " 0.00%"
        ratio = min(progress / total, 1.0)
        filled = max(1, round(ratio * width)) if progress > 0 else 0
        return "🟩" * filled + "⬜" * (width - filled) + f" {ratio * 100:.2f}%"
    except (TypeError, ValueError):
        return "⬜" * width + " --%"


async def send_rich_message(target, html_text: str, reply_markup=None, is_edit: bool = False, effect_id: str | None = None):
    kwargs = {"parse_mode": ParseMode.HTML}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    elif not is_edit:
        kwargs["reply_markup"] = main_menu()
    if effect_id and not is_edit:
        kwargs["message_effect_id"] = effect_id
    try:
        if is_edit:
            await target.edit_message_text(text=html_text, **kwargs)
        else:
            await target.reply_text(text=html_text, **kwargs)
    except BadRequest as exc:
        if is_edit and "message is not modified" in str(exc).lower():
            return
        logger.exception("BadRequest sending HTML message")
        fallback = {}
        if "reply_markup" in kwargs:
            fallback["reply_markup"] = kwargs["reply_markup"]
        if is_edit:
            await target.edit_message_text(text=html_text, **fallback)
        else:
            await target.reply_text(text=html_text, **fallback)
    except Exception:
        logger.exception("Failed sending HTML message")
        fallback = {}
        if "reply_markup" in kwargs:
            fallback["reply_markup"] = kwargs["reply_markup"]
        if is_edit:
            await target.edit_message_text(text=html_text, **fallback)
        else:
            await target.reply_text(text=html_text, **fallback)


async def _auto_logout_callback(context: ContextTypes.DEFAULT_TYPE):
    return
    job = context.job
    if not job or not job.chat_id:
        return
    user_id = job.chat_id
    logged_out = logout_user_accounts(user_id)
    await close_client(user_id)
    if logged_out:
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "🔒 <b>تم تسجيل الخروج تلقائيًا</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n\n"
                    "مرّت 10 دقائق بدون نشاط، تم إغلاق جلستك حفاظًا على أمان حسابك."
                ),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            logger.exception("Failed sending auto-logout notice")


def schedule_auto_logout(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    return
    if context and getattr(context, "user_data", None) is not None:
        context.user_data["last_activity_ts"] = _time.time()
    if not context or not getattr(context, "job_queue", None):
        return
    job_name = f"auto_logout_{user_id}"
    for old_job in context.job_queue.get_jobs_by_name(job_name):
        old_job.schedule_removal()
    context.job_queue.run_once(
        _auto_logout_callback,
        when=AUTO_LOGOUT_SECONDS,
        chat_id=user_id,
        name=job_name,
    )


async def show_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    account = get_twist_account(user.id)
    phone = None
    balance_text = "0"
    tasks_text = "0/0"
    prog_bar = progress_bar(0, 0)

    if account and account["status"] == "active":
        phone = account["phone"]
        try:
            session = get_twist_session(user.id, account["id"])
            if session:
                balance = await get_balance(user.id, session)
                balance_text = f"{balance:,}"
                tasks_data = await get_twist_tasks(user.id, session)
                if isinstance(tasks_data, dict):
                    total_tasks = sum(len(tasks_data.get(c, [])) for c in ("new", "active", "completed"))
                    completed_tasks = len(tasks_data.get("completed", []))
                    tasks_text = f"{completed_tasks}/{total_tasks}"
                    prog_bar = progress_bar(completed_tasks, total_tasks)
        except Exception:
            logger.exception("Failed to fetch Twist dashboard")

    safe_name = escape(user.first_name or "مستخدم")
    if not phone:
        html_msg = (
            "📡 <b>مركز التحكم • Twist Music</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👋 أهلاً بك يا <b>{safe_name}</b>\n"
            "🔴 <b>الحالة:</b> غير مربوط\n\n"
            "💰 <b>الرصيد:</b> <code>0 Coins</code>\n"
            "⚡ <b>المهام:</b> <code>0/0</code>\n"
            f"📊 <b>التقدم:</b> <code>{escape(prog_bar)}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ اربط حسابك برقم الهاتف\n"
            "2️⃣ نفّذ المهام واكسب الكوينز\n"
            "3️⃣ استبدل الكوينز بالوحدات"
        )
    else:
        html_msg = (
            "🔥 <b>TWIST COINS • مركز التحكم</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👋 أهلاً بك يا <b>{safe_name}</b>\n"
            f"🟢 <b>الحساب مربوط:</b> <code>{escape(str(phone))}</code>\n\n"
            f"💰 <b>الرصيد:</b> <code>{escape(balance_text)} Coins</code>\n"
            f"⚡ <b>المهام:</b> <code>{escape(tasks_text)}</code>\n"
            f"📊 <b>التقدم:</b> <code>{escape(prog_bar)}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "⚡ اختر إجراءً من القائمة بالأسفل"
        )

    force_new = bool(context and getattr(context, "user_data", None) and context.user_data.get("_force_send_new"))
    chat = update.effective_chat
    if force_new and chat:
        await context.bot.send_message(
            chat_id=chat.id, text=html_msg, parse_mode=ParseMode.HTML, reply_markup=main_menu()
        )
    elif update.callback_query:
        try:
            await update.callback_query.edit_message_text(html_msg, parse_mode=ParseMode.HTML)
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            if chat:
                await context.bot.send_message(
                    chat_id=chat.id, text=html_msg, parse_mode=ParseMode.HTML, reply_markup=main_menu()
                )
        except Exception:
            if chat:
                await context.bot.send_message(
                    chat_id=chat.id, text=html_msg, parse_mode=ParseMode.HTML, reply_markup=main_menu()
                )
    elif update.message:
        await update.message.reply_text(html_msg, parse_mode=ParseMode.HTML, reply_markup=main_menu())


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if user:
        register_user(user.id, user.username or "", user.first_name or "")
        schedule_auto_logout(context, user.id)
    await show_dashboard(update, context)


async def show_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    account = get_twist_account(user.id)
    if not account or account["status"] != "active":
        msg = "🔴 اربط حساب Twist أولاً لعرض المهام."
    else:
        session = get_twist_session(user.id, account["id"])
        if not session:
            msg = "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول."
        else:
            try:
                tasks = await get_twist_tasks(user.id, session)
                lines = ["🚀 <b>مهام Twist</b>", "━━━━━━━━━━━━━━━━━━"]
                for category, title in (
                    ("new", "🆕 مهام جديدة"),
                    ("active", "⏳ مهام نشطة"),
                    ("completed", "✅ مهام مكتملة"),
                ):
                    items = tasks.get(category, []) if isinstance(tasks, dict) else []
                    lines.append(f"\n<b>{title} ({len(items)})</b>")
                    for item in items[:15]:
                        t_title = escape(str(item.get("title") or "مهمة"))
                        reward = escape(str(item.get("reward") or ""))
                        lines.append(f"• {t_title}" + (f" — 🎁 {reward}" if reward else ""))
                        if category == "active":
                            lines.append(f"  <code>{progress_bar(item.get('progress', 0), item.get('total', 0))}</code>")
                msg = "\n".join(lines)
            except Exception:
                logger.exception("Failed fetching Twist tasks")
                msg = "⚠️ تعذر تحميل المهام حاليًا."

    if query:
        try:
            await query.edit_message_text(msg, parse_mode=ParseMode.HTML)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    elif update.message:
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML, reply_markup=main_menu())


async def show_rewards(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    account = get_twist_account(user.id)
    if not account or account["status"] != "active":
        msg = "🔴 اربط حساب Twist أولاً لعرض المكافآت."
        if query:
            await query.edit_message_text(msg)
        elif update.message:
            await update.message.reply_text(msg, reply_markup=main_menu())
        return

    session = get_twist_session(user.id, account["id"])
    if not session:
        msg = "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول."
        if query:
            await query.edit_message_text(msg)
        elif update.message:
            await update.message.reply_text(msg, reply_markup=main_menu())
        return

    try:
        data = await get_twist_rewards(user.id, session)
        data = data if isinstance(data, dict) else {}
        bal = int(data.get("balance", 0) or 0)
        items = data.get("items", []) or []
        context.user_data["rewards_by_num"] = {}
        context.user_data["awaiting_reward_num"] = True

        lines = [
            "🎁 <b>الباقات والهدايا المتاحة</b>",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"💰 <b>رصيدك الحالي:</b> <code>{bal:,} Coins</code>",
            "━━━━━━━━━━━━━━━━━━━━━━",
        ]
        avail_count = 0
        for idx, it in enumerate(items[:14], 1):
            raw_name = str(it.get("name") or "باقة").replace("&e", "").strip()
            cost = int(it.get("cost") or 0)
            ok = bool(it.get("available", True)) and bool(it.get("can_afford", bal >= cost))
            pkg_id = str(it.get("id") or "").strip()
            if ok and pkg_id:
                avail_count += 1
                context.user_data["rewards_by_num"][str(idx)] = {
                    "id": pkg_id,
                    "name": raw_name,
                    "cost": cost,
                }
            lines.append(f"<b>{idx}.</b> {escape(raw_name)} — <code>{cost:,}</code> ({'✅ متاح' if ok else '❌ مغلق'})")

        lines.append("━━━━━━━━━━━━━━━━━━━━━━")
        lines.append(
            "🔄 أرسل <b>رقم الباقة</b> فقط للاستبدال (مثال: <code>1</code>)."
            if avail_count
            else "⚠️ لا توجد باقات متاحة لرصيدك الحالي."
        )
        await send_rich_message(query or update.message, "\n".join(lines), is_edit=bool(query))
    except Exception:
        logger.exception("Failed fetching rewards")
        err = "⚠️ تعذر تحميل المكافآت حاليًا."
        if query:
            await query.edit_message_text(err)
        elif update.message:
            await update.message.reply_text(err, reply_markup=main_menu())


async def show_profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    account = get_twist_account(user.id)
    if not account or account["status"] != "active":
        msg = "👤 <b>ملفك الشخصي</b>\n\n🔴 الحساب غير مربوط حاليًا. اضغط على <b>🟢 تسجيل الدخول / ربط</b>."
        await send_rich_message(query or update.message, msg, is_edit=bool(query))
        return

    phone = str(account["phone"] or "غير متاح")
    bal_val = "0"
    tasks_val = "0"
    try:
        session = get_twist_session(user.id, account["id"])
        if session:
            bal_val = f"{await get_balance(user.id, session):,}"
            tasks_data = await get_twist_tasks(user.id, session)
            if isinstance(tasks_data, dict):
                tasks_val = str(sum(len(tasks_data.get(c, [])) for c in ("new", "active", "completed")))
    except Exception:
        logger.exception("Failed fetching profile stats")

    msg = (
        "💎 <b>بيانات الحساب</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>المعرّف:</b> <code>{user.id}</code>\n"
        f"🔹 <b>الاسم:</b> <b>{escape(user.full_name or 'مستخدم')}</b>\n"
        f"📱 <b>الهاتف:</b> <code>{escape(phone)}</code>\n"
        f"💰 <b>الرصيد:</b> <code>{escape(bal_val)} Coins</code>\n"
        f"⚡ <b>إجمالي المهام:</b> <code>{escape(tasks_val)}</code>"
    )
    await send_rich_message(query or update.message, msg, is_edit=bool(query))


_stream_running_users: set[int] = set()
_stream_stop_flags: dict[int, bool] = {}


async def _fetch_stream_progress(user_id: int, session: dict, account_id: int):
    tasks_data = await get_twist_tasks(user_id, session, account_id=account_id)
    if not isinstance(tasks_data, dict):
        return None
    for cat in ("active", "new", "completed"):
        for t in tasks_data.get(cat) or []:
            if isinstance(t, dict) and str(t.get("id") or "").strip() == "STREAM_SONG":
                return t
    return None


async def _sleep_interruptible(user_id: int, seconds: int) -> bool:
    """Sleep in 1s slices; returns True if stop was requested."""
    for _ in range(max(0, int(seconds))):
        if _stream_stop_flags.get(user_id):
            return True
        await asyncio.sleep(1)
    return bool(_stream_stop_flags.get(user_id))


async def auto_stream_songs_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    if not user:
        return

    if user.id in _stream_running_users:
        msg = "⏳ بث الأغاني التلقائي شغّال بالفعل الآن. استخدم زر الإيقاف لإيقافه."
        if query:
            await query.answer(msg, show_alert=True)
        else:
            await update.message.reply_text(msg)
        return

    account = get_twist_account(user.id)
    if not account or account["status"] != "active":
        msg = "⚠️ لا يوجد حساب Twist نشط. سجّل الدخول أولاً."
        if query:
            await query.edit_message_text(msg)
        else:
            await update.message.reply_text(msg)
        return

    session = get_twist_session(user.id, account["id"])
    if not session:
        msg = "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول."
        if query:
            await query.edit_message_text(msg)
        else:
            await update.message.reply_text(msg)
        return

    stop_kb = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⛔ إيقاف بث الأغاني", callback_data="stop_auto_stream")]]
    )

    if query:
        status_msg = await query.edit_message_text(
            "🎧 <b>جاري فحص مهمة بث الأغاني (STREAM_SONG)...</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=stop_kb,
        )
    else:
        status_msg = await update.message.reply_text(
            "🎧 <b>جاري فحص مهمة بث الأغاني (STREAM_SONG)...</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=stop_kb,
        )

    _stream_running_users.add(user.id)
    _stream_stop_flags[user.id] = False
    target_milestone = 250
    delay_seconds = 15
    sent_requests = 0
    accepted = 0
    counted = 0
    failed = 0
    consecutive_failures = 0
    stalled_checks = 0
    stop_reason = ""
    start_progress = 0
    current_progress = 0
    deep_link = None

    try:
        stream_task = await _fetch_stream_progress(user.id, session, account["id"])
        if not stream_task:
            await status_msg.edit_text("⚠️ لم أجد مهمة <code>STREAM_SONG</code> في رد Twist.", parse_mode=ParseMode.HTML)
            return

        start_progress = int(stream_task.get("progress") or 0)
        current_progress = start_progress
        deep_link = stream_task.get("deepLink")
        if current_progress >= target_milestone:
            await status_msg.edit_text(
                f"✅ مهمة <b>بث الأغاني</b> وصلت بالفعل إلى <b>{current_progress}/{target_milestone}</b>!",
                parse_mode=ParseMode.HTML,
            )
            return

        while current_progress < target_milestone:
            if _stream_stop_flags.get(user.id):
                stop_reason = "تم الإيقاف يدوياً."
                break

            if sent_requests > 0:
                if await _sleep_interruptible(user.id, delay_seconds):
                    stop_reason = "تم الإيقاف يدوياً."
                    break

            sent_requests += 1
            res = await execute_twist_task(
                user.id, session, "STREAM_SONG", deep_link=deep_link, account_id=account["id"]
            )

            if isinstance(res, dict) and res.get("ok"):
                accepted += 1
                consecutive_failures = 0
                await asyncio.sleep(2)
                try:
                    updated_task = await _fetch_stream_progress(user.id, session, account["id"])
                    if updated_task:
                        new_prog = int(updated_task.get("progress") or 0)
                        if new_prog > current_progress:
                            counted += (new_prog - current_progress)
                            current_progress = new_prog
                            stalled_checks = 0
                        else:
                            stalled_checks += 1
                except Exception:
                    pass

                if stalled_checks >= 3:
                    stop_reason = (
                        "تم الإيقاف: 3 طلبات متتالية لم ترفع العداد "
                        "(قد يكون هناك حد يومي أو فاصل أطول في Twist)."
                    )
                    break
            else:
                failed += 1
                sc = (res or {}).get("status_code")
                err_msg = str((res or {}).get("message") or "تعذر إرسال الطلب")
                if sc in (401, 403):
                    stop_reason = f"انتهت الجلسة ({sc}): {escape(err_msg)}"
                    break
                if sc == 429:
                    ra_raw = (res or {}).get("retry_after")
                    wait_429 = 60
                    if ra_raw is not None:
                        try:
                            wait_429 = max(15, min(300, int(float(str(ra_raw).strip()))))
                        except (TypeError, ValueError):
                            wait_429 = 60
                    try:
                        await status_msg.edit_text(
                            "⏳ <b>حد الطلبات (429) — استراحة مؤقتة...</b>\n"
                            "━━━━━━━━━━━━━━━━━━\n"
                            f"📈 التقدم الحالي: <b>{current_progress}/{target_milestone}</b> (+{counted})\n"
                            f"🕒 سيستأنف البث تلقائياً بعد <b>{wait_429} ث</b>...",
                            parse_mode=ParseMode.HTML,
                            reply_markup=stop_kb,
                        )
                    except Exception:
                        pass
                    if await _sleep_interruptible(user.id, wait_429):
                        stop_reason = "تم الإيقاف يدوياً."
                        break
                    continue
                consecutive_failures += 1
                if consecutive_failures >= 3:
                    stop_reason = f"3 أخطاء متتالية — آخر خطأ: {escape(err_msg)}"
                    break

            try:
                await status_msg.edit_text(
                    "🎧 <b>جاري تنفيذ بث الأغاني تلقائياً...</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    f"📈 التقدم الحالي: <b>{current_progress}/{target_milestone}</b> (+{counted})\n"
                    f"⏱ الفاصل الحالي: <b>{delay_seconds} ث</b>\n"
                    f"📤 الطلبات: <b>{sent_requests}</b> | ✅ مقبول: <b>{accepted}</b> | ❌ فاشل: <b>{failed}</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=stop_kb,
                )
            except Exception:
                pass

        if not stop_reason and current_progress >= target_milestone:
            stop_reason = f"تم الوصول للهدف ({target_milestone}) بنجاح!"

        final_bal = None
        try:
            final_bal = await get_balance(user.id, session, account_id=account["id"])
        except Exception:
            pass

        lines = [
            "🎧 <b>تقرير بث الأغاني التلقائي</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"📌 السبب: {stop_reason or 'اكتملت الدورة.'}",
            f"📈 التقدم: <b>{start_progress} → {current_progress}</b> / {target_milestone} (+{counted})",
            f"📤 الطلبات: <b>{sent_requests}</b> | ✅ مقبول: <b>{accepted}</b> | ❌ فاشل: <b>{failed}</b>",
        ]
        if final_bal is not None:
            lines.append(f"💰 الرصيد الحالي: <b>{final_bal:,}</b> كوينز")

        await status_msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)
    except Exception as exc:
        logger.exception("auto_stream_songs_task failed")
        try:
            await status_msg.edit_text(f"❌ حدث خطأ أثناء بث الأغاني: <code>{escape(str(exc)[:200])}</code>", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    finally:
        _stream_running_users.discard(user.id)
        _stream_stop_flags.pop(user.id, None)


async def auto_execute_twist_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    if not user:
        return

    guard = context.application.bot_data.setdefault("task_execution_guard", asyncio.Lock())
    running = context.application.bot_data.setdefault("task_execution_running", set())

    async with guard:
        if user.id in running:
            txt = "⏳ جاري تنفيذ طلبات المهام بالفعل، انتظر لحظات."
            if query:
                await query.answer(txt, show_alert=True)
            else:
                await update.message.reply_text(txt, reply_markup=main_menu())
            return
        running.add(user.id)

    try:
        account = get_twist_account(user.id)
        if not account or account["status"] != "active":
            msg = "🔴 اربط حساب Twist أولاً."
            if query:
                await query.edit_message_text(msg)
            else:
                await update.message.reply_text(msg, reply_markup=main_menu())
            return

        session = get_twist_session(user.id, account["id"])
        if not session:
            msg = "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول."
            if query:
                await query.edit_message_text(msg)
            else:
                await update.message.reply_text(msg, reply_markup=main_menu())
            return

        if query:
            status_msg = await query.edit_message_text("⚡ <b>جاري فحص وتنفيذ المهام المتاحة...</b>", parse_mode=ParseMode.HTML)
        else:
            status_msg = await update.message.reply_text("⚡ <b>جاري فحص وتنفيذ المهام المتاحة...</b>", parse_mode=ParseMode.HTML)

        balance_before = await get_balance(user.id, session, account_id=account['id'])
        tasks_data = await get_twist_tasks(user.id, session, account_id=account['id'])
        raw_candidates = ((tasks_data.get("new") or []) + (tasks_data.get("active") or [])) if isinstance(tasks_data, dict) else []
        candidates = []
        seen_ids = set()
        for t in raw_candidates:
            if not isinstance(t, dict):
                continue
            tid = str(t.get("id") or "").strip()
            if not tid or tid in seen_ids or tid == "UPGRADE_TO_PREMIUM":
                continue
            seen_ids.add(tid)
            candidates.append(t)

        report = []
        total_requests = 0
        accepted_requests = 0
        failed_count = 0
        consecutive_failures = 0
        stopped_429 = False
        stopped_401 = False
        stopped_on_failure = False
        retry_after_value = None
        total_candidates = len(candidates)

        for idx, task in enumerate(candidates, 1):
            task_id = str(task.get("id") or "").strip()
            title = escape(str(task.get("title") or task_id))
            points_val = task.get("points") or task.get("reward") or task.get("coins") or ""
            pts_tag = f" (+{escape(str(points_val))} Coins)" if points_val else ""

            desc_str = f"{task.get('title') or ''} {task.get('description') or ''}"
            m_count = re.search(r"(\d+)\s*(?:أغاني|اغاني|أغنية|اغنية|مرات|مرة)", desc_str)
            if m_count and 1 <= int(m_count.group(1)) <= 10:
                repeat = int(m_count.group(1))
            elif task_id == "ARTIST_FAN_STREAMING":
                repeat = 5
            else:
                repeat = 1

            accepted = 0
            last_msg = ""
            for _ in range(repeat):
                if total_requests > 0:
                    await asyncio.sleep(2.5)
                total_requests += 1
                res = await execute_twist_task(user.id, session, task_id, deep_link=task.get("deepLink"), account_id=account["id"])
                if isinstance(res, dict) and res.get("ok"):
                    accepted += 1
                    accepted_requests += 1
                    consecutive_failures = 0
                    last_msg = "تم التنفيذ بنجاح"
                else:
                    msg_now = str((res or {}).get("message") or "تعذر إرسال الطلب")
                    failed_count += 1
                    last_msg = msg_now
                    status_code = (res or {}).get("status_code")
                    if status_code == 429:
                        stopped_429 = True
                        retry_after_value = (res or {}).get("retry_after")
                        break
                    if status_code == 401:
                        stopped_401 = True
                        stopped_on_failure = True
                        break
                    consecutive_failures += 1
                    if consecutive_failures >= 3:
                        stopped_on_failure = True
                    break

            icon = "✅" if accepted == repeat else ("⚠️" if accepted > 0 else "❌")
            report.append(f"{icon} <b>{title}</b>{pts_tag}: {accepted}/{repeat} — {escape(last_msg)}")

            # تحديث الرسالة مباشرة مع كل مهمة يتم تنفيذها
            try:
                live_lines = [
                    f"⚡ <b>جاري تنفيذ المهام... ({len(report)}/{total_candidates})</b>",
                    "━━━━━━━━━━━━━━━━━━",
                    *report[-20:],
                ]
                live_text = "\n".join(live_lines)[:4000]
                await status_msg.edit_text(live_text, parse_mode=ParseMode.HTML)
            except Exception:
                pass
            if stopped_429 or stopped_on_failure:
                break

        if (not stopped_429 and not stopped_401) and (not stopped_on_failure or accepted_requests > 0):
            await asyncio.sleep(1.0)
            try:
                balance_after = await get_balance(user.id, session, account_id=account['id'])
                diff = balance_after - balance_before
            except Exception:
                balance_after = balance_before
                diff = 0
        else:
            balance_after = balance_before
            diff = 0

        lines = [
            "⚡ <b>تقرير تنفيذ المهام</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"📨 الطلبات المقبولة: <b>{accepted_requests}/{total_requests}</b>",
            f"❌ المتعثرة: <b>{failed_count}</b>",
            f"💰 تغير الرصيد: <b>{diff:+,} Coins</b>",
            f"💎 الرصيد الحالي: <b>{balance_after:,} Coins</b>",
            "",
            *report[:25],
        ]
        if stopped_429:
            wait_text = (
                f" مدة الانتظار التي حددها الخادم: {escape(str(retry_after_value))}"
                if retry_after_value else ""
            )
            lines.append(
                "\n⏸️ تم الإيقاف بسبب حد الطلبات (429)." + wait_text
            )
        elif stopped_401:
            lines.append(
                "\n⛔ تم إيقاف الجولة بسبب انتهاء صلاحية الجلسة (401). أعد تسجيل الدخول."
            )
        elif stopped_on_failure:
            lines.append(
                "\n⛔ تم إيقاف الجولة بعد 3 محاولات فاشلة متتالية."
            )
            if any("access denied" in r.casefold() for r in report):
                lines.append(
                    "💡 لو ده رقم جديد: افتح تطبيق Twist Music وسجل دخول بنفس الرقم مرة واحدة، وبعدها ارجع شغّل المهام."
                )

        out_text = "\n".join(lines)
        if len(out_text) > 4000:
            out_text = out_text[:3990] + "\n..."
        if query:
            await query.edit_message_text(out_text, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(out_text, parse_mode=ParseMode.HTML, reply_markup=main_menu())
    except Exception as exc:
        logger.exception("Failed executing Twist tasks")
        err = f"⚠️ حدث خطأ أثناء تنفيذ المهام ({type(exc).__name__}): {escape(str(exc)[:180])}"
        if query:
            await query.edit_message_text(err, parse_mode=ParseMode.HTML)
        else:
            await update.message.reply_text(err, parse_mode=ParseMode.HTML, reply_markup=main_menu())
    finally:
        async with guard:
            running.discard(user.id)


# --- Admin Panel & Auto-Redeem Helpers ---

def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 تحديث الإحصائيات", callback_data="admin_refresh")],
        [InlineKeyboardButton("👥 عرض المستخدمين", callback_data="admin_users")],
        [
            InlineKeyboardButton("🟢 الحسابات النشطة", callback_data="admin_active"),
            InlineKeyboardButton("📱 الحسابات المرتبطة", callback_data="admin_linked"),
        ],
        [InlineKeyboardButton("📢 إذاعة جماعية", callback_data="admin_broadcast")],
        [InlineKeyboardButton("🤖 التبديل التلقائي", callback_data="admin_ar_menu")],
        [InlineKeyboardButton("🔎 تشخيص حسابي", callback_data="admin_diag")],
        [InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="admin_back")],
    ])


def _mask_admin_phone(phone) -> str:
    phone = str(phone or "").strip()
    if not phone:
        return "غير متوفر"
    if len(phone) <= 4:
        return "*" * len(phone)
    return "*" * (len(phone) - 4) + phone[-4:]


def _admin_accounts_message(rows, title: str) -> str:
    lines = [f"<b>{escape(title)}</b>", f"العدد المعروض: <b>{len(rows)}</b>", "━━━━━━━━━━━━━━━━━━"]
    if not rows:
        lines.append("لا توجد حسابات لعرضها.")
    for row in rows:
        name = escape(str(row["first_name"] or "مستخدم")[:40])
        account = escape(str(row["account_name"] or "حساب Twist")[:40])
        phone = escape(_mask_admin_phone(row["phone"]))
        uid = int(row["telegram_id"])
        status = "🟢 نشط" if row["status"] == "active" else "⚪ غير نشط"
        lines.append(f"👤 <b>{name}</b>\n📱 {account} — <code>{phone}</code>\n🆔 <code>{uid}</code> | {status}\n──────────────")
    return "\n".join(lines)


async def show_admin_panel(target, is_edit: bool = False):
    stats = get_admin_stats()
    msg = (
        "👑 <b>لوحة تحكم الأدمن • Hamada Twist</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 إجمالي المستخدمين: <b>{stats['total_users']}</b>\n"
        f"🟢 الحسابات النشطة: <b>{stats['active_accs']}</b>\n"
        f"📱 إجمالي الحسابات المرتبطة: <b>{stats['total_accs']}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await send_rich_message(target, msg, reply_markup=admin_keyboard(), is_edit=is_edit)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != ADMIN_ID or not ADMIN_PASSWORD:
        return ConversationHandler.END
    await update.message.reply_text(
        "🔐 <b>منطقة الإدارة المحمية</b>\n\nأرسل كلمة مرور الأدمن للدخول:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_admin_login")]
        ]),
    )
    return ADMIN_PASS_STATE


async def verify_admin_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    if not user or user.id != ADMIN_ID or not update.message or not chat:
        return ConversationHandler.END

    entered = (update.message.text or "").strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    if not ADMIN_PASSWORD or not hmac.compare_digest(entered, ADMIN_PASSWORD):
        await context.bot.send_message(
            chat_id=chat.id,
            text="❌ <b>كلمة المرور غير صحيحة!</b> حاول مرة أخرى:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_admin_login")]
            ]),
        )
        return ADMIN_PASS_STATE

    stats = get_admin_stats()
    msg = (
        "👑 <b>لوحة تحكم الأدمن • Hamada Twist</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 إجمالي المستخدمين: <b>{stats['total_users']}</b>\n"
        f"🟢 الحسابات النشطة: <b>{stats['active_accs']}</b>\n"
        f"📱 إجمالي الحسابات المرتبطة: <b>{stats['total_accs']}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━"
    )
    await context.bot.send_message(
        chat_id=chat.id,
        text=msg,
        parse_mode=ParseMode.HTML,
        reply_markup=admin_keyboard(),
    )
    return ConversationHandler.END


async def cancel_admin_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer("تم الإلغاء")
        await query.edit_message_text("🔒 تم إلغاء الدخول للوحة الإدارة.")
    return ConversationHandler.END


async def start_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user or query.from_user.id != ADMIN_ID:
        return ConversationHandler.END
    await query.answer("📢 وضع الإذاعة")
    await query.edit_message_text(
        "📢 <b>إرسال إذاعة جماعية</b>\n\nأرسل الآن نص الرسالة للجميع:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ إلغاء الإذاعة", callback_data="cancel_broadcast")]
        ]),
    )
    return BROADCAST_MSG


async def receive_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != ADMIN_ID or not update.message:
        return ConversationHandler.END

    msg_text = (update.message.text or "").strip()
    if not msg_text:
        await update.message.reply_text("⚠️ أرسل نص رسالة غير فارغ للإذاعة.")
        return BROADCAST_MSG

    user_ids = get_all_user_ids()
    status_msg = await update.message.reply_text(f"⏳ جاري الإرسال إلى {len(user_ids)} مستخدم...")

    sent = failed = blocked = 0
    broadcast_html = f"📢 <b>إشعار من الإدارة</b>\n━━━━━━━━━━━━━━━━━━\n\n{escape(msg_text)}"
    if len(broadcast_html) > 4096:
        broadcast_html = broadcast_html[:4090] + "..."

    for uid in user_ids:
        try:
            await context.bot.send_message(chat_id=uid, text=broadcast_html, parse_mode=ParseMode.HTML)
            sent += 1
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
            try:
                await context.bot.send_message(chat_id=uid, text=broadcast_html, parse_mode=ParseMode.HTML)
                sent += 1
            except Forbidden:
                blocked += 1
            except Exception:
                failed += 1
        except Forbidden:
            blocked += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)

    await status_msg.edit_text(
        f"✅ <b>انتهت الإذاعة!</b>\n\n📤 وصلت: <b>{sent}</b>\n🚫 حظروا: <b>{blocked}</b>\n❌ فشل: <b>{failed}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_keyboard(),
    )
    return ConversationHandler.END


async def cancel_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query and query.from_user and query.from_user.id == ADMIN_ID:
        await query.answer("تم الإلغاء")
        await show_admin_panel(query, is_edit=True)
    return ConversationHandler.END


async def _render_ar_menu(query):
    rows = _ar_db_call("get_auto_redeem_targets", only_enabled=False, default=[]) or []
    lines = ["<b>🤖 التبديل التلقائي</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    kb_rows = []
    if not rows:
        lines.append("لا يوجد مستهدفون مضافون حالياً.")
    else:
        for r in rows:
            uid = int(r["telegram_id"])
            pkg = escape(str(r["package_id"])[:28])
            enabled = bool(r["enabled"])
            lines.append(f"🆔 <code>{uid}</code> | {'🟢 مفعّل' if enabled else '🔴 متوقف'}\n📦 <code>{pkg}</code>\n──────────────")
            kb_rows.append([
                InlineKeyboardButton(f"{'⏸ إيقاف' if enabled else '▶️ تشغيل'} ({uid})", callback_data=f"admin_ar_tgl:{uid}"),
                InlineKeyboardButton(f"🗑 حذف ({uid})", callback_data=f"admin_ar_del:{uid}"),
            ])
    kb_rows.append([InlineKeyboardButton("➕ إضافة مستهدف", callback_data="admin_ar_add_pick_user")])
    kb_rows.append([InlineKeyboardButton("🔙 رجوع للوحة الإدارة", callback_data="admin_home")])
    await send_rich_message(query, "\n".join(lines), reply_markup=InlineKeyboardMarkup(kb_rows), is_edit=True)


async def _render_ar_pick_user(query):
    users = get_recent_users(20)
    lines = ["<b>➕ اختر المستخدم لإضافته للتبديل التلقائي</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
    kb_rows = [
        [InlineKeyboardButton(f"👤 {str(u['first_name'] or 'مستخدم')[:24]} ({u['user_id']})", callback_data=f"admin_ar_pick_pkg:{u['user_id']}")]
        for u in users
    ]
    kb_rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="admin_ar_menu")])
    await send_rich_message(query, "\n".join(lines), reply_markup=InlineKeyboardMarkup(kb_rows), is_edit=True)


async def _render_ar_pick_pkg(query, target_uid: int, context: ContextTypes.DEFAULT_TYPE | None = None):
    acc = get_twist_account(target_uid)
    sess = get_twist_session(target_uid, acc["id"]) if acc else None
    if not acc or acc["status"] != "active" or not sess:
        await query.answer("⚠️ حساب Twist غير نشط لهذا المستخدم.", show_alert=True)
        await _render_ar_pick_user(query)
        return
    try:
        data = await get_twist_rewards(target_uid, sess)
    except Exception:
        await query.answer("❌ تعذر جلب باقات Twist حالياً.", show_alert=True)
        await _render_ar_menu(query)
        return
    await query.answer("✨ جاري التحميل...")

    items = (data or {}).get("items") or []
    kb_rows = []
    prefix = f"admin_ar_save:{target_uid}:"
    pkg_map = context.application.bot_data.setdefault("ar_pkg_map", {}) if context and context.application else None
    for idx, it in enumerate(items[:12]):
        pkg_id = str(it.get("id") or "").strip()
        if not pkg_id:
            continue
        raw_name = str(it.get("name") or "باقة").replace("&e", "").strip()[:26]
        cost = int(it.get("cost") or 0)
        cb_data = f"{prefix}{pkg_id}"
        if len(cb_data.encode("utf-8")) > 64:
            if pkg_map is not None:
                token = f"k{idx}"
                pkg_map[f"{target_uid}:{token}"] = pkg_id
                cb_data = f"admin_ar_savek:{target_uid}:{token}"
            else:
                max_bytes = max(0, 64 - len(prefix.encode("utf-8")))
                cb_data = f"{prefix}{pkg_id[:max_bytes]}"
        kb_rows.append([InlineKeyboardButton(f"🎁 {raw_name} ({cost}c)", callback_data=cb_data)])
    kb_rows.append([InlineKeyboardButton("🔙 رجوع", callback_data="admin_ar_add_pick_user")])
    await send_rich_message(query, f"<b>🎁 اختر الباقة للمستخدم <code>{target_uid}</code></b>", reply_markup=InlineKeyboardMarkup(kb_rows), is_edit=True)


async def menu_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return

    data = query.data or ""
    if data.startswith("admin_") and (not query.from_user or query.from_user.id != ADMIN_ID):
        await query.answer("غير مصرح لك باستخدام لوحة الإدارة.", show_alert=True)
        return

    if not data.startswith("admin_ar_pick_pkg:"):
        await query.answer("✨ جاري التحميل...")
    if query.from_user:
        schedule_auto_logout(context, query.from_user.id)

    if data == "home":
        await show_dashboard(update, context)
    elif data == "profile":
        await show_profile(update, context)
    elif data in ("tasks", "tasks_view", "tasks_cancel"):
        await show_tasks(update, context)
    elif data == "tasks_execute":
        await auto_execute_twist_tasks(update, context)
    elif data == "auto_music_tasks":
        context.application.create_task(auto_stream_songs_task(update, context))
    elif data == "stop_auto_stream":
        _stream_stop_flags[query.from_user.id] = True
        await query.answer("⛔ جاري إيقاف بث الأغاني فوراً...", show_alert=False)
        try:
            await query.edit_message_reply_markup(
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⏳ جاري الإيقاف...", callback_data="stop_auto_stream")]]
                )
            )
        except Exception:
            pass
    elif data == "rewards":
        await show_rewards(update, context)
    elif data == "help":
        await send_rich_message(query, "📖 <b>الدليل</b>\n\n• <code>/start</code> — لوحة التحكم\n• <code>/help</code> — المساعدة\n• <code>/clear</code> — مسح المحادثة", is_edit=True)
    elif data == "manual_logout":
        uid = query.from_user.id
        logout_user_accounts(uid)
        await close_client(uid)
        await send_rich_message(query, "🔒 <b>تم تسجيل الخروج بنجاح.</b>", is_edit=True)
    elif data == "history":
        uid = query.from_user.id
        acc = get_twist_account(uid)
        sess = get_twist_session(uid, acc["id"]) if acc and acc["status"] == "active" else None
        if not sess:
            await query.edit_message_text("🔴 اربط حساب Twist أولاً.")
            return
        items = await get_twist_history(uid, sess)
        if not items:
            await query.edit_message_text("📜 لا توجد عمليات مسجلة حاليًا.")
        else:
            lines = ["📜 <b>آخر العمليات</b>", ""]
            for it in items[:10]:
                sign = "-" if it.get("direction") == "DEBIT" else "+"
                lines.append(f"• {escape(str(it.get('description') or 'عملية')[:25])}: <code>{sign}{it.get('amount', 0)}</code>")
            await query.edit_message_text("\n".join(lines), parse_mode=ParseMode.HTML)
    elif data.startswith("admin_"):
        if data in ("admin_home", "admin_refresh"):
            await show_admin_panel(query, is_edit=True)
        elif data == "admin_back":
            await show_dashboard(update, context)
        elif data == "admin_users":
            rows = get_recent_users(20)
            lines = ["<b>👥 آخر 20 مستخدم</b>", "━━━━━━━━━━━━━━━━━━━━━━"]
            for r in rows:
                lines.append(f"👤 <b>{escape(str(r['first_name'] or 'مستخدم')[:40])}</b> | <code>{r['user_id']}</code>")
            await send_rich_message(query, "\n".join(lines), reply_markup=admin_keyboard(), is_edit=True)
        elif data == "admin_active":
            await send_rich_message(query, _admin_accounts_message(get_admin_accounts(status="active", limit=20), "🟢 الحسابات النشطة"), reply_markup=admin_keyboard(), is_edit=True)
        elif data == "admin_linked":
            await send_rich_message(query, _admin_accounts_message(get_admin_accounts(limit=20), "📱 الحسابات المرتبطة"), reply_markup=admin_keyboard(), is_edit=True)
        elif data == "admin_diag":
            await cmd_profile(update, context)
        elif data == "admin_ar_menu":
            await _render_ar_menu(query)
        elif data == "admin_ar_add_pick_user":
            await _render_ar_pick_user(query)
        elif data.startswith("admin_ar_pick_pkg:"):
            try:
                target_uid = int(data.split(":", 1)[1])
            except (ValueError, IndexError):
                await query.answer("معرف مستخدم غير صالح.", show_alert=True)
                return
            await _render_ar_pick_pkg(query, target_uid, context=context)
        elif data.startswith("admin_ar_save:"):
            try:
                _, uid_s, pkg_id = data.split(":", 2)
                _ar_db_call("upsert_auto_redeem_target", telegram_id=int(uid_s), package_id=pkg_id, min_coins=100, cooldown_hours=6, enabled=True)
            except (ValueError, IndexError):
                logger.warning("Malformed admin_ar_save callback: %s", data)
            await _render_ar_menu(query)
        elif data.startswith("admin_ar_savek:"):
            try:
                _, uid_s, token = data.split(":", 2)
                pkg_id = context.application.bot_data.get("ar_pkg_map", {}).get(f"{uid_s}:{token}")
                if pkg_id:
                    _ar_db_call("upsert_auto_redeem_target", telegram_id=int(uid_s), package_id=pkg_id, min_coins=100, cooldown_hours=6, enabled=True)
            except (ValueError, IndexError):
                logger.warning("Malformed admin_ar_savek callback: %s", data)
            await _render_ar_menu(query)
        elif data.startswith("admin_ar_tgl:"):
            try:
                uid_i = int(data.split(":", 1)[1])
                rows = _ar_db_call("get_auto_redeem_targets", only_enabled=False, default=[]) or []
                cur = any(int(r["telegram_id"]) == uid_i and bool(r["enabled"]) for r in rows)
                _ar_db_call("set_auto_redeem_enabled", uid_i, not cur)
            except (ValueError, IndexError):
                logger.warning("Malformed admin_ar_tgl callback: %s", data)
            await _render_ar_menu(query)
        elif data.startswith("admin_ar_del:"):
            try:
                _ar_db_call("remove_auto_redeem_target", int(data.split(":", 1)[1]))
            except (ValueError, IndexError):
                logger.warning("Malformed admin_ar_del callback: %s", data)
            await _render_ar_menu(query)


async def clear_chat_messages(chat_id: int, current_msg_id: int, bot):
    for msg_id in range(current_msg_id, max(0, current_msg_id - 50), -1):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat and update.message:
        await clear_chat_messages(update.effective_chat.id, update.message.message_id, context.bot)
    context.user_data["_force_send_new"] = True
    try:
        await show_dashboard(update, context)
    finally:
        context.user_data.pop("_force_send_new", None)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_rich_message(
        update.message,
        "📖 <b>الدليل</b>\n\n• 🟢 تسجيل الدخول — ربط رقمك بكود OTP\n• 📋 المهام — عرض حالة المهام\n• ⚡ تنفيذ المهام — تنفيذ المهام المتاحة\n• 🎁 استبدال وحدات — تحويل الكوينز لوحدات",
    )


async def inline_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.inline_query
    if not query:
        return
    user = query.from_user
    acc = get_twist_account(user.id)
    bal_text = "غير مربوط"
    if acc and acc["status"] == "active":
        sess = get_twist_session(user.id, acc["id"])
        if sess:
            try:
                bal_text = f"{await get_balance(user.id, sess):,} Coins"
            except Exception:
                bal_text = "متاح"
    article = InlineQueryResultArticle(
        id="twist_card",
        title="🔥 بطاقة حسابي في Twist Coins",
        description=f"الرصيد الحالي: {bal_text}",
        input_message_content=InputTextMessageContent(
            message_text=f"🔥 <b>TWIST COINS</b>\n👤 <b>{escape(user.first_name or 'مستخدم')}</b>\n💰 الرصيد: <b>{escape(bal_text)}</b>",
            parse_mode=ParseMode.HTML,
        ),
    )
    await query.answer([article], cache_time=5, is_personal=True)


async def reply_keyboard_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    user = update.effective_user
    if not user or user.is_bot:
        return
    txt = update.message.text.strip()
    if context.user_data.get("etisalat_mode"):
        return await handle_etisalat_mode(update, context, txt)
    if txt == "📱 اتصالات":
        context.user_data["awaiting_reward_num"] = False
        context.user_data["etisalat_mode"] = True
        context.user_data.pop("etisalat_step", None)
        uid_str = str(user.id)
        ok_db, db = await _et_call(_et_load_db)
        u_data = (db or {}).get(uid_str) if (ok_db and isinstance(db, dict)) else {}
        if isinstance(u_data, dict) and u_data.get("msisdn"):
            ok_ref, tok = await _et_call(_et_refresh_token, uid_str, False)
            if ok_ref and tok:
                m_show = f"0{str(u_data['msisdn']).lstrip('0')}"
                await update.message.reply_text(
                    f"📱 <b>واجهة اتصالات</b>\nالرقم المتصل: <code>{escape(m_show)}</code>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=ETISALAT_REPLY_MENU,
                )
                return
        context.user_data["etisalat_step"] = "wait_phone"
        await update.message.reply_text(
            "📱 <b>واجهة اتصالات</b>\nأرسل رقمك 11 رقم (مثال: <code>01154217812</code>):",
            parse_mode=ParseMode.HTML,
            reply_markup=ETISALAT_REPLY_MENU,
        )
        return

    last_ts = context.user_data.get("last_activity_ts")
    if last_ts and (_time.time() - float(last_ts)) >= AUTO_LOGOUT_SECONDS:
        if logout_user_accounts(user.id):
            await close_client(user.id)
            context.user_data.pop("last_activity_ts", None)
            await update.message.reply_text("🔒 <b>تم تسجيل الخروج تلقائيًا</b> لعدم النشاط لمدة 10 دقائق.", parse_mode=ParseMode.HTML)
            return
    schedule_auto_logout(context, user.id)

    norm_txt = txt.translate(_AR_DIGITS)
    if norm_txt.isascii() and norm_txt.isdigit() and len(norm_txt) <= 3 and context.user_data.get("awaiting_reward_num"):
        context.user_data["awaiting_reward_num"] = False
        pkg_info = context.user_data.get("rewards_by_num", {}).get(norm_txt)
        if not pkg_info:
            await update.message.reply_text("⚠️ رقم الباقة غير متاح. افتح <b>🎁 استبدال وحدات</b> مجددًا.", parse_mode=ParseMode.HTML, reply_markup=main_menu())
            return
        acc = get_twist_account(user.id)
        sess = get_twist_session(user.id, acc["id"]) if acc and acc["status"] == "active" else None
        if not sess:
            await update.message.reply_text("🔴 اربط حساب Twist أولاً.", reply_markup=main_menu())
            return
        res = await redeem_twist_reward(user.id, sess, pkg_info["id"])
        if isinstance(res, dict) and res.get("ok"):
            try:
                new_bal = await get_balance(user.id, sess)
                bal_line = f"\n💰 رصيدك الحالي: <b>{new_bal:,} Coins</b>"
            except Exception:
                bal_line = ""
            await update.message.reply_text(f"🎉 تم الاستبدال بنجاح!{bal_line}", parse_mode=ParseMode.HTML, reply_markup=main_menu())
        else:
            await update.message.reply_text(f"❌ تعذر الاستبدال: {escape(str((res or {}).get('message') or 'خطأ'))}", parse_mode=ParseMode.HTML, reply_markup=main_menu())
        return

    if "نسخ المعرّف" in txt:
        context.user_data["awaiting_reward_num"] = False
        await update.message.reply_text(f"📋 المعرّف الخاص بك: <code>{user.id}</code>", parse_mode=ParseMode.HTML, reply_markup=main_menu())
    elif "تسجيل الدخول" in txt or "ربط" in txt:
        context.user_data["awaiting_reward_num"] = False
        return await start_login(update, context)
    elif "بث الأغاني تلقائي" in txt:
        context.user_data["awaiting_reward_num"] = False
        context.application.create_task(auto_stream_songs_task(update, context))
    elif "تنفيذ المهام" in txt:
        context.user_data["awaiting_reward_num"] = False
        await auto_execute_twist_tasks(update, context)
    elif "المهام" in txt:
        context.user_data["awaiting_reward_num"] = False
        await show_tasks(update, context)
    elif "استبدال وحدات" in txt or "وحدات" in txt:
        await show_rewards(update, context)
    elif "ملفي" in txt:
        context.user_data["awaiting_reward_num"] = False
        await show_profile(update, context)
    elif "المساعدة" in txt:
        context.user_data["awaiting_reward_num"] = False
        await help_command(update, context)
    elif "مسح" in txt:
        context.user_data["awaiting_reward_num"] = False
        await clear_command(update, context)


async def auto_redeem_job(context: ContextTypes.DEFAULT_TYPE):
    if callable(_fetch_consumptions_with_auto_refresh) and callable(find_depleted_consumption_items):
        targets = _ar_db_call("get_auto_redeem_targets", only_enabled=True, default=[]) or []
        for t in targets:
            try:
                tg_id = int(_row_get(t, "telegram_id", 0))
                pkg_id = str(_row_get(t, "package_id", "") or "").strip()
                min_coins = int(_row_get(t, "min_coins", 0) or 0)
                if not tg_id or not pkg_id or pkg_id == "DEFAULT_TWIST_PACKAGE_ID":
                    continue
                phone, cons = await _fetch_consumptions_with_auto_refresh(tg_id)
                if not phone or cons is None or not find_depleted_consumption_items(cons):
                    continue
                acc = get_twist_account(tg_id)
                sess = get_twist_session(tg_id, acc["id"]) if acc and acc["status"] == "active" else None
                if not sess:
                    continue
                coins = int(await get_balance(tg_id, sess))
                if coins < min_coins:
                    continue
                res = await redeem_twist_reward(tg_id, sess, pkg_id)
                if isinstance(res, dict) and res.get("ok"):
                    _ar_db_call("mark_auto_redeem_executed", tg_id)
                    if ADMIN_ID:
                        await context.bot.send_message(
                            chat_id=ADMIN_ID,
                            text=f"✅ تم التبديل التلقائي للمستخدم <code>{tg_id}</code> على الباقة <code>{escape(pkg_id)}</code>.",
                            parse_mode=ParseMode.HTML,
                        )
            except Exception:
                logger.exception("Auto-redeem job error for target %s", _row_get(t, "telegram_id"))

    ok_db, db = await _et_call(_et_load_db)
    if not ok_db or not isinstance(db, dict):
        return
    for uid_str, u_rec in list(db.items()):
        if not isinstance(u_rec, dict):
            continue
        cfg = u_rec.get("auto_minutes_redeem")
        if not isinstance(cfg, dict) or not cfg.get("enabled"):
            continue
        pkg_id = (cfg.get("package_id") or "").strip()
        if not pkg_id:
            continue
        try:
            tg_id = int(uid_str)
            ok_m, m_res = await _et_call(_et_check_minutes_zero, uid_str)
            if not ok_m or not isinstance(m_res, tuple) or len(m_res) != 3:
                continue
            depleted, lbl, sig = m_res
            if not depleted or not sig:
                continue
            if cfg.get("last_depleted_sig") == sig:
                continue
            acc = get_twist_account(tg_id)
            sess = get_twist_session(tg_id, acc["id"]) if acc and acc["status"] == "active" else None
            if not sess:
                continue
            res = await redeem_twist_reward(tg_id, sess, pkg_id, account_id=acc["id"])
            if isinstance(res, dict) and res.get("ok"):
                ok_db2, db2 = await _et_call(_et_load_db)
                if ok_db2 and isinstance(db2, dict) and isinstance(db2.get(uid_str), dict):
                    cfg2 = db2[uid_str].get("auto_minutes_redeem")
                    if isinstance(cfg2, dict):
                        cfg2["last_depleted_sig"] = sig
                        db2[uid_str]["auto_minutes_redeem"] = cfg2
                        await _et_call(_et_save_db, db2)
                await context.bot.send_message(
                    chat_id=tg_id,
                    text=(
                        f"⚡ وصل عدّاد الدقائق (<code>{escape(str(lbl))}</code>) إلى <b>2 دقيقة أو أقل</b> "
                        f"وتم استبدال باقة Twist <code>{escape(pkg_id)}</code> تلقائياً!"
                    ),
                    parse_mode=ParseMode.HTML,
                )
        except Exception:
            logger.exception("Etisalat auto-minutes redeem error for uid %s", uid_str)


async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    target = update.message or (update.callback_query.message if update.callback_query else None)
    if not user or not target:
        return
    acc = get_twist_account(user.id)
    sess = get_twist_session(user.id, acc["id"]) if acc and acc["status"] == "active" else None
    if not sess:
        await target.reply_text("🔴 اربط حساب Twist أولاً.", reply_markup=main_menu())
        return
    res = await get_twist_profile(user.id, sess, account_id=acc["id"])
    res = res if isinstance(res, dict) else {}
    body = str(res.get("data"))[:3000]
    await target.reply_text(
        f"🔎 register/getProfile\nHTTP {res.get('status')}\n\n<pre>{escape(body)}</pre>",
        parse_mode=ParseMode.HTML,
    )

async def cmd_probe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return
    if not ADMIN_ID or user.id != ADMIN_ID:
        await update.message.reply_text("⛔ هذا الأمر متاح للأدمن فقط.")
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        await update.message.reply_text(
            "الاستخدام:\n<code>/probe register/createProfile {}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu(),
        )
        return
    path = parts[1].strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-/]{3,120}", path):
        await update.message.reply_text("مسار غير صالح.")
        return
    payload = {}
    if len(parts) == 3 and parts[2].strip():
        try:
            payload = json.loads(parts[2])
        except Exception:
            await update.message.reply_text("الـ JSON مش صالح.")
            return
        if not isinstance(payload, dict):
            await update.message.reply_text("لازم يكون JSON object.")
            return
    acc = get_twist_account(user.id)
    sess = get_twist_session(user.id, acc["id"]) if acc and acc["status"] == "active" else None
    if not sess:
        await update.message.reply_text("🔴 اربط حساب Twist أولاً.", reply_markup=main_menu())
        return
    res = await probe_endpoint(user.id, sess, path, payload, account_id=acc["id"])
    res = res if isinstance(res, dict) else {}
    body = str(res.get("data"))[:3000]
    await update.message.reply_text(
        f"🧪 <code>{escape(path)}</code>\nHTTP {res.get('status')}\n\n<pre>{escape(body)}</pre>",
        parse_mode=ParseMode.HTML,
    )

async def _cancel_to_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("twist_phone", None)
    await start(update, context)
    return ConversationHandler.END

async def _on_post_shutdown(application: Application):
    try:
        await close_clients(application)
    except Exception:
        logger.exception("Error closing HTTP clients on shutdown")

async def _on_post_init(application: Application):
    await application.bot.set_my_commands([
        BotCommand("start", "🚀 البداية ولوحة التحكم"),
        BotCommand("menu", "📋 القائمة الرئيسية"),
        BotCommand("help", "💬 المساعدة والدعم"),
        BotCommand("clear", "🧹 مسح المحادثة"),
    ])
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    if application.job_queue:
        application.job_queue.run_repeating(auto_redeem_job, interval=300, first=15, name="auto_redeem_loop")


async def _global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled bot exception", exc_info=context.error)

def main():
    init_db()
    application = Application.builder().token(BOT_TOKEN).post_init(_on_post_init).post_shutdown(_on_post_shutdown).build()

    # Global guards (group moderation first, then channel subscription)
    application.add_handler(TypeHandler(Update, moderate_group_message), group=-2)
    application.add_handler(TypeHandler(Update, enforce_channel_subscription), group=-1)

    admin_conv = ConversationHandler(
        entry_points=[
            CommandHandler("admin", admin_command),
            CallbackQueryHandler(start_broadcast, pattern=r"^admin_broadcast$"),
        ],
        states={
            ADMIN_PASS_STATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, verify_admin_password)],
            BROADCAST_MSG: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_broadcast)],
        },
        fallbacks=[
            CallbackQueryHandler(cancel_admin_login, pattern=r"^cancel_admin_login$"),
            CallbackQueryHandler(cancel_broadcast, pattern=r"^cancel_broadcast$"),
            CommandHandler("start", _cancel_to_start),
            CommandHandler("menu", _cancel_to_start),
        ],
        allow_reentry=True,
    )

    login_conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.TEXT & ~filters.COMMAND & filters.Regex(r"^(?:🟢\s*)?(?:تسجيل الدخول|ربط)"), start_login),
            CallbackQueryHandler(start_login, pattern=r"^start_login$"),
        ],
        states={
            PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_phone)],
            OTP: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_otp)],
        },
        fallbacks=[
            CallbackQueryHandler(cancel_login, pattern=r"^cancel_login$"),
            CommandHandler("start", _cancel_to_start),
            CommandHandler("menu", _cancel_to_start),
        ],
        allow_reentry=True,
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("menu", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("profile", cmd_profile))
    application.add_handler(CommandHandler("probe", cmd_probe))
    application.add_handler(CommandHandler("clear", clear_command))
    application.add_handler(admin_conv)
    application.add_handler(login_conv)
    application.add_handler(CallbackQueryHandler(menu_handler))
    application.add_handler(InlineQueryHandler(inline_query_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, reply_keyboard_handler))

    application.add_error_handler(_global_error_handler)
    application.run_polling()


if __name__ == "__main__":
    main()
