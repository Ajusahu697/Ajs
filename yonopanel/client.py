import asyncio
import json
from pathlib import Path
import aiohttp
from utils.google_sheet import get_ist_time

BASE_DIR = Path(__file__).resolve().parent.parent
HISTORY_FILE = BASE_DIR / "data" / "yonopanel_history.json"


class YonoPanelClient:
    """Async client for YonoPanel Registration API (https://yonopanel.tech/backend)."""

    def __init__(self, base_url: str, api_key: str):
        self.base_url = str(base_url).rstrip("/")
        self.api_key = str(api_key).strip()
        self._resolved_slugs: dict[str, str] = {}
        self._session_credits_used: int = 0
        self._verified_count: int = 0
        self._last_known_credits = None

    def _headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "X-API-Key": self.api_key,
        }

    def _candidate_slugs(self, app_name: str) -> list[str]:
        raw = str(app_name or "").strip()
        if not raw:
            return []
        if raw in self._resolved_slugs:
            return [self._resolved_slugs[raw]]

        candidates = [raw]
        low = raw.lower()
        if low not in candidates:
            candidates.append(low)

        if low == "567_slot":
            for alt in ("567_slots", "567slots"):
                if alt not in candidates:
                    candidates.append(alt)

        compact = low.replace("_", "")
        if compact and compact not in candidates:
            candidates.append(compact)

        return candidates

    @staticmethod
    def _format_error_message(data: dict, fallback_status: int | None = None) -> str:
        parts = []
        err_code = data.get("error") or data.get("code") or data.get("error_code")
        spcode = data.get("spcode")
        msg = data.get("message") or data.get("msg") or data.get("detail")

        if err_code:
            parts.append(str(err_code))
        if spcode not in (None, 0, "0"):
            parts.append(f"spcode: {spcode}")
        if msg:
            parts.append(str(msg))
        if not parts and fallback_status is not None:
            parts.append(f"HTTP {fallback_status}")

        combined = " | ".join(parts) if parts else "Unknown YonoPanel error"
        upper = combined.upper()
        if "PROXY_NOT_CONFIGURED" in upper and "proxy" not in combined.lower():
            combined += " (proxy error)"
        return combined

    @staticmethod
    async def _parse_json_response(resp: aiohttp.ClientResponse) -> dict:
        raw_text = await resp.text()
        try:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                return parsed
            return {"success": False, "message": str(parsed), "raw": raw_text}
        except Exception:
            return {
                "success": False,
                "status_code": resp.status,
                "message": raw_text[:300] or f"HTTP {resp.status}",
                "raw": raw_text,
            }

    async def send_otp(self, session: aiohttp.ClientSession, app_name: str, number: str) -> dict:
        url = f"{self.base_url}/api/v1/reg/send-otp"
        phone = str(number or "").strip()[-10:]
        slugs = self._candidate_slugs(app_name)
        last_result = {"success": False, "msg": "No app_slug configured", "message": "No app_slug configured"}

        for slug in slugs:
            payload = {
                "app_slug": slug,
                "phone": phone,
            }
            async with session.post(url, json=payload, headers=self._headers(), ssl=False, timeout=55) as resp:
                data = await self._parse_json_response(resp)

            if data.get("success") is True:
                self._resolved_slugs[app_name] = slug
                session_id = data.get("session_id") or data.get("requestid") or data.get("task_id")
                data["session_id"] = session_id
                data["requestid"] = session_id
                data.setdefault("msg", data.get("message", "OTP Sent Successfully"))
                return data

            formatted_err = self._format_error_message(data, resp.status)
            data["msg"] = formatted_err
            data["message"] = formatted_err
            last_result = data

            if "INVALID_APP_SLUG" in formatted_err.upper():
                continue

            self._resolved_slugs[app_name] = slug

            if "RATE_LIMIT_EXCEEDED" in formatted_err.upper() or str(data.get("spcode")) == "429":
                await asyncio.sleep(2.0)

            return data

        return last_result

    async def verify_otp(self, session: aiohttp.ClientSession, app_name: str, request_id: str, otp: str) -> dict:
        url = f"{self.base_url}/api/v1/reg/verify-otp"
        payload = {
            "session_id": str(request_id).strip(),
            "otp": str(otp).strip(),
        }
        async with session.post(url, json=payload, headers=self._headers(), ssl=False, timeout=40) as resp:
            data = await self._parse_json_response(resp)

        if data.get("success") is True:
            coin_val = data.get("coin")
            if coin_val is None:
                coin_val = data.get("balance", 0)
            data["balance"] = coin_val
            data.setdefault("msg", "Verified Successfully")
            data.setdefault("message", "Verified Successfully")

            try:
                credit_cut = int(data.get("credit_cut", 1) or 1)
            except Exception:
                credit_cut = 1
            self._session_credits_used += credit_cut
            self._verified_count += 1
            if isinstance(self._last_known_credits, (int, float)):
                self._last_known_credits = max(0, self._last_known_credits - credit_cut)

            self._append_history_record(
                {
                    "app_name": data.get("app_slug") or app_name,
                    "deviceid": data.get("device_id") or "-",
                    "balance": coin_val if coin_val is not None else 0,
                    "phone": data.get("phone") or "-",
                    "password": data.get("pwd") or "-",
                    "date": get_ist_time(),
                    "uid": data.get("uid") or "-",
                    "gid": data.get("name") or "-",
                }
            )
            return data

        formatted_err = self._format_error_message(data, resp.status)
        data["msg"] = formatted_err
        data["message"] = formatted_err
        return data

    async def cancel_request(self, session: aiohttp.ClientSession, app_name: str, request_id: str) -> dict:
        # YonoPanel API docs: "3. Cancel API: No need - server automatically removes session after 3 minutes."
        return {
            "success": True,
            "message": "No cancel needed - YonoPanel auto-removes session after 3 minutes",
        }

    async def check_status(self, session: aiohttp.ClientSession, app_name: str, request_id: str) -> dict:
        return {
            "success": True,
            "session_id": request_id,
            "status": "active",
        }

    async def _probe_profile(self, session: aiohttp.ClientSession) -> dict | None:
        candidate_paths = (
            "/api/v1/user/profile",
            "/api/v1/profile",
            "/api/v1/account",
            "/api/v1/user/me",
        )
        for path in candidate_paths:
            try:
                async with session.get(
                    f"{self.base_url}{path}",
                    headers=self._headers(),
                    ssl=False,
                    timeout=5,
                ) as resp:
                    if resp.status == 200:
                        data = await self._parse_json_response(resp)
                        if isinstance(data, dict) and data.get("success") is not False:
                            return data
            except Exception:
                continue
        return None

    async def get_balance_display(self, session: aiohttp.ClientSession) -> str:
        profile = await self._probe_profile(session)
        if profile:
            for key in ("credits", "credit", "balance", "wallet"):
                val = profile.get(key)
                if val is None and isinstance(profile.get("data"), dict):
                    val = profile["data"].get(key)
                if val is not None:
                    try:
                        num = int(float(val))
                        self._last_known_credits = num
                        return f" {num} CR"
                    except Exception:
                        return f" {val}"

        if self._last_known_credits is not None:
            return f" {self._last_known_credits} CR"
        if self._session_credits_used > 0:
            return f" -{self._session_credits_used} CR"
        return " Active"

    async def get_account_info(self, session: aiohttp.ClientSession) -> dict:
        profile = await self._probe_profile(session)
        if profile:
            return profile

        return {
            "success": True,
            "provider": "YonoPanel",
            "base_url": self.base_url,
            "api_key": self.api_key,
            "status": "Connected",
            "credits": self._last_known_credits if self._last_known_credits is not None else "Active (1 CR / Verify)",
            "session_verified_count": self._verified_count,
            "session_credits_cut": self._session_credits_used,
            "session_auto_expiry": "3 minutes",
        }

    def _append_history_record(self, record: dict) -> None:
        try:
            HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            records = []
            if HISTORY_FILE.exists():
                try:
                    loaded = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
                    if isinstance(loaded, list):
                        records = loaded
                except Exception:
                    records = []

            records.insert(0, record)
            if len(records) > 2000:
                records = records[:2000]

            tmp = HISTORY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(HISTORY_FILE)
        except Exception:
            pass

    async def get_history(self, session: aiohttp.ClientSession) -> dict:
        try:
            if HISTORY_FILE.exists():
                loaded = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    return {"success": True, "history": loaded}
        except Exception as e:
            return {"success": False, "history": [], "error": str(e)}
        return {"success": True, "history": []}
