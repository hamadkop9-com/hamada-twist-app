import json
import asyncio
import os
from pathlib import Path
import flet as ft
import flet_webview as fwv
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

    assets_dir = Path(
        os.environ.get(
            "FLET_ASSETS_DIR",
            str(Path(__file__).parent / "assets")
        )
    ).resolve()

    html_file = assets_dir / "index.html"
    css_file = assets_dir / "style.css"
    js_file = assets_dir / "app.js"
    for f in (html_file, css_file, js_file):
        if not f.is_file():
            raise FileNotFoundError(f"ملف الواجهة غير موجود: {f}")

    raw_html = html_file.read_text(encoding="utf-8")
    raw_css = css_file.read_text(encoding="utf-8")
    raw_js = js_file.read_text(encoding="utf-8")
    bundled_html = raw_html.replace(
        '<link rel="stylesheet" href="style.css">',
        f"<style>{raw_css}</style>",
    ).replace(
        '<script src="app.js"></script>',
        f"<script>{raw_js}</script>",
    )

    diag_text = ft.Text(
        "DIAG: initializing webview...",
        size=11,
        color=ft.Colors.AMBER_300,
        selectable=True,
    )

    def set_diag(msg: str):
        print(f"WEBVIEW DIAG: {msg}", flush=True)
        diag_text.value = f"DIAG: {msg}"
        page.update()

    web_ready = False
    pending_ui = []

    async def send_ui(data):
        if not web_ready:
            pending_ui.append(data)
            return
        encoded = json.dumps(data, ensure_ascii=False)
        argument = json.dumps(encoded, ensure_ascii=False)
        await webview.run_javascript(f"window.hamadaReceive({argument});")

    async def on_web_console(e):
        nonlocal web_ready, latest_rewards
        message = getattr(e, "message", "")
        prefix = "HAMADA:"
        if not message.startswith(prefix):
            set_diag(f"console: {message[:120]}")
            return

        try:
            payload = json.loads(message[len(prefix):])
        except Exception:
            return

        if not isinstance(payload, dict):
            return

        action = payload.get("action")
        if action == "ready":
            web_ready = True
            set_diag("JS bridge ready!")
            await send_ui({"type": "bridge", "status": "connected"})
            queued = pending_ui[:]
            pending_ui.clear()
            for item in queued:
                await send_ui(item)

        elif action == "send_code":
            await on_send_code(None, payload.get("phone"))

        elif action == "verify_code":
            await on_verify_code(
                None,
                payload.get("phone"),
                payload.get("code"),
            )

        elif action == "refresh":
            await refresh_dashboard()

        elif action == "execute_tasks":
            await on_execute_tasks(None)

        elif action == "redeem_reward":
            if not session:
                await send_ui({
                    "type": "status",
                    "message": "سجّل الدخول أولاً."
                })
                return

            reward_id = str(payload.get("reward_id") or "").strip()
            if not reward_id:
                await send_ui({
                    "type": "status",
                    "message": "معرّف الباقة غير صحيح."
                })
                return

            try:
                data = await api.get_twist_rewards(APP_USER_ID, session)
                latest_rewards = data.get("items", [])
                item = next(
                    (
                        reward for reward in latest_rewards
                        if str(reward.get("id") or "").strip() == reward_id
                    ),
                    None,
                )

                if item is None:
                    await send_ui({
                        "type": "status",
                        "message": "الباقة غير موجودة أو لم تعد متاحة."
                    })
                    return

                await on_redeem_reward(None, item)
            except Exception as ex:
                print(f"Redeem bridge error: {ex}")
                await send_ui({
                    "type": "status",
                    "message": "تعذر تحميل الباقة. حاول مرة أخرى."
                })

        elif action == "history":
            if not session:
                await send_ui({
                    "type": "status",
                    "message": "سجّل الدخول أولاً."
                })
                return

            try:
                items = await api.get_twist_history(APP_USER_ID, session)
                await send_ui({
                    "type": "history",
                    "items": items,
                })
            except Exception as ex:
                print(f"History bridge error: {ex}")
                await send_ui({
                    "type": "status",
                    "message": "تعذر تحميل سجل العمليات حالياً."
                })

        elif action == "logout":
            await on_logout(None)

    webview = fwv.WebView(
        expand=True,
        on_console_message=on_web_console,
        on_page_started=lambda e: set_diag(f"started: {getattr(e, 'data', '')}"),
        on_page_ended=lambda e: set_diag(f"ended: {getattr(e, 'data', '')}"),
        on_web_resource_error=lambda e: set_diag(f"res_err: {getattr(e, 'data', '')}"),
    )

    page.padding = 0
    page.add(
        ft.SafeArea(
            content=ft.Column(
                controls=[
                    ft.Container(
                        content=diag_text,
                        padding=ft.Padding.symmetric(horizontal=8, vertical=4),
                        bgcolor="#1b0b2e",
                    ),
                    webview,
                ],
                spacing=0,
                expand=True,
            ),
            expand=True,
        )
    )

    async def init_app():
        await asyncio.sleep(0.2)
        await webview.load_html(bundled_html)
        if await load_session():
            await send_ui({"type": "authenticated"})
            await refresh_dashboard()
        else:
            await send_ui({"type": "auth_required"})

    page.run_task(init_app)


if __name__ == "__main__":
    ft.run(main, assets_dir="assets")
