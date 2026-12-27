import os
import json
import html
import time
import base64
import threading
import xml.etree.ElementTree as ET
import requests

DB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "etisalat_users.json")
HOST = "https://etisalat.com.eg"
AUTH_API = f"{HOST}/eshopapi/selfcare/api/v1/auth"
SAYTAR_API = f"{HOST}/Saytar/rest/selfCare"
DB_LOCK = threading.Lock()

def _saytar_url(endpoint: str) -> str:
    base = str(globals().get("SAYTAR_API", HOST)).rstrip("/")
    path = str(endpoint).lstrip("/")
    return f"{base}/{path}"

def _log_consumptions_debug(status_code, text, endpoint="getGenericConsumptionsV2"):
    print(f"[403-DEBUG] endpoint={_saytar_url(endpoint)} status={status_code} body={str(text)[:400]}")

def _fernet():
    key = os.getenv("TWIST_ENCRYPTION_KEY")
    if not key:
        try:
            env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
            with open(env_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("TWIST_ENCRYPTION_KEY="):
                        key = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
        except Exception:
            key = None
    if not key:
        return None
    try:
        from cryptography.fernet import Fernet
        return Fernet(key.encode())
    except Exception:
        return None

def load_db():
    with DB_LOCK:
        if not os.path.exists(DB_FILE):
            return {}
        try:
            with open(DB_FILE, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
        except Exception:
            return {}
        if not raw:
            return {}
        fer = _fernet()
        if fer is not None:
            try:
                raw = fer.decrypt(raw.encode()).decode("utf-8")
            except Exception:
                pass
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(val or 0)
    except (TypeError, ValueError):
        return default

def _update_user_record(uid: str, updater):
    uid = str(uid)
    with DB_LOCK:
        data = {}
        if os.path.exists(DB_FILE):
            try:
                with open(DB_FILE, "r", encoding="utf-8") as fh:
                    raw = fh.read().strip()
                if raw:
                    fer = _fernet()
                    if fer is not None:
                        try:
                            raw = fer.decrypt(raw.encode()).decode("utf-8")
                        except Exception:
                            pass
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        data = parsed
            except Exception:
                data = {}
        rec = data.get(uid) if isinstance(data.get(uid), dict) else {}
        updated = updater(dict(rec))
        if updated is None:
            return rec
        data[uid] = updated
        payload = json.dumps(data, ensure_ascii=False, indent=4)
        fer = _fernet()
        if fer is not None:
            payload = fer.encrypt(payload.encode("utf-8")).decode("ascii")
        tmp_file = f"{DB_FILE}.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_file, DB_FILE)
        except Exception:
            try:
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)
            except OSError:
                pass
            raise
        return updated

def save_db(data):
    with DB_LOCK:
        payload = json.dumps(data, ensure_ascii=False, indent=4)
        fer = _fernet()
        if fer is not None:
            payload = fer.encrypt(payload.encode("utf-8")).decode("ascii")
        tmp_file = f"{DB_FILE}.tmp"
        try:
            with open(tmp_file, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_file, DB_FILE)
        except Exception:
            try:
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)
            except OSError:
                pass
            raise

def get_b64(msisdn: str) -> str:
    return base64.b64encode(msisdn.encode("utf-8")).decode("utf-8")

def safe_xml(xml_text: str):
    if not xml_text:
        return None
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError:
        return None

def auth_headers(extra=None):
    h = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "applicationName": "WEB",
        "Origin": HOST,
        "Referer": f"{HOST}/selfcare/",
        "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 Chrome/134.0.0.0 Mobile Safari/537.36",
    }
    if extra:
        h.update(extra)
    return h

def saytar_headers(token: str, mode="WEB"):
    if mode == "ANDROID":
        return {
            "Content-Type": "text/xml",
            "Accept": "text/xml, application/xml, */*",
            "applicationName": "ANDROID",
            "APP-Version": "37.5.0",
            "User-Agent": "okhttp/4.12.0",
            "auth": token,
        }
    return {
        "Content-Type": "text/xml",
        "Accept": "text/xml, application/xml, */*",
        "applicationName": "WEB",
        "APP-Version": "29.2.0",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": HOST,
        "Referer": f"{HOST}/selfcare/",
        "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 Chrome/134.0.0.0 Mobile Safari/537.36",
        "auth": token,
    }

def _extract_tokens(resp):
    h = {k.lower(): v for k, v in resp.headers.items()}
    acc_tok = h.get("access-token")
    ref_tok = h.get("refresh-token")
    if not acc_tok or not ref_tok:
        try:
            j = resp.json()
            if isinstance(j, dict):
                acc_tok = acc_tok or j.get("accessToken") or j.get("access-token") or j.get("token")
                ref_tok = ref_tok or j.get("refreshToken") or j.get("refresh-token")
        except Exception:
            pass
    return acc_tok, ref_tok

def send_otp(msisdn: str):
    s = requests.Session()
    try:
        s.get(f"{HOST}/selfcare/", headers={"User-Agent": auth_headers()["User-Agent"]}, timeout=15)
        r = s.post(
            f"{AUTH_API}/sendOTP",
            json={"msisdn": msisdn, "deviceID": get_b64(msisdn), "scope": "LOGIN", "type": "MOBILE"},
            headers=auth_headers(),
            timeout=15,
        )
        safe_hdrs = {
            k: v for k, v in r.headers.items()
            if not any(s_word in k.lower() for s_word in ("token", "auth", "cookie"))
        }
        masked_msisdn = f"***{str(msisdn)[-4:]}" if len(str(msisdn)) >= 4 else "***"
        print(f"[ETISALAT-OTP-DBG] msisdn={masked_msisdn} status={r.status_code} hdrs={safe_hdrs} body={r.text[:250]}")
        if r.status_code == 200:
            return True, s.cookies.get_dict()
        return False, f"Status: {r.status_code}\n{r.text[:150]}"
    except Exception as e:
        return False, str(e)

def verify_otp(msisdn: str, otp: str, cookies=None):
    s = requests.Session()
    if isinstance(cookies, dict):
        s.cookies.update(cookies)
    try:
        r = s.post(
            f"{AUTH_API}/login",
            json={"deviceID": get_b64(msisdn), "msisdn": msisdn, "otp": otp, "type": "OTPLogin"},
            headers=auth_headers(),
            timeout=15,
        )
        if r.status_code == 200:
            acc_tok, ref_tok = _extract_tokens(r)
            if acc_tok and ref_tok:
                return True, {
                    "access": str(acc_tok),
                    "refresh": str(ref_tok),
                    "device_id": get_b64(msisdn),
                    "cookies": s.cookies.get_dict(),
                    "time": time.time(),
                }
        return False, f"Status: {r.status_code}\n{r.text[:150]}"
    except Exception as e:
        return False, str(e)

def refresh_token(uid, force=False):
    uid = str(uid)
    db = load_db()
    u = db.get(uid)
    if not isinstance(u, dict) or not u.get("access"):
        return None
    if not force and (time.time() - _safe_float(u.get("time")) < 120):
        return u["access"]
    try:
        m = str(u.get("msisdn") or "")
        s = requests.Session()
        if isinstance(u.get("cookies"), dict):
            s.cookies.update(u["cookies"])
        payload = {"msisdn": m, "deviceID": get_b64(m)} if m else {}
        r = s.post(
            f"{AUTH_API}/refresh",
            json=payload,
            headers=auth_headers({
                "access-token": str(u.get("access") or ""),
                "refresh-token": str(u.get("refresh") or ""),
            }),
            timeout=15,
        )
        if r.status_code == 200:
            new_acc, new_ref = _extract_tokens(r)
            if new_acc:
                new_cookies = s.cookies.get_dict()
                def _apply(rec):
                    rec["access"] = str(new_acc)
                    if new_ref:
                        rec["refresh"] = str(new_ref)
                    rec["cookies"] = new_cookies
                    rec["time"] = time.time()
                    rec.pop("_sdp_retried", None)
                    rec.pop("needs_relogin", None)
                    return rec
                updated = _update_user_record(uid, _apply)
                return updated.get("access")
        else:
            print(f"[ETISALAT-REFRESH] uid={uid} status={r.status_code}")
            if "SDP_1" in r.text and not u.get("_sdp_retried"):
                try:
                    _update_user_record(uid, lambda rec: {**rec, "_sdp_retried": True})
                    _activate_web_profile(uid, str(u.get("access") or ""), s.cookies.get_dict(), m)
                    refreshed_rec = load_db().get(uid, {})
                    if isinstance(refreshed_rec, dict) and isinstance(refreshed_rec.get("cookies"), dict):
                        s.cookies.update(refreshed_rec["cookies"])
                    alt_headers = auth_headers({
                        "applicationName": "ANDROID",
                        "APP-Version": "37.5.0",
                        "User-Agent": "okhttp/4.12.0",
                        "access-token": str(u.get("access") or ""),
                        "refresh-token": str(u.get("refresh") or ""),
                    })
                    r2 = s.post(f"{AUTH_API}/refresh", json=payload, headers=alt_headers, timeout=15)
                    if r2.status_code == 200:
                        n_acc, n_ref = _extract_tokens(r2)
                        if n_acc:
                            new_cookies = s.cookies.get_dict()
                            def _apply_alt(rec):
                                rec["access"] = str(n_acc)
                                if n_ref:
                                    rec["refresh"] = str(n_ref)
                                rec["cookies"] = new_cookies
                                rec["time"] = time.time()
                                rec.pop("_sdp_retried", None)
                                rec.pop("needs_relogin", None)
                                rec.pop("sdp_1_seen", None)
                                return rec
                            updated = _update_user_record(uid, _apply_alt)
                            return updated.get("access")
                except Exception as e2:
                    print(f"[ETISALAT-REFRESH-ALT] uid={uid} err={e2}")
            if "SDP_1" in r.text and force:
                _update_user_record(uid, lambda rec: {**rec, "sdp_1_seen": True})
                return None
    except Exception as e:
        print(f"[ETISALAT-REFRESH] uid={uid} err={e}")
    return u.get("access") if not force else None

def get_user_msisdn(uid):
    u = load_db().get(str(uid), {})
    return u.get("msisdn") if isinstance(u, dict) else None

def _activate_web_profile(uid: str, tok: str, cookies: dict, msisdn: str):
    uid = str(uid)
    s = requests.Session()
    if isinstance(cookies, dict):
        s.cookies.update(cookies)
    web_headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "applicationName": "WEB",
        "Origin": HOST,
        "Referer": f"{HOST}/selfcare/",
        "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 Chrome/134.0.0.0 Mobile Safari/537.36",
        "access-token": tok,
    }
    for ep in (
        f"{HOST}/eshopapi/selfcare/api/v1/profile",
        f"{HOST}/eshopapi/selfcare/api/v1/user/profile",
        f"{HOST}/eshopapi/selfcare/api/v1/account/register",
        f"{HOST}/eshopapi/selfcare/api/v1/customer/info",
    ):
        try:
            r = s.get(ep, headers=web_headers, timeout=12)
            if r.status_code == 200:
                new_cookies = s.cookies.get_dict()
                _update_user_record(uid, lambda rec: {**rec, "cookies": new_cookies} if rec else None)
                return True
        except Exception:
            pass
    try:
        safe_msisdn = html.escape(str(msisdn))
        xml_req = (
            f"<dialAndLanguageRequest><subscriberNumber>{safe_msisdn}</subscriberNumber>"
            f"<language>1</language><shortCode>undefined</shortCode></dialAndLanguageRequest>"
        )
        r = s.get(
            _saytar_url("/servicemanagement/getGenericConsumptionsV2"),
            params={"requestParam": xml_req},
            headers=saytar_headers(tok, mode="ANDROID"),
            timeout=15,
        )
        if r.status_code == 200 and "<" in r.text:
            new_cookies = s.cookies.get_dict()
            _update_user_record(uid, lambda rec: {**rec, "cookies": new_cookies} if rec else None)
            return True
    except Exception:
        pass
    return False

def saytar_get(uid, ep, param, xml_body):
    uid = str(uid)
    u_cur = load_db().get(uid, {})
    tok = (
        u_cur.get("access")
        if isinstance(u_cur, dict) and (time.time() - _safe_float(u_cur.get("time")) < 900)
        else refresh_token(uid)
    )
    if not tok and isinstance(u_cur, dict):
        tok = u_cur.get("access")
    if not tok:
        return None, "❌ انتهت الجلسة، أرسل /start للدخول مجدداً."
    u = load_db().get(uid, {})
    if not isinstance(u, dict):
        u = {}
    msisdn = u.get("msisdn", "")
    url = _saytar_url(ep)
    s = requests.Session()
    if isinstance(u.get("cookies"), dict):
        s.cookies.update(u["cookies"])

    def _try_modes(current_tok):
        resp = None
        for mode in ("ANDROID", "WEB"):
            resp = s.get(url, params={param: xml_body}, headers=saytar_headers(current_tok, mode=mode), timeout=15)
            if resp.status_code == 200:
                return resp, mode
        return resp, "WEB"

    try:
        r, _ = _try_modes(tok)
        if r is not None and r.status_code in (401, 403) and msisdn:
            _activate_web_profile(uid, tok, s.cookies.get_dict(), msisdn)
            new_tok = refresh_token(uid, force=True)
            if new_tok:
                tok = new_tok
                u_after = load_db().get(uid, {})
                if isinstance(u_after, dict) and isinstance(u_after.get("cookies"), dict):
                    s.cookies.update(u_after["cookies"])
                r, _ = _try_modes(tok)
        if r is not None and r.status_code == 200:
            return r.text, None
        code = r.status_code if r is not None else "ERR"
        clean_ep = str(ep).lstrip("/")
        if code in (401, 403):
            return None, f"⚠️ انتهت صلاحية الجلسة ({code}) في {clean_ep}. اضغط «🔑 تسجيل دخول» لتجديد الدخول."
        return None, f"⚠️ خطأ ({code}) في {clean_ep}"
    except Exception as e:
        return None, f"❌ خطأ اتصال: {e}"

def get_consumption(uid):
    uid = str(uid)
    msisdn = get_user_msisdn(uid)
    if not msisdn:
        return "❌ لم يتم ربط رقم هاتف بحسابك بعد. اضغط «📱 اتصالات» لتسجيل الدخول."
    safe_msisdn = html.escape(str(msisdn))
    xml_req = (
        f"<dialAndLanguageRequest><subscriberNumber>{safe_msisdn}</subscriberNumber>"
        f"<language>1</language><shortCode>undefined</shortCode></dialAndLanguageRequest>"
    )
    xml_res, err = saytar_get(uid, "/servicemanagement/getGenericConsumptionsV2", "requestParam", xml_req)
    if err:
        _log_consumptions_debug("ERR", err)
        return html.escape(str(err))
    root = safe_xml(xml_res)
    if root is None:
        _log_consumptions_debug("XML_ERR", xml_res)
        return "⚠️ تعذر قراءة بيانات الاستهلاك من الخادم."

    bal, pkg, st, days, addons, meters, seen_m = "0.0", "غير محدد", "غير معروف", "0", [], [], set()
    for el in root.iter():
        t, txt_val = el.tag.lower(), (el.text or "").strip()
        if txt_val:
            if t == "balance":
                bal = txt_val
            elif t == "productname" and any(w in txt_val for w in ["حكاية", "دماغ", "إميرالد", "فليكس", "ميكسات"]):
                pkg = txt_val
            elif t == "renewaldate":
                st = "مُجددة ✅" if txt_val != "PASSED" else "تحتاج تجديد ⚠️"
            elif t == "remainingdays":
                days = txt_val
            elif t == "name" and txt_val not in ["minAppVersion", "segmentName", "FEES", "WalletFEES", "ETNews plus"] and txt_val not in addons:
                addons.append(txt_val)

        rem = el.findtext("remainingValue")
        tot = el.findtext("totalValue")
        unit = el.findtext("remainingUnit") or ""
        lbl = el.findtext("totalLabel") or el.findtext("remainingLabel") or ""
        if rem is not None and tot is not None:
            try:
                rem_f, tot_f = float(rem), float(tot)
                if tot_f > 0:
                    key = (lbl, rem, tot, unit)
                    if key not in seen_m:
                        seen_m.add(key)
                        pct = max(0, min(6, int((rem_f / tot_f) * 6)))
                        bar = "🟦" * pct + "⬜" * (6 - pct)
                        meters.append(
                            "📊 <b>" + html.escape(lbl) + "</b>" + chr(10) +
                            "• <code>" + html.escape(rem) + " / " + html.escape(tot) + " " + html.escape(unit) + "</code>" + chr(10) +
                            "• <code>" + bar + "</code>"
                        )
            except ValueError:
                pass

    meters_str = (chr(10) + chr(10)).join(meters) if meters else "• لا توجد وحدات نشطة حالياً"
    addons_str = html.escape(" | ".join(addons[:4])) if addons else "لا يوجد"
    return (
        "📱 <b>لوحة تحكم خطك (My e&amp;)</b>" + chr(10) +
        "━━━━━━━━━━━━━━" + chr(10) +
        "💰 <b>الرصيد:</b> <code>" + html.escape(bal) + " ج.م</code>" + chr(10) +
        "🔄 <b>الحالة:</b> <code>" + html.escape(st) + "</code>" + chr(10) +
        "📦 <b>الباقة:</b> <code>" + html.escape(pkg) + "</code>" + chr(10) +
        "⏳ <b>متبقي:</b> <code>" + html.escape(days) + " يوم</code>" + chr(10) +
        "━━━━━━━━━━━━━━" + chr(10) +
        meters_str + chr(10) +
        "━━━━━━━━━━━━━━" + chr(10) +
        "🎁 <b>الإضافات:</b> <code>" + addons_str + "</code>"
    )

def check_minutes_zero(uid):
    uid = str(uid)
    msisdn = get_user_msisdn(uid)
    if not msisdn:
        return False, None, None
    if not refresh_token(uid, force=False):
        if not refresh_token(uid, force=True):
            print(f"[AUTO-MIN] refresh_token failed for uid={uid}")
            return False, None, None
    safe_msisdn = html.escape(str(msisdn))
    xml_req = (
        f"<dialAndLanguageRequest><subscriberNumber>{safe_msisdn}</subscriberNumber>"
        f"<language>1</language><shortCode>undefined</shortCode></dialAndLanguageRequest>"
    )
    xml_res, err = saytar_get(uid, "/servicemanagement/getGenericConsumptionsV2", "requestParam", xml_req)
    if err or not xml_res:
        print(f"[AUTO-MIN] saytar_get failed for uid={uid}: {err}")
        return False, None, None
    root = safe_xml(xml_res)
    if root is None:
        print(f"[AUTO-MIN] invalid XML for uid={uid}")
        return False, None, None

    minute_tokens = ("دقيقة", "دقائق", "min", "minutes", "وحدة", "وحدات", "unit", "units")
    matched_low = None
    saw_minute_bundle = False

    for el in root.iter():
        rem = el.findtext("remainingValue")
        tot = el.findtext("totalValue")
        unit = (el.findtext("remainingUnit") or "").strip()
        lbl = (el.findtext("totalLabel") or el.findtext("remainingLabel") or "").strip()
        if rem is not None and tot is not None:
            try:
                rem_f = float(rem)
                tot_f = float(tot)
            except ValueError:
                continue
            combined = f"{lbl} {unit}".lower()
            if any(tok in combined for tok in minute_tokens) and tot_f > 0:
                saw_minute_bundle = True
                if rem_f <= 2.0:
                    sig = f"{lbl}|{tot_f}"
                    if matched_low is None or rem_f < matched_low[0]:
                        matched_low = (rem_f, lbl or unit or "الدقائق", sig)

    if matched_low is not None:
        _, name_lbl, sig = matched_low
        return True, name_lbl, sig

    if saw_minute_bundle:
        def _clear_sig(rec):
            cfg = rec.get("auto_minutes_redeem")
            if isinstance(cfg, dict) and "last_depleted_sig" in cfg:
                cfg = dict(cfg)
                cfg.pop("last_depleted_sig", None)
                rec["auto_minutes_redeem"] = cfg
                return rec
            return None
        _update_user_record(uid, _clear_sig)

    return False, None, None

