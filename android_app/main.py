import json
import asyncio
import os
from pathlib import Path
import flet as ft
import flet_secure_storage as fss
import twist_api as api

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


def main(page: ft.Page):
    secure_storage = fss.SecureStorage()
    page.services.append(secure_storage)
    page.title = "Hamada Twist"
    page.rtl = True
    page.theme_mode = ft.ThemeMode.DARK
    page.scroll = ft.ScrollMode.AUTO
    page.padding = 16

    session = {}

    status_text = ft.Text("", size=13, color=ft.Colors.AMBER_300)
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

    tasks_column = ft.Column(spacing=10)
    rewards_column = ft.Column(spacing=10)
    tasks_running = False
    redeeming_ids = set()
    latest_rewards = []

    async def save_session():
        await secure_storage.set(
            SESSION_KEY,
            json.dumps(session, ensure_ascii=False),
        )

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
            rewards_column.controls.append(
                ft.Text("لا توجد باقات متاحة حاليًا.")
            )

        for item in items:
            cost = item.get("cost", 0)
            affordable = item.get("can_afford", False)
            available = item.get("available", False)

            rewards_column.controls.append(
                ft.Card(
                    content=ft.Container(
                        padding=12,
                        content=ft.Column(
                            spacing=6,
                            controls=[
                                ft.Text(
                                    item.get("name", "باقة"),
                                    weight=ft.FontWeight.BOLD,
                                    size=15,
                                ),
                                ft.Text(
                                    item.get("category", ""),
                                    size=12,
                                    color=ft.Colors.BLUE_300,
                                ),
                                ft.Text(f"التكلفة: {cost} Coins"),
                                ft.Text(
                                    item.get("description", ""),
                                    size=12,
                                ),
                                ft.Button(
                                    "استبدال الباقة",
                                    disabled=not (affordable and available),
                                    on_click=lambda e, pkg=item: on_redeem_reward(e, pkg),
                                ),
                            ],
                        ),
                    )
                )
            )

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
            status_text.value = "تنفيذ المهام جارٍ بالفعل، انتظر حتى ينتهي."
            await send_ui({"type": "status", "message": status_text.value})
            page.update()
            return

        if not session:
            status_text.value = "سجّل الدخول أولًا."
            await send_ui({"type": "status", "message": status_text.value})
            page.update()
            return

        tasks_running = True
        status_text.value = "جاري تنفيذ المهام المتاحة..."
        await send_ui({"type": "status", "message": status_text.value})
        page.update()

        total_requests = 0
        accepted_requests = 0
        failed_count = 0
        stopped_by_limit = False
        seen_ids = set()
        report = []

        try:
            balance_before = await api.get_balance(APP_USER_ID, session)
            tasks_data = await api.get_twist_tasks(APP_USER_ID, session)

            if not isinstance(tasks_data, dict):
                raise ValueError("استجابة المهام غير متوقعة.")

            candidates = (
                (tasks_data.get("new") or [])
                + (tasks_data.get("active") or [])
            )

            for task in candidates:
                task_id = str(task.get("id") or "").strip()
                if not task_id or task_id in seen_ids:
                    continue
                seen_ids.add(task_id)

                title = str(task.get("title") or task_id)
                repeat_count = 5 if (
                    task_id == "ARTIST_FAN_STREAMING"
                    and any(
                        word in title.casefold()
                        for word in ("اليسا", "إليسا", "elissa")
                    )
                ) else 1

                accepted = 0
                last_message = ""

                for attempt in range(repeat_count):
                    if total_requests > 0:
                        await asyncio.sleep(1.5)

                    total_requests += 1
                    result = await api.execute_twist_task(
                        APP_USER_ID,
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
                        break

                icon = (
                    "✅" if accepted == repeat_count
                    else ("⚠️" if accepted > 0 else "❌")
                )
                report.append(
                    f"{icon} {title}: {accepted}/{repeat_count} — {last_message}"
                )

                if stopped_by_limit:
                    break

            await asyncio.sleep(1.0)
            balance_after = await api.get_balance(APP_USER_ID, session)
            diff = balance_after - balance_before

            lines = [
                "⚡ تقرير تنفيذ جميع المهام",
                "━━━━━━━━━━━━━━━━━━",
                "",
                f"📨 الطلبات المقبولة: {accepted_requests}/{total_requests}",
                f"❌ الطلبات المتعثرة: {failed_count}",
                f"💰 تغير الرصيد: {diff:+,} Coins",
                f"💎 الرصيد الحالي: {balance_after:,} Coins",
                "",
            ]
            lines.extend(report[:30])

            if stopped_by_limit:
                lines.extend([
                    "",
                    "⏸️ تم إيقاف الجولة بسبب حد الطلبات (429).",
                ])

            await refresh_dashboard()
            status_text.value = "\n".join(lines)
            await send_ui({
                "type": "status",
                "message": status_text.value,
            })

        except Exception as ex:
            status_text.value = (
                f"⚠️ حدث خطأ أثناء تنفيذ طلبات المهام: {ex}"
            )
            await send_ui({
                "type": "status",
                "message": status_text.value,
            })

        finally:
            tasks_running = False
            page.update()

    async def on_redeem_reward(e, item):
        if not session:
            status_text.value = "سجّل الدخول أولًا."
            page.update()
            return

        reward_id = str(item.get("id") or "").strip()
        if not reward_id:
            status_text.value = "معرّف الباقة غير موجود."
            page.update()
            return

        if reward_id in redeeming_ids:
            status_text.value = "طلب استبدال هذه الباقة جارٍ بالفعل."
            page.update()
            return

        if not item.get("available") or not item.get("can_afford"):
            status_text.value = "الباقة غير متاحة أو رصيدك غير كافٍ."
            page.update()
            return

        redeeming_ids.add(reward_id)
        status_text.value = f"جاري استبدال: {item.get('name', 'الباقة')}..."
        page.update()

        try:
            result = await api.redeem_twist_reward(
                APP_USER_ID,
                session,
                reward_id,
            )

            if not result.get("ok"):
                status_text.value = (
                    f"فشل الاستبدال: {result.get('message', 'خطأ غير معروف')}"
                )
            else:
                await refresh_dashboard()
                status_text.value = result.get(
                    "message", "تم إرسال طلب الاستبدال."
                )
                if result.get("code"):
                    status_text.value += f"\nكود الاستبدال: {result['code']}"

        except Exception as ex:
            status_text.value = f"حدث خطأ أثناء الاستبدال: {ex}"
        finally:
            redeeming_ids.discard(reward_id)

        page.update()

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
        nonlocal session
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

        except Exception as ex:
            status_text.value = f"فشل التحقق أو حفظ الجلسة: {ex}"
            await send_ui({"type": "status", "message": status_text.value})
            return

        status_text.value = "تم تسجيل الدخول وحفظ الجلسة."
        await send_ui({"type": "authenticated"})
        await refresh_dashboard()

    async def on_logout(e=None):
        nonlocal session
        session = {}
        await secure_storage.remove(SESSION_KEY)
        await api.close_client(APP_USER_ID)

        balance_text.value = "الرصيد: --"
        tasks_column.controls.clear()
        status_text.value = "تم تسجيل الخروج."
        await send_ui({"type": "logged_out"})
        page.update()

    page.bgcolor = "#071522"
    page.padding = 0
    history_column = ft.Column(spacing=8)
    account_info_text = ft.Text("رقم الهاتف: --", size=14, color="#a9c9dc")

    async def send_ui(data):
        t = data.get("type")
        if t == "authenticated":
            login_view.visible = False
            app_view.visible = True
            account_info_text.value = f"رقم الهاتف: {session.get('phone', 'غير متاح')}"
            page.update()
        elif t in ("logged_out", "auth_required"):
            app_view.visible = False
            login_view.visible = True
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
                history_column.controls.append(ft.Text("لا توجد عمليات سابقة.", size=12, color="#a9c9dc"))
            for item in items:
                history_column.controls.append(ft.Container(padding=12, border_radius=14, bgcolor="#102b40", border=ft.Border.all(1, "#1b5878"), content=ft.Column(spacing=4, controls=[ft.Text(str(item.get("description") or "عملية Coins"), weight=ft.FontWeight.BOLD, size=13), ft.Text(f"المبلغ: {item.get('amount', 0)} | النوع: {item.get('direction', '')}", size=12, color=ft.Colors.GREEN_300), ft.Text(f"التاريخ: {item.get('date', '')}", size=11, color="#a9c9dc")])))
            status_text.value = "تم تحديث سجل العمليات."
        except Exception as ex:
            status_text.value = f"تعذر تحميل سجل العمليات: {ex}"
        page.update()

    def styled_btn(text, on_click, bg="#168bd0"):
        return ft.Button(
            content=ft.Text(text, weight=ft.FontWeight.BOLD),
            on_click=on_click,
            style=ft.ButtonStyle(
                bgcolor=bg,
                color=ft.Colors.WHITE,
                overlay_color="#58dcff33",
                shadow_color="#087acb",
                elevation=4,
                shape=ft.RoundedRectangleBorder(radius=14),
                padding=ft.Padding.symmetric(horizontal=16, vertical=14),
            ),
        )

    phone_input.border_radius = 12
    phone_input.bgcolor = "#071c2b"
    code_input.border_radius = 12
    code_input.bgcolor = "#071c2b"

    login_view = ft.Container(visible=True, expand=True, padding=20, alignment=ft.Alignment.CENTER, content=ft.Container(padding=22, border_radius=24, bgcolor="#102b40", border=ft.Border.all(1, "#247da8"), content=ft.Column(tight=True, spacing=14, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[ft.Text("✦ Hamada Twist", size=26, weight=ft.FontWeight.BOLD, color="#58dcff", text_align=ft.TextAlign.CENTER), ft.Text("سجّل دخولك بحساب Twist للبدء", size=13, color="#a9c9dc", text_align=ft.TextAlign.CENTER), phone_input, styled_btn("إرسال كود التحقق", on_send_code, bg="#087acb"), code_input, styled_btn("تأكيد الدخول", on_verify_code, bg="#168bd0"), status_text])))

    home_tab = ft.Column(visible=True, spacing=14, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[ft.Container(padding=20, border_radius=20, bgcolor="#102b40", border=ft.Border.all(1, "#247da8"), content=ft.Column(spacing=8, controls=[ft.Text("رصيدك الحالي", size=14, color="#a9c9dc"), balance_text])), styled_btn("تحديث البيانات", refresh_dashboard, bg="#168bd0"), status_text])
    tasks_tab = ft.Column(visible=False, spacing=12, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[ft.Row(spacing=10, controls=[ft.Container(expand=True, content=styled_btn("تحديث المهام", refresh_dashboard, bg="#1b5878")), ft.Container(expand=True, content=styled_btn("تنفيذ المهام", on_execute_tasks, bg="#168bd0"))]), status_text, tasks_column])
    rewards_tab = ft.Column(visible=False, spacing=12, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[styled_btn("تحديث الباقات", refresh_dashboard, bg="#168bd0"), status_text, rewards_column])
    account_tab = ft.Column(visible=False, spacing=12, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, controls=[ft.Container(padding=16, border_radius=18, bgcolor="#102b40", border=ft.Border.all(1, "#247da8"), content=ft.Column(spacing=8, controls=[ft.Text("بيانات الحساب", size=16, weight=ft.FontWeight.BOLD, color="#58dcff"), account_info_text])), styled_btn("تحديث سجل العمليات", on_load_history, bg="#1b5878"), styled_btn("تسجيل الخروج", on_logout, bg="#8e1b3e"), status_text, history_column])
    tabs = [home_tab, tasks_tab, rewards_tab, account_tab]

    def on_nav_change(e):
        idx = int(e.control.selected_index)
        for i, tab in enumerate(tabs):
            tab.visible = (i == idx)
        if idx == 3 and not history_column.controls:
            page.run_task(on_load_history)
        page.update()

    nav_bar = ft.NavigationBar(
        bgcolor="#102b40",
        selected_index=0,
        on_change=on_nav_change,
        label_behavior=ft.NavigationBarLabelBehavior.ONLY_SHOW_SELECTED,
        indicator_color="#247da8",
        indicator_shape=ft.RoundedRectangleBorder(radius=14),
        overlay_color="#58dcff33",
        elevation=8,
        shadow_color="#087acb",
        animation_duration=250,
        destinations=[ft.NavigationBarDestination(icon=ft.Icons.HOME_ROUNDED, label="الرئيسية"), ft.NavigationBarDestination(icon=ft.Icons.TASK_ALT_ROUNDED, label="المهام"), ft.NavigationBarDestination(icon=ft.Icons.CARD_GIFTCARD_ROUNDED, label="المكافآت"), ft.NavigationBarDestination(icon=ft.Icons.PERSON_ROUNDED, label="حسابي")])
    app_view = ft.Column(visible=False, expand=True, spacing=0, controls=[ft.Container(padding=ft.Padding.symmetric(horizontal=18, vertical=14), bgcolor="#102b40", content=ft.Row(alignment=ft.MainAxisAlignment.SPACE_BETWEEN, controls=[ft.Text("✦ Hamada Twist", size=20, weight=ft.FontWeight.BOLD, color="#58dcff"), balance_text])), ft.Container(expand=True, padding=16, content=ft.Column(scroll=ft.ScrollMode.AUTO, expand=True, controls=tabs)), nav_bar])
    page.add(ft.SafeArea(expand=True, content=ft.Column(expand=True, spacing=0, controls=[login_view, app_view])))

    async def init_app():
        if await load_session():
            await send_ui({"type": "authenticated"})
            await refresh_dashboard()
        else:
            await send_ui({"type": "auth_required"})

    page.run_task(init_app)


if __name__ == "__main__":
    ft.run(main, assets_dir="assets")
