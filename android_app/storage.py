import json
import flet as ft
import flet_secure_storage as fss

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


class SessionStore:
    def __init__(self, page: ft.Page):
        self.secure_storage = fss.SecureStorage()
        page.services.append(self.secure_storage)

    async def save(self, session: dict) -> None:
        await self.secure_storage.set(
            SESSION_KEY,
            json.dumps(session, ensure_ascii=False),
        )

    async def load(self) -> dict | None:
        raw = await self.secure_storage.get(SESSION_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data:
                return data
        except Exception:
            pass
        return None

    async def clear(self) -> None:
        try:
            await self.secure_storage.remove(SESSION_KEY)
        except Exception:
            try:
                await self.secure_storage.set(SESSION_KEY, "")
            except Exception:
                pass


class ActivityHistory:
    def __init__(self, column: ft.Column, limit: int = 40):
        self.column = column
        self.limit = limit

    def append(self, message: str, ok: bool = True) -> None:
        try:
            self.column.controls.insert(
                0,
                ft.Text(
                    message,
                    size=12,
                    color=ft.Colors.GREEN_300 if ok else ft.Colors.AMBER_300,
                ),
            )
            if len(self.column.controls) > self.limit:
                del self.column.controls[self.limit :]
        except Exception:
            pass
