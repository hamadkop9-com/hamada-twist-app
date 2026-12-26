import re
import os
import fcntl
import socket
import struct
import httpx

def _get_direct_ip() -> str | None:
    """البحث عن عنوان IP الداخلي للشريحة أو الواي فاي لتجاوز نفق VPN"""
    try:
        for iface in os.listdir("/sys/class/net"):
            if iface.startswith(("rmnet", "ccmni", "pdp", "wlan")):
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    ip = socket.inet_ntoa(fcntl.ioctl(
                        s.fileno(),
                        0x8915,  # SIOCGIFADDR
                        struct.pack("256s", iface[:15].encode("utf-8"))
                    )[20:24])
                    s.close()
                    if ip and not ip.startswith("127."):
                        return ip
                except Exception:
                    continue
    except Exception:
        pass
    return None


BASE_URL = "https://twistmena.com/api/"

DEFAULT_HEADERS = {
    "User-Agent": "okhttp/4.9.2",
    "Accept": "application/json",
    "Content-Type": "application/json",
    "X-App-OS": "ANDROID",
    "X-App-Version": "4.39.0",
}


def format_phone(phone: str) -> str:
    value = "".join(str(phone).strip().split()).replace("-", "")
    if value.startswith("+"):
        value = value[1:]
    if value.startswith("002"):
        value = value[3:]
    if value.startswith("20") and len(value) == 12:
        value = value[2:]
    if len(value) == 10 and value.startswith("1"):
        value = "0" + value
    if not value.isdigit() or len(value) != 11 or not value.startswith("01"):
        raise ValueError("رقم الهاتف المصري غير صحيح.")
    return value


def clean_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>", " - ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return " ".join(text.split())


class TwistMobileClient:
    def __init__(self, session: dict | None = None):
        self.session: dict = dict(session) if isinstance(session, dict) else {}

    def _client(self) -> httpx.AsyncClient:
        proxy_url = str(self.session.get("proxy") or "").strip()
        if proxy_url and not proxy_url.startswith(("http://", "https://", "socks5://")):
            proxy_url = "http://" + proxy_url
        if proxy_url:
            return httpx.AsyncClient(base_url=BASE_URL, timeout=25.0, proxy=proxy_url)
        return httpx.AsyncClient(base_url=BASE_URL, timeout=20.0)

    def _auth_headers(self) -> dict:
        headers = dict(DEFAULT_HEADERS)
        header_map = {
            "tgDeviceId": "TGDeviceId",
            "tgToken": "TG-Token",
            "tgRefreshToken": "TG-Refresh-Token",
            "accessToken": "Access-Token",
        }
        for field, header in header_map.items():
            val = self.session.get(field)
            if val:
                headers[header] = str(val)
        if self.session.get("tgDeviceId"):
            headers["DEVICE_ID"] = str(self.session["tgDeviceId"])
        if self.session.get("token"):
            headers["Authorization"] = f"Bearer {self.session['token']}"
        return headers

    async def send_code(self, phone: str) -> dict:
        payload = {"dial": "2" + format_phone(phone)}
        async with self._client() as client:
            resp = await client.post("Dlogin/sendCode", json=payload, headers=DEFAULT_HEADERS)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("استجابة غير متوقعة من Twist.")
            return data

    async def verify_code(self, phone: str, code: str) -> dict:
        clean_code = str(code).strip()
        if not clean_code.isdigit() or not 4 <= len(clean_code) <= 8:
            raise ValueError("كود التحقق غير صحيح.")
        payload = {
            "dial": "2" + format_phone(phone),
            "verifyCode": clean_code,
            "socialServiceName": "",
            "socialServiceToken": "",
        }
        async with self._client() as client:
            resp = await client.post("Dlogin/verify", json=payload, headers=DEFAULT_HEADERS)
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("استجابة غير متوقعة من Twist.")
            self.session.update(data)
            return data

    async def get_balance(self) -> int:
        async with self._client() as client:
            resp = await client.get("loyalty/balance", headers=self._auth_headers())
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict) or "balance" not in data:
                raise ValueError("تعذر قراءة الرصيد.")
            return int(data["balance"])

    async def get_tasks(self) -> dict:
        async with self._client() as client:
            resp = await client.get("user/v3/loyalty/achievements", headers=self._auth_headers())
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError("تعذر قراءة المهام.")

        categorized = {"new": [], "active": [], "completed": []}
        for sec in data.get("badges", []) if isinstance(data.get("badges"), list) else []:
            if not isinstance(sec, dict):
                continue
            sec_title = str(sec.get("title") or "").strip()
            for badge in sec.get("badges", []) if isinstance(sec.get("badges"), list) else []:
                if not isinstance(badge, dict):
                    continue
                rewarded = badge.get("rewarded") is True
                coins = badge.get("coins") or 0
                item = {
                    "id": badge.get("id"),
                    "title": str(badge.get("title") or "مهمة Twist").strip(),
                    "description": f"[{sec_title}] {clean_html(str(badge.get('description') or ''))}".strip(),
                    "status": "المكافأة مستلمة" if rewarded else "في انتظار استلام المكافأة",
                    "reward": f"{coins} Coins" if coins else "حسب التفاعل",
                    "raw": badge,
                }
                categorized["completed" if rewarded else "new"].append(item)

        for item in data.get("progress", []) if isinstance(data.get("progress"), list) else []:
            if not isinstance(item, dict):
                continue
            progress = item.get("progress") or 0
            total = item.get("total") or 0
            earned = item.get("earnedCoins") or 0
            task_obj = {
                "id": item.get("id"),
                "title": str(item.get("title") or "مهمة التقدم").strip(),
                "description": clean_html(str(item.get("description") or "")),
                "status": f"{progress}/{total}",
                "reward": f"{earned} Coins" if earned else "مكافأة تقدم",
            }
            if isinstance(progress, (int, float)) and isinstance(total, (int, float)) and total > 0 and progress >= total:
                categorized["completed"].append(task_obj)
            elif isinstance(progress, (int, float)) and progress > 0:
                categorized["active"].append(task_obj)
            else:
                categorized["new"].append(task_obj)

        return categorized
