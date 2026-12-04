import flet as ft


class RewardsController:
    def __init__(
        self,
        page: ft.Page,
        api_module,
        app_user_id: int,
        get_session,
        live_box: ft.Container,
        spinner: ft.ProgressRing,
        live_title: ft.Text,
        copy_btn: ft.TextButton,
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
        self.copy_btn = copy_btn
        self.history = history
        self.on_completed_refresh = on_completed_refresh
        self.redeeming_ids = set()

    def _open_dialog(self, dlg: ft.AlertDialog) -> None:
        if hasattr(self.page, "show_dialog"):
            self.page.show_dialog(dlg)
        elif hasattr(self.page, "open"):
            self.page.open(dlg)
        else:
            self.page.dialog = dlg
            dlg.open = True
            self.page.update()

    def _close_dialog(self, dlg: ft.AlertDialog) -> None:
        if hasattr(self.page, "pop_dialog"):
            self.page.pop_dialog()
        elif hasattr(self.page, "close"):
            self.page.close(dlg)
        else:
            dlg.open = False
            self.page.update()

    def _copy_code(self, code_val: str) -> None:
        try:
            self.page.set_clipboard(str(code_val))
            self.live_title.value = f"📋 تم نسخ الكود: {code_val}"
            self.page.update()
        except Exception:
            pass

    async def _run_confirmed(self, item: dict) -> None:
        session = self.get_session() or {}
        reward_id = str(item.get("id") or "").strip()
        pkg_name = str(item.get("name") or "الباقة")
        cost = item.get("cost", 0)

        self.redeeming_ids.add(reward_id)
        self.copy_btn.visible = False
        self.live_box.visible = True
        self.spinner.visible = True
        self.live_title.value = f"🎁 جاري استبدال: {pkg_name}..."
        self.page.update()

        try:
            try:
                bal_before = await self.api.get_balance(self.app_user_id, session)
            except Exception:
                bal_before = None

            result = await self.api.redeem_twist_reward(self.app_user_id, session, reward_id)
            self.spinner.visible = False

            if not result.get("ok"):
                msg = str(result.get("message") or "خطأ غير معروف")
                self.live_title.value = f"❌ فشل الاستبدال ({pkg_name}): {msg}"
                if self.history:
                    self.history.append(f"❌ فشل استبدال {pkg_name} ({cost}) — {msg}", ok=False)
            else:
                bal_after = None
                try:
                    if self.on_completed_refresh:
                        await self.on_completed_refresh()
                    bal_after = await self.api.get_balance(self.app_user_id, session)
                except Exception:
                    pass

                bal_diff_str = ""
                if isinstance(bal_before, (int, float)) and isinstance(bal_after, (int, float)):
                    bal_diff_str = f" | الرصيد: {int(bal_before):,} ⬅️ {int(bal_after):,} Coins"

                code_val = str(result.get("code") or "").strip()
                code_str = f" | الكود: {code_val}" if code_val else ""
                self.live_title.value = (
                    f"✅ تم استبدال ({pkg_name}): {result.get('message', 'بنجاح!')}{bal_diff_str}{code_str}"
                )
                if self.history:
                    self.history.append(f"✅ استبدال {pkg_name} (-{cost} Coins){code_str}", ok=True)

                if code_val:
                    self.copy_btn.text = f"نسخ الكود ({code_val})"
                    self.copy_btn.on_click = lambda e, c=code_val: self._copy_code(c)
                    self.copy_btn.visible = True
        except Exception as ex:
            self.spinner.visible = False
            self.live_title.value = f"⚠️ خطأ أثناء الاستبدال: {ex}"
            if self.history:
                self.history.append(f"⚠️ خطأ استبدال {pkg_name}: {ex}", ok=False)
        finally:
            self.redeeming_ids.discard(reward_id)
            self.spinner.visible = False
            self.page.update()

    async def request_redeem(self, e, item: dict) -> None:
        session = self.get_session() or {}
        if not session:
            self.live_box.visible = True
            self.spinner.visible = False
            self.live_title.value = "⚠️ سجّل الدخول أولًا."
            self.page.update()
            return

        reward_id = str(item.get("id") or "").strip()
        if (
            not reward_id
            or reward_id in self.redeeming_ids
            or not item.get("available")
            or not item.get("can_afford")
        ):
            self.live_box.visible = True
            self.spinner.visible = False
            self.live_title.value = "⚠️ الباقة غير متاحة أو قيد التنفيذ."
            self.page.update()
            return

        pkg_name = str(item.get("name") or "الباقة")
        cost = item.get("cost", 0)
        cost_label = f"{cost:,} Coins" if isinstance(cost, int) else f"{cost} Coins"

        def close_dlg(ev=None):
            self._close_dialog(dlg)

        def confirm_dlg(ev=None):
            self._close_dialog(dlg)
            self.page.run_task(self._run_confirmed, item)

        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Text("تأكيد استبدال الباقة", weight=ft.FontWeight.BOLD),
            content=ft.Text(f"هل تريد استبدال باقة ({pkg_name}) بتكلفة {cost_label}؟"),
            actions=[
                ft.TextButton("إلغاء", on_click=close_dlg),
                (
                    ft.Button("تأكيد الاستبدال", on_click=confirm_dlg)
                    if hasattr(ft, "Button")
                    else ft.FilledButton("تأكيد الاستبدال", on_click=confirm_dlg)
                ),
            ],
            actions_alignment=ft.MainAxisAlignment.END,
        )
        self._open_dialog(dlg)
