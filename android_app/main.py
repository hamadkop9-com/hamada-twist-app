import json
import asyncio
import random
import re
import time
import os
from pathlib import Path
import flet as ft
import flet_secure_storage as fss
import flet_notifications as ftn
import httpx
import sys
_APP_DIR = str(Path(__file__).resolve().parent)
if _APP_DIR not in sys.path:
    sys.path.insert(0, _APP_DIR)

import certifi

def _ensure_certifi_where():
    if getattr(certifi, "__file__", None):
        ca_path = Path(certifi.__file__).resolve().parent / "cacert.pem"
        if ca_path.is_file():
            certifi.where = lambda: str(ca_path)
            return
    bundled_ca = Path(_APP_DIR) / "cacert.pem"
    if bundled_ca.is_file():
        certifi.where = lambda: str(bundled_ca)
        return
    if not callable(getattr(certifi, "where", None)):
        def _fallback_where():
            for c in ("/etc/ssl/certs/ca-certificates.crt", "/system/etc/security/cacerts"):
                if os.path.exists(c):
                    return c
            return ""
        certifi.where = _fallback_where

_ensure_certifi_where()
import twist_api as api

import theme as app_theme
from storage import SessionStore, ActivityHistory, SESSION_KEY, APP_USER_ID, SESSION_FIELDS
from controllers.tasks_controller import TasksController
from controllers.rewards_controller import RewardsController

SESSION_KEY = "hamada_twist_session_v1"
APP_USER_ID = 987654321

SESSION_FIELDS = (
    "userId",
    "token",
    "accessToken",
    "refreshToken",
    "tgDeviceId",
    "tgToken",
    "tgRefreshToken",
)


APP_VERSION = "0.1.7"
UPDATE_METADATA_URL = "https://github.com/hamadkop9-com/hamada-twist-app/releases/download/latest/update.json"
UPDATE_RELEASE_URL = "https://github.com/hamadkop9-com/hamada-twist-app/releases/tag/latest"

def response_status(data):
    header = data.get("responseHeader", {}) if isinstance(data, dict) else {}
    if isinstance(header, str):
        try:
            header = json.loads(header)
        except Exception:
            header = {}
    if isinstance(header, dict):
        return str(header.get("statusCode", ""))
    return ""


_notifications = None

async def _start_background_service(page: ft.Page):
    """Keep the app alive in the background with a foreground service."""
    global _notifications
    try:
        if _notifications is None:
            _notifications = ftn.Notifications()
        await _notifications.request_permissions()
        await _notifications.start_foreground_service(
            1,
            title="Hamada Twist",
            body="المهام شغالة في الخلفية",
            service_types=[ftn.AndroidForegroundServiceType.DATA_SYNC],
        )
        print("foreground service started")
    except Exception as exc:
        print("foreground service failed:", type(exc).__name__, exc)

def main(page: ft.Page):
    secure_storage = fss.SecureStorage()
    page.services.append(secure_storage)
    url_launcher = ft.UrlLauncher()
    page.services.append(url_launcher)
    page.title = "Hamada Twist"
    page.rtl = True
    page.theme_mode = ft.ThemeMode.DARK
    page.scroll = ft.ScrollMode.AUTO
    page.padding = 0

    session = {}
    IDLE_TIMEOUT_SECONDS = 600
    last_activity_at = None
    logout_in_progress = False

    _original_page_before_event = page.before_event

    def _track_activity_before_event(e):
        nonlocal last_activity_at
        if session and not logout_in_progress:
            last_activity_at = time.monotonic()
        return _original_page_before_event(e)

    page.before_event = _track_activity_before_event
    status_text = ft.Text("", size=13, color=ft.Colors.AMBER_300)
    tasks_spinner = ft.ProgressRing(width=20, height=20, stroke_width=2.5, color="#00e5ff", visible=False)
    tasks_live_title = ft.Text("", size=14, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE)
    tasks_live_list = ft.Column(spacing=6)
    tasks_live_box = ft.Container(visible=False, padding=14, border_radius=18, gradient=ft.LinearGradient(colors=["#0e2748", "#081627"]), border=ft.Border.all(1.5, "#1f6f9e"), content=ft.Column(spacing=8, controls=[ft.Row(spacing=10, controls=[tasks_spinner, tasks_live_title]), tasks_live_list]))
    rewards_spinner = ft.ProgressRing(width=20, height=20, stroke_width=2.5, color="#00e5ff", visible=False)
    rewards_live_title = ft.Text("", size=14, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE)
    copy_code_btn = ft.TextButton(
        "نسخ الكود",
        icon=ft.Icons.COPY_ROUNDED,
        visible=False,
    )
    rewards_live_box = ft.Container(
        visible=False,
        padding=14,
        border_radius=18,
        gradient=ft.LinearGradient(colors=["#0e2748", "#081627"]),
        border=ft.Border.all(1.5, "#1f6f9e"),
        content=ft.Column(
            spacing=6,
            controls=[
                ft.Row(spacing=10, controls=[rewards_spinner, rewards_live_title]),
                copy_code_btn,
            ],
        ),
    )
    balance_text = ft.Text(
        "الرصيد: --",
        size=20,
        weight=ft.FontWeight.BOLD,
        color=ft.Colors.GREEN_400,
    )

    phone_input = ft.TextField(
        label="رقم الموبايل المصري (مثال: 010xxxxxxxx)",
        keyboard_type=ft.KeyboardType.PHONE,
        text_align=ft.TextAlign.LEFT,
    )
    code_input = ft.TextField(
        label="كود التحقق (OTP)",
        keyboard_type=ft.KeyboardType.NUMBER,
        text_align=ft.TextAlign.LEFT,
    )

    tasks_column = ft.Column(spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
    rewards_column = ft.Column(spacing=10, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
    history_column = ft.Column(spacing=10)
    history = ActivityHistory(history_column)
    async def _trigger_refresh():
        await refresh_dashboard()

    tasks_controller = TasksController(
        page=page,
        api_module=api,
        app_user_id=APP_USER_ID,
        get_session=lambda: session,
        live_box=tasks_live_box,
        spinner=tasks_spinner,
        live_title=tasks_live_title,
        live_list=tasks_live_list,
        history=history,
        on_completed_refresh=_trigger_refresh,
    )
    tasks_running = False
    rewards_controller = RewardsController(
        page=page,
        api_module=api,
        app_user_id=APP_USER_ID,
        get_session=lambda: session,
        live_box=rewards_live_box,
        spinner=rewards_spinner,
        live_title=rewards_live_title,
        copy_btn=copy_code_btn,
        history=history,
        on_completed_refresh=_trigger_refresh,
    )
    redeeming_ids = set()
    latest_rewards = []

    async def save_session():
        await secure_storage.set(
            SESSION_KEY,
            json.dumps(session, ensure_ascii=False),
        )
    api.set_session_persister(save_session)

    async def load_session():
        nonlocal session
        raw = await secure_storage.get(SESSION_KEY)
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and data:
                    session = data
                    return True
            except Exception:
                pass
        return False

    def render_tasks(categorized):
        tasks_column.controls.clear()

        sections = [
            ("مهام جديدة / متاحة", categorized.get("new", []), ft.Colors.BLUE_300),
            ("مهام جارية", categorized.get("active", []), ft.Colors.AMBER_300),
            ("مهام مكتملة", categorized.get("completed", []), ft.Colors.GREEN_300),
        ]

        for title, items, color in sections:
            tasks_column.controls.append(
                ft.Text(title + f" ({len(items)})", size=16,
                        weight=ft.FontWeight.BOLD, color=color)
            )

            if not items:
                tasks_column.controls.append(
                    ft.Text("لا توجد مهام في هذا القسم.",
                            size=12, color=ft.Colors.GREY_400)
                )

            for task in items:
                tasks_column.controls.append(
                    ft.Card(
                        content=ft.Container(
                            padding=12,
                            content=ft.Column(
                                spacing=4,
                                controls=[
                                    ft.Text(
                                        task.get("title", "مهمة"),
                                        weight=ft.FontWeight.BOLD,
                                        size=14,
                                    ),
                                    ft.Text(
                                        task.get("description", ""),
                                        size=12,
                                        color=ft.Colors.GREY_300,
                                    ),
                                    ft.Text(
                                        f"الحالة: {task.get('status', '')}",
                                        size=12,
                                    ),
                                    ft.Text(
                                        f"المكافأة: {task.get('reward', '')}",
                                        size=12,
                                        color=ft.Colors.GREEN_300,
                                    ),
                                ],
                            ),
                        )
                    )
                )

        page.update()

    def render_rewards(items):
        rewards_column.controls.clear()
        if not items:
            rewards_column.controls.append(ft.Text("لا توجد باقات متاحة حاليًا.", color="#7fa6c9"))
        for item in items:
            cost = item.get("cost", 0)
            can_redeem = bool(item.get("can_afford", False)) and bool(item.get("available", False))
            async def redeem_click(e, pkg=item):
                await rewards_controller.request_redeem(e, pkg)

            btn = ft.Container(on_click=redeem_click if can_redeem else None, ink=can_redeem, ink_color="#44ffffff", border_radius=24, padding=ft.Padding.symmetric(horizontal=18, vertical=13), bgcolor="#12304a" if not can_redeem else None, gradient=ft.LinearGradient(colors=["#0a84ff", "#00e5ff"]) if can_redeem else None, border=ft.Border.all(1, "#1f6f9e" if can_redeem else "#12304a"), alignment=ft.Alignment.CENTER, content=ft.Row(alignment=ft.MainAxisAlignment.CENTER, spacing=8, controls=[ft.Icon(ft.Icons.CARD_GIFTCARD_ROUNDED if can_redeem else ft.Icons.LOCK_ROUNDED, size=18, color=ft.Colors.WHITE if can_redeem else "#5b7a94"), ft.Text("استبدال الباقة" if can_redeem else "الرصيد غير كافٍ أو غير متاحة", size=14, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE if can_redeem else "#5b7a94")]))
            rewards_column.controls.append(ft.Container(padding=16, border_radius=20, gradient=ft.LinearGradient(colors=["#0e2748", "#081627"]), border=ft.Border.all(1.2, "#153a5c"), content=ft.Column(spacing=8, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[ft.Text(item.get("name", "باقة"), weight=ft.FontWeight.BOLD, size=16, color=ft.Colors.WHITE), ft.Text(item.get("category", ""), size=12, color="#00e5ff"), ft.Text(f"التكلفة: {cost:,} Coins" if isinstance(cost, int) else f"التكلفة: {cost} Coins", size=13, weight=ft.FontWeight.BOLD, color=ft.Colors.GREEN_300), ft.Text(item.get("description", ""), size=12, color="#b9d9f2"), btn])))
        page.update()

    async def load_rewards():
        nonlocal latest_rewards
        try:
            data = await api.get_twist_rewards(APP_USER_ID, session)
            items = data.get("items", [])
            latest_rewards = items
            render_rewards(items)
            balance_text.value = f"الرصيد: {data.get('balance', 0)} Coins"

            await send_ui({
                "type": "rewards",
                "items": items,
            })
            await send_ui({
                "type": "balance",
                "balance": data.get("balance", 0),
            })
            return True
        except Exception as ex:
            rewards_column.controls.clear()
            rewards_column.controls.append(
                ft.Text(f"تعذر تحميل الباقات: {ex}")
            )
            await send_ui({
                "type": "status",
                "message": f"تعذر تحميل الباقات: {ex}",
            })
            page.update()
            return False

    async def on_execute_tasks(e):
        nonlocal tasks_running
        if tasks_running:
            tasks_live_box.visible, tasks_live_title.value = True, "⏳ تنفيذ المهام جارٍ بالفعل..."
            page.update(); return
        if not session:
            tasks_live_box.visible, tasks_live_title.value = True, "⚠️ سجّل الدخول أولًا."
            page.update(); return
        tasks_running = True
        tasks_live_list.controls.clear()
        tasks_spinner.visible = True
        tasks_live_title.value = "⚡ جاري تنفيذ المهام تلقائيًا..."
        tasks_live_box.visible = True
        page.update()
        total_requests = accepted_requests = 0
        stopped_by_limit = False
        retry_after_hint = None
        seen_ids = set()
        try:
            balance_before = await api.get_balance(APP_USER_ID, session)
            tasks_data = await api.get_twist_tasks(APP_USER_ID, session)
            candidates = (tasks_data.get("new") or []) + (tasks_data.get("active") or [])
            if not candidates:
                tasks_live_list.controls.append(ft.Text("لا توجد مهام متاحة للتنفيذ حاليًا.", size=12, color="#b9d9f2"))
            for task in candidates:
                task_id = str(task.get("id") or "").strip()
                if not task_id or task_id in seen_ids:
                    continue
                seen_ids.add(task_id)
                title = str(task.get("title") or task_id)
                tasks_live_title.value = f"⚡ جاري تنفيذ: {title}..."
                page.update()
                repeat_count = 5 if (task_id == "ARTIST_FAN_STREAMING" and any(w in title.casefold() for w in ("اليسا", "إليسا", "elissa"))) else 1
                accepted = 0
                last_message = ""
                for _step in range(repeat_count):
                    if total_requests > 0:
                        await asyncio.sleep(1.5)
                    total_requests += 1
                    res = await api.execute_twist_task(APP_USER_ID, session, task_id, deep_link=task.get("deepLink"))
                    if res.get("ok"):
                        accepted += 1; accepted_requests += 1; last_message = "تم التنفيذ بنجاح"
                    else:
                        last_message = str(res.get("message") or "تعذر إرسال الطلب")
                        if res.get("status_code") == 429:
                            stopped_by_limit = True
                            retry_after_hint = res.get('retry_after')
                        break
                    if _step < repeat_count - 1:
                        await asyncio.sleep(random.uniform(1.5, 3.5))
                icon = "✅" if accepted == repeat_count else ("⚠️" if accepted > 0 else "❌")
                line_msg = f"{icon} {title} ({accepted}/{repeat_count}) — {last_message}"
                tasks_live_list.controls.append(ft.Text(line_msg, size=12, color=ft.Colors.GREEN_300 if accepted > 0 else ft.Colors.AMBER_300))
                _append_history(line_msg, ok=(accepted > 0))
                page.update()
                if stopped_by_limit:
                    break
                await asyncio.sleep(random.uniform(1.2, 2.8))
            if stopped_by_limit:
                tasks_spinner.visible = False
                wait_text = f" | Retry-After: {retry_after_hint}" if retry_after_hint else ""
                tasks_live_title.value = f"⏸️ توقف التنفيذ بسبب حد الطلبات (429){wait_text}"
                _append_history("⏸️ تم إيقاف التنفيذ بسبب حد الطلبات (429).", ok=False)
            else:
                await asyncio.sleep(1.0)
                diff = (await api.get_balance(APP_USER_ID, session)) - balance_before
                tasks_spinner.visible = False
                tasks_live_title.value = f"✅ اكتمل التنفيذ ({accepted_requests}/{total_requests}) | الربح: {diff:+,} Coins"
                _append_history(f"⚡ تنفيذ المهام ({accepted_requests}/{total_requests}) | الربح: {diff:+,} Coins", ok=(accepted_requests > 0))
                await refresh_dashboard()
        except Exception as ex:
            tasks_spinner.visible = False
            tasks_live_title.value = f"⚠️ خطأ أثناء تنفيذ المهام: {ex}"
        finally:
            tasks_running = False; tasks_spinner.visible = False; page.update()

    def _append_history(entry_text: str, ok: bool = True, limit: int = 40):
        try:
            history_column.controls.insert(
                0,
                ft.Text(
                    entry_text,
                    size=12,
                    color=ft.Colors.GREEN_300 if ok else ft.Colors.AMBER_300,
                ),
            )
            if len(history_column.controls) > limit:
                del history_column.controls[limit:]
        except Exception:
            pass

    def _copy_redeem_code(code_val: str):
        try:
            page.set_clipboard(str(code_val))
            rewards_live_title.value = f"📋 تم نسخ الكود: {code_val}"
            page.update()
        except Exception:
            pass

    async def _run_redeem_confirmed(item):
        reward_id = str(item.get("id") or "").strip()
        pkg_name = item.get("name", "الباقة")
        cost = item.get("cost", 0)
        redeeming_ids.add(reward_id)
        copy_code_btn.visible = False
        rewards_live_box.visible, rewards_spinner.visible = True, True
        rewards_live_title.value = f"🎁 جاري استبدال: {pkg_name}..."
        page.update()
        try:
            try:
                bal_before = await api.get_balance(APP_USER_ID, session)
            except Exception:
                bal_before = None

            result = await api.redeem_twist_reward(APP_USER_ID, session, reward_id)
            rewards_spinner.visible = False
            if not result.get("ok"):
                msg = result.get("message", "خطأ غير معروف")
                rewards_live_title.value = f"❌ فشل الاستبدال ({pkg_name}): {msg}"
                _append_history(f"❌ فشل استبدال {pkg_name} ({cost}) — {msg}", ok=False)
            else:
                bal_after = None
                try:
                    await refresh_dashboard()
                    bal_after = await api.get_balance(APP_USER_ID, session)
                except Exception:
                    pass

                bal_diff_str = ""
                if isinstance(bal_before, (int, float)) and isinstance(bal_after, (int, float)):
                    bal_diff_str = f" | الرصيد: {int(bal_before):,} ⬅️ {int(bal_after):,} Coins"

                code_val = str(result.get("code") or "").strip()
                code_str = f" | الكود: {code_val}" if code_val else ""
                rewards_live_title.value = (
                    f"✅ تم استبدال ({pkg_name}): {result.get('message', 'بنجاح!')}{bal_diff_str}{code_str}"
                )
                _append_history(f"✅ استبدال {pkg_name} (-{cost} Coins){code_str}", ok=True)

                if code_val:
                    copy_code_btn.text = f"نسخ الكود ({code_val})"
                    copy_code_btn.on_click = lambda e, c=code_val: _copy_redeem_code(c)
                    copy_code_btn.visible = True
        except Exception as ex:
            rewards_spinner.visible = False
            rewards_live_title.value = f"⚠️ خطأ أثناء الاستبدال: {ex}"
            _append_history(f"⚠️ خطأ استبدال {pkg_name}: {ex}", ok=False)
        finally:
            redeeming_ids.discard(reward_id)
            rewards_spinner.visible = False
            page.update()

    async def on_redeem_reward(e, item):
        if not session:
            rewards_live_box.visible, rewards_spinner.visible, rewards_live_title.value = True, False, "⚠️ سجّل الدخول أولًا."
            page.update(); return
        reward_id = str(item.get("id") or "").strip()
        if not reward_id or reward_id in redeeming_ids or not item.get("available") or not item.get("can_afford"):
            rewards_live_box.visible, rewards_spinner.visible, rewards_live_title.value = True, False, "⚠️ الباقة غير متاحة أو قيد التنفيذ."
            page.update(); return

        pkg_name = item.get("name", "الباقة")
        cost = item.get("cost", 0)
        cost_label = f"{cost:,} Coins" if isinstance(cost, int) else f"{cost} Coins"

        def close_dlg(ev=None):
            page.pop_dialog()

        def confirm_dlg(ev=None):
            page.pop_dialog()
            page.run_task(_run_redeem_confirmed, item)

        cancel_btn = ft.Container(
            on_click=close_dlg,
            ink=True,
            ink_color="#44ffffff",
            border_radius=24,
            padding=ft.Padding.symmetric(horizontal=22, vertical=11),
            gradient=ft.LinearGradient(
                begin=ft.Alignment.TOP_LEFT,
                end=ft.Alignment.BOTTOM_RIGHT,
                colors=["#334155", "#64748B"],
            ),
            border=ft.Border.all(1, "#94a3b8"),
            alignment=ft.Alignment.CENTER,
            content=ft.Row(
                tight=True,
                alignment=ft.MainAxisAlignment.CENTER,
                spacing=6,
                controls=[
                    ft.Icon(ft.Icons.CLOSE_ROUNDED, size=18, color=ft.Colors.WHITE),
                    ft.Text("إلغاء", size=14, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE),
                ],
            ),
        )

        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Text("تأكيد استبدال الباقة", weight=ft.FontWeight.BOLD),
            content=ft.Column(
                controls=[
                    ft.Text(f"هل تريد استبدال باقة ({pkg_name}) بتكلفة {cost_label}؟", text_align=ft.TextAlign.CENTER),
                    ft.Container(
                        width=240,
                        content=gradient_btn(
                            "تأكيد الاستبدال",
                            confirm_dlg,
                            colors=["#16A34A", "#22C55E"],
                            icon=ft.Icons.CHECK_CIRCLE_ROUNDED,
                        ),
                    ),
                ],
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=20,
            ),
            actions=[
                cancel_btn,
            ],
            actions_alignment=ft.MainAxisAlignment.CENTER,
        )
        page.show_dialog(dlg)

    async def refresh_dashboard(e=None):
        status_text.value = "جاري تحديث الرصيد والمهام..."
        await send_ui({
            "type": "status",
            "message": "جاري تحديث البيانات...",
        })
        page.update()

        try:
            balance = await api.get_balance(APP_USER_ID, session)
            balance_text.value = f"الرصيد: {balance} Coins"
            await send_ui({
                "type": "balance",
                "balance": balance,
            })

            tasks = await api.get_twist_tasks(APP_USER_ID, session)
            render_tasks(tasks)
            await send_ui({
                "type": "tasks",
                "sections": tasks,
            })

            total_tasks = sum(
                len(tasks.get(category, []) or [])
                for category in ("new", "active", "completed")
            )
            await send_ui({
                "type": "profile",
                "profile": {
                    "phone": session.get("phone", ""),
                    "balance": balance,
                    "totalTasks": total_tasks,
                },
            })

            await load_rewards()

            status_text.value = "تم تحديث البيانات بنجاح."
            await send_ui({
                "type": "status",
                "message": status_text.value,
            })

        except Exception as ex:
            status_text.value = f"خطأ أثناء التحديث: {ex}"
            await send_ui({
                "type": "status",
                "message": status_text.value,
            })
            page.update()

    async def on_send_code(e=None, phone=None):
        phone = str(phone if phone is not None else (phone_input.value or "")).strip()
        if not phone or len(phone) > 20:
            await send_ui({"type": "status", "message": "رقم الموبايل غير صحيح."})
            return

        status_text.value = "جاري إرسال كود التحقق..."
        await send_ui({"type": "status", "message": status_text.value})

        try:
            result = await api.send_code(APP_USER_ID, phone)
            if response_status(result) != "0":
                raise ValueError(str(result.get("message") or "Twist لم يؤكد إرسال الكود."))

            status_text.value = "تم إرسال الكود. أدخله لتأكيد الدخول."
            await send_ui({"type": "otp_sent", "message": status_text.value})

        except Exception as ex:
            status_text.value = f"تعذر إرسال الكود: {ex}"
            await send_ui({"type": "status", "message": status_text.value})

    async def on_verify_code(e=None, phone=None, code=None):
        nonlocal session, last_activity_at
        phone = str(phone if phone is not None else (phone_input.value or "")).strip()
        code = str(code if code is not None else (code_input.value or "")).strip()

        if not phone or len(phone) > 20 or not code or len(code) > 10:
            await send_ui({"type": "status", "message": "رقم الموبايل أو كود التحقق غير صحيح."})
            return

        status_text.value = "جاري التحقق من الكود..."
        await send_ui({"type": "status", "message": status_text.value})

        try:
            result = await api.verify_code(APP_USER_ID, phone, code)

            if response_status(result) != "0":
                raise ValueError(str(result.get("message") or "كود التحقق غير مقبول."))

            new_session = {
                key: result[key]
                for key in SESSION_FIELDS
                if result.get(key) not in (None, "")
            }

            if not any(new_session.get(k) for k in (
                "token", "accessToken", "refreshToken", "tgToken"
            )):
                raise ValueError("لم تصل بيانات جلسة الدخول من Twist.")

            new_session["phone"] = phone
            session = new_session
            await save_session()
            last_activity_at = time.monotonic()

        except Exception as ex:
            status_text.value = f"فشل التحقق أو حفظ الجلسة: {ex}"
            await send_ui({"type": "status", "message": status_text.value})
            return

        status_text.value = "تم تسجيل الدخول وحفظ الجلسة."
        await send_ui({"type": "authenticated"})
        await refresh_dashboard()

    async def _logout_session(reason):
        nonlocal session, last_activity_at, logout_in_progress
        if logout_in_progress:
            return

        logout_in_progress = True
        session = {}
        last_activity_at = None

        # إظهار شاشة الدخول قبل أي عملية تنظيف قد تتعطل.
        app_view.visible = False
        login_view.visible = True
        phone_step_col.visible = True
        otp_step_col.visible = False
        phone_input.value = ""
        code_input.value = ""
        otp_phone_hint.value = ""
        account_info_text.value = "رقم الهاتف: --"
        balance_text.value = "الرصيد: --"
        home_balance_text.value = "-- Coins"
        tasks_column.controls.clear()
        rewards_column.controls.clear()
        history_column.controls.clear()
        tasks_live_list.controls.clear()
        tasks_live_box.visible = False
        rewards_live_box.visible = False
        tasks_spinner.visible = False
        rewards_spinner.visible = False
        status_text.value = reason
        page.update()

        storage_failed = False
        try:
            await secure_storage.remove(SESSION_KEY)
        except Exception:
            storage_failed = True

        try:
            await api.close_client(APP_USER_ID)
        except Exception:
            pass

        logout_in_progress = False
        if storage_failed:
            status_text.value = "تم الرجوع لشاشة الدخول، لكن تعذر حذف الجلسة المحفوظة. أعد محاولة تسجيل الخروج."
            page.update()

    async def on_logout(e=None):
        await _logout_session("تم تسجيل الخروج. يمكنك تسجيل الدخول بحساب آخر.")

    async def _check_idle_timeout():
        if not session or last_activity_at is None or logout_in_progress:
            return
        if time.monotonic() - last_activity_at >= IDLE_TIMEOUT_SECONDS:
            await _logout_session(
                "🔒 تم تسجيل الخروج تلقائيًا لمرور 10 دقائق بدون نشاط."
            )

    async def _idle_timeout_monitor():
        while True:
            await asyncio.sleep(1)
            await _check_idle_timeout()

    def _on_app_lifecycle_change(e):
        # الرجوع من الخلفية لا يُحسب كنشاط جديد.
        if e.state in (
            ft.AppLifecycleState.RESUME,
            ft.AppLifecycleState.RESTART,
            ft.AppLifecycleState.SHOW,
        ):
            page.run_task(_check_idle_timeout)

    page.bgcolor = "#030b1c"
    page.theme = ft.Theme(color_scheme_seed="#0a84ff")
    page.padding = 0
    account_info_text = ft.Text("رقم الهاتف: --", size=14, color="#e6f4ff")
    otp_phone_hint = ft.Text("", size=12, color="#b9d9f2", text_align=ft.TextAlign.CENTER)
    home_balance_text = ft.Text("-- Coins", size=40, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE)

    def show_phone_step(e=None):
        phone_step_col.visible = True
        otp_step_col.visible = False
        code_input.value = ""
        status_text.value = ""
        page.update()

    def show_otp_step():
        otp_phone_hint.value = f"أدخل الكود المرسل إلى: {(phone_input.value or '').strip()}"
        phone_step_col.visible = False
        otp_step_col.visible = True
        page.update()
    async def send_ui(data):
        t = data.get("type")
        if t == "balance":
            bal = data.get("balance", "--")
            home_balance_text.value = f"{bal:,} Coins" if isinstance(bal, int) else f"{bal} Coins"
            page.update()
        elif t == "otp_sent":
            show_otp_step()
        elif t == "authenticated":
            login_view.visible = False
            app_view.visible = True
            select_tab(0)
            show_phone_step()
            account_info_text.value = f"رقم الهاتف: {session.get('phone', 'غير متاح')}"
            page.update()
        elif t in ("logged_out", "auth_required"):
            app_view.visible = False
            login_view.visible = True
            show_phone_step()
            history_column.controls.clear()
            page.update()
        elif t == "profile":
            p = data.get("profile") or {}
            account_info_text.value = f"رقم الهاتف: {p.get('phone') or session.get('phone', 'غير متاح')}\nالرصيد: {p.get('balance', '--')} Coins\nإجمالي المهام: {p.get('totalTasks', '--')}"
            page.update()

    async def on_load_history(e=None):
        if not session:
            status_text.value = "سجّل الدخول أولاً."
            page.update()
            return
        status_text.value = "جاري تحميل سجل العمليات..."
        page.update()
        try:
            items = await api.get_twist_history(APP_USER_ID, session)
            history_column.controls.clear()
            if not items:
                history_column.controls.append(ft.Text("لا توجد عمليات سابقة.", size=12, color="#7fa6c9"))
            for item in items:
                history_column.controls.append(ft.Container(padding=14, border_radius=16, gradient=ft.LinearGradient(colors=["#0e2748", "#081627"]), border=ft.Border.all(1, "#153a5c"), content=ft.Column(spacing=4, controls=[ft.Text(str(item.get("description") or "عملية Coins"), weight=ft.FontWeight.BOLD, size=14), ft.Text(f"المبلغ: {item.get('amount', 0)} | النوع: {item.get('direction', '')}", size=12, color="#00e5ff"), ft.Text(f"التاريخ: {item.get('date', '')}", size=11, color="#7fa6c9")])))
            status_text.value = "تم تحديث سجل العمليات."
        except Exception as ex:
            status_text.value = f"تعذر تحميل سجل العمليات: {ex}"
        page.update()

    def gradient_btn(text, on_click, colors=None, icon=None, outlined=False):
        c_list = colors or ["#0a84ff", "#00e5ff"]
        row_items = ([ft.Icon(icon, size=20, color=ft.Colors.WHITE)] if icon else []) + [ft.Text(text, size=15, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE)]
        return ft.Container(on_click=on_click, ink=True, ink_color="#44ffffff", border_radius=28, padding=ft.Padding.symmetric(horizontal=22, vertical=16), bgcolor="#0e2748" if outlined else None, gradient=None if outlined else ft.LinearGradient(begin=ft.Alignment.CENTER_LEFT, end=ft.Alignment.CENTER_RIGHT, colors=c_list), border=ft.Border.all(1.5, "#1f6f9e" if outlined else "#44ffffff"), shadow=None if outlined else ft.BoxShadow(blur_radius=20, spread_radius=1, color="#6600e5ff", offset=ft.Offset(0, 6)), alignment=ft.Alignment.CENTER, content=ft.Row(alignment=ft.MainAxisAlignment.CENTER, vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8, controls=row_items))
    def logo_badge(size=72, font_size=34):
        return ft.Container(
            width=size,
            height=size,
            border_radius=size // 2,
            border=ft.Border.all(2, "#00e5ff"),
            shadow=ft.BoxShadow(blur_radius=24, color="#8800b4ff"),
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            content=ft.Image(src="icon.png", width=size, height=size, fit=ft.BoxFit.COVER),
        )

    for fld in (phone_input, code_input):
        fld.border_radius = 16
        fld.bgcolor = "#081627"
        fld.border_color = "#153a5c"
        fld.focused_border_color = "#00e5ff"
        fld.cursor_color = "#00e5ff"
        fld.label_style = ft.TextStyle(color="#7fa6c9", size=13)

    phone_step_col = ft.Column(visible=True, spacing=14, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[phone_input, gradient_btn("إرسال كود التحقق", on_send_code, icon=ft.Icons.SEND_ROUNDED)])
    otp_step_col = ft.Column(visible=False, spacing=14, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[otp_phone_hint, code_input, gradient_btn("تأكيد الدخول", on_verify_code, icon=ft.Icons.LOGIN_ROUNDED), gradient_btn("تغيير رقم الموبايل", show_phone_step, icon=ft.Icons.ARROW_FORWARD_ROUNDED, outlined=True)])
    login_view = ft.Container(visible=True, expand=True, padding=20, gradient=ft.RadialGradient(center=ft.Alignment.TOP_LEFT, radius=1.4, colors=["#0b1f3a", "#030b1c"]), alignment=ft.Alignment.CENTER, content=ft.Container(padding=24, border_radius=26, gradient=ft.LinearGradient(begin=ft.Alignment.TOP_LEFT, end=ft.Alignment.BOTTOM_RIGHT, colors=["#0b1f3a", "#06101f"]), border=ft.Border.all(1, "#153a5c"), shadow=ft.BoxShadow(blur_radius=30, color="#66000000"), content=ft.Column(tight=True, spacing=15, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[ft.Row(alignment=ft.MainAxisAlignment.CENTER, controls=[logo_badge(68, 36)]), ft.Row(alignment=ft.MainAxisAlignment.CENTER, spacing=6, controls=[ft.Text("Hamada", size=26, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE), ft.Text("Twist", size=26, weight=ft.FontWeight.BOLD, italic=True, color="#00e5ff")]), ft.Text("اكسب .. اجمع .. استبدل", size=12, color="#7fa6c9", text_align=ft.TextAlign.CENTER), ft.Divider(height=6, color="#153a5c"), phone_step_col, otp_step_col, status_text])))

    update_status_text = ft.Text(
        "يُرجى تثبيت أحدث إصدار للمتابعة.",
        size=12,
        color="#7fa6c9",
        text_align=ft.TextAlign.CENTER,
    )

    async def open_update_release(e=None):
        try:
            await url_launcher.launch_url(
                UPDATE_RELEASE_URL,
                mode=ft.LaunchMode.PLATFORM_DEFAULT,
            )
        except Exception as exc:
            update_status_text.value = "تعذر فتح صفحة التحديث. حاول مرة أخرى."
            print(f"Update link error: {type(exc).__name__}")
            page.update()

    update_view = ft.Container(
        visible=False,
        expand=True,
        padding=20,
        alignment=ft.Alignment.CENTER,
        gradient=ft.RadialGradient(
            center=ft.Alignment.TOP_LEFT,
            radius=1.4,
            colors=["#0b1f3a", "#030b1c"],
        ),
        content=ft.Container(
            padding=24,
            border_radius=26,
            gradient=ft.LinearGradient(
                begin=ft.Alignment.TOP_LEFT,
                end=ft.Alignment.BOTTOM_RIGHT,
                colors=["#0b1f3a", "#06101f"],
            ),
            border=ft.Border.all(1, "#153a5c"),
            shadow=ft.BoxShadow(blur_radius=30, color="#66000000"),
            content=ft.Column(
                tight=True,
                spacing=16,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                controls=[
                    ft.Row(
                        alignment=ft.MainAxisAlignment.CENTER,
                        controls=[logo_badge(76, 38)],
                    ),
                    ft.Text(
                        "تحديث إجباري",
                        size=24,
                        weight=ft.FontWeight.BOLD,
                        color=ft.Colors.WHITE,
                        text_align=ft.TextAlign.CENTER,
                    ),
                    ft.Text(
                        "يتوفر إصدار أحدث من Hamada Twist. "
                        "يجب تثبيت الإصدار الجديد قبل استخدام التطبيق.",
                        size=14,
                        color="#dbeafe",
                        text_align=ft.TextAlign.CENTER,
                    ),
                    ft.Text(
                        f"الإصدار الحالي: {APP_VERSION}",
                        size=12,
                        color="#7fa6c9",
                        text_align=ft.TextAlign.CENTER,
                    ),
                    gradient_btn(
                        "تنزيل التحديث",
                        open_update_release,
                        colors=["#0a84ff", "#00a6ff"],
                        icon=ft.Icons.DOWNLOAD_ROUNDED,
                    ),
                    update_status_text,
                    ft.Text(
                        "بعد تنزيل APK، قد تحتاج إلى إزالة النسخة القديمة "
                        "ثم تثبيت النسخة الجديدة. قد يؤدي ذلك إلى فقدان "
                        "بيانات الجلسة المحفوظة على الهاتف.",
                        size=11,
                        color="#fbbf24",
                        text_align=ft.TextAlign.CENTER,
                    ),
                ],
            ),
        ),
    )

    def menu_card_btn(title_txt, subtitle_txt, icon, on_click, accent="#0a84ff"):
        return ft.Container(
            on_click=on_click,
            ink=True,
            ink_color="#33ffffff",
            border_radius=20,
            padding=ft.Padding.symmetric(horizontal=18, vertical=16),
            gradient=ft.LinearGradient(
                begin=ft.Alignment.CENTER_LEFT,
                end=ft.Alignment.CENTER_RIGHT,
                colors=["#0e2748", "#081627"],
            ),
            border=ft.Border.all(1.5, accent),
            shadow=ft.BoxShadow(blur_radius=16, color="#440099ff", offset=ft.Offset(0, 4)),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                controls=[
                    ft.Row(
                        spacing=14,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        controls=[
                            ft.Container(
                                width=46,
                                height=46,
                                border_radius=15,
                                gradient=ft.LinearGradient(colors=[accent, "#00e5ff"]),
                                alignment=ft.Alignment.CENTER,
                                content=ft.Icon(icon, size=24, color=ft.Colors.WHITE),
                            ),
                            ft.Column(
                                spacing=2,
                                controls=[
                                    ft.Text(title_txt, size=16, weight=ft.FontWeight.BOLD, color=ft.Colors.WHITE),
                                    ft.Text(subtitle_txt, size=11, color="#7fa6c9"),
                                ],
                            ),
                        ],
                    ),
                    ft.Icon(ft.Icons.ARROW_BACK_IOS_NEW_ROUNDED, size=18, color="#00e5ff"),
                ],
            ),
        )

    def select_tab(idx):
        for i, tab in enumerate(tabs):
            tab.visible = (i == idx)
        if idx == 3:
            page.run_task(on_load_history)
        page.update()

    home_tab = ft.Column(
        visible=True,
        spacing=14,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        controls=[
            ft.Container(
                padding=24,
                border_radius=24,
                gradient=ft.LinearGradient(
                    begin=ft.Alignment.TOP_LEFT,
                    end=ft.Alignment.BOTTOM_RIGHT,
                    colors=["#0b1f3a", "#06101f"],
                ),
                border=ft.Border.all(1.5, "#1f6f9e"),
                shadow=ft.BoxShadow(blur_radius=24, color="#550099ff"),
                content=ft.Column(
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    spacing=8,
                    controls=[
                        logo_badge(64),
                        ft.Text("رصيدك الحالي", size=14, color="#b9d9f2"),
                        home_balance_text,
                    ],
                ),
            ),
            menu_card_btn("المهام", "عرض وتنفيذ مهام Twist المتاحة", ft.Icons.TASK_ALT_ROUNDED, lambda e: select_tab(1)),
            menu_card_btn("المكافآت", "استبدال النقاط بالباقات والعروض", ft.Icons.CARD_GIFTCARD_ROUNDED, lambda e: select_tab(2)),
            menu_card_btn("حسابي", "بيانات الحساب وسجل العمليات", ft.Icons.PERSON_ROUNDED, lambda e: select_tab(3)),
            menu_card_btn("تحديث البيانات", "تحديث الرصيد والمهام والباقات", ft.Icons.REFRESH_ROUNDED, refresh_dashboard, accent="#153a5c"),
            status_text,
        ],
    )

    tasks_tab = ft.Column(
        visible=False,
        spacing=12,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        controls=[
            gradient_btn("رجوع للرئيسية", lambda e: select_tab(0), icon=ft.Icons.ARROW_FORWARD_ROUNDED, outlined=True),
            gradient_btn("تنفيذ المهام المتاحة", on_execute_tasks, icon=ft.Icons.ROCKET_LAUNCH_ROUNDED),
            tasks_live_box,
            tasks_column,
        ],
    )

    rewards_tab = ft.Column(
        visible=False,
        spacing=12,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        controls=[
            gradient_btn("رجوع للرئيسية", lambda e: select_tab(0), icon=ft.Icons.ARROW_FORWARD_ROUNDED, outlined=True),
            rewards_live_box,
            rewards_column,
        ],
    )

    account_tab = ft.Column(
        visible=False,
        spacing=12,
        horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        controls=[
            gradient_btn("رجوع للرئيسية", lambda e: select_tab(0), icon=ft.Icons.ARROW_FORWARD_ROUNDED, outlined=True),
            ft.Container(
                padding=18,
                border_radius=20,
                gradient=ft.LinearGradient(colors=["#0b1f3a", "#081627"]),
                border=ft.Border.all(1, "#153a5c"),
                content=ft.Column(
                    spacing=8,
                    controls=[
                        ft.Text("بيانات الحساب", size=16, weight=ft.FontWeight.BOLD, color="#00e5ff"),
                        account_info_text,
                    ],
                ),
            ),
            gradient_btn("تسجيل الخروج", on_logout, colors=["#9f1239", "#e11d48"], icon=ft.Icons.LOGOUT_ROUNDED),
            status_text,
            history_column,
        ],
    )

    tabs = [home_tab, tasks_tab, rewards_tab, account_tab]

    app_view = ft.Container(
        visible=False,
        expand=True,
        content=ft.ListView(
            expand=True,
            padding=ft.Padding(left=16, right=16, top=28, bottom=24),
            controls=tabs,
        ),
    )

    page.add(
        ft.SafeArea(
            expand=True,
            content=ft.Stack(
                expand=True,
                controls=[login_view, app_view, update_view],
            ),
        )
    )

    def version_key(value):
        if not isinstance(value, str):
            return None
        value = value.strip()
        if not re.fullmatch(r"\d+(?:\.\d+){1,2}", value):
            return None
        return tuple(int(part) for part in value.split("."))

    async def check_mandatory_update():
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                follow_redirects=True,
                headers={"Accept": "application/json"},
            ) as client:
                response = await client.get(UPDATE_METADATA_URL)
                response.raise_for_status()
                metadata = response.json()

            remote_version = metadata.get("version") if isinstance(metadata, dict) else None
            remote_key = version_key(remote_version)
            local_key = version_key(APP_VERSION)

            if remote_key is None or local_key is None:
                return False

            width = max(len(remote_key), len(local_key))
            remote_key += (0,) * (width - len(remote_key))
            local_key += (0,) * (width - len(local_key))

            if remote_key > local_key:
                login_view.visible = False
                app_view.visible = False
                update_view.visible = True
                page.update()
                return True

        except Exception as exc:
            # Fail open: a temporary network/API failure must not lock out users.
            print(f"Update check skipped: {type(exc).__name__}")

        return False

    async def init_app():
        nonlocal last_activity_at
        if await check_mandatory_update():
            return
        if await load_session():
            last_activity_at = time.monotonic()
            await send_ui({"type": "authenticated"})
            await refresh_dashboard()
        else:
            await send_ui({"type": "auth_required"})

    page.on_app_lifecycle_state_change = _on_app_lifecycle_change
    page.run_task(_idle_timeout_monitor)
    page.run_task(init_app)
    page.run_task(_start_background_service)
if __name__ == "__main__":
    ft.run(main, assets_dir="assets")
