"""Private, single-owner Greedy SMS console for Render."""
import hmac
import json
import os
import re
import secrets
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
KEY = os.environ.get("GREEDY_SMS_API_KEY", "")
OWNER = int(os.environ.get("TELEGRAM_OWNER_ID", "0"))
WEBHOOK = secrets.token_urlsafe(32)
pending = None
seen = set()

class ApiError(Exception):
    pass

def call(url, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(req, timeout=16) as res:
            return json.load(res)
    except HTTPError as exc:
        try:
            result = json.load(exc)
        except (ValueError, OSError):
            result = {}
        code = result.get("errorCode") or result.get("code") or exc.code
        raise ApiError(str(code) if re.fullmatch(r"[A-Z0-9_]{1,60}", str(code)) else f"HTTP {exc.code}") from None
    except (URLError, OSError, ValueError):
        raise ApiError("Ответ не получен. Не повторяй покупку, пока не проверишь её в Greedy SMS.") from None

def tg(method, body):
    result = call(f"https://api.telegram.org/bot{TOKEN}/{method}", body)
    if not result.get("ok"):
        raise ApiError("Telegram отклонил запрос.")
    return result["result"]

def greedy(path, body=None):
    return call("https://api.greedy-sms.com" + path, body, {"x-api-key": KEY})

def handle(update):
    global pending
    message = update.get("message", {})
    chat = message.get("chat", {})
    if not OWNER or chat.get("type") != "private" or chat.get("id") != OWNER or message.get("from", {}).get("id") != OWNER:
        return
    words = message.get("text", "").strip().split()
    if not words:
        return
    update_id = update.get("update_id")
    if update_id in seen:
        return
    if len(seen) > 2048:
        seen.clear()
    seen.add(update_id)
    cmd = words[0].split("@")[0]
    try:
        if cmd == "/balance":
            reply = f"Баланс: {greedy('/users/getMe')['balance']} ₽"
        elif cmd == "/prices" and len(words) == 2 and re.fullmatch(r"[a-z0-9]{1,12}", words[1]):
            service = words[1]
            countries = greedy("/activations/getCountries", {"page": 1, "pageSize": 100})["countries"]
            names = {c["id"]: c["title"]["rus"] for c in countries}
            prices = greedy("/activations/getListOfTopCountriesByService", {"service": service})
            reply = "Цены из каталога, не гарантия наличия:\n" + "\n".join(
                f"{names.get(x['country'], x['country'])} ({x['country']}): {x['price']} ₽"
                for x in sorted(prices, key=lambda x: (x["price"], x["country"]))
            )
        elif cmd == "/buy" and len(words) == 4 and re.fullmatch(r"[a-z0-9]{1,12}", words[1]) and re.fullmatch(r"\d{1,4}", words[2]) and re.fullmatch(r"\d{1,3}(?:[.,]\d{1,2})?", words[3]):
            limit = Decimal(words[3].replace(",", "."))
            if not 0 < limit <= 100:
                reply = "Допустимый лимит для одной покупки: от 0,01 до 100 ₽."
            else:
                nonce = secrets.token_hex(4)
                pending = (nonce, time.monotonic() + 180, {"service": words[1], "country": int(words[2]), "verificationType": 1, "max": True, "maxPrice": float(limit)})
                reply = f"Один SMS-номер: сервис {words[1]}, страна {words[2]}, максимум {limit} ₽. Подтверди за 3 минуты: /confirm {nonce}"
        elif cmd == "/confirm" and len(words) == 2 and pending and pending[0] == words[1] and pending[1] > time.monotonic():
            body = pending[2]
            pending = None
            order = greedy("/activations/getNumber", body)
            reply = f"Номер: +{str(order['phone']).lstrip('+')}\nЦена: {order['price']} ₽\nID: {order['activationId']}\n/cancel {order['activationId']}"
        elif cmd == "/cancel" and len(words) == 2 and re.fullmatch(r"\d{1,20}", words[1]):
            result = greedy("/activations/setStatus", {"activationId": words[1], "status": "Cancel"})
            reply = f"Ответ Greedy SMS: {result['status']}"
        else:
            reply = "/balance — баланс\n/prices tg — цены по странам\n/buy tg 6 6 — запросить один номер, Индонезия, до 6 ₽\n/confirm КОД — подтвердить покупку\n/cancel ID — отменить активацию"
    except ApiError as exc:
        reply = f"Greedy SMS: {exc}"
    except (KeyError, TypeError, ValueError):
        reply = "Неожиданный ответ API. Проверь статус в Greedy SMS перед повтором."
    tg("sendMessage", {"chat_id": OWNER, "text": reply})

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass
    def answer(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)
    def do_GET(self):
        self.answer(200, b"ok") if self.path == "/healthz" else self.answer(404)
    def do_POST(self):
        if self.path != "/telegram" or not hmac.compare_digest(self.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), WEBHOOK):
            self.answer(403)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536:
                self.answer(413)
                return
            update = json.loads(self.rfile.read(size))
            self.answer(200)
            handle(update)
        except (ApiError, ValueError, OSError):
            pass

def main():
    public_url = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not TOKEN or not KEY or OWNER <= 0 or not public_url.startswith("https://"):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN, GREEDY_SMS_API_KEY, TELEGRAM_OWNER_ID and an HTTPS RENDER_EXTERNAL_URL.")
    server = HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), Handler)
    def register():
        for delay in (0, 3, 10, 30, 60):
            time.sleep(delay)
            try:
                tg("setWebhook", {"url": public_url + "/telegram", "secret_token": WEBHOOK, "allowed_updates": ["message"], "max_connections": 1})
                print("Webhook registered", flush=True)
                return
            except ApiError:
                print("Webhook registration failed; will retry", flush=True)
    threading.Thread(target=register, daemon=True).start()
    server.serve_forever()

if __name__ == "__main__":
    main()
