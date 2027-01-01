import asyncio
import hashlib
import html
import logging
import re
import uuid
from datetime import datetime
from urllib.parse import quote

import httpx
from config.settings import PROXY_URL

logger = logging.getLogger(__name__)

BASE_URL = "https://api.twistmena.com/music/"
TIMEOUT = httpx.Timeout(45.0, connect=15.0, read=45.0, write=20.0)

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_RETRYABLE_ERRORS = (
    httpx.ReadTimeout,
    httpx.ConnectTimeout,
    httpx.ConnectError,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)

_clients = {}
_working_proxies = []
_refresh_locks: dict[int, asyncio.Lock] = {}
_refresh_unsupported_users: set[int] = set()
_dead_refresh_eps: set[str] = set()


def _safe_int(value, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_valid_path_segment(value: str) -> bool:
    if not value:
        return False
    if any(ch in value for ch in ("/", "\\", "?", "#")) or ".." in value:
        return False
    return True


def _get_refresh_lock(user_id: int) -> asyncio.Lock:
    lock = _refresh_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _refresh_locks[user_id] = lock
    return lock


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
    return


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

        client = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=TIMEOUT,
            headers=headers,
            proxy=PROXY_URL or None,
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
    value = str(phone).translate(_ARABIC_DIGITS)
    value = re.sub(r"[\s\-().]+", "", value)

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
    code = str(code).translate(_ARABIC_DIGITS).strip()

    if not code.isdigit() or not 4 <= len(code) <= 8:
        raise ValueError("كود التحقق غير صحيح.")

    return {
        "dial": "2" + format_phone(phone),
        "verifyCode": code,
        "socialServiceName": "",
        "socialServiceToken": "",
    }


async def _post(user_id: int, endpoint: str, payload: dict):
    response = None
    last_exc = None
    for attempt in range(3):
        try:
            client = get_client(user_id)
            response = await client.post(endpoint, json=payload)
            break
        except _RETRYABLE_ERRORS as exc:
            last_exc = exc
            logger.warning(
                "Twist _post timeout/error on %s (attempt %d/3): %s",
                endpoint, attempt + 1, exc,
            )
            await close_client(user_id)
            if attempt < 2:
                await asyncio.sleep(2.0 * (attempt + 1))

    if response is None:
        raise last_exc or RuntimeError("Twist request failed without a response")

    if response.is_error:
        logger.error(
            "Twist API Error | Endpoint: %s | Status: %s",
            endpoint,
            response.status_code,
        )
        response.raise_for_status()

    try:
        data = response.json()
    except ValueError as exc:
        raise ValueError("استجابة غير صالحة (ليست JSON) من Twist.") from exc

    if not isinstance(data, dict):
        raise ValueError("استجابة غير متوقعة من Twist.")

    for nest in ("data", "result", "body", "payload", "response"):
        nested = data.get(nest)
        if isinstance(nested, dict):
            for k, v in nested.items():
                data.setdefault(k, v)

    hdr_map = {
        "tg-token": "tgToken",
        "tg-refresh-token": "tgRefreshToken",
        "access-token": "accessToken",
        "refresh-token": "refreshToken",
        "tgdeviceid": "tgDeviceId",
        "device-id": "tgDeviceId",
    }
    for h_key, d_key in hdr_map.items():
        val = response.headers.get(h_key)
        if val and not data.get(d_key):
            data[d_key] = val

    auth_hdr = response.headers.get("authorization")
    if auth_hdr and not data.get("token"):
        data["token"] = auth_hdr.replace("Bearer ", "").replace("bearer ", "").strip()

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


_SAFE_RETRY_POST_ENDPOINTS = frozenset({
    "register/getProfile",
    "register/createProfile",
})

_AUTH_ERROR_KEYWORDS = (
    "unauthorized",
    "token expired",
    "invalid token",
    "invalid id token",
    "invalid authorization",
    "session expired",
    "unauthenticated",
    "jwt expired",
)

_BUSINESS_DENIAL_KEYWORDS = (
    "not eligible",
    "insufficient",
    "already redeemed",
    "already claimed",
    "already completed",
    "daily limit",
    "limit reached",
    "out of stock",
    "quota",
    "not subscribed",
    "subscription required",
)


def _extract_error_texts(data) -> list[str]:
    texts: list[str] = []
    if not isinstance(data, dict):
        return texts
    if data.get("_non_json") and isinstance(data.get("_text"), str):
        texts.append(data["_text"])
    for field in ("message", "error", "description", "title", "detail"):
        val = data.get(field)
        if isinstance(val, str) and val.strip():
            texts.append(val)
    fault = data.get("fault")
    if isinstance(fault, dict):
        for field in ("message", "description", "detail"):
            val = fault.get(field)
            if isinstance(val, str) and val.strip():
                texts.append(val)
    header = data.get("responseHeader")
    if isinstance(header, dict):
        for field in ("statusDescription", "message"):
            val = header.get(field)
            if isinstance(val, str) and val.strip():
                texts.append(val)
    return texts


def _is_auth_failure(status_code: int | None, data=None) -> bool:
    if status_code == 401:
        return True
    texts = _extract_error_texts(data)
    combined_low = " | ".join(t.casefold() for t in texts)
    if any(k in combined_low for k in _AUTH_ERROR_KEYWORDS):
        return True
    if isinstance(data, dict):
        fault = data.get("fault")
        if isinstance(fault, dict):
            base_code = str(fault.get("baseCode") or "")
            fault_code = str(fault.get("code") or "")
            if base_code == "401" or fault_code in ("401", "4011"):
                return True
        header = data.get("responseHeader")
        if isinstance(header, dict):
            if str(header.get("statusCode") or "") == "401":
                return True
    if status_code == 403:
        if combined_low and any(k in combined_low for k in _BUSINESS_DENIAL_KEYWORDS):
            return False
        return True
    return False

def _body_hint(data) -> str:
    if isinstance(data, dict):
        if data.get("_non_json"):
            return (data.get("_text") or "").strip()[:200] or "(non-json reply)"
        fault = data.get("fault")
        if isinstance(fault, dict):
            f_msg = fault.get("message")
            f_code = fault.get("code") or fault.get("baseCode")
            if isinstance(f_msg, str) and f_msg.strip():
                hint = f_msg.strip()[:180]
                if f_code is not None and str(f_code).strip():
                    hint = f"{hint} (code {f_code})"
                return hint[:200]
        for field in ("message", "error", "description", "title", "detail"):
            val = data.get(field)
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
        header = data.get("responseHeader")
        if isinstance(header, dict):
            for field in ("statusDescription", "message", "statusCode"):
                if header.get(field):
                    return str(header[field])[:200]
    return ""


def _ensure_ok(response, data):
    if not response.is_error:
        return
    hint = _body_hint(data)
    _refresh_log(None, "api error | HTTP=%s | %s" % (response.status_code, hint[:300]))
    msg = "HTTP %s" % response.status_code
    if response.status_code in (401, 403):
        msg += " - التوكن انتهى أو الحساب مش مفعل. سجل دخول من زر دخول برقم الهاتف"
    if hint:
        msg += ": " + hint
    raise httpx.HTTPStatusError(msg, request=response.request, response=response)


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
        "DEVICE_TOKEN": str(session.get("deviceToken") or ""),
        "TGDeviceId": tg_device_id,
        "sessionId": str(session.get("sessionId") or dev["DEVICE_ID"]),
    }
    if session.get("token"):
        headers["deadToken"] = str(session["token"])
    if session.get("tgToken"):
        headers["TG-Token"] = str(session["tgToken"])
    if session.get("tgRefreshToken"):
        headers["TG-Refresh-Token"] = str(session["tgRefreshToken"])
    if session.get("accessToken"):
        headers["Access-Token"] = str(session["accessToken"])
    return headers


def _extract_refreshed_tokens(payload: dict, response: httpx.Response, base_session: dict) -> dict | None:
    if not isinstance(payload, dict):
        return None
    flat = dict(payload)
    for nest in ("data", "result", "body", "payload", "response"):
        nested = flat.get(nest)
        if isinstance(nested, dict):
            for k, v in nested.items():
                flat.setdefault(k, v)

    id_token = flat.get("idToken") or flat.get("token")
    access_token = flat.get("access_token") or flat.get("accessToken")
    refresh_token = flat.get("refresh_token") or flat.get("refreshToken")
    tg_token = flat.get("tgAccessToken") or flat.get("tgToken")
    tg_device_id = flat.get("tgDeviceId")
    tg_refresh_token = flat.get("tgRefreshToken")
    ext_user_id = flat.get("userId")

    hdr_map = {
        "tg-token": "tgToken",
        "tg-refresh-token": "tgRefreshToken",
        "access-token": "accessToken",
        "refresh-token": "refreshToken",
        "tgdeviceid": "tgDeviceId",
    }
    hdr_vals = {f: response.headers.get(h) for h, f in hdr_map.items() if response.headers.get(h)}
    auth_hdr = response.headers.get("authorization")
    if auth_hdr and not id_token:
        id_token = auth_hdr.replace("Bearer ", "").replace("bearer ", "").strip()

    id_token = id_token or None
    access_token = access_token or hdr_vals.get("accessToken") or None
    refresh_token = refresh_token or hdr_vals.get("refreshToken") or None
    tg_token = tg_token or hdr_vals.get("tgToken") or None
    tg_device_id = tg_device_id or hdr_vals.get("tgDeviceId") or None
    tg_refresh_token = tg_refresh_token or hdr_vals.get("tgRefreshToken") or None

    if not any((id_token, access_token, tg_token)):
        return None

    updated = dict(base_session)
    if id_token:
        updated["token"] = str(id_token)
    if access_token:
        updated["accessToken"] = str(access_token)
    if refresh_token:
        updated["refreshToken"] = str(refresh_token)
    if tg_token:
        updated["tgToken"] = str(tg_token)
    if tg_device_id:
        updated["tgDeviceId"] = str(tg_device_id)
    if tg_refresh_token:
        updated["tgRefreshToken"] = str(tg_refresh_token)
    if ext_user_id:
        updated["userId"] = str(ext_user_id)
    return updated

def _persist_refreshed_session(user_id: int, account_id: int | None, updated_session: dict) -> bool:
    from bot.database.db import get_twist_account, update_twist_session

    target_account_id = account_id
    if target_account_id is None:
        active = get_twist_account(user_id)
        if active is not None and active["id"] is not None:
            target_account_id = int(active["id"])
    if target_account_id is None:
        logger.warning("Cannot persist refreshed Twist session: no account_id resolved for user %s", user_id)
        return False
    return bool(update_twist_session(user_id, target_account_id, updated_session))


async def refresh_twist_session(
    user_id: int,
    session: dict,
    account_id: int | None = None,
) -> dict | None:
    """Refresh Twist session tokens via POST mondia/getToken without logging sensitive values."""
    if not isinstance(session, dict):
        return None
    initial_refresh = str(session.get("refreshToken") or "").strip()
    if not initial_refresh:
        _refresh_log(user_id, "skipped: session has no refreshToken")
        return None

    lock = _get_refresh_lock(int(user_id))
    async with lock:
        previous = _LAST_REFRESH.get(int(user_id))
        if previous and previous.get("from") == initial_refresh and previous.get("session"):
            _refresh_log(user_id, "reused the session another task just refreshed")
            return dict(previous["session"])

        current_refresh = str(session.get("refreshToken") or "").strip()
        if not current_refresh:
            return None

        req_headers = _build_refresh_headers(int(user_id), session)
        payload = {"refresh_token": current_refresh, "grant_type": "token"}

        try:
            client = get_client(int(user_id))
            response = await client.post("mondia/getToken", headers=req_headers, json=payload)
        except Exception as exc:
            _refresh_log(user_id, "transport failure: %s" % type(exc).__name__)
            await close_client(int(user_id))
            return None

        if response.is_error:
            _refresh_log(user_id, "rejected | HTTP=%s | %s" % (response.status_code, (response.text or "")[:200]))
            return None

        try:
            data = response.json() if response.content else {}
        except ValueError:
            _refresh_log(user_id, "non-JSON refresh body")
            return None

        updated = _extract_refreshed_tokens(data, response, session)
        if not updated:
            keys = ",".join(sorted(k for k in data if isinstance(k, str)))[:200]
            _refresh_log(user_id, "no usable token fields | keys=%s" % keys)
            return None

        try:
            persisted = _persist_refreshed_session(int(user_id), account_id, updated)
            if not persisted:
                _refresh_log(user_id, "refreshed but DB update returned False")
        except Exception as exc:
            _refresh_log(user_id, "persist failed: %s" % type(exc).__name__)
            return None

        _LAST_REFRESH[int(user_id)] = {"from": initial_refresh, "session": dict(updated)}
        _refresh_unsupported_users.discard(int(user_id))
        got = ",".join(sorted(k for k in updated if k in ("token", "accessToken", "refreshToken", "tgToken", "tgRefreshToken")))
        _refresh_log(user_id, "refreshed ok | fields=%s" % got)
        return updated


async def _send_with_retry(
    user_id: int,
    method: str,
    endpoint: str,
    req_headers: dict,
    json_payload: dict | None = None,
) -> httpx.Response:
    method = method.upper()
    attempts = 3 if method == "GET" else 1
    for attempt in range(attempts):
        try:
            client = get_client(user_id)
            if method == "GET":
                return await client.get(endpoint, headers=req_headers)
            if method == "PUT":
                return await client.put(endpoint, headers=req_headers, json=json_payload)
            if method == "DELETE":
                return await client.delete(endpoint, headers=req_headers)
            return await client.post(endpoint, headers=req_headers, json=json_payload)
        except _RETRYABLE_ERRORS:
            logger.warning("Twist request transport error | method=%s endpoint=%s attempt=%s/%s", method, endpoint, attempt + 1, attempts)
            await close_client(user_id)
            if method != "GET" or attempt + 1 >= attempts:
                raise
            await asyncio.sleep(2.5 * (attempt + 1))
    raise RuntimeError("Twist request failed without a response")


_LAST_REFRESH: dict[int, dict] = {}

def _refresh_log(user_id, message: str) -> None:
    """Append one diagnostic line to twist_refresh.log. Never writes token values."""
    try:
        import datetime as _dt
        from pathlib import Path as _Path
        path = _Path.home() / "Hamada-Twist" / "twist_refresh.log"
        stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        who = "user=-" if user_id is None else "user=%s" % user_id
        with path.open("a", encoding="utf-8") as fh:
            fh.write("%s | %s | %s\n" % (stamp, who, message))
    except Exception:
        pass

def _can_auto_replay_after_refresh(method: str, endpoint: str) -> bool:
    # A request rejected by the auth check never executed, so replaying it after a
    # successful refresh is safe for any method, POST included.
    return True


async def _request_with_refresh(
    user_id: int,
    session: dict,
    method: str,
    endpoint: str,
    *,
    headers: dict | None = None,
    json_payload: dict | None = None,
    account_id: int | None = None,
) -> tuple[httpx.Response, dict]:
    current_session = dict(session) if isinstance(session, dict) else {}
    req_headers = _build_auth_headers(current_session)
    if headers:
        req_headers.update(headers)
    resp = await _send_with_retry(user_id, method, endpoint, req_headers, json_payload)
    try:
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            data = {"_raw": data}
    except ValueError:
        data = {"_non_json": True, "_text": (resp.text or "")[:300]}

    if _is_auth_failure(resp.status_code, data):
        refreshed = await refresh_twist_session(user_id, current_session, account_id=account_id)
        if refreshed:
            session.clear()
            session.update(refreshed)
            if _can_auto_replay_after_refresh(method, endpoint):
                retry_headers = _build_auth_headers(refreshed)
                if headers:
                    retry_headers.update(headers)
                resp = await _send_with_retry(user_id, method, endpoint, retry_headers, json_payload)
                try:
                    data = resp.json() if resp.content else {}
                    if not isinstance(data, dict):
                        data = {"_raw": data}
                except ValueError:
                    data = {"_non_json": True, "_text": (resp.text or "")[:300]}
            else:
                logger.info("Session refreshed on non-idempotent POST %s; skipping automatic replay", endpoint)
    return resp, data


async def get_balance(user_id: int, session: dict, account_id: int | None = None) -> int:
    response, data = await _request_with_refresh(
        user_id,
        session,
        "GET",
        "loyalty/balance",
        account_id=account_id,
    )
    _ensure_ok(response, data)

    if not isinstance(data, dict) or "balance" not in data:
        raise ValueError("استجابة الرصيد غير متوقعة من Twist.")

    raw_balance = data["balance"]
    if isinstance(raw_balance, bool) or raw_balance is None:
        raise ValueError("قيمة الرصيد المستلمة غير صالحة.")

    try:
        return int(raw_balance)
    except (TypeError, ValueError):
        raise ValueError("قيمة الرصيد المستلمة غير صالحة.")


def _clean_html(text: str) -> str:
    text = html.unescape(text)
    text = re.sub(r"<br\s*/?>", " - ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return " ".join(text.split())


async def get_twist_tasks(user_id: int, session: dict, account_id: int | None = None) -> dict:
    response, data = await _request_with_refresh(
        user_id,
        session,
        "GET",
        "user/v3/loyalty/achievements",
        headers={"X-App-OS": "ANDROID", "X-App-Version": "4.39.0"},
        account_id=account_id,
    )
    _ensure_ok(response, data)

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
                coins = _safe_int(badge.get("coins"), 0)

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

            progress = _safe_int(item.get("progress"), 0)
            total = _safe_int(item.get("total"), 0)
            earned = _safe_int(item.get("earnedCoins"), 0)

            milestones = item.get("milestoneToCoins")
            if not isinstance(milestones, dict):
                milestones = {}

            next_step = None
            next_coins = 0
            parsed_milestones = []
            for k, v in milestones.items():
                if isinstance(k, bool):
                    continue
                try:
                    step_num = int(k)
                except (TypeError, ValueError):
                    continue
                coins_num = _safe_int(v, 0)
                if step_num > progress and coins_num > 0:
                    parsed_milestones.append((step_num, coins_num))
            if parsed_milestones:
                next_step, next_coins = min(parsed_milestones, key=lambda pair: pair[0])

            if next_coins:
                reward_part = (
                    f"{next_coins} Coins"
                    if next_step == progress + 1
                    else f"{next_coins} Coins (عند {next_step})"
                )
                reward = (
                    f"{reward_part} (المكتسب: {earned} Coins)"
                    if earned
                    else reward_part
                )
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

            if total > 0 and progress >= total:
                categorized["completed"].append(task)
            elif progress > 0:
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


async def get_twist_rewards(user_id: int, session: dict, account_id: int | None = None) -> dict:
    response, data = await _request_with_refresh(
        user_id,
        session,
        "GET",
        "user/v2/loyalty/packages",
        headers={"X-App-OS": "ANDROID", "X-App-Version": "4.39.0"},
        account_id=account_id,
    )
    _ensure_ok(response, data)

    if not isinstance(data, dict):
        raise ValueError("استجابة المكافآت غير متوقعة من Twist.")

    balance = _safe_int(data.get("balance"), 0)
    rewards_list = []

    def extract_pkg(pkg: dict, category: str):
        if not isinstance(pkg, dict):
            return

        name = _clean_html(str(pkg.get("name") or "هدية Twist"))
        desc = _clean_html(str(pkg.get("description") or ""))
        cost = _safe_int(pkg.get("cost"), 0)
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
        ("E_AND", "باقات &e"),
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


async def get_twist_history(user_id: int, session: dict, account_id: int | None = None) -> list:
    response, data = await _request_with_refresh(
        user_id,
        session,
        "GET",
        "user/loyalty/history",
        headers={"X-App-OS": "ANDROID", "X-App-Version": "4.39.0"},
        account_id=account_id,
    )
    _ensure_ok(response, data)

    if not isinstance(data, dict):
        raise ValueError("استجابة سجل العمليات غير متوقعة من Twist.")

    raw_list = []
    if isinstance(data, dict) and isinstance(data.get("data"), list):
        raw_list.extend(data["data"])

    pages = 1
    while pages < 20:
        token = str(data.get("paginationTokens") or "").strip() if isinstance(data, dict) else ""
        if not token:
            break
        response, data = await _request_with_refresh(
            user_id,
            session,
            "GET",
            "user/loyalty/history?paginationToken=" + quote(token, safe=""),
            headers={"X-App-OS": "ANDROID", "X-App-Version": "4.39.0"},
            account_id=account_id,
        )
        _ensure_ok(response, data)
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            raw_list.extend(data["data"])
        pages += 1

    history_items = []

    for item in raw_list:
        if not isinstance(item, dict):
            continue

        description = _clean_html(
            str(item.get("description") or item.get("type") or "عملية كوينز")
        )
        amount = _safe_int(item.get("amount"), 0)
        direction = str(item.get("direction") or "").strip().upper()
        raw_date = item.get("date")
        date_str = ""

        if (
            not isinstance(raw_date, bool)
            and isinstance(raw_date, (int, float))
            and raw_date > 0
        ):
            timestamp = raw_date / 1000 if raw_date > 1e11 else raw_date
            try:
                date_str = datetime.fromtimestamp(timestamp).strftime(
                    "%Y-%m-%d %H:%M"
                )
            except (OverflowError, OSError, ValueError):
                date_str = ""

        history_items.append({
            "description": description,
            "amount": amount,
            "direction": direction,
            "date": date_str,
        })

    return history_items


def _log_operation_response(endpoint: str, response, data):
    """Log response structure only; never log tokens or response bodies."""
    is_json = isinstance(data, dict)
    keys = sorted(str(k) for k in data.keys())[:30] if is_json else []

    header = data.get("responseHeader") if is_json else None
    header_keys = (
        sorted(str(k) for k in header.keys())[:20]
        if isinstance(header, dict) else []
    )

    app_status = None
    if isinstance(header, dict):
        value = header.get("statusCode")
        if not isinstance(value, bool) and isinstance(value, (int, float)):
            app_status = str(value)
        elif isinstance(value, str) and value.isdigit():
            app_status = value[:12]

    denial_hint = False
    if is_json:
        for field in ("message", "error", "description"):
            value = data.get(field)
            if isinstance(value, str):
                lowered = value.casefold()
                if any(term in lowered for term in (
                    "access denied", "unauthorized",
                    "forbidden", "token expired",
                )):
                    denial_hint = True
                    break

    if response.is_error:
        logger.error(
            "Twist API error | HTTP=%s | endpoint=%s",
            response.status_code, endpoint
        )
    logger.info(
        "Twist operation diagnostic | endpoint=%s | HTTP=%s | "
        "JSON=%s | keys=%s | header_keys=%s | app_status=%s | "
        "denial_hint=%s",
        endpoint,
        response.status_code,
        is_json,
        keys,
        header_keys,
        app_status,
        denial_hint,
    )


def _extract_deeplink_id(link_str: str, marker: str) -> str:
    raw = link_str.split(marker, 1)[-1]
    return raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()


async def _execute_twist_task_orig(
    user_id: int,
    session: dict,
    task_id: str,
    deep_link: str | None = None,
    account_id: int | None = None,
) -> dict:
    clean_id = str(task_id or "").strip()
    if not _is_valid_path_segment(clean_id):
        return {"ok": False, "message": "معرّف المهمة غير صالح."}

    payload = {}
    link_str = str(deep_link or "")
    if "/artist/" in link_str:
        val = _extract_deeplink_id(link_str, "/artist/")
        if val.isdigit():
            payload = {"artistId": int(val), "id": int(val)}
    elif "/playlist/" in link_str:
        val = _extract_deeplink_id(link_str, "/playlist/")
        if val.isdigit():
            payload = {"playlistId": int(val), "id": int(val)}
    elif "/radioLive/" in link_str:
        val = _extract_deeplink_id(link_str, "/radioLive/")
        if val.isdigit():
            payload = {"radioId": int(val), "stationId": int(val), "id": int(val)}
    elif "/radio/" in link_str:
        val = _extract_deeplink_id(link_str, "/radio/")
        if val.isdigit():
            payload = {"radioId": int(val), "stationId": int(val), "id": int(val)}

    encoded_id = quote(clean_id, safe="")
    endpoint = f"loyalty/action/{encoded_id}"
    response, data = await _request_with_refresh(
        user_id,
        session,
        "POST",
        endpoint,
        headers={"X-App-OS": "ANDROID", "X-App-Version": "4.39.0"},
        json_payload=payload,
        account_id=account_id,
    )

    _log_operation_response(endpoint, response, data)

    if response.is_error:
        msg = _body_hint(data)
        return {
            "ok": False,
            "status_code": response.status_code,
            "message": msg or f"فشل الطلب (HTTP {response.status_code})",
            "retry_after": response.headers.get("Retry-After"),
            "data": data,
        }

    if isinstance(data, dict):
        inner_codes = [str(data.get("statusCode") or ""), str(data.get("code") or "")]
        if isinstance(data.get("fault"), dict):
            inner_codes.append(str(data["fault"].get("code") or ""))
            inner_codes.append(str(data["fault"].get("baseCode") or ""))
        if isinstance(data.get("responseHeader"), dict):
            inner_codes.append(str(data["responseHeader"].get("statusCode") or ""))
        hint_low = _body_hint(data).casefold()
        if "429" in inner_codes or "too many" in hint_low or "rate limit" in hint_low:
            return {
                "ok": False,
                "status_code": 429,
                "message": _body_hint(data) or "حد الطلبات (429)",
                "retry_after": response.headers.get("Retry-After") or data.get("retryAfter"),
                "data": data,
            }

    return {
        "ok": True,
        "status_code": response.status_code,
        "message": "تم قبول طلب الإرسال من Twist",
        "data": data,
    }


async def probe_endpoint(
    user_id: int,
    session: dict,
    path: str,
    payload: dict | None = None,
    account_id: int | None = None,
) -> dict:
    """Debug probe: POST an arbitrary API path and return the raw response."""
    clean_path = str(path or "").strip().lstrip("/")
    if not clean_path or "://" in clean_path or ".." in clean_path:
        raise ValueError("مسار الـ API غير صالح.")

    response, data = await _request_with_refresh(
        user_id,
        session,
        "POST",
        clean_path,
        json_payload=payload or {},
        account_id=account_id,
    )
    return {"status": response.status_code, "data": data}


async def get_twist_profile(user_id: int, session: dict, account_id: int | None = None) -> dict:
    """Read-only probe: register/getProfile."""
    response, data = await _request_with_refresh(
        user_id,
        session,
        "POST",
        "register/getProfile",
        json_payload={},
        account_id=account_id,
    )
    return {"status": response.status_code, "data": data}


async def redeem_twist_reward(
    user_id: int,
    session: dict,
    package_id: str,
    account_id: int | None = None,
) -> dict:
    clean_id = str(package_id or "").strip()
    if not _is_valid_path_segment(clean_id):
        return {"ok": False, "message": "معرّف الباقة غير صالح."}

    encoded_id = quote(clean_id, safe="")
    endpoint = f"loyalty/redeem/{encoded_id}"
    response, data = await _request_with_refresh(
        user_id,
        session,
        "POST",
        endpoint,
        headers={"X-App-OS": "ANDROID", "X-App-Version": "4.39.0"},
        json_payload={},
        account_id=account_id,
    )

    _log_operation_response(endpoint, response, data)

    if response.is_error:
        msg = _body_hint(data)
        return {
            "ok": False,
            "status_code": response.status_code,
            "message": msg or f"فشل الاستبدال (HTTP {response.status_code})",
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


async def initialize_twist_profile(user_id: int, session: dict, account_id: int | None = None) -> None:
    """Trigger initial profile & loyalty sync endpoints just like opening the official app."""
    warmup_endpoints = [
        "register/createProfile",
        "register/getProfile",
    ]
    for idx, ep in enumerate(warmup_endpoints):
        try:
            await _request_with_refresh(
                user_id,
                session,
                "POST",
                ep,
                headers={"X-App-OS": "ANDROID", "X-App-Version": "4.39.0"},
                json_payload={},
                account_id=account_id,
            )
            if idx < len(warmup_endpoints) - 1:
                await asyncio.sleep(0.5)
        except Exception as exc:
            logger.debug("Warmup endpoint %s skipped/failed for user %s: %s", ep, user_id, exc)


MONTHLY_UNIT_LIMIT = 2000

def _units_from_description(text: str) -> int:
    if not text:
        return 0
    for pattern in (
        r"(\d+)\s*وحد[ةه]",
        r"(\d+)\s*وحدات",
        r"(\d+)\s*units?",
        r"EAND[_\s]*(\d+)",
    ):
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            return int(m.group(1))
    if "خصم" in text or "discount" in text.lower():
        return 0
    nums = re.findall(r"\d+", text)
    if nums:
        n = int(nums[0])
        if n >= 50:
            return n
    return 0

def monthly_units_summary(items) -> tuple:
    now = datetime.now()
    prefix = now.strftime("%Y-%m")
    used = 0
    for it in items or []:
        if not isinstance(it, dict):
            continue
        if str(it.get("direction") or "").upper() != "DEBIT":
            continue
        if not str(it.get("date") or "").startswith(prefix):
            continue
        if int(it.get("amount") or 0) <= 0:
            continue
        used += _units_from_description(str(it.get("description") or ""))
    left = MONTHLY_UNIT_LIMIT - used
    if left < 0:
        left = 0
    return used, left, MONTHLY_UNIT_LIMIT


# ---- added: real account actions ----
import random as _random
import uuid as _uuid

_APP_HDRS = {"X-App-OS": "ANDROID", "X-App-Version": "11.9.0"}

async def _pick_track(user_id, session, account_id=None, playlist_id=5764333):
    resp, data = await _request_with_refresh(
        user_id, session, "GET", "songs/getPlaylistsSongs/%s" % playlist_id,
        headers=_APP_HDRS,
        account_id=account_id,
    )
    items = (data or {}).get("items") or (data or {}).get("songs") or []
    ids = []
    for it in items:
        if isinstance(it, dict):
            song_obj = it.get("song") if isinstance(it.get("song"), dict) else it
            sid = song_obj.get("id")
            if sid:
                ids.append(sid)
    if not ids:
        raise RuntimeError("no songs in playlist %s" % playlist_id)
    return _random.choice(ids)

async def _pick_artist_track(user_id, session, artist_id, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "GET", "songs/getArtistSongs/%s/song" % int(artist_id),
        headers=_APP_HDRS,
        account_id=account_id,
    )
    items = (data or {}).get("items") or (data or {}).get("songs") or []
    ids = []
    for it in items:
        if isinstance(it, dict):
            song_obj = it.get("song") if isinstance(it.get("song"), dict) else it
            sid = song_obj.get("id")
            if sid:
                ids.append(sid)
    if not ids:
        return await _pick_track(user_id, session, account_id=account_id)
    return _random.choice(ids)

async def _report_stream_v2(
    user_id,
    session,
    track_id,
    seconds=30,
    source="HOME",
    source_id=0,
    wait_seconds=3,
    account_id=None,
):
    if wait_seconds > 0:
        await asyncio.sleep(wait_seconds)
    entry = {
        "trackId": str(track_id),
        "seconds": str(max(15, int(seconds))),
        "source": str(source),
        "sourceId": int(source_id or 0),
        "audioQuality": "HIGH",
        "country": "EG",
        "description": "",
        "fileSource": "STREAMING",
        "guid": str(_uuid.uuid4()),
        "latitude": 0.0,
        "logPlayType": "PLAY",
        "longitude": 0.0,
        "recommendationId": "",
    }
    resp, data = await _request_with_refresh(
        user_id,
        session,
        "POST",
        "streamingV2/reportSongStreamingV2",
        headers=_APP_HDRS,
        json_payload={
            "logList": [
                {
                    "dateTime": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S.000"),
                    "log": entry,
                }
            ]
        },
        account_id=account_id,
    )
    return {"track_id": str(track_id), "status": getattr(resp, "status_code", None), "data": data}

async def like_song(user_id, session, track_id=None, account_id=None):
    if not track_id:
        track_id = await _pick_track(user_id, session, account_id=account_id)
    resp, data = await _request_with_refresh(
        user_id, session, "PUT", "favorite/like/%s" % int(track_id),
        headers=_APP_HDRS,
        account_id=account_id,
    )
    return {"track_id": track_id, "status": getattr(resp, "status_code", None), "data": data}

async def download_song(user_id, session, track_id=None, account_id=None):
    if not track_id:
        track_id = await _pick_track(user_id, session, account_id=account_id)
    resp, data = await _request_with_refresh(
        user_id, session, "POST", "fetch/download",
        headers=_APP_HDRS,
        json_payload={"trackId": str(track_id), "songId": int(track_id), "id": int(track_id)},
        account_id=account_id,
    )
    return {"track_id": track_id, "status": getattr(resp, "status_code", None), "data": data}

async def share_item(user_id, session, item_id=None, item_type="TRACK", account_id=None):
    if not item_id:
        item_id = await _pick_track(user_id, session, account_id=account_id)
    resp, data = await _request_with_refresh(
        user_id, session, "POST", "plus/share",
        headers=_APP_HDRS,
        json_payload={"songId": int(item_id), "id": int(item_id), "type": str(item_type)},
        account_id=account_id,
    )
    return {"id": item_id, "status": getattr(resp, "status_code", None), "data": data}

async def check_and_vote_poll(user_id, session, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "GET", "gamification/sessions?type=POLL",
        headers=_APP_HDRS,
        account_id=account_id,
    )
    return {"status": getattr(resp, "status_code", None), "data": data}

async def report_radio_stream(user_id, session, station_id=136963, account_id=None):
    await _request_with_refresh(
        user_id, session, "GET", "home/radioStation",
        headers=_APP_HDRS,
        account_id=account_id,
    )
    resp, data = await _request_with_refresh(
        user_id, session, "POST", "radio/report",
        headers=_APP_HDRS,
        json_payload={"stationId": int(station_id), "status": "PLAYING", "totalDuration": 30},
        account_id=account_id,
    )
    return {"station_id": station_id, "status": getattr(resp, "status_code", None), "data": data}

async def report_podcast_stream(user_id, session, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "POST", "podcast/report",
        headers=_APP_HDRS,
        json_payload=[{
            "channelId": "1",
            "episodeId": "1",
            "episodeImage": "",
            "listenedDuration": "30",
            "totalDuration": "300",
        }],
        account_id=account_id,
    )
    return {"status": getattr(resp, "status_code", None), "data": data}

async def report_audiobook_progress(user_id, session, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "POST", "me/audiobooks/progress",
        headers=_APP_HDRS,
        json_payload={"episodeId": "1", "durationSeconds": 300, "positionSeconds": 30},
        account_id=account_id,
    )
    return {"status": getattr(resp, "status_code", None), "data": data}

async def touch_my_playlists(user_id, session, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "GET", "myPlaylist/getMyCreatedPlaylists",
        headers=_APP_HDRS,
        account_id=account_id,
    )
    return {"status": getattr(resp, "status_code", None), "data": data}

async def watch_video_action(user_id, session, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "GET", "me/videos",
        headers=_APP_HDRS,
        account_id=account_id,
    )
    return {"status": getattr(resp, "status_code", None), "data": data}

async def favorite_artists_action(user_id, session, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "GET", "favorite/get",
        headers=_APP_HDRS,
        account_id=account_id,
    )
    return {"status": getattr(resp, "status_code", None), "data": data}

async def echo_song_action(user_id, session, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "GET", "voiceRecognition",
        headers=_APP_HDRS,
        account_id=account_id,
    )
    return {"status": getattr(resp, "status_code", None), "data": data}

async def update_profile_action(user_id, session, account_id=None):
    resp, data = await _request_with_refresh(
        user_id, session, "POST", "register/updateProfile",
        headers=_APP_HDRS,
        json_payload={},
        account_id=account_id,
    )
    return {"status": getattr(resp, "status_code", None), "data": data}

async def execute_twist_task(user_id, session, task_id, deep_link=None, account_id=None):
    tid = str(task_id or "").strip()
    link_str = str(deep_link or "")
    try:
        if tid == "LIKE_SONG":
            await like_song(user_id, session, account_id=account_id)
        elif tid == "DOWNLOAD_SONG":
            await download_song(user_id, session, account_id=account_id)
        elif tid in ("ADD_TO_PLAYLIST", "CREATE_PLAYLIST"):
            await touch_my_playlists(user_id, session, account_id=account_id)
        elif tid in ("SHARE", "SHARE_SONG", "SHARE_TRACK"):
            await share_item(user_id, session, item_type="TRACK", account_id=account_id)
        elif tid == "SHARE_PLAYLIST":
            await share_item(user_id, session, item_id=5764333, item_type="PLAYLIST", account_id=account_id)
        elif tid == "POLLS":
            await check_and_vote_poll(user_id, session, account_id=account_id)
        elif tid == "WATCH_VIDEO":
            await watch_video_action(user_id, session, account_id=account_id)
        elif tid == "CHOSE_FAVORITE_ARTISTS":
            await favorite_artists_action(user_id, session, account_id=account_id)
        elif tid == "ECHO_SONG":
            await echo_song_action(user_id, session, account_id=account_id)
        elif tid == "COMPLETE_PROFILE":
            await update_profile_action(user_id, session, account_id=account_id)
        elif tid == "SIGNUP":
            await initialize_twist_profile(user_id, session, account_id=account_id)
        elif tid in ("QURAN_RADIO", "FIRST_RADIO_OF_THE_DAY", "FIRST_TWIST_LIVE_RADIO_OF_THE_DAY"):
            st_id = 136963
            if "/radioLive/" in link_str:
                val = _extract_deeplink_id(link_str, "/radioLive/")
                if val.isdigit():
                    st_id = int(val)
            await report_radio_stream(user_id, session, station_id=st_id, account_id=account_id)
        elif tid == "FIRST_PODCAST_OF_THE_DAY":
            await report_podcast_stream(user_id, session, account_id=account_id)
        elif tid == "FIRST_AUDIOBOOK_OF_THE_DAY":
            await report_audiobook_progress(user_id, session, account_id=account_id)
        elif tid == "PLAYLIST_FAN_STREAMING":
            pl_id = 5764333
            if "/playlist/" in link_str:
                val = _extract_deeplink_id(link_str, "/playlist/")
                if val.isdigit():
                    pl_id = int(val)
            track_id = await _pick_track(user_id, session, account_id=account_id, playlist_id=pl_id)
            await _report_stream_v2(
                user_id, session, track_id,
                seconds=30, source="PLAYLIST", source_id=pl_id,
                wait_seconds=3, account_id=account_id,
            )
        elif tid == "ARTIST_FAN_STREAMING":
            art_id = 180931
            if "/artist/" in link_str:
                val = _extract_deeplink_id(link_str, "/artist/")
                if val.isdigit():
                    art_id = int(val)
            track_id = await _pick_artist_track(user_id, session, art_id, account_id=account_id)
            await _report_stream_v2(
                user_id, session, track_id,
                seconds=30, source="ARTIST", source_id=art_id,
                wait_seconds=3, account_id=account_id,
            )
        elif tid in ("STREAM_SONG", "FIRST_STREAM_OF_THE_DAY"):
            track_id = await _pick_track(user_id, session, account_id=account_id)
            await _report_stream_v2(
                user_id, session, track_id,
                seconds=30, source="HOME", source_id=0,
                wait_seconds=0, account_id=account_id,
            )
    except Exception:
        logger.warning("Pre-action failed for task %s", tid, exc_info=True)

    return await _execute_twist_task_orig(
        user_id, session, task_id, deep_link=deep_link, account_id=account_id
    )
