import flet as ft

BG_DARK = "#030b1c"
CARD_GRADIENT = ["#0b1f3a", "#06101f"]
SUBCARD_GRADIENT = ["#0e2748", "#081627"]
LIVE_BOX_GRADIENT = ["#0e2748", "#081627"]

NEON_BLUE_GRADIENT = ["#0a84ff", "#00e5ff"]
DANGER_GRADIENT = ["#9f1239", "#e11d48"]

BORDER_PRIMARY = "#1f6f9e"
BORDER_SUBTLE = "#153a5c"
BORDER_LOCKED = "#12304a"
ACCENT_CYAN = "#00e5ff"
TEXT_SOFT_BLUE = "#b9d9f2"
TEXT_MUTED_BLUE = "#7fa6c9"


def tap_feedback(page: ft.Page | None) -> None:
    if page is None:
        return
    try:
        if hasattr(page, "haptic_feedback"):
            page.haptic_feedback()
    except Exception:
        pass


def pill_button(
    text: str,
    on_click,
    icon=None,
    colors=None,
    outlined: bool = False,
    page: ft.Page | None = None,
):
    grad = colors or NEON_BLUE_GRADIENT

    def _handle_click(e):
        tap_feedback(page)
        if callable(on_click):
            return on_click(e)
        return None

    return ft.Container(
        on_click=_handle_click,
        ink=True,
        ink_color="#44ffffff",
        border_radius=24,
        padding=ft.Padding.symmetric(horizontal=18, vertical=13),
        bgcolor="#071a3b" if outlined else None,
        gradient=None if outlined else ft.LinearGradient(colors=grad),
        border=ft.Border.all(1.2, BORDER_PRIMARY if outlined else grad[-1]),
        alignment=ft.Alignment.CENTER,
        content=ft.Row(
            alignment=ft.MainAxisAlignment.CENTER,
            spacing=8,
            controls=[
                *(
                    [ft.Icon(icon, size=18, color=ft.Colors.WHITE)]
                    if icon is not None
                    else []
                ),
                ft.Text(
                    text,
                    size=14,
                    weight=ft.FontWeight.BOLD,
                    color=ft.Colors.WHITE,
                ),
            ],
        ),
    )
