import asyncio
import json
import random
import flet as ft


class TasksController:
    def __init__(
        self,
        page: ft.Page,
        api_module,
        app_user_id: int,
        get_session,
        live_box: ft.Container,
        spinner: ft.ProgressRing,
        live_title: ft.Text,
        live_list: ft.Column,
        history,
        on_completed_refresh,
    ):
        self.page = page
        self.api = api_module
        self.app_user_id = app_user_id
        self.get_session = get_session
        self.live_box = live_box
        self.spinner = spinner
        self.live_title = live_title
        self.live_list = live_list
        self.history = history
        self.on_completed_refresh = on_completed_refresh
        self.running = False

    async def execute_all(self) -> None:
        session = self.get_session() or {}
        if self.running:
            self.live_box.visible = True
            self.live_title.value = "⏳ تنفيذ المهام جارٍ بالفعل..."
            self.page.update()
            return

        if not session:
            self.live_box.visible = True
            self.spinner.visible = False
            self.live_title.value = "⚠️ سجّل الدخول أولًا."
            self.page.update()
            return

        self.running = True
        self.live_list.controls.clear()
        self.spinner.visible = True
        self.live_title.value = "⚡ جاري تنفيذ المهام تلقائيًا..."
        self.live_box.visible = True
        self.page.update()

        total_requests = 0
        accepted_requests = 0
        stopped_by_limit = False
        retry_after_hint = None

        try:
            balance_before = await self.api.get_balance(self.app_user_id, session)
            categorized = await self.api.get_twist_tasks(self.app_user_id, session)
            queue = []
            for key in ("new", "active"):
                for t in categorized.get(key, []) or []:
                    if isinstance(t, dict):
                        queue.append(t)

            if queue:
                _probe = json.dumps(queue[0].get("raw"), ensure_ascii=False)[:600]
                self.live_list.controls.append(
                    ft.Text(f"🔍 بيانات المهمة من Twist: {_probe}", size=10, color="#7fa6c9")
                )
                self.page.update()

            for task in queue:
                task_id = task.get("id") or task.get("taskId")
                if not task_id:
                    continue
                title = str(task.get("title") or "مهمة")
                repeat_count = max(1, int(task.get("repeatCount") or task.get("remaining") or 1))
                accepted = 0
                last_message = ""
                last_raw = None

                for step_idx in range(repeat_count):
                    total_requests += 1
                    res = await self.api.execute_twist_task(
                        self.app_user_id,
                        session,
                        task_id,
                        deep_link=task.get("deepLink"),
                    )
                    last_raw = res.get("data")
                    if res.get("ok"):
                        accepted += 1
                        accepted_requests += 1
                        last_message = "تم التنفيذ بنجاح"
                    else:
                        last_message = str(res.get("message") or "تعذر إرسال الطلب")
                        if res.get("status_code") == 429:
                            stopped_by_limit = True
                            retry_after_hint = res.get('retry_after')
                        break

                    if step_idx < repeat_count - 1:
                        await asyncio.sleep(random.uniform(1.5, 3.5))

                icon = "✅" if accepted == repeat_count else ("⚠️" if accepted > 0 else "❌")
                line_msg = f"{icon} {title} ({accepted}/{repeat_count}) — {last_message}"
                if last_raw is not None:
                    self.live_list.controls.append(
                        ft.Text(
                            "🔍 رد السيرفر: " + json.dumps(last_raw, ensure_ascii=False)[:400],
                            size=10,
                            color="#7fa6c9",
                        )
                    )
                self.live_list.controls.append(
                    ft.Text(
                        line_msg,
                        size=12,
                        color=ft.Colors.GREEN_300 if accepted > 0 else ft.Colors.AMBER_300,
                    )
                )
                if self.history:
                    self.history.append(line_msg, ok=(accepted > 0))
                self.page.update()

                if stopped_by_limit:
                    break

                await asyncio.sleep(random.uniform(1.2, 2.8))

            if stopped_by_limit:
                self.spinner.visible = False
                wait_text = f" | Retry-After: {retry_after_hint}" if retry_after_hint else ""
                self.live_title.value = f"⏸️ توقف التنفيذ بسبب حد الطلبات (429){wait_text}"
                if self.history:
                    self.history.append("⏸️ تم إيقاف التنفيذ بسبب حد الطلبات (429).", ok=False)
            else:
                await asyncio.sleep(1.0)
                balance_after = await self.api.get_balance(self.app_user_id, session)
                diff = (balance_after or 0) - (balance_before or 0)
                self.spinner.visible = False
                self.live_title.value = (
                    f"✅ اكتمل التنفيذ ({accepted_requests}/{total_requests}) | الربح: {diff:+,} Coins"
                )
                if self.history:
                    self.history.append(
                        f"⚡ تنفيذ المهام ({accepted_requests}/{total_requests}) | الربح: {diff:+,} Coins",
                        ok=(accepted_requests > 0),
                    )
                if self.on_completed_refresh:
                    await self.on_completed_refresh()
        except Exception as ex:
            self.spinner.visible = False
            self.live_title.value = f"⚠️ خطأ أثناء تنفيذ المهام: {ex}"
        finally:
            self.running = False
            self.spinner.visible = False
            self.page.update()
