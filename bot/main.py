import asyncio
import json
from pathlib import Path
import logging
import re
from datetime import datetime, timedelta, timezone
from html import escape

from telegram import ChatPermissions, ChatMember, Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, BotCommand, MenuButtonCommands, CopyTextButton, InlineQueryResultArticle, InputTextMessageContent
from telegram.constants import ParseMode
from telegram.ext import (
    TypeHandler,
    ApplicationHandlerStop,
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ConversationHandler,
    MessageHandler,
    ContextTypes,
    filters,
    InlineQueryHandler,
)

from config.settings import BOT_TOKEN, ADMIN_ID, ADMIN_PASSWORD
from bot.database.db import (
    init_db,
    register_user,
    get_twist_account,
    get_twist_session,
    logout_user_accounts,
    get_admin_stats,
    get_all_user_ids,
    get_recent_users,
    get_admin_accounts,
    cleanup_inactive_accounts,
)
from bot.services.twist_api import get_balance, get_twist_tasks, get_twist_rewards, build_task_plan, redeem_twist_reward, close_client, close_clients, get_twist_history, execute_twist_task

from bot.handlers.login import (
    start_login,
    receive_phone,
    receive_otp,
    cancel_login,
    PHONE,
    OTP,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

TEMP_BAN_SECONDS = 30
URL_PATTERN = re.compile(
    r"(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|\b[a-z0-9-]+\.(?:com|net|org|me|gg|xyz|info|biz|co|eg)\b(?:/\S*)?)",
    re.IGNORECASE,
)
PROFANITY_WORDS = {
    "شرموط", "متناك", "خول", "عرص", "معرص", "قحبه", "قحبة", "كلب", "حيوان", "يلعن",
    "كسختك", "كسمك", "كسم", "طيز", "زب", "احا", "يا ابن", "يا كلب", "يا حيوان",
}


def _contains_profanity(text: str) -> bool:
    norm = re.sub(r"[\W_]+", " ", (text or "").lower())
    for word in PROFANITY_WORDS:
        if word in norm or word in (text or "").lower():
            return True
    return False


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


FORCE_SUB_CHANNEL = "@hamadi011i"
FORCE_SUB_URL = "https://t.me/hamadi011i"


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
        if status in {
            ChatMember.MEMBER,
            ChatMember.ADMINISTRATOR,
            ChatMember.OWNER,
        }:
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
    user = update.effective_user
    if not user or user.is_bot:
        return

    if update.callback_query and update.callback_query.data == "check_force_sub":
        query = update.callback_query
        subscribed = await is_user_subscribed(context.bot, user.id)
        if subscribed:
            await query.answer("✅ تم تأكيد اشتراكك في القناة!", show_alert=False)
            try:
                await query.message.delete()
            except Exception:
                pass
            await start(update, context)
            raise ApplicationHandlerStop()
        else:
            await query.answer("⚠️ لم يتم رصد اشتراكك بعد. اشترك أولاً ثم اضغط تحقق.", show_alert=True)
            raise ApplicationHandlerStop()

    if await is_user_subscribed(context.bot, user.id):
        return

    msg_text = (
        "🔒 اشتراك القناة مطلوب\n\n"
        "لاستخدام البوت وتنفيذ المهام، يرجى الاشتراك في القناة أولاً ثم الضغط على تحققت من الاشتراك."
    )
    if update.callback_query:
        q = update.callback_query
        await q.answer("🔒 اشترك في القناة أولاً للمتابعة.", show_alert=True)
        try:
            await q.message.reply_text(
                msg_text,
                reply_markup=_force_sub_keyboard(),
            )
        except Exception:
            pass
    elif update.message:
        await update.message.reply_text(
            msg_text,
            reply_markup=_force_sub_keyboard(),
        )
    raise ApplicationHandlerStop()


async def send_rich_message(target, markdown_text: str, reply_markup=None, is_edit: bool = False, effect_id: str | None = None):
    kwargs = {"parse_mode": ParseMode.HTML}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    elif not is_edit:
        kwargs["reply_markup"] = main_menu()
    if effect_id and not is_edit:
        kwargs["message_effect_id"] = effect_id
    try:
        if is_edit:
            await target.edit_message_text(text=markdown_text, **kwargs)
        else:
            await target.reply_text(text=markdown_text, **kwargs)
    except Exception:
        logger.exception("Failed sending HTML rich message")
        fallback_kwargs = {}
        if "reply_markup" in kwargs:
            fallback_kwargs["reply_markup"] = kwargs["reply_markup"]
        if is_edit:
            await target.edit_message_text(text=markdown_text, **fallback_kwargs)
        else:
            await target.reply_text(text=markdown_text, **fallback_kwargs)


def format_table(headers, rows):
    col_widths = [max(len(str(h)), max((len(str(r[i])) for r in rows), default=0)) + 2 for i, h in enumerate(headers)]
    sep_top = "┌" + "┬".join("─" * w for w in col_widths) + "┐"
    sep_mid = "├" + "┼".join("─" * w for w in col_widths) + "┤"
    sep_bot = "└" + "┴".join("─" * w for w in col_widths) + "┘"
    head_line = "│" + "│".join(f" {str(h):<{col_widths[i]-2}} " for i, h in enumerate(headers)) + "│"
    body_lines = [
        "│" + "│".join(f" {str(r[i]):<{col_widths[i]-2}} " for i in range(len(headers))) + "│"
        for r in rows
    ]
    return "\n".join([sep_top, head_line, sep_mid, *body_lines, sep_bot])


AUTO_LOGOUT_SECONDS = 600


async def _auto_logout_callback(context: ContextTypes.DEFAULT_TYPE):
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
                reply_markup=None,
            )
        except Exception:
            logger.exception("Failed sending auto-logout notice")


import time as _time

def schedule_auto_logout(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    if context is not None and getattr(context, "user_data", None) is not None:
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


async def send_animated_emoji(chat_id: int, bot, emoji: str = "🔥", effect_id: str | None = None, context=None):
    try:
        if context is not None:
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
        if context is not None and msg:
            context.user_data["last_emoji_msg_id"] = msg.message_id
    except Exception:
        pass


async def react_to_message(update: Update, emoji: str = "🔥"):
    try:
        if update.message:
            await update.message.set_reaction(emoji)
    except Exception:
        pass


def progress_bar(progress, total, width=10):
    try:
        progress = max(0.0, float(progress))
        total = float(total)
        if total <= 0:
            return "⬜" * width + " 0.00%"

        ratio = min(progress / total, 1.0)
        filled = max(1, round(ratio * width)) if progress > 0 else 0
        percent = ratio * 100

        return (
            "🟩" * filled
            + "⬜" * (width - filled)
            + f" {percent:.2f}%"
        )
    except (TypeError, ValueError):
        return "⬜" * width + " --%"


def main_menu():
    keyboard = [
        [
            KeyboardButton("📋 نسخ المعرّف"),
            KeyboardButton("🟢 تسجيل الدخول / ربط"),
        ],
        [
            KeyboardButton("📋 المهام"),
            KeyboardButton("⚡ تنفيذ المهام"),
        ],
        [
            KeyboardButton("🎁 استبدال وحدات"),
            KeyboardButton("📊 ملفي"),
        ],
        [
            KeyboardButton("📖 المساعدة"),
            KeyboardButton("🧹 مسح"),
        ],
        [
            KeyboardButton("🔙 رجوع"),
        ],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, is_persistent=True)


def _inline_or_none_for_edit(markup):
    return markup if isinstance(markup, InlineKeyboardMarkup) else None

def dashboard_text(user, phone=None, balance="غير متاح", tasks="غير متاحة", progress="غير متاح"):
    linked = bool(phone)
    name = escape(user.first_name or "مستخدم")

    if not linked:
        return (
            "🔥 <b>TWIST COINS • مركز التحكم</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👋 أهلاً بك يا <b>{name}</b>\n"
            "🔴 <b>الحالة:</b> الحساب غير مربوط\n\n"
            "💎 <b>الرصيد:</b> <code>0 Coins</code>\n"
            "📌 <b>المهام:</b> <code>0 / 0</code>\n"
            "📊 <b>الإنجاز:</b> <code>⬜⬜⬜⬜⬜⬜⬜⬜⬜⬜ 0%</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <b>ابدأ في 3 خطوات:</b>\n"
            "• اربط حسابك برقم الهاتف\n"
            "• نفّذ المهام واكسب الكوينز\n"
            "• استبدل الكوينز بالوحدات"
        )

    bal_clean = escape(str(balance)).replace("كوينز", "").strip()
    bal_str = f"{bal_clean} Coins" if balance not in ("غير متاح", None, "") else "غير متاح"
    tasks_str = escape(str(tasks))
    prog_str = escape(str(progress))

    return (
        "🔥 <b>TWIST COINS • مركز التحكم</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👋 أهلاً بك يا <b>{name}</b>\n"
        f"🟢 <b>الحساب:</b> <code>{escape(str(phone))}</code>\n\n"
        f"💰 <b>الرصيد الحالي:</b> <code>{bal_str}</code>\n"
        f"✅ <b>المهام المكتملة:</b> <code>{tasks_str}</code>\n"
        f"📈 <b>نسبة الإنجاز:</b> <code>{prog_str}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "⚡ اختر إجراءً من القائمة بالأسفل"
    )


async def show_dashboard(update, context):
    user = update.effective_user
    account = get_twist_account(user.id)

    phone = None
    balance_text = "0"
    tasks_text = "0/0"
    prog_bar = progress_bar(0, 0)

    checkin_coins = "0/3000"
    checkin_days = "0 يوم"
    streak_text = "0 أيام"
    stream_coins = "0/3000"
    stream_songs = "0 أغنية"

    if account and account["status"] == "active":
        phone = account["phone"]
        try:
            session = get_twist_session(user.id, account["id"])
            if session:
                balance = await get_balance(user.id, session)
                balance_text = f"{balance:,}"
                tasks_data = await get_twist_tasks(user.id, session)
                if isinstance(tasks_data, dict):
                    total_tasks = sum(
                        len(tasks_data.get(c, [])) for c in ("new", "active", "completed")
                    )
                    completed_tasks = len(tasks_data.get("completed", []))
                    tasks_text = f"{completed_tasks}/{total_tasks}"
                    prog_bar = progress_bar(completed_tasks, total_tasks)

                    all_items = []
                    for cat in ("new", "active", "completed"):
                        grp = tasks_data.get(cat, [])
                        if isinstance(grp, list):
                            all_items.extend([x for x in grp if isinstance(x, dict)])

                    checkin_item = next(
                        (x for x in all_items if str(x.get("id") or "").upper() == "DAILY_CHECKIN"),
                        None,
                    )
                    stream_item = next(
                        (x for x in all_items if str(x.get("id") or "").upper() == "STREAM_SONG"),
                        None,
                    )

                    if checkin_item:
                        e_val = 0 if checkin_item.get("earnedCoins") is None else checkin_item.get("earnedCoins")
                        c_total = checkin_item.get("total")
                        t_val = 3000 if c_total in (None, 0) else c_total
                        c_prog = 0 if checkin_item.get("progress") is None else checkin_item.get("progress")
                        c_streak = 0 if checkin_item.get("consecutiveCount") is None else checkin_item.get("consecutiveCount")
                        checkin_coins = f"{e_val}/{t_val}"
                        checkin_days = f"{c_prog} يوم"
                        streak_text = f"{c_streak} أيام"

                    if stream_item:
                        se_val = 0 if stream_item.get("earnedCoins") is None else stream_item.get("earnedCoins")
                        s_total = stream_item.get("total")
                        st_val = 3000 if s_total in (None, 0) else s_total
                        s_prog = 0 if stream_item.get("progress") is None else stream_item.get("progress")
                        stream_coins = f"{se_val}/{st_val}"
                        stream_songs = f"{s_prog} أغنية"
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
            f"📊 <b>التقدم:</b> <code>{escape(str(prog_bar))}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "✨ <b>ابدأ في 3 خطوات:</b>\n"
            "1️⃣ اربط حسابك برقم الهاتف\n"
            "2️⃣ نفّذ المهام واكسب الكوينز\n"
            "3️⃣ استبدل الكوينز بالوحدات"
        )
        kb = main_menu()
    else:
        html_msg = (
            "🔥 <b>TWIST COINS • مركز التحكم</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👋 أهلاً بك يا <b>{safe_name}</b>\n"
            f"🟢 <b>الحساب مربوط:</b> <code>{escape(str(phone))}</code>\n\n"
            f"💰 <b>الرصيد:</b> <code>{escape(str(balance_text))} Coins</code>\n"
            f"⚡ <b>المهام:</b> <code>{escape(str(tasks_text))}</code>\n"
            f"📅 <b>التسجيلات:</b> <code>{escape(checkin_coins)}</code>\n"
            f"🗓 <b>الدخول:</b> <code>{escape(checkin_days)}</code>\n"
            f"🔥 <b>الستريك:</b> <code>{escape(streak_text)}</code>\n"
            f"📻 <b>البث:</b> <code>{escape(stream_coins)}</code>\n"
            f"🎧 <b>الاستماع:</b> <code>{escape(stream_songs)}</code>\n"
            f"📊 <b>التقدم:</b> <code>{escape(str(prog_bar))}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "⚡ اختر إجراءً من القائمة بالأسفل"
        )
        kb = main_menu()

    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                html_msg,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        except Exception:
            if update.callback_query.message:
                await update.callback_query.message.reply_text(
                    html_msg,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
    elif update.message:
        await update.message.reply_text(
            html_msg,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            message_effect_id="5104841245755180586",
        )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await react_to_message(update, "🔥")
    user = update.effective_user
    if update.effective_chat:
        await send_animated_emoji(update.effective_chat.id, context.bot, "🔥", "5104841245755180586", context=context)

    register_user(
        user.id,
        user.username or "",
        user.first_name or "",
    )

    schedule_auto_logout(context, user.id)
    await show_dashboard(update, context)


async def show_tasks(update, context, show_execute_button=True):
    query = update.callback_query
    user = query.from_user if query else update.effective_user

    account = get_twist_account(user.id)
    if not account or account["status"] != "active":
        message = "🔴 اربط حساب Twist أولاً لعرض المهام."
    else:
        try:
            session = get_twist_session(user.id, account["id"])
            if not session:
                message = "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول."
            else:
                tasks = await get_twist_tasks(user.id, session)
                lines = ["🚀 <b>مهام Twist</b>", "━━━━━━━━━━━━━━━━━━"]

                for category, title in (
                    ("new", "🆕 مهام جديدة"),
                    ("active", "⏳ مهام نشطة"),
                    ("completed", "✅ مهام مكتملة"),
                ):
                    items = tasks.get(category, [])
                    lines.append(f"\n<b>{title} ({len(items)})</b>")
                    for item in items:
                        task_title = escape(str(item.get("title") or "مهمة"))
                        status = escape(str(item.get("status") or ""))
                        reward = escape(str(item.get("reward") or ""))
                        lines.append(f"• {task_title}")
                        lines.append(f"  الحالة: {status} | المكافأة: {reward}")

                        if category == "active":
                            bar = progress_bar(
                                item.get("progress", 0),
                                item.get("total", 0),
                            )
                            lines.append(f"  التقدم: <code>{bar}</code>")
                            ptype = item.get("progressType")
                            streak = item.get("consecutiveCount")
                            extras = []
                            if ptype:
                                extras.append(f"النوع: {escape(str(ptype))}")
                            if streak:
                                extras.append(f"التتابع: {escape(str(streak))}")
                            if extras:
                                lines.append("  " + " | ".join(extras))

                message = "\n".join(lines)
        except Exception:
            logger.exception("Failed to fetch Twist tasks")
            message = "⚠️ تعذر تحميل المهام حاليًا. حاول مرة أخرى لاحقًا."

    await (query.edit_message_text if query else update.message.reply_text)(
        message,
        parse_mode=ParseMode.HTML,
        reply_markup=None,
    )


async def show_rewards(update, context):
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    account = get_twist_account(user.id)

    if not account or account["status"] != "active":
        msg = "🔴 اربط حساب Twist أولاً لعرض المكافآت."
        if query:
            await query.edit_message_text(msg, reply_markup=None)
        elif update.message:
            await update.message.reply_text(msg, reply_markup=main_menu())
        return

    session = get_twist_session(user.id, account["id"])
    if not session:
        msg = "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول."
        if query:
            await query.edit_message_text(msg, reply_markup=None)
        elif update.message:
            await update.message.reply_text(msg, reply_markup=main_menu())
        return

    try:
        data = await get_twist_rewards(user.id, session)
        bal = data.get("balance", 0)
        items = data.get("items", [])

        context.user_data["rewards_cache"] = {
            str(it.get("id")): it for it in items if it.get("id")
        }
        context.user_data["rewards_by_num"] = {}
        context.user_data["awaiting_reward_num"] = True

        html_lines = [
            "🎁 <b>الباقات والهدايا المتاحة</b>",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"💰 <b>رصيدك الحالي:</b> <code>{bal:,} Coins</code>",
            "━━━━━━━━━━━━━━━━━━━━━━",
        ]

        avail_count = 0
        for idx, it in enumerate(items[:14], 1):
            raw_name = escape(str(it.get("name") or "باقة").replace("اتصالات", "").strip())
            cost = int(it.get("cost") or 0)
            ok = bool(it.get("available", True)) and bool(it.get("can_afford", bal >= cost))
            st_icon = "✅ متاح" if ok else "❌ مغلق"
            pkg_id = str(it.get("id") or "").strip()
            if ok and pkg_id:
                avail_count += 1
                context.user_data["rewards_by_num"][str(idx)] = {
                    "id": pkg_id,
                    "name": str(it.get("name") or "باقة").replace("اتصالات", "").strip(),
                    "cost": cost,
                }
            html_lines.append(f"<b>{idx}.</b> {raw_name} — <code>{cost:,}</code> ({st_icon})")

        html_lines.append("━━━━━━━━━━━━━━━━━━━━━━")
        if avail_count:
            html_lines.append("🔄 <b>لتبديل باقة متاحة:</b> أرسل <b>رقم الباقة</b> فقط (مثال: <code>3</code>).")
        else:
            html_lines.append("⚠️ لا توجد باقات متاحة لرصيدك الحالي.")

        await send_rich_message(
            query or update.message,
            "\n".join(html_lines),
            reply_markup=main_menu() if not query else None,
            is_edit=bool(query),
        )
    except Exception:
        logger.exception("Failed to fetch Twist rewards")
        err_msg = "⚠️ تعذر تحميل المكافآت حاليًا."
        if query:
            await query.edit_message_text(err_msg, reply_markup=None)
        elif update.message:
            await update.message.reply_text(err_msg, reply_markup=main_menu())

async def show_profile(update, context):
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    account = get_twist_account(user.id)

    if not account or account["status"] != "active":
        md = (
            f"👤 **ملفك الشخصي**\n\n"
            f"🔴 **الحساب غير مربوط حاليًا**\n"
            f"تم تسجيل الخروج أو لم يتم ربط أي رقم بعد.\n\n"
            f"👇 اضغط على **🟢 تسجيل الدخول / ربط** للبدء."
        )
        kb = None
        if query:
            await send_rich_message(query or update.message, md, reply_markup=kb, is_edit=bool(query))
        elif update.message:
            await send_rich_message(update.message, md, reply_markup=main_menu(), is_edit=False)
        return

    phone = str(account["phone"]) if account["phone"] else "غير متاح"
    bal_val = "0"
    tasks_val = "0"

    try:
        session = get_twist_session(user.id, account["id"])
        if session:
            balance = await get_balance(user.id, session)
            bal_val = f"{balance:,}"
            tasks_data = await get_twist_tasks(user.id, session)
            total_t = sum(len(tasks_data.get(c, [])) for c in ("new", "active", "completed"))
            tasks_val = str(total_t)
    except Exception:
        logger.exception("Failed profile stats")

    blue_link = f"tg://user?id={user.id}"
    safe_name = escape(user.full_name or "مستخدم")
    safe_phone = escape(phone)
    safe_bal = escape(str(bal_val))
    safe_tasks = escape(str(tasks_val))
    md = (
        f"💠 <a href=\"{blue_link}\"><b>بيانات الحساب</b></a>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>المعرّف:</b> <a href=\"{blue_link}\"><code>{user.id}</code></a>\n"
        f"🔹 <b>الاسم:</b> <a href=\"{blue_link}\"><b>{safe_name}</b></a>\n"
        f"🌐 <b>الهاتف:</b> <a href=\"{blue_link}\"><code>{safe_phone}</code></a>\n\n"
        f"💎 <a href=\"{blue_link}\"><b>الإحصائيات</b></a>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💠 <b>الرصيد:</b> <a href=\"{blue_link}\"><code>{safe_bal}</code></a>\n"
        f"⚡ <b>إجمالي المهام:</b> <a href=\"{blue_link}\"><code>{safe_tasks}</code></a>"
    )

    kb = None

    await send_rich_message(query or update.message, md, reply_markup=kb, is_edit=bool(query))


async def menu_handler(update, context):
    query = update.callback_query
    if query.data.startswith("admin_") and (
        not query.from_user or query.from_user.id != ADMIN_ID
    ):
        await query.answer("غير مصرح لك باستخدام لوحة الإدارة.", show_alert=True)
        return
    toast_map = {
        "tasks_execute": "📋 جاري مراجعة المهام...",
        "rewards": "🎁 جاري تحميل باقات الوحدات...",
        "profile": "📊 جاري فتح ملفك الشخصي...",
        "home": "🏠 القائمة الرئيسية",
        "help": "💬 مركز المساعدة",
    }
    await query.answer(toast_map.get(query.data, "✨ جاري التحميل..."))
    if query.from_user:
        schedule_auto_logout(context, query.from_user.id)

    if query.message and not query.data.startswith("admin_"):
        emoji_map = {
            "home": ("🔥", "5104841245755180586"),
            "tasks_execute": ("⚡", "5104841245755180586"),
            "tasks": ("⚡", "5104841245755180586"),
            "rewards": ("🎁", "5046509860389126442"),
            "profile": ("💎", "5046509860389126442"),
            "help": ("💬", "5104841245755180586"),
        }
        chosen_emoji, chosen_effect = emoji_map.get(query.data, ("✨", "5104841245755180586"))
        if query.data.startswith("redeem_"):
            chosen_emoji, chosen_effect = ("🎁", "5046509860389126442")
        await send_animated_emoji(query.message.chat_id, context.bot, chosen_emoji, chosen_effect, context=context)

    if query.data == "tasks_view":
        await handle_tasks_view(update, context)
        return

    if query.data == "profile":
        await show_profile(update, context)
        return


    if query.data == "home":
        await show_dashboard(update, context)
        return

    if query.data.startswith("admin_"):
        if query.data in ("admin_home", "admin_refresh"):
            await show_admin_panel(query, is_edit=True)
            return

        if query.data == "admin_back":
            await show_dashboard(update, context)
            return

        if query.data == "admin_users":
            rows = get_recent_users(20)
            lines = [
                "<b>👥 قائمة المستخدمين — آخر 20</b>",
                "━━━━━━━━━━━━━━━━━━━━━━",
            ]
            for row in rows:
                name = escape(str(row["first_name"] or "مستخدم")[:40])
                uid = int(row["user_id"])
                phone = _mask_admin_phone(row["active_phone"])
                state = "🟢 مربوط" if row["active_phone"] else "🔴 غير مربوط"
                lines.append(
                    f"👤 <b>{name}</b>\n"
                    f"🆔 <code>{uid}</code>\n"
                    f"📱 {escape(phone)} — {state}\n"
                    "──────────────"
                )
            if not rows:
                lines.append("لا يوجد مستخدمون مسجلون.")
            await send_rich_message(
                query, "\n".join(lines),
                reply_markup=admin_keyboard(), is_edit=True,
            )
            return

        if query.data == "admin_active":
            rows = get_admin_accounts(status="active", limit=20)
            await send_rich_message(
                query,
                _admin_accounts_message(rows, "🟢 الحسابات النشطة"),
                reply_markup=admin_keyboard(), is_edit=True,
            )
            return

        if query.data == "admin_linked":
            rows = get_admin_accounts(limit=20)
            await send_rich_message(
                query,
                _admin_accounts_message(rows, "📱 الحسابات المرتبطة — آخر 20"),
                reply_markup=admin_keyboard(), is_edit=True,
            )
            return

        await query.answer("الزر غير معروف.", show_alert=True)
        return

    if query.data == "clear_chat":
        if query.message:
            chat_id = query.message.chat_id
            msg_id = query.message.message_id
            await clear_chat_messages(chat_id, msg_id, context.bot)
            user = query.from_user
            await send_animated_emoji(chat_id, context.bot, "🧹", "5104841245755180586", context=context)
            await context.bot.send_message(
                chat_id=chat_id,
                text="✨ <b>تم تنظيف المحادثة بنجاح!</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
        return

    if query.data == "manual_logout":
        user = query.from_user
        logout_user_accounts(user.id)
        await close_client(user.id)
        md = (
            "🔒 **تم تسجيل الخروج بنجاح**\n\n"
            "تم مسح جلستك وإغلاق الاتصال بأمان تام."
        )
        await send_rich_message(query, md, reply_markup=None, is_edit=True)
        return

    if query.data == "history":
        user = query.from_user
        account = get_twist_account(user.id)
        if not account or account["status"] != "active":
            await (query.edit_message_text if query else update.message.reply_text)("🔴 اربط حساب Twist أولاً.", reply_markup=None)
            return
        session = get_twist_session(user.id, account["id"])
        if not session:
            await (query.edit_message_text if query else update.message.reply_text)("⚠️ جلسة الحساب غير موجودة.", reply_markup=None)
            return
        try:
            items = await get_twist_history(user.id, session)
            if not items:
                md = "📜 **سجل العمليات**\n\nلا توجد عمليات مسجلة حاليًا."
            else:
                lines = [
                    "📜 **آخر العمليات على حسابك**",
                    "",
                    "| العملية | المبلغ | التاريخ |",
                    "| --- | --- | --- |",
                ]
                for it in items[:10]:
                    desc = str(it.get("description") or "عملية")[:22]
                    amt = it.get("amount", 0)
                    sign = "-" if it.get("direction") == "DEBIT" else "+"
                    dt = str(it.get("date") or "-")
                    lines.append(f"| {desc} | {sign}{amt} | {dt} |")
                md = "\n".join(lines)
            kb = None
            await send_rich_message(query or update.message, md, reply_markup=kb, is_edit=bool(query))
        except Exception:
            logger.exception("Failed fetching history")
            await (query.edit_message_text if query else update.message.reply_text)("⚠️ تعذر تحميل سجل العمليات حاليًا.", reply_markup=None)
        return

    if query.data == "tasks_confirm":
        await (query.edit_message_text if query else update.message.reply_text)(
            "📋 <b>مراجعة مهام Twist</b>\n"
            "━━━━━━━━━━━━━━━━━━\n\n"
            "هل تريد مراجعة المهام ومعرفة ما يحتاج إلى تدخل منك؟",
            parse_mode=ParseMode.HTML,
            reply_markup=None,
        )
        return

    if query.data == "tasks_cancel":
        await show_tasks(update, context)
        return

    if query.data == "auto_music_tasks":
        review_guard = context.application.bot_data.setdefault(
            "task_execution_guard", asyncio.Lock()
        )
        running_users = context.application.bot_data.setdefault(
            "task_execution_running", set()
        )

        async with review_guard:
            if query.from_user.id in running_users:
                await query.answer(
                    "⏳ توجد جولة تنفيذ جارية بالفعل.",
                    show_alert=True,
                )
                return
            running_users.add(query.from_user.id)
            try:
                user = query.from_user
                account = get_twist_account(user.id)
                if not account or account["status"] != "active":
                    await (query.edit_message_text if query else update.message.reply_text)(
                        "🔴 اربط حساب Twist أولاً.",
                        reply_markup=None,
                    )
                    return

                session = get_twist_session(user.id, account["id"])
                if not session:
                    await (query.edit_message_text if query else update.message.reply_text)(
                        "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول.",
                        reply_markup=None,
                    )
                    return

                await (query.edit_message_text if query else update.message.reply_text)(
                    "🎵 <b>جاري تنفيذ مهام Twist Music تلقائياً...</b>",
                    parse_mode=ParseMode.HTML,
                )

                try:
                    balance_before = await get_balance(user.id, session)
                    tasks_data = await get_twist_tasks(user.id, session)
                    if not isinstance(tasks_data, dict):
                        raise ValueError("استجابة المهام غير متوقعة.")

                    pending_pool = (
                        tasks_data.get("new", [])
                        + tasks_data.get("active", [])
                    )

                    music_tasks = []
                    seen_ids = set()
                    for item in pending_pool:
                        if not isinstance(item, dict):
                            continue
                        t_id = str(item.get("id") or "").strip()
                        if not t_id or t_id in seen_ids:
                            continue
                        seen_ids.add(t_id)
                        music_tasks.append(item)

                    report_lines = []
                    succeeded = 0
                    attempted = 0
                    stopped_429 = False
                    retry_after = None

                    if not music_tasks:
                        report_lines.append("ℹ️ لا توجد مهام Twist Music متاحة للتنفيذ حالياً.")
                    else:
                        for task in music_tasks:
                            t_id = str(task.get("id") or "").strip()
                            t_title = escape(str(task.get("title") or t_id).strip())
                            attempted += 1
                            res = await execute_twist_task(
                                user.id,
                                session,
                                t_id,
                                deep_link=task.get("deepLink"),
                            )
                            if res.get("ok"):
                                succeeded += 1
                                report_lines.append(f"✅ <b>{t_title}</b> — تم إرسال/تنفيذ الطلب")
                            else:
                                err_msg = escape(str(res.get("message") or "تعذر التنفيذ").strip())
                                status_code = res.get("status_code")
                                report_lines.append(f"❌ <b>{t_title}</b> — {err_msg}")
                                if status_code == 429 or "429" in err_msg:
                                    stopped_429 = True
                                    retry_after = res.get("retry_after")
                                    report_lines.append("⏸️ تم إيقاف الجولة مؤقتاً بسبب حد الطلبات (429).")
                                    break
                            await asyncio.sleep(3.0)

                    if not stopped_429:
                        await asyncio.sleep(1.0)
                        tasks_after = await get_twist_tasks(user.id, session)
                        completed_after = {
                            str(x.get("id") or "").strip()
                            for x in (tasks_after.get("completed") or [])
                            if isinstance(x, dict)
                        } if isinstance(tasks_after, dict) else set()
                        if completed_after:
                            report_lines.append(f"✔️ إجمالي المهام المكتملة الآن: <b>{len(completed_after)}</b>")
                        balance_after = await get_balance(user.id, session)
                        diff = balance_after - balance_before
                    else:
                        balance_after = balance_before
                        diff = 0
                        report_lines.append("ℹ️ لم يتم تحديث الرصيد بعد 429 لتجنب طلبات إضافية.")
                        if retry_after:
                            report_lines.append(f"⏳ Retry-After: {escape(str(retry_after))}")

                    out_lines = [
                        "🎵 <b>تقرير التنفيذ التلقائي لمهام Twist Music</b>",
                        "━━━━━━━━━━━━━━━━━━",
                        "",
                        f"📌 المهام المنفذة: <b>{succeeded} / {attempted}</b>",
                        f"💰 تغير الرصيد: <b>{diff:+,} Coins</b>",
                        f"💎 الرصيد الحالي: <b>{balance_after:,} Coins</b>",
                        "",
                    ]
                    if report_lines:
                        out_lines.append("<b>تفاصيل المهام:</b>")
                        out_lines.extend(report_lines)

                    if stopped_429:
                        out_lines.extend([
                            "",
                            "⚠️ تم التوقف مؤقتاً لتفادي حظر الطلبات (HTTP 429).",
                        ])

                    await (query.edit_message_text if query else update.message.reply_text)(
                        "\n".join(out_lines),
                        parse_mode=ParseMode.HTML,
                        reply_markup=None,
                    )
                except Exception:
                    logger.exception("Failed auto executing Twist Music tasks")
                    await (query.edit_message_text if query else update.message.reply_text)(
                        "⚠️ حدث خطأ أثناء التنفيذ التلقائي لمهام Twist Music.",
                        reply_markup=None,
                    )
            finally:
                running_users.discard(query.from_user.id)
        return

    if query.data == "tasks_execute":
        review_guard = context.application.bot_data.setdefault(
            "task_execution_guard", asyncio.Lock()
        )
        running_users = context.application.bot_data.setdefault(
            "task_execution_running", set()
        )

        async with review_guard:
            if query.from_user.id in running_users:
                await query.answer(
                    "⏳ توجد جولة تنفيذ جارية بالفعل.",
                    show_alert=True,
                )
                return
            running_users.add(query.from_user.id)

        try:
            user = query.from_user
            account = get_twist_account(user.id)

            if not account or account["status"] != "active":
                await (query.edit_message_text if query else update.message.reply_text)(
                    "🔴 اربط حساب Twist أولاً.",
                    reply_markup=None,
                )
                return

            session = get_twist_session(user.id, account["id"])
            if not session:
                await (query.edit_message_text if query else update.message.reply_text)(
                    "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول.",
                    reply_markup=None,
                )
                return

            await (query.edit_message_text if query else update.message.reply_text)(
                "⚡ <b>جاري تجهيز طلبات المهام...</b>",
                parse_mode=ParseMode.HTML,
            )

            try:
                balance_before = await get_balance(user.id, session)
                tasks_data = await get_twist_tasks(user.id, session)

                if not isinstance(tasks_data, dict):
                    raise ValueError("استجابة المهام غير متوقعة.")

                all_pending = (
                    tasks_data.get("new", [])
                    + tasks_data.get("active", [])
                )

                selected = []
                for task in all_pending:
                    task_id = str(task.get("id") or "").strip()
                    title = str(task.get("title") or "").strip()
                    title_lower = title.casefold()

                    if task_id == "ARTIST_FAN_STREAMING":
                        if "اليسا" in title or "إليسا" in title or "elissa" in title_lower:
                            selected.append((task, 5))
                    elif task_id == "DAILY_CHECKIN":
                        selected.append((task, 1))

                report = []
                total_requests = 0
                accepted_requests = 0
                stopped_by_limit = False
                retry_after = None

                if not selected:
                    report.append(
                        "ℹ️ لم يتم العثور على مهمة إليسا أو تسجيل دخول يومي مؤهلة."
                    )

                for task, repeat_count in selected:
                    task_id = str(task.get("id") or "").strip()
                    title = escape(str(task.get("title") or task_id))
                    accepted = 0
                    last_message = ""

                    for attempt in range(repeat_count):
                        total_requests += 1
                        result = await execute_twist_task(
                            user.id,
                            session,
                            task_id,
                            deep_link=task.get("deepLink"),
                        )

                        if result.get("ok"):
                            accepted += 1
                            accepted_requests += 1
                            last_message = "السيرفر قبل الطلب"
                        else:
                            last_message = str(
                                result.get("message") or "تعذر إرسال الطلب"
                            )
                            status_code = result.get("status_code")

                            if status_code == 429:
                                stopped_by_limit = True
                                retry_after = result.get("retry_after")
                            break

                        if attempt < repeat_count - 1:
                            await asyncio.sleep(3.0)

                    report.append(
                        f"🎵 <b>{title}</b>: "
                        f"تم قبول {accepted} من {repeat_count} طلبات"
                    )
                    if last_message:
                        report.append(escape(last_message))

                    if stopped_by_limit:
                        break

                if not stopped_by_limit:
                    await asyncio.sleep(1.0)
                    balance_after = await get_balance(user.id, session)

                    # Refresh task state; acceptance is not proof of completion.
                    refreshed = await get_twist_tasks(user.id, session)
                    if not isinstance(refreshed, dict):
                        refreshed = {}

                    diff = balance_after - balance_before
                else:
                    balance_after = balance_before
                    diff = 0
                    report.append("ℹ️ لم يتم تحديث الرصيد أو المهام بعد 429 لتجنب طلبات إضافية.")
                    if retry_after:
                        report.append(f"⏳ Retry-After: {escape(str(retry_after))}")

                lines = [
                    "⚡ <b>تقرير طلبات تنفيذ المهام</b>",
                    "━━━━━━━━━━━━━━━━━━",
                    "",
                    f"📨 الطلبات المقبولة: <b>{accepted_requests}/{total_requests}</b>",
                    f"💰 تغير الرصيد: <b>{diff:+,} Coins</b>",
                    f"💎 الرصيد الحالي: <b>{balance_after:,} Coins</b>",
                    "",
                ]
                lines.extend(report)

                if stopped_by_limit:
                    lines.extend([
                        "",
                        "⏸️ أوقفنا الجولة بسبب حد الطلبات (429).",
                    ])

                lines.extend([
                    "",
                    "⚠️ قبول الطلب لا يؤكد تشغيل الأغنية أو اكتمال المهمة.",
                    "راجع حالة المهمة في Twist للتأكد من تسجيل الاستماع.",
                ])

                result_text = "\n".join(lines)

            except Exception:
                logger.exception("Failed executing Twist task requests")
                result_text = (
                    "⚠️ حدث خطأ أثناء إرسال طلبات المهام. "
                    "راجع سجل الأخطاء قبل إعادة المحاولة."
                )

            await (query.edit_message_text if query else update.message.reply_text)(
                result_text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
            return

        finally:
            async with review_guard:
                running_users.discard(query.from_user.id)

    if query.data == "tasks":
        await show_tasks(update, context)
        return

    if query.data == "rewards":
        await show_rewards(update, context)
        return

    if query.data.startswith("redeem_ask:"):
        pkg_id = query.data.split(":", 1)[1]
        cache = context.user_data.get("rewards_cache", {})
        item = cache.get(pkg_id, {})
        name = escape(str(item.get("name") or pkg_id))
        cost = item.get("cost", 0)
        await (query.edit_message_text if query else update.message.reply_text)(
            f"🎁 <b>تأكيد استبدال المكافأة</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"📦 الباقة: <b>{name}</b>\n"
            f"💎 التكلفة: <b>{cost:,} Coins</b>\n\n"
            f"⚠️ سيتم خصم الكوينز من رصيدك وتفعيل الباقة على حسابك.",
            parse_mode=ParseMode.HTML,
            reply_markup=None,
        )
        return

    if query.data.startswith("redeem_do:"):
        pkg_id = query.data.split(":", 1)[1]
        user = query.from_user
        account = get_twist_account(user.id)
        if not account or account["status"] != "active":
            await (query.edit_message_text if query else update.message.reply_text)("🔴 اربط حساب Twist أولاً.", reply_markup=None)
            return

        session = get_twist_session(user.id, account["id"])
        if not session:
            await (query.edit_message_text if query else update.message.reply_text)("⚠️ جلسة الحساب غير موجودة.", reply_markup=None)
            return

        await (query.edit_message_text if query else update.message.reply_text)("⏳ <b>جاري استبدال المكافأة...</b>", parse_mode=ParseMode.HTML)
        try:
            res = await redeem_twist_reward(user.id, session, pkg_id)
            if res.get("ok"):
                new_bal = await get_balance(user.id, session)
                code_line = f"\n🎟️ الكود: <code>{escape(res['code'])}</code>" if res.get("code") else ""
                text = (
                    f"🎉 <b>{escape(res.get('message', 'تم الاستبدال بنجاح!'))}</b>{code_line}\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"💰 رصيدك الحالي: <b>{new_bal:,} Coins</b>"
                )
            else:
                text = f"❌ <b>تعذر الاستبدال</b>\n{escape(res.get('message', 'خطأ غير معروف'))}"
        except Exception:
            logger.exception("Redeem failed")
            text = "⚠️ حدث خطأ أثناء استبدال المكافأة."

        await (query.edit_message_text if query else update.message.reply_text)(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=None,
        )
        if "🎉" in text and query.message:
            await send_animated_emoji(query.message.chat_id, context.bot, "🎉", "5046509860389126442")
        return

    if query.data == "help":
        await send_rich_message(query, build_help_markdown(), reply_markup=None, is_edit=True)
        return

    pages = {
        "tasks": (
            "📋 <b>مراجعة المهام</b>\n\n"
            "سيتم عرض المهام وحالتها بعد ربط حساب Twist."
        ),
        "rewards": (
            "🎁 <b>استبدال الوحدات</b>\n\n"
            "سيتم عرض الباقات والرصيد المطلوب بعد ربط الحساب."
        ),
        "profile": (
            "👤 <b>ملفي</b>\n\n"
            f"الاسم: {escape(query.from_user.full_name)}\n"
            f"Telegram ID: <code>{query.from_user.id}</code>"
        ),
        "help": (
            "💬 <b>المساعدة • حماده تويست</b>\n"
            "كل اللي محتاج تعرفه في مكان واحد\n\n"
            "<pre>"
            "┌────────────────┬────────────────────┐\n"
            "│ الميزة         │ الوظيفة            │\n"
            "├────────────────┼────────────────────┤\n"
            "│ 🟢 تسجيل الدخول│ ربط رقمك بكود OTP  │\n"
            "│ 📋 مراجعة المهام│ عرض حالة المهام   │\n"
            "│ 🎁 استبدال     │ تحويل الكوينز لوحدات│\n"
            "│ 📊 ملفي        │ الرصيد والإحصائيات │\n"
            "└────────────────┴────────────────────┘"
            "</pre>"
        ),
    }

    await (query.edit_message_text if query else update.message.reply_text)(
        pages.get(query.data, "اختار من القائمة."),
        parse_mode=ParseMode.HTML,
        reply_markup=None,
    )


async def setup_bot_commands(application: Application):
    commands = [
        BotCommand("start", "🚀 البداية ولوحة التحكم"),
        BotCommand("menu", "📋 القائمة الرئيسية"),
        BotCommand("help", "💬 المساعدة والدعم"),
        BotCommand("clear", "🧹 مسح المحادثة"),
    ]
    await application.bot.set_my_commands(commands)
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())


def build_help_markdown():
    return (
        "📖 **الدليل**\n\n"
        "كل اللي محتاج تعرفه في مكان واحد\n\n"
        "| الميزة | الوظيفة |\n"
        "| --- | --- |\n"
        "| 🟢 تسجيل الدخول | أرسل رقمك ثم كود الـ OTP |\n"
        "| 📋 مراجعة المهام | عرض المهام وحالتها |\n"
        "| 🎁 استبدال | اختر الباقة والخصم من الرصيد |\n"
        "| 📊 ملفي | الرصيد والمستبدل والمتبقي |\n\n"
        "**> 📋 الأوامر المتاحة**\n"
        "> • البداية – `/start`\n"
        "> • القائمة الرئيسية – `/menu`\n"
        "> • المساعدة – `/help`\n\n"
        "**> 🔍 وضع inline**\n"
        "> اكتب في أي محادثة: `@HamadaTwistBot`"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await react_to_message(update, "🔥")
    await send_rich_message(
        update.message,
        build_help_markdown(),
        reply_markup=None,
        is_edit=False,
        effect_id="5104841245755180586",
    )


async def inline_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.inline_query
    if not query:
        return

    user = query.from_user
    account = get_twist_account(user.id)
    bal_text = "غير مربوط"

    if account and account["status"] == "active":
        try:
            session = get_twist_session(user.id, account["id"])
            if session:
                bal = await get_balance(user.id, session)
                bal_text = f"{bal:,} Coins"
        except Exception:
            bal_text = "متاح في البوت"

    bot_username = context.bot.username or "HamadaTwistBot"
    results = [
        InlineQueryResultArticle(
            id="twist_card",
            title="🔥 بطاقة حسابي في Twist Coins",
            description=f"الرصيد الحالي: {bal_text}",
            input_message_content=InputTextMessageContent(
                message_text=(
                    f"🔥 <b>TWIST COINS • حماده تويست</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"👤 اللاعب: <b>{escape(user.first_name or 'مستخدم')}</b>\n"
                    f"💰 الرصيد: <b>{bal_text}</b>\n\n"
                    f"🚀 اجمع كوينز واستبدلها بوحدات مجانًا!"
                ),
                parse_mode=ParseMode.HTML,
            ),
            reply_markup=None,
        )
    ]
    await query.answer(results, cache_time=5, is_personal=True)


async def clear_chat_messages(chat_id: int, current_msg_id: int, bot):
    for msg_id in range(current_msg_id, max(0, current_msg_id - 60), -1):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=msg_id)
        except Exception:
            pass


async def clear_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat and update.message:
        await clear_chat_messages(update.effective_chat.id, update.message.message_id, context.bot)
    await show_dashboard(update, context)


ADMIN_PASS_STATE = 11
BROADCAST_MSG = 10


def admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 تحديث الإحصائيات", callback_data="admin_refresh")],
        [InlineKeyboardButton("👥 عرض المستخدمين", callback_data="admin_users")],
        [
            InlineKeyboardButton("🟢 الحسابات النشطة", callback_data="admin_active"),
            InlineKeyboardButton("📱 الحسابات المرتبطة", callback_data="admin_linked"),
        ],
        [InlineKeyboardButton("🔙 رجوع للقائمة الرئيسية", callback_data="admin_back")],
    ])


def _mask_admin_phone(phone):
    phone = str(phone or "").strip()
    if not phone:
        return "غير متوفر"
    if len(phone) <= 4:
        return "*" * len(phone)
    return "*" * (len(phone) - 4) + phone[-4:]


def _admin_accounts_message(rows, title):
    lines = [f"<b>{escape(title)}</b>", f"العدد المعروض: <b>{len(rows)}</b>", "━━━━━━━━━━━━━━━━━━"]
    if not rows:
        lines.append("لا توجد حسابات لعرضها.")
    for row in rows:
        name = escape(str(row["first_name"] or "مستخدم")[:40])
        account = escape(str(row["account_name"] or "حساب Twist")[:40])
        phone = escape(_mask_admin_phone(row["phone"]))
        uid = int(row["telegram_id"])
        status = "🟢 نشط" if row["status"] == "active" else "⚪ غير نشط"
        lines.append(
            f"👤 <b>{name}</b>\n"
            f"📱 {account} — <code>{phone}</code>\n"
            f"🆔 <code>{uid}</code> | {status}\n"
            "──────────────"
        )
    return "\n".join(lines)




async def show_admin_panel(target, is_edit: bool = False):
    stats = get_admin_stats()
    message = (
        "👑 <b>لوحة تحكم الأدمن • Hamada Twist</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 إجمالي المستخدمين: <b>{stats['total_users']}</b>\n"
        f"🟢 الحسابات النشطة: <b>{stats['active_accs']}</b>\n"
        f"📱 إجمالي الحسابات المرتبطة: <b>{stats['total_accs']}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "اختر العملية المطلوبة من الأزرار:"
    )
    await send_rich_message(
        target, message,
        reply_markup=admin_keyboard(),
        is_edit=is_edit,
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != ADMIN_ID or not ADMIN_PASSWORD:
        return ConversationHandler.END
    await react_to_message(update, "🔐")
    await update.message.reply_text(
        "🔐 <b>منطقة الإدارة المحمية</b>\n\n"
        "أرسل كلمة مرور الأدمن للدخول:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_admin_login", style="success")]
        ]),
    )
    return ADMIN_PASS_STATE


async def verify_admin_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != ADMIN_ID:
        return ConversationHandler.END

    entered = (update.message.text or "").strip()
    try:
        await update.message.delete()
    except Exception:
        pass

    if entered != ADMIN_PASSWORD:
        await update.message.reply_text(
            "❌ <b>كلمة المرور غير صحيحة!</b>\nحاول مرة أخرى أو اضغط إلغاء:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ إلغاء", callback_data="cancel_admin_login", style="success")]
            ]),
        )
        return ADMIN_PASS_STATE

    await show_admin_panel(update.message, is_edit=False)
    return ConversationHandler.END


async def cancel_admin_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or query.from_user.id != ADMIN_ID:
        if query:
            await query.answer("غير مصرح لك بهذا الإجراء", show_alert=True)
        return ConversationHandler.END
    await query.answer("تم الإلغاء")
    await (query.edit_message_text if query else update.message.reply_text)("🔒 تم إلغاء الدخول للوحة الإدارة.", reply_markup=None)
    return ConversationHandler.END


async def start_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or query.from_user.id != ADMIN_ID:
        return ConversationHandler.END
    await query.answer("📢 وضع الإذاعة")
    await (query.edit_message_text if query else update.message.reply_text)(
        "📢 <b>إرسال إذاعة جماعية</b>\n\n"
        "أرسل الآن نص الرسالة التي تريد إرسالها لجميع مستخدمي البوت:",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ إلغاء الإذاعة", callback_data="cancel_broadcast", style="success")]
        ]),
    )
    return BROADCAST_MSG


async def receive_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or user.id != ADMIN_ID:
        return ConversationHandler.END

    msg_text = update.message.text
    user_ids = get_all_user_ids()
    status_msg = await update.message.reply_text(f"⏳ جاري الإرسال إلى {len(user_ids)} مستخدم...")

    sent = 0
    failed = 0
    blocked = 0
    broadcast_text = (
        f"📢 <b>إشعار من الإدارة</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        f"{escape(msg_text)}"
    )

    for uid in user_ids:
        delivered = False
        for attempt in range(2):
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=broadcast_text,
                    parse_mode=ParseMode.HTML,
                )
                sent += 1
                delivered = True
                break
            except Exception as exc:
                retry_after = getattr(exc, "retry_after", None)
                error_code = getattr(exc, "error_code", None)
                if retry_after is not None and attempt == 0:
                    try:
                        if isinstance(retry_after, timedelta):
                            retry_seconds = retry_after.total_seconds()
                        else:
                            retry_seconds = float(retry_after)
                        if retry_seconds >= 0:
                            await asyncio.sleep(retry_seconds + 0.5)
                        continue
                    except (TypeError, ValueError):
                        pass

                if error_code == 403:
                    blocked += 1
                else:
                    failed += 1
                logger.warning(
                    "Broadcast delivery failed for a recipient (code=%s)",
                    error_code,
                )
                break

        if delivered:
            await asyncio.sleep(0.05)

    await status_msg.edit_text(
        f"✅ <b>انتهت الإذاعة!</b>\n\n"
        f"📤 وصلت إلى: <b>{sent}</b>\n"
        f"🚫 حظروا البوت: <b>{blocked}</b>\n"
        f"❌ تعذر الإرسال: <b>{failed}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=admin_keyboard(),
    )
    return ConversationHandler.END


async def cancel_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or query.from_user.id != ADMIN_ID:
        if query:
            await query.answer("غير مصرح لك بهذا الإجراء", show_alert=True)
        return ConversationHandler.END
    await query.answer("تم الإلغاء")
    await show_admin_panel(query, is_edit=True)
    return ConversationHandler.END


async def handle_tasks_view(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    account = get_twist_account(user_id)
    if not account or account["status"] != "active":
        await (query.edit_message_text if query else update.message.reply_text)(
            "🔗 اربط حساب Twist أولًا لعرض المهام.",
            reply_markup=None,
        )
        return

    session = get_twist_session(user_id, account["id"])
    if not session:
        await (query.edit_message_text if query else update.message.reply_text)(
            "⚠️ انتهت صلاحية الجلسة. أعد ربط حسابك.",
            reply_markup=None,
        )
        return

    await (query.edit_message_text if query else update.message.reply_text)("⏳ جاري جلب مهام Twist...")
    try:
        tasks_data = await get_twist_tasks(user_id, session)
        sections = [
            ("🆕 المهام الجديدة", tasks_data.get("new", [])),
            ("⏳ مهامي الجارية", tasks_data.get("active", [])),
            ("✅ المهام المكتملة", tasks_data.get("completed", [])),
        ]
        lines = ["📋 <b>مهام حساب Twist</b>\n"]
        for sec_title, items in sections:
            lines.append(f"<b>{sec_title} ({len(items)}):</b>")
            if not items:
                lines.append("  • لا توجد مهام")
            else:
                for idx, t in enumerate(items[:10], 1):
                    title = escape(str(t.get("title") or t.get("name") or f"مهمة {idx}"))
                    reward = escape(str(t.get("reward", "")))
                    status = escape(str(t.get("status", "")))
                    row = f"  {idx}. {title}"
                    if reward:
                        row += f" — 🎁 {reward}"
                    if status:
                        row += f" ({status})"
                    lines.append(row)
            lines.append("")

        markup = None
        await (query.edit_message_text if query else update.message.reply_text)("\n".join(lines).strip(), parse_mode="HTML", reply_markup=markup)
    except Exception:
        logger.exception("Failed to display Twist tasks")
        await (query.edit_message_text if query else update.message.reply_text)(
            "❌ تعذر جلب المهام حاليًا. حاول مرة أخرى.",
            reply_markup=None,
        )




async def auto_execute_twist_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user if query else update.effective_user
    if not user:
        return

    review_guard = context.application.bot_data.setdefault(
        "task_execution_guard", asyncio.Lock()
    )
    running_users = context.application.bot_data.setdefault(
        "task_execution_running", set()
    )

    async with review_guard:
        if user.id in running_users:
            await (query.edit_message_text if query else update.message.reply_text)(
                "⏳ جاري تنفيذ طلبات المهام بالفعل، انتظر لحظات.",
                reply_markup=main_menu() if not query else None,
            )
            return
        running_users.add(user.id)

    try:
        account = get_twist_account(user.id)
        if not account or account["status"] != "active":
            await (query.edit_message_text if query else update.message.reply_text)(
                "🔴 اربط حساب Twist أولاً.",
                reply_markup=main_menu() if not query else None,
            )
            return

        session = get_twist_session(user.id, account["id"])
        if not session:
            await (query.edit_message_text if query else update.message.reply_text)(
                "⚠️ جلسة الحساب غير موجودة. أعد تسجيل الدخول.",
                reply_markup=main_menu() if not query else None,
            )
            return

        await (query.edit_message_text if query else update.message.reply_text)(
            "⚡ <b>جاري تنفيذ جميع المهام المتاحة...</b>",
            parse_mode=ParseMode.HTML,
        )

        try:
            balance_before = await get_balance(user.id, session)
            tasks_data = await get_twist_tasks(user.id, session)

            if not isinstance(tasks_data, dict):
                raise ValueError("استجابة المهام غير متوقعة.")

            candidates = (tasks_data.get("new") or []) + (tasks_data.get("active") or [])

            report = []
            total_requests = 0
            accepted_requests = 0
            failed_count = 0
            stopped_by_limit = False
            retry_after = None
            seen_ids = set()

            for task in candidates:
                task_id = str(task.get("id") or "").strip()
                if not task_id or task_id in seen_ids:
                    continue
                seen_ids.add(task_id)

                title = escape(str(task.get("title") or task_id))
                repeat_count = 5 if (
                    task_id == "ARTIST_FAN_STREAMING"
                    and any(k in str(task.get("title") or "").casefold() for k in ("اليسا", "إليسا", "elissa"))
                ) else 1

                accepted = 0
                last_message = ""

                for attempt in range(repeat_count):
                    if total_requests > 0:
                        await asyncio.sleep(1.5)
                    total_requests += 1
                    result = await execute_twist_task(
                        user.id,
                        session,
                        task_id,
                        deep_link=task.get("deepLink"),
                    )

                    if result.get("ok"):
                        accepted += 1
                        accepted_requests += 1
                        last_message = "تم قبول الطلب"
                    else:
                        failed_count += 1
                        last_message = str(
                            result.get("message") or "تعذر إرسال الطلب"
                        )
                        if result.get("status_code") == 429:
                            stopped_by_limit = True
                            retry_after = result.get("retry_after")
                        break

                icon = "✅" if accepted == repeat_count else ("⚠️" if accepted > 0 else "❌")
                report.append(
                    f"{icon} <b>{title}</b>: {accepted}/{repeat_count} — {escape(last_message)}"
                )

                if stopped_by_limit:
                    break

            if not stopped_by_limit:
                await asyncio.sleep(1.0)
                balance_after = await get_balance(user.id, session)
                diff = balance_after - balance_before
            else:
                balance_after = balance_before
                diff = 0

            lines = [
                "⚡ <b>تقرير تنفيذ جميع المهام</b>",
                "━━━━━━━━━━━━━━━━━━",
                "",
                f"📨 الطلبات المقبولة: <b>{accepted_requests}/{total_requests}</b>",
                f"❌ المهام/الطلبات المتعثرة: <b>{failed_count}</b>",
                f"💰 تغير الرصيد: <b>{diff:+,} Coins</b>",
                f"💎 الرصيد الحالي: <b>{balance_after:,} Coins</b>",
                "",
            ]
            lines.extend(report[:30])

            if stopped_by_limit:
                lines.extend([
                    "",
                    "⏸️ تم إيقاف الجولة بسبب حد الطلبات (429).",
                    "ℹ️ لم يتم تحديث الرصيد بعد 429 لتجنب طلبات إضافية.",
                ])
                if retry_after:
                    lines.append(f"⏳ Retry-After: {escape(str(retry_after))}")

            result_text = "\n".join(lines)

        except Exception:
            logger.exception("Failed executing all Twist task requests")
            result_text = (
                "⚠️ حدث خطأ أثناء إرسال طلبات المهام. "
                "راجع سجل الأخطاء قبل إعادة المحاولة."
            )

        if query:
            await query.edit_message_text(
                result_text,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
        else:
            await update.message.reply_text(
                result_text,
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu(),
            )
    finally:
        async with review_guard:
            running_users.discard(user.id)


async def reply_keyboard_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    txt = update.message.text.strip()
    _u = update.effective_user
    if _u and not _u.is_bot:
        last_ts = context.user_data.get("last_activity_ts")
        if last_ts and (_time.time() - float(last_ts)) >= AUTO_LOGOUT_SECONDS:
            if logout_user_accounts(_u.id):
                await close_client(_u.id)
                context.user_data.pop("last_activity_ts", None)
                await update.message.reply_text(
                    "🔒 <b>تم تسجيل الخروج تلقائيًا</b>\n━━━━━━━━━━━━━━━━━━\nمرّت 10 دقائق بدون نشاط، تم إغلاق جلستك نهائيًا. أعد تسجيل الدخول للمتابعة.",
                    parse_mode=ParseMode.HTML,
                )
                return
        schedule_auto_logout(context, _u.id)
    try:
        if "نسخ المعرّف" in txt:
            uid = update.effective_user.id if update.effective_user else ""
            await update.message.reply_text(
                f"📋 المعرّف الخاص بك: <code>{uid}</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu(),
            )
        elif "تسجيل الدخول" in txt or "ربط" in txt:
            context.user_data["awaiting_reward_num"] = False
            return
        elif "تنفيذ المهام" in txt:
            await auto_execute_twist_tasks(update, context)
        elif "المهام" in txt:
            await show_tasks(update, context)
        elif ((txt.isdigit() and len(txt) <= 3 and context.user_data.get("awaiting_reward_num")) or (txt.startswith("استبدل ") and txt.split()[-1].isdigit())):
            num_key = txt.split()[-1].strip()
            context.user_data["awaiting_reward_num"] = False
            pkg_info = context.user_data.get("rewards_by_num", {}).get(num_key)
            if not pkg_info:
                await update.message.reply_text(
                    "⚠️ رقم الباقة غير متاح أو منتهي. اضغط <b>🎁 استبدال وحدات</b> لعرض القائمة المحدثة.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=main_menu(),
                )
                return
            user = update.effective_user
            if not user:
                await update.message.reply_text("⚠️ تعذر تحديد المستخدم.", reply_markup=main_menu())
                return
            account = get_twist_account(user.id)
            session = get_twist_session(user.id, account["id"]) if account else None
            if not account or account["status"] != "active" or not session:
                await update.message.reply_text("🔴 اربط حساب Twist أولاً.", reply_markup=main_menu())
                return
            await update.message.reply_text(
                f"⏳ <b>جاري استبدال:</b> {escape(pkg_info['name'])} (<code>{pkg_info['cost']:,}</code>)...",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu(),
            )
            res = await redeem_twist_reward(user.id, session, pkg_info["id"])
            if res.get("ok"):
                new_bal = await get_balance(user.id, session)
                code_line = f"\n🎟️ <b>الكود:</b> <code>{escape(str(res['code']))}</code>" if res.get("code") else ""
                msg_out = (
                    f"🎉 <b>{escape(str(res.get('message', 'تم الاستبدال بنجاح!')))}</b>{code_line}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"💰 <b>رصيدك الحالي:</b> <code>{new_bal:,} Coins</code>"
                )
            else:
                msg_out = f"❌ <b>تعذر الاستبدال:</b> {escape(str(res.get('message', 'خطأ غير معروف')))}"
            await update.message.reply_text(msg_out, parse_mode=ParseMode.HTML, reply_markup=main_menu())
        elif "استبدال وحدات" in txt or "وحدات" in txt:
            await show_rewards(update, context)
        elif "ملفي" in txt:
            await show_profile(update, context)
        elif "المساعدة" in txt:
            await help_command(update, context)
        elif "مسح" in txt:
            await clear_command(update, context)
        elif "رجوع" in txt:
            await show_dashboard(update, context)
    except Exception as e:
        logger.exception("Error in reply_keyboard_handler for text: %s", txt)
        await update.message.reply_text(
            f"⚠️ تعذر تنفيذ الزر: <code>{escape(str(e))}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu(),
        )

def main():
    if not BOT_TOKEN or BOT_TOKEN == "PUT_YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("ضع BOT_TOKEN في ملف .env")

    init_db()

    app = Application.builder().token(BOT_TOKEN).post_init(setup_bot_commands).post_shutdown(close_clients).build()

    login_conversation = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(start_login, pattern="^login$"),
            MessageHandler(
                filters.TEXT & ~filters.COMMAND & filters.Regex(r"(تسجيل الدخول|ربط)"),
                start_login,
            ),
        ],
        states={
            PHONE: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_phone,
                ),
            ],
            OTP: [
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND,
                    receive_otp,
                ),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(
                cancel_login,
                pattern="^cancel_login$",
            ),
        ],
        allow_reentry=True,
        per_message=False,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("clear", clear_command))
    app.add_handler(login_conversation)
    app.add_handler(InlineQueryHandler(inline_query_handler))

    admin_login_conv = ConversationHandler(
        entry_points=[CommandHandler("admin", admin_command)],
        states={
            ADMIN_PASS_STATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, verify_admin_password)],
        },
        fallbacks=[CallbackQueryHandler(cancel_admin_login, pattern="^cancel_admin_login$")],
        allow_reentry=True,
        per_message=False,
    )
    app.add_handler(admin_login_conv)

    broadcast_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(start_broadcast, pattern="^admin_broadcast$")],
        states={
            BROADCAST_MSG: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_broadcast)],
        },
        fallbacks=[CallbackQueryHandler(cancel_broadcast, pattern="^cancel_broadcast$")],
        allow_reentry=True,
        per_message=False,
    )
    app.add_handler(broadcast_conv)
    app.add_handler(CallbackQueryHandler(menu_handler))

    app.add_handler(TypeHandler(Update, enforce_channel_subscription), group=-1)
    app.add_handler(
        MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND & ~filters.ChatType.PRIVATE, moderate_group_message),
        group=1,
    )
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            reply_keyboard_handler,
        ),
        group=-2,
    )
    print("Hamada Twist is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
