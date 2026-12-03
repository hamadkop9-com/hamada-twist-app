import asyncio
import json
import flet as ft
from twist_client import TwistMobileClient

SESSION_KEY = "hamada_twist_session_v1"


def main(page: ft.Page):
    page.title = "Hamada Twist"
    page.rtl = True
    page.theme_mode = ft.ThemeMode.DARK
    page.scroll = ft.ScrollMode.AUTO
    page.padding = 16

    client = TwistMobileClient()

    status_text = ft.Text("", size=13, color=ft.Colors.AMBER_300)
    balance_text = ft.Text("الرصيد: --", size=20, weight=ft.FontWeight.BOLD, color=ft.Colors.GREEN_400)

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
        await page.client_storage.set_async(SESSION_KEY, json.dumps(client.session, ensure_ascii=False))

    async def load_session():
        raw = await page.client_storage.get_async(SESSION_KEY)
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict) and data:
                    client.session = data
                    return True
            except Exception:
                pass
        return False

    def render_tasks(categorized: dict):
        tasks_column.controls.clear()
        sections = [
            ("مهام جديدة / متاحة", categorized.get("new", []), ft.Colors.BLUE_300),
            ("مهام جارية", categorized.get("active", []), ft.Colors.AMBER_300),
            ("مهام مكتملة", categorized.get("completed", []), ft.Colors.GREEN_300),
        ]
        for sec_title, items, sec_color in sections:
            tasks_column.controls.append(
                ft.Text(f"{sec_title} ({len(items)})", size=16, weight=ft.FontWeight.BOLD, color=sec_color)
            )
            if not items:
                tasks_column.controls.append(ft.Text("لا توجد مهام في هذا القسم.", size=12, color=ft.Colors.GREY_400))
            for t in items:
                tasks_column.controls.append(
                    ft.Card(
                        content=ft.Container(
                            padding=12,
                            content=ft.Column(
                                spacing=4,
                                controls=[
                                    ft.Text(t.get("title", "مهمة"), weight=ft.FontWeight.BOLD, size=14),
                                    ft.Text(t.get("description", ""), size=12, color=ft.Colors.GREY_300),
                                    ft.Row(
                                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                                        controls=[
                                            ft.Text(f"الحالة: {t.get('status', '')}", size=12),
                                            ft.Text(f"المكافأة: {t.get('reward', '')}", size=12, color=ft.Colors.GREEN_300),
                                        ],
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
            bal = await client.get_balance()
            balance_text.value = f"الرصيد: {bal} Coins"
            tasks_data = await client.get_tasks()
            render_tasks(tasks_data)
            status_text.value = "تم التحديث بنجاح."
        except Exception as ex:
            status_text.value = f"خطأ أثناء التحديث: {ex}"
        page.update()

    async def on_send_code(e):
        status_text.value = "جاري إرسال كود التحقق..."
        page.update()
        try:
            await client.send_code(phone_input.value or "")
            status_text.value = "تم إرسال كود التحقق، أدخله ثم اضغط تأكيد الدخول."
        except Exception as ex:
            status_text.value = f"تعذر إرسال الكود: {ex}"
        page.update()

    async def on_verify_code(e):
        status_text.value = "جاري التحقق من الكود..."
        page.update()
        try:
            await client.verify_code(phone_input.value or "", code_input.value or "")
            await save_session()
            status_text.value = "تم تسجيل الدخول وحفظ الجلسة بنجاح."
            await refresh_dashboard()
        except Exception as ex:
            status_text.value = f"فشل التحقق: {ex}"
        page.update()

    async def on_logout(e):
        client.session = {}
        await page.client_storage.remove_async(SESSION_KEY)
        balance_text.value = "الرصيد: --"
        tasks_column.controls.clear()
        status_text.value = "تم تسجيل الخروج."
        page.update()

    page.add(
        ft.Text("Hamada Twist", size=24, weight=ft.FontWeight.BOLD),
        phone_input,
        ft.Row(
            spacing=10,
            controls=[
                ft.ElevatedButton("إرسال الكود", on_click=on_send_code),
                ft.Expanded(child=code_input),
            ],
        ),
        ft.Row(
            spacing=10,
            wrap=True,
            controls=[
                ft.ElevatedButton("تأكيد الدخول", on_click=on_verify_code),
                ft.ElevatedButton("تحديث البيانات", on_click=refresh_dashboard),
                ft.OutlinedButton("خروج", on_click=on_logout),
            ],
        ),
        ft.Divider(),
        balance_text,
        status_text,
        tasks_column,
    )

    async def init_app():
        has_session = await load_session()
        if has_session:
            await refresh_dashboard()

    page.run_task(init_app)


if __name__ == "__main__":
    ft.app(target=main)
