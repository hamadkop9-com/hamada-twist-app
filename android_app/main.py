import json
import flet as ft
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

    async def save_session():
        await page.client_storage.set_async(
            SESSION_KEY,
            json.dumps(session, ensure_ascii=False),
        )

    async def load_session():
        nonlocal session
        raw = await page.client_storage.get_async(SESSION_KEY)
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

    async def refresh_dashboard(e=None):
        status_text.value = "جاري تحديث الرصيد والمهام..."
        page.update()

        try:
            balance = await api.get_balance(APP_USER_ID, session)
            balance_text.value = f"الرصيد: {balance} Coins"

            tasks = await api.get_twist_tasks(APP_USER_ID, session)
            render_tasks(tasks)

            status_text.value = "تم تحديث البيانات بنجاح."

        except Exception as ex:
            status_text.value = f"خطأ أثناء التحديث: {ex}"
            page.update()

    async def on_send_code(e):
        status_text.value = "جاري إرسال كود التحقق..."
        page.update()

        try:
            result = await api.send_code(APP_USER_ID, phone_input.value or "")

            if response_status(result) != "0":
                raise ValueError(
                    str(result.get("message") or "Twist لم يؤكد إرسال الكود.")
                )

            status_text.value = "تم إرسال الكود. أدخله ثم اضغط تأكيد الدخول."

        except Exception as ex:
            status_text.value = f"تعذر إرسال الكود: {ex}"

        page.update()

    async def on_verify_code(e):
        nonlocal session
        status_text.value = "جاري التحقق من الكود..."
        page.update()

        try:
            result = await api.verify_code(
                APP_USER_ID,
                phone_input.value or "",
                code_input.value or "",
            )

            if response_status(result) != "0":
                raise ValueError(
                    str(result.get("message") or "كود التحقق غير مقبول.")
                )

            session = {
                key: result[key]
                for key in SESSION_FIELDS
                if result.get(key) not in (None, "")
            }

            if not any(session.get(k) for k in (
                "token", "accessToken", "refreshToken", "tgToken"
            )):
                raise ValueError("لم تصل بيانات جلسة الدخول من Twist.")

            await save_session()
            status_text.value = "تم تسجيل الدخول وحفظ الجلسة."
            await refresh_dashboard()

        except Exception as ex:
            status_text.value = f"فشل التحقق: {ex}"
            page.update()

    async def on_logout(e):
        nonlocal session
        session = {}
        await page.client_storage.remove_async(SESSION_KEY)
        await api.close_client(APP_USER_ID)

        balance_text.value = "الرصيد: --"
        tasks_column.controls.clear()
        status_text.value = "تم تسجيل الخروج."
        page.update()

    page.add(
        ft.Text("Hamada Twist", size=24, weight=ft.FontWeight.BOLD),
        phone_input,
        ft.Row(
            spacing=10,
            wrap=True,
            controls=[
                ft.Button("إرسال الكود", on_click=on_send_code),
                code_input,
            ],
        ),
        ft.Row(
            spacing=10,
            wrap=True,
            controls=[
                ft.Button("تأكيد الدخول", on_click=on_verify_code),
                ft.Button("تحديث البيانات", on_click=refresh_dashboard),
                ft.OutlinedButton("خروج", on_click=on_logout),
            ],
        ),
        ft.Divider(),
        balance_text,
        status_text,
        tasks_column,
    )

    async def init_app():
        if await load_session():
            await refresh_dashboard()

    page.run_task(init_app)


if __name__ == "__main__":
    ft.run(main)
