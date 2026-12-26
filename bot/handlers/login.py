import re
import json
import html
import logging

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes, ConversationHandler

from bot.services.twist_api import send_code, verify_code, initialize_twist_profile
from bot.database.db import (
    register_user,
    add_twist_account,
    save_twist_session,
)

PHONE, OTP = range(2)
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

logger = logging.getLogger(__name__)

def _refresh_auto_logout(context, update):
    user = update.effective_user
    if user is not None:
        from bot.main import schedule_auto_logout
        schedule_auto_logout(context, user.id)



SESSION_FIELDS = (
    "userId",
    "token",
    "accessToken",
    "refreshToken",
    "tgDeviceId",
    "tgToken",
    "tgRefreshToken",
)


def normalize_phone(phone):
    phone = re.sub(r"[\s+\-]", "", (phone or "").translate(_AR_DIGITS))

    if phone.isascii() and phone.isdigit():
        if phone.startswith("01") and len(phone) == 11:
            return "2" + phone
        if phone.startswith("201") and len(phone) == 12:
            return phone

    raise ValueError("اكتب رقم مصري صحيح يبدأ بـ 01")


def response_status(data):
    header = data.get("responseHeader", {})

    if isinstance(header, str):
        try:
            header = json.loads(header)
        except (ValueError, TypeError):
            return None

    if not isinstance(header, dict):
        return None

    return str(header.get("statusCode", ""))


def cancel_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("❌ إلغاء", callback_data="cancel_login", style="primary")]])


async def start_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _refresh_auto_logout(context, update)
    from bot.main import send_animated_emoji
    if update.effective_chat:
        await send_animated_emoji(update.effective_chat.id, context.bot, "🚀", "5104841245755180586", context=context)
    if update.callback_query:
        await update.callback_query.answer()

    target_msg = update.callback_query.message if (update.callback_query and update.callback_query.message) else update.message
    if not target_msg:
        return PHONE

    await target_msg.reply_text(
        "🔗 <b>ربط حساب Twist</b>\n\n"
        "الخطوة 1 من 2\n"
        "📱 أرسل رقم الهاتف المسجل في Twist.\n\n"
        "مثال: <code>01012345678</code>",
        parse_mode="HTML",
        reply_markup=cancel_keyboard(),
    )

    return PHONE


async def receive_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _refresh_auto_logout(context, update)
    if not update.message or not update.message.text:
        return PHONE
    try:
        await update.message.set_reaction("📱")
    except Exception:
        pass
    try:
        phone = normalize_phone(update.message.text)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return PHONE

    await update.message.reply_text("⏳ جاري إرسال كود التحقق...")

    try:
        result = await send_code(update.effective_user.id, phone)

        if not isinstance(result, dict) or response_status(result) != "0":
            await update.message.reply_text(
                "❌ Twist لم يؤكد إرسال الكود.\n"
                "راجع الرقم وحاول مرة أخرى."
            )
            return PHONE

    except Exception:
        logger.exception("Twist send code failed")
        await update.message.reply_text(
            "❌ تعذر إرسال الكود. حاول مرة أخرى."
        )
        return PHONE

    context.user_data["twist_phone"] = phone

    await update.message.reply_text(
        "🔐 <b>ربط حساب Twist</b>\n\n"
        "الخطوة 2 من 2\n"
        "📩 تم طلب كود التحقق.\n"
        "أرسل كود OTP الذي وصلك من Twist.",
        parse_mode="HTML",
        reply_markup=cancel_keyboard(),
    )

    return OTP


async def cancel_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _refresh_auto_logout(context, update)
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()

    context.user_data.pop("twist_phone", None)

    await query.edit_message_text("تم إلغاء ربط الحساب.")

    return ConversationHandler.END


async def receive_otp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _refresh_auto_logout(context, update)
    if not update.message or not update.message.text:
        return OTP
    try:
        await update.message.set_reaction("🔐")
    except Exception:
        pass
    code = update.message.text.strip().translate(_AR_DIGITS)
    phone = context.user_data.get("twist_phone")

    if not phone:
        await update.message.reply_text(
            "انتهت جلسة الربط. ابدأ من جديد."
        )
        return ConversationHandler.END

    if not code.isascii() or not code.isdigit() or not 4 <= len(code) <= 8:
        await update.message.reply_text(
            "❌ الكود غير صحيح. حاول مرة أخرى."
        )
        return OTP

    await update.message.reply_text("⏳ جاري التحقق من الكود...")

    try:
        result = await verify_code(
            update.effective_user.id,
            phone,
            code,
        )

        if not isinstance(result, dict):
            await update.message.reply_text(
                "❌ استجابة غير متوقعة من Twist. حاول مرة أخرى."
            )
            return OTP

        if response_status(result) != "0":
            await update.message.reply_text(
                "❌ Twist لم يؤكد صحة الكود.\n"
                "تأكد من الكود وحاول مرة أخرى."
            )
            return OTP

        session_data = {
            key: result[key]
            for key in SESSION_FIELDS
            if key in result and result[key] not in (None, "")
        }

        # نحفظ أي حقل تاني راجع من السيرفر (مثل idToken) بدون طباعة قيمه
        for _k, _v in result.items():
            if _k in session_data or _k == "responseHeader":
                continue
            if _v in (None, "", [], {}):
                continue
            session_data[_k] = _v

        if not any(
            session_data.get(key)
            for key in ("token", "accessToken", "refreshToken", "tgToken")
        ):
            await update.message.reply_text(
                "❌ تسجيل الدخول لم يُرجع بيانات جلسة صالحة.\n"
                "لم يتم حفظ الحساب."
            )
            return ConversationHandler.END

        user = update.effective_user

        register_user(
            user.id,
            user.username,
            user.first_name,
        )

        external_user_id = session_data.get("userId")

        account_id = add_twist_account(
            telegram_id=user.id,
            account_name=None,
            external_user_id=str(external_user_id) if external_user_id else None,
            phone=phone,
        )

        saved = save_twist_session(
            user.id,
            account_id,
            session_data,
        )

        if not saved:
            await update.message.reply_text(
                "❌ تعذر حفظ الجلسة أو يوجد حساب نشط آخر.\n"
                "لم يتم اعتماد الحساب."
            )
            return ConversationHandler.END

        try:
            await initialize_twist_profile(user.id, session_data, account_id=account_id)
        except Exception:
            logger.warning("Profile warmup after OTP verification had non-fatal error", exc_info=True)

        context.user_data.pop("twist_phone", None)

        from bot.main import main_menu, schedule_auto_logout
        schedule_auto_logout(context, user.id)
        await update.message.reply_text(
            "🔥 <b>تم الربط بنجاح!</b>\n"
            f"<code>{html.escape(str(phone))}</code>\n\n"
            "🔐 تم حفظ جلسة الحساب بصورة مشفّرة.",
            parse_mode="HTML",
            message_effect_id="5046509860389126442",
            reply_markup=main_menu(),
        )

        return ConversationHandler.END

    except Exception:
        logger.exception("Twist verification or session saving failed")
        await update.message.reply_text(
            "❌ حصل خطأ أثناء التحقق أو حفظ الحساب.\n"
            "راجع السجل الفني قبل إعادة المحاولة."
        )
        return OTP
