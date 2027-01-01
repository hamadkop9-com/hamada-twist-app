import hashlib
import os
import uuid
import httpx
import logging
import asyncio
import random

logger = logging.getLogger(__name__)

BASE_URL = "https://api.twistmena.com/music/"
TIMEOUT = 20.0

_clients = {}
_working_proxies = []


def generate_device_headers(user_id: int):
    seed = f"twist_user_{user_id}".encode("utf-8")
    device_uuid = str(uuid.UUID(bytes=hashlib.md5(seed).digest()))
    device_token = hashlib.sha256(seed).hexdigest()

    return {
        "DEVICE_ID": device_uuid,
        "DEVICE_TOKEN": device_token,
        "TGDeviceId": device_uuid,
    }


async def initialize_proxy_pool():
    # Proxy pool is intentionally disabled.
    return


def set_custom_proxy(proxy_str: str):
    val = str(proxy_str or "").strip()
    if val and "://" not in val:
        val = "http://" + val
    os.environ["TWIST_EGYPT_PROXY"] = ''
    for client in list(_clients.values()):
        try:
            if not client.is_closed:
                asyncio.create_task(client.aclose())
        except Exception:
            pass
    _clients.clear()

def get_client(user_id: int):
    client = _clients.get(user_id)
    if client is None or client.is_closed:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Connection": "keep-alive",
            "PLATFORM": "android",
            "Accept-Language": "ar",
            "AppVersion": "4.39.0",
            "APP_VERSION": "4.39.0",
            "channel": "mobileapp",
            "User-Agent": "okhttp/4.9.2",
        }
        headers.update(generate_device_headers(user_id))

        egypt_proxies = [x.strip() for x in os.getenv("TWIST_EGYPT_PROXY", "").split(",") if x.strip()]
        if egypt_proxies:
            proxy = None
            logger.info("Twist client using configured Egypt proxy.")
        elif _working_proxies:
            proxy = None
            logger.info("Twist client using a tested proxy.")
        else:
            proxy = None
            logger.info("Twist client using direct connection.")

        client = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=TIMEOUT,
            headers=headers,
            proxy=proxy,
        )
        _clients[user_id] = client
    return client


async def close_client(user_id: int):
    """Close only one user's HTTP client."""
    client = _clients.pop(user_id, None)

    if client is None or client.is_closed:
        return

    try:
        await client.aclose()
    except Exception:
        logger.exception("Failed to close HTTP client for user %s", user_id)


async def close_clients(application=None):
    clients = list(_clients.values())
    _clients.clear()

    for client in clients:
        if client.is_closed:
            continue

        try:
            await client.aclose()
        except Exception:
            logger.exception("Failed to close an HTTP client during shutdown")


def format_phone(phone: str):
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


def build_send_code_payload(phone: str):
    return {"dial": "2" + format_phone(phone)}


def build_verify_payload(phone: str, code: str):
    code = str(code).strip()

    if not code.isdigit() or not 4 <= len(code) <= 8:
        raise ValueError("كود التحقق غير صحيح.")

    return {
        "dial": "2" + format_phone(phone),
        "verifyCode": code,
        "socialServiceName": "",
        "socialServiceToken": "",
    }


async def _post(user_id: int, endpoint: str, payload: dict):
    client = get_client(user_id)
    response = await client.post(endpoint, json=payload)

    if response.is_error:
        logger.error(
            "Twist API Error | Endpoint: %s | Status: %s | Response: %s",
            endpoint,
            response.status_code,
            response.text[:500],
        )

        try:
            error_data = response.json()
        except Exception:
            error_data = {}

        detail = ""
        if isinstance(error_data, dict):
            detail = (
                error_data.get("message")
                or error_data.get("error")
                or error_data.get("detail")
                or error_data.get("title")
                or ""
            )

        if not detail:
            detail = "السيرفر لم يوضح سبب الرفض."

        raise ValueError(
            f"Twist رفض الطلب (HTTP {response.status_code}): {str(detail)[:250]}"
        )

    data = response.json()

    if not isinstance(data, dict):
        raise ValueError("استجابة غير متوقعة من Twist.")

    return data


async def send_code(user_id: int, phone: str):
    return await _post(
        user_id,
        "Dlogin/sendCode",
        build_send_code_payload(phone),
    )


async def verify_code(user_id: int, phone: str, code: str):
    return await _post(
        user_id,
        "Dlogin/verify",
        build_verify_payload(phone, code),
    )


def _build_auth_headers(session: dict) -> dict:
    if not isinstance(session, dict):
        raise ValueError("جلسة Twist غير صالحة.")

    headers = {}
    header_map = {
        "tgDeviceId": "TGDeviceId",
        "tgToken": "TG-Token",
        "tgRefreshToken": "TG-Refresh-Token",
        "accessToken": "Access-Token",
    }

    for field, header in header_map.items():
        value = session.get(field)
        if value:
            headers[header] = str(value)

    if session.get("tgDeviceId"):
        headers["DEVICE_ID"] = str(session["tgDeviceId"])

    api_token = session.get("token")
    if api_token:
        headers["Authorization"] = f"Bearer {api_token}"

    if not headers:
        raise ValueError("جلسة Twist لا تحتوي على بيانات مصادقة.")

    return headers


def _get_retry_after(response):
    try:
        value = response.headers.get("Retry-After")
        return str(value).strip() if value else None
    except Exception:
        return None


def _raise_twist_http_error(response, endpoint: str):
    if not response.is_error:
        return

    try:
        data = response.json()
    except Exception:
        data = {}

    detail = ""
    if isinstance(data, dict):
        detail = (
            data.get("message")
            or data.get("error")
            or data.get("detail")
            or data.get("title")
            or ""
        )
    if not detail:
        detail = "السيرفر لم يوضح سبب الرفض."

    logger.error(
        "Twist API Error | Endpoint: %s | Status: %s",
        endpoint,
        response.status_code,
    )
    error = ValueError(
        f"Twist رفض الطلب {endpoint} "
        f"(HTTP {response.status_code}): {str(detail)[:250]}"
    )
    error.status_code = response.status_code
    error.retry_after = _get_retry_after(response)
    raise error

async def get_balance(user_id: int, session: dict) -> int:
    headers = _build_auth_headers(session)

    response = await get_client(user_id).get(
        "loyalty/balance",
        headers=headers,
    )
    _raise_twist_http_error(response, "loyalty/balance")

    data = response.json()

    if not isinstance(data, dict) or "balance" not in data:
        raise ValueError("استجابة الرصيد غير متوقعة من Twist.")

    try:
        return int(data["balance"])
    except (TypeError, ValueError):
        raise ValueError("قيمة الرصيد المستلمة غير صالحة.")


def _clean_html(text: str) -> str:
    import re
    text = re.sub(r"<br\s*/?>", " - ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return " ".join(text.split())


async def get_twist_tasks(user_id: int, session: dict) -> dict:
    headers = _build_auth_headers(session)
    headers["X-App-OS"] = "ANDROID"
    headers["X-App-Version"] = "4.39.0"

    response = await get_client(user_id).get(
        "user/v3/loyalty/achievements",
        headers=headers,
    )
    _raise_twist_http_error(response, "user/v3/loyalty/achievements")
    data = response.json()

    if not isinstance(data, dict):
        raise ValueError("استجابة المهام غير متوقعة من Twist.")


    categorized = {"new": [], "active": [], "completed": []}

    sections = data.get("badges", [])
    if isinstance(sections, list):
        for sec in sections:
            if not isinstance(sec, dict):
                continue

            section_title = str(sec.get("title") or "").strip()
            badges = sec.get("badges", [])

            if not isinstance(badges, list):
                continue

            for badge in badges:
                if not isinstance(badge, dict):
                    continue

                rewarded = badge.get("rewarded") is True
                coins = badge.get("coins") or 0

                task = {
                    "id": badge.get("id"),
                    "title": str(badge.get("title") or "مهمة Twist").strip(),
                    "description": (
                        f"[{section_title}] "
                        f"{_clean_html(str(badge.get('description') or ''))}"
                    ).strip(),
                    "status": (
                        "المكافأة مستلمة"
                        if rewarded else "في انتظار استلام المكافأة"
                    ),
                    "reward": f"{coins} Coins" if coins else "حسب التفاعل",
                    "rewarded": rewarded,
                "deepLink": badge.get("deepLink"),
                }

                if rewarded:
                    categorized["completed"].append(task)
                else:
                    categorized["new"].append(task)

    progress_items = data.get("progress", [])
    if isinstance(progress_items, list):
        for item in progress_items:
            if not isinstance(item, dict):
                continue

            progress = item.get("progress") or 0
            total = item.get("total") or 0
            earned = item.get("earnedCoins") or 0

            milestones = item.get("milestoneToCoins")
            if not isinstance(milestones, dict):
                milestones = {}

            try:
                next_coins = milestones.get(str(int(progress) + 1), 0)
            except (TypeError, ValueError):
                next_coins = 0

            if next_coins and earned:
                reward = f"{next_coins} Coins (المكتسب: {earned} Coins)"
            elif next_coins:
                reward = f"{next_coins} Coins"
            elif earned:
                reward = f"المكتسب: {earned} Coins"
            else:
                reward = "مكافأة تقدم"

            task = {
                "id": item.get("id"),
                "title": str(item.get("title") or "مهمة التقدم").strip(),
                "description": _clean_html(
                    str(item.get("description") or "")
                ),
                "status": f"{progress}/{total}",
                "reward": reward,
                "progress": progress,
                "total": total,
                "earnedCoins": earned,
                "progressType": item.get("progressType"),
                "consecutiveCount": item.get("consecutiveCount"),
                "resetsAt": item.get("resetsAt"),
            }

            if (
                isinstance(progress, (int, float))
                and isinstance(total, (int, float))
                and total > 0
                and progress >= total
            ):
                categorized["completed"].append(task)
            elif isinstance(progress, (int, float)) and progress > 0:
                categorized["active"].append(task)
            else:
                categorized["new"].append(task)

    return categorized



def build_task_plan(tasks: dict) -> dict:
    """إنشاء خطة محلية للمهام دون تنفيذ أي طلبات على Twist."""
    plan = {
        "completed": [],
        "needs_user": [],
        "unverified": [],
        "counts": {},
    }

    for category in ("new", "active", "completed"):
        items = tasks.get(category, [])
        if not isinstance(items, list):
            continue

        for task in items:
            if not isinstance(task, dict):
                continue

            item = {
                "id": task.get("id"),
                "title": str(task.get("title") or "مهمة Twist"),
                "status": str(task.get("status") or ""),
                "reward": str(task.get("reward") or ""),
                "category": category,
            }

            if category == "completed":
                plan["completed"].append(item)
            else:
                plan["needs_user"].append(item)
                plan["unverified"].append(item)

    plan["counts"] = {
        "completed": len(plan["completed"]),
        "needs_user": len(plan["needs_user"]),
        "unverified": len(plan["unverified"]),
    }

    return plan

async def get_twist_rewards(user_id: int, session: dict) -> dict:
    headers = _build_auth_headers(session)
    headers["X-App-OS"] = "ANDROID"
    headers["X-App-Version"] = "4.39.0"

    response = await get_client(user_id).get(
        "user/v2/loyalty/packages",
        headers=headers,
    )
    _raise_twist_http_error(response, "user/v2/loyalty/packages")

    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("استجابة المكافآت غير متوقعة من Twist.")

    balance = int(data.get("balance") or 0)
    rewards_list = []

    def extract_pkg(pkg: dict, category: str):
        if not isinstance(pkg, dict):
            return

        name = _clean_html(str(pkg.get("name") or "هدية Twist"))
        desc = _clean_html(str(pkg.get("description") or ""))
        cost = int(pkg.get("cost") or 0)
        available = bool(pkg.get("available", True))

        how_to = pkg.get("howToClaim")
        if not isinstance(how_to, dict):
            how_to = {}

        claim_steps = how_to.get("text")
        if not isinstance(claim_steps, list):
            claim_steps = []

        rewards_list.append({
            "id": str(pkg.get("id") or "").strip(),
            "category": category,
            "name": name,
            "description": desc,
            "cost": cost,
            "available": available,
            "can_afford": balance >= cost and available,
            "how_to_claim": [
                str(step).strip() for step in claim_steps if step
            ],
        })

    packages = data.get("packages")
    if not isinstance(packages, dict):
        packages = {}

    for key, label in [
        ("E_AND", "باقات اتصالات (&e)"),
        ("TWIST", "باقات Twist"),
    ]:
        items = packages.get(key)
        if isinstance(items, list):
            for pkg in items:
                extract_pkg(pkg, label)

    lifestyle = data.get("lifestyle")
    if isinstance(lifestyle, list):
        for category in lifestyle:
            if not isinstance(category, dict):
                continue

            category_name = _clean_html(
                str(category.get("name") or "هدايا متنوعة")
            )
            sub_packages = category.get("packages")

            if isinstance(sub_packages, list):
                for pkg in sub_packages:
                    extract_pkg(pkg, category_name)

    return {
        "balance": balance,
        "items": rewards_list,
    }


from datetime import datetime


async def get_twist_history(user_id: int, session: dict) -> list:
    headers = _build_auth_headers(session)
    headers["X-App-OS"] = "ANDROID"
    headers["X-App-Version"] = "4.39.0"

    response = await get_client(user_id).get(
        "user/loyalty/history",
        headers=headers,
    )
    response.raise_for_status()

    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("استجابة سجل العمليات غير متوقعة من Twist.")

    raw_list = data.get("data")
    if not isinstance(raw_list, list):
        raw_list = []

    history_items = []

    for item in raw_list:
        if not isinstance(item, dict):
            continue

        description = _clean_html(
            str(item.get("description") or item.get("type") or "عملية كوينز")
        )

        try:
            amount = int(item.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0

        direction = str(item.get("direction") or "").strip().upper()
        raw_date = item.get("date")
        date_str = ""

        if isinstance(raw_date, (int, float)) and raw_date > 0:
            timestamp = raw_date / 1000 if raw_date > 1e11 else raw_date
            date_str = datetime.fromtimestamp(timestamp).strftime(
                "%Y-%m-%d %H:%M"
            )

        history_items.append({
            "description": description,
            "amount": amount,
            "direction": direction,
            "date": date_str,
        })

    return history_items


async def execute_twist_task(user_id: int, session: dict, task_id: str, deep_link: str | None = None) -> dict:
    clean_id = str(task_id or "").strip()
    if not clean_id:
        return {"ok": False, "message": "معرّف المهمة غير صالح."}

    payload = {}
    if deep_link and "/artist/" in str(deep_link):
        artist_part = str(deep_link).split("/artist/")[-1].split("/")[0].strip()
        if artist_part.isdigit():
            payload = {"artistId": int(artist_part), "id": int(artist_part)}

    headers = _build_auth_headers(session)
    headers["X-App-OS"] = "ANDROID"
    headers["X-App-Version"] = "4.39.0"

    response = await get_client(user_id).post(
        f"loyalty/action/{clean_id}",
        headers=headers,
        json=payload,
    )

    try:
        data = response.json()
    except ValueError:
        data = {"raw": response.text[:200]}

    if response.is_error:
        msg = None
        if isinstance(data, dict):
            msg = data.get("message") or data.get("error")
        return {
            "ok": False,
            "status_code": response.status_code,
            "retry_after": _get_retry_after(response),
            "message": str(msg or f"فشل الطلب (HTTP {response.status_code})"),
            "data": data,
        }

    return {
        "ok": True,
        "status_code": response.status_code,
        "message": "تم قبول طلب الإرسال من Twist",
        "data": data,
    }


async def redeem_twist_reward(user_id: int, session: dict, package_id: str) -> dict:
    clean_id = str(package_id or "").strip()
    if not clean_id:
        return {"ok": False, "message": "معرّف الباقة غير صالح."}

    headers = _build_auth_headers(session)
    headers["X-App-OS"] = "ANDROID"
    headers["X-App-Version"] = "4.39.0"

    response = await get_client(user_id).post(
        f"loyalty/redeem/{clean_id}",
        headers=headers,
        json={},
    )

    try:
        data = response.json()
    except ValueError:
        data = {"raw": response.text[:200]}

    if response.is_error:
        msg = data.get("message") or data.get("error") if isinstance(data, dict) else None
        return {
            "ok": False,
            "status_code": response.status_code,
            "message": str(msg or f"فشل الاستبدال (HTTP {response.status_code})"),
            "data": data,
        }

    msg = data.get("message") if isinstance(data, dict) else None
    code = data.get("code") or data.get("voucherCode") if isinstance(data, dict) else None
    return {
        "ok": True,
        "status_code": response.status_code,
        "message": str(msg or "تم استبدال المكافأة بنجاح!"),
        "code": str(code) if code else "",
        "data": data,
    }


# ===== تجديد الجلسة تلقائيًا =====

_session_persister = None

def set_session_persister(fn):
    global _session_persister
    _session_persister = fn

async def _persist_session(session: dict) -> None:
    if _session_persister is None:
        return
    try:
        await _session_persister(session)
    except Exception:
        logger.exception("Failed to persist refreshed Twist session")

def _build_refresh_headers(user_id: int, session: dict) -> dict:
    dev = generate_device_headers(user_id)
    tg_device_id = str(session.get("tgDeviceId") or dev["DEVICE_ID"])
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Platform": "android",
        "clientPlatform": "ANDROID_AUTO",
        "AppVersion": "4.39.0",
        "APP_VERSION": "4.39.0",
        "DEVICE_ID": tg_device_id,
        "DEVICE_TOKEN": str(session.get("deviceToken") or dev["DEVICE_TOKEN"]),
        "TGDeviceId": tg_device_id,
        "sessionId": str(session.get("sessionId") or dev["DEVICE_ID"]),
    }
    for field, header in (
        ("token", "deadToken"),
        ("tgToken", "TG-Token"),
        ("tgRefreshToken", "TG-Refresh-Token"),
        ("accessToken", "Access-Token"),
    ):
        if session.get(field):
            headers[header] = str(session[field])
    return headers

async def refresh_session(user_id: int, session: dict) -> bool:
    if not isinstance(session, dict):
        return False
    refresh_token = str(session.get("refreshToken") or "").strip()
    if not refresh_token:
        return False
    try:
        response = await get_client(user_id).post(
            "mondia/getToken",
            headers=_build_refresh_headers(user_id, session),
            json={"refresh_token": refresh_token, "grant_type": "token"},
        )
    except Exception:
        logger.exception("Twist refresh transport failure")
        return False

    if response.is_error:
        logger.warning("Twist refresh rejected | HTTP=%s", response.status_code)
        return False

    try:
        data = response.json()
    except Exception:
        return False
    if not isinstance(data, dict):
        return False

    header = data.get("responseHeader")
    if isinstance(header, dict) and str(header.get("statusCode", "0")) not in ("0", ""):
        logger.warning("Twist refresh status=%s", header.get("statusCode"))
        return False

    id_token = data.get("idToken") or data.get("access_token") or data.get("accessToken")
    if not id_token:
        logger.warning("Twist refresh returned no token")
        return False

    session["token"] = str(id_token)
    if data.get("access_token"):
        session["accessToken"] = str(data["access_token"])
    if data.get("refresh_token"):
        session["refreshToken"] = str(data["refresh_token"])
    if data.get("tgAccessToken"):
        session["tgToken"] = str(data["tgAccessToken"])
    if data.get("tgRefreshToken"):
        session["tgRefreshToken"] = str(data["tgRefreshToken"])
    if data.get("tgDeviceId"):
        session["tgDeviceId"] = str(data["tgDeviceId"])
    if data.get("userId"):
        session["userId"] = str(data["userId"])

    await _persist_session(session)
    logger.info("Twist session refreshed")
    return True

def _apk_refresh_log(message: str) -> None:
    try:
        import datetime as _dt
        from pathlib import Path as _Path
        path = _Path.home() / "Hamada-Twist" / "apk_refresh.log"
        stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as fh:
            fh.write("%s | %s\n" % (stamp, message))
    except Exception:
        pass

def _exc_status_code(exc):
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None

def _looks_like_auth_failure(exc) -> bool:
    text = str(exc or "").casefold()
    for needle in ("401", "403", "unauthorized", "token expired", "invalid token", "access denied", "session expired"):
        if needle in text:
            return True
    return False

def _with_refresh(fn):
    async def wrapper(user_id, session, *args, **kwargs):
        try:
            return await fn(user_id, session, *args, **kwargs)
        except Exception as exc:
            status = _exc_status_code(exc)
            is_auth = status in (401, 403) or (status is None and _looks_like_auth_failure(exc))
            if is_auth and isinstance(session, dict):
                _apk_refresh_log("auth failure | status=%s | %s" % (status, str(exc)[:200]))
                if await refresh_session(user_id, session):
                    _apk_refresh_log("refreshed, retrying %s" % getattr(fn, "__name__", "?"))
                    return await fn(user_id, session, *args, **kwargs)
                _apk_refresh_log("refresh failed, giving up on this call")
            raise

    wrapper.__name__ = getattr(fn, "__name__", "wrapped")
    return wrapper

for _name in (
    "get_balance",
    "get_twist_tasks",
    "get_twist_rewards",
    "get_twist_history",
    "execute_twist_task",
    "redeem_twist_reward",
):
    if _name in globals() and callable(globals()[_name]):
        globals()[_name] = _with_refresh(globals()[_name])
