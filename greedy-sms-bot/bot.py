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


last_orders = {}
custom_country = None

def button(label, action):
    return {"text": label, "callback_data": action}

def home():
    return [[button("💳 Баланс", "balance"), button("📱 Купить номер", "catalog")]]

def say(text, rows=None):
    tg("sendMessage", {"chat_id": OWNER, "text": text,
                       "reply_markup": {"inline_keyboard": home() if rows is None else rows}})

def live_price(country):
    data = greedy("/activations/getPrices", {"country": country, "service": "tg", "page": 1, "pageSize": 100})
    available = []
    for entry in data["countries"]:
        if int(entry["country"]) != country:
            continue
        for item in entry["services"]:
            if item.get("name", "").strip().lower() not in {"tg", "telegram"}:
                continue
            offers = item.get("priceRange") or [item]
            for offer in offers:
                try:
                    price = Decimal(str(offer["price"]))
                    if price.is_finite() and price > 0 and int(offer["count"]) > 0:
                        available.append(price)
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    continue
    return min(available, default=None)

def choose_limit(country, cap):
    global pending, custom_country
    pending = None
    custom_country = None
    actual = live_price(country)
    retry = [[button("Проверить снова", f"recheck:{country}:{cap:g}"),
              button("Другой лимит", f"country:{country}")], *home()]
    if actual is None:
        say(f"Greedy SMS не показывает доступных SMS-номеров для страны {country}. Ничего не куплено.", retry)
        return
    if actual > cap:
        say(f"По данным API, минимальная цена с остатком — {actual:g} ₽, это выше лимита {cap:g} ₽. Ничего не куплено.", retry)
        return
    nonce = secrets.token_hex(8)
    body = {"service": "tg", "country": country, "verificationType": 1,
            "max": True, "maxPrice": float(cap)}
    pending = (nonce, time.monotonic() + 180, body)
    say(f"Один SMS-номер для Telegram, страна {country}. Сейчас API показывает от {actual:g} ₽; лимит {cap:g} ₽. Наличие может измениться.",
        [[button(f"Подтвердить до {cap:g} ₽", "confirm:" + nonce)], *home()])

def launch_confirm(nonce):
    global pending
    if not pending or not hmac.compare_digest(pending[0], nonce) or pending[1] <= time.monotonic():
        say("Подтверждение уже использовано или истекло. Начни новую покупку.")
        return
    body = pending[2]
    pending = None  # Never retry a purchase automatically, even on a timeout.
    order = greedy("/activations/getNumber", body)
    order_id = str(order["activationId"])
    if len(last_orders) >= 32:
        last_orders.pop(next(iter(last_orders)))
    last_orders[order_id] = body
    say(f"Номер: +{str(order['phone']).lstrip('+')}\nЦена: {order['price']} ₽\nАктивация: {order_id}",
        [[button("Отменить этот номер", "cancel:" + order_id)],
         [button(f"Купить ещё до {body['maxPrice']:g} ₽", "again:" + order_id)], *home()])

def menu(update):
    global custom_country
    query = update.get("callback_query")
    msg = query.get("message", {}) if query else update.get("message", {})
    actor = (query or msg).get("from", {})
    chat = msg.get("chat", {})
    if not OWNER or actor.get("id") != OWNER or chat.get("id") != OWNER or chat.get("type") != "private":
        return
    # The command handler has its own deduplication for slash commands.
    if not query:
        text = msg.get("text", "").strip()
        if text.startswith("/") and text.split()[0].split("@")[0] != "/start":
            return handle(update)
    uid = update.get("update_id")
    if uid in seen:
        return
    if len(seen) > 2048:
        seen.clear()
    seen.add(uid)
    try:
        if not query:
            if custom_country is not None and re.fullmatch(r"\d{1,3}(?:[.,]\d{1,2})?", text):
                cap = Decimal(text.replace(",", "."))
                if 0 < cap <= 100:
                    choose_limit(custom_country, cap)
                else:
                    say("Введи лимит от 0,01 до 100 ₽.")
            elif custom_country is not None and not text.startswith("/start"):
                say("Пришли цену числом, например 6 или 5,90.")
            else:
                custom_country = None
                say("Greedy SMS · Telegram")
            return
        try:
            tg("answerCallbackQuery", {"callback_query_id": query["id"]})
        except ApiError:
            pass
        action = query.get("data", "")
        if action == "balance":
            say(f"Баланс: {greedy('/users/getMe')['balance']} ₽")
        elif action == "catalog" or re.fullmatch(r"filter:(5|6|10|25)", action):
            custom_country = None
            cutoff = int(action.split(":")[1]) if action.startswith("filter:") else None
            prices = greedy("/activations/getListOfTopCountriesByService", {"service": "tg"})
            countries = greedy("/activations/getCountries", {"page": 1, "pageSize": 100})["countries"]
            names = {c["id"]: c["title"]["rus"] for c in countries}
            rows = [[button(f"{names.get(x['country'], x['country'])} · от {x['price']:g} ₽", f"country:{x['country']}")]
                    for x in sorted(prices, key=lambda x: (x["price"], x["country"])) if cutoff is None or x["price"] <= cutoff]
            filters = [[button(f"До {n} ₽", f"filter:{n}") for n in (5, 6, 10, 25)]]
            line = "Страны из каталога, от дешёвых к дорогим. Цена «от» не гарантирует наличие." if rows else "В каталоге нет стран с такой ценой."
            say(line, [*filters, *rows, *home()])
        elif re.fullmatch(r"country:\d{1,4}", action):
            country = int(action.split(":")[1])
            custom_country = None
            rows = [[button(f"{price} ₽", f"cap:{country}:{price}") for price in row] for row in ((5, 6, 10), (15, 25, 50))]
            say("Выбери максимальную цену за один номер:", [*rows, [button("Своя цена", f"custom:{country}")], *home()])
        elif re.fullmatch(r"custom:\d{1,4}", action):
            custom_country = int(action.split(":")[1])
            say("Пришли лимит числом, например 6 или 5,90. Списание только после подтверждения.")
        elif re.fullmatch(r"cap:\d{1,4}:(5|6|10|15|25|50)", action):
            _, country, cap = action.split(":")
            choose_limit(int(country), Decimal(cap))
        elif re.fullmatch(r"recheck:\d{1,4}:\d{1,3}(?:\.\d{1,2})?", action):
            _, country, limit = action.split(":")
            if 0 < Decimal(limit) <= 100:
                choose_limit(int(country), Decimal(limit))
        elif re.fullmatch(r"confirm:[0-9a-f]{16}", action):
            launch_confirm(action.split(":")[1])
        elif re.fullmatch(r"(cancel|again):\d{1,20}", action):
            verb, order_id = action.split(":")
            body = last_orders.get(order_id)
            if verb == "cancel":
                result = greedy("/activations/setStatus", {"activationId": order_id, "status": "Cancel"})
                rows = [[button(f"Купить ещё до {body['maxPrice']:g} ₽", "again:" + order_id)], *home()] if body else home()
                say(f"Greedy SMS: {result['status']}", rows)
            elif body:
                choose_limit(body["country"], Decimal(str(body["maxPrice"])))
            else:
                say("Лимит этой покупки больше не сохранён. Выбери его заново.")
    except ApiError as exc:
        say("У Greedy SMS нет номера по этому лимиту." if str(exc) == "NO_NUMBERS" else f"Greedy SMS: {exc}")
    except (KeyError, TypeError, ValueError):
        say("Неожиданный ответ API. Перед повтором проверь активации в Greedy SMS.")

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
            menu(update)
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
                tg("setWebhook", {"url": public_url + "/telegram", "secret_token": WEBHOOK, "allowed_updates": ["message", "callback_query"], "max_connections": 1})
                print("Webhook registered", flush=True)
                return
            except ApiError:
                print("Webhook registration failed; will retry", flush=True)
    threading.Thread(target=register, daemon=True).start()
    server.serve_forever()

if __name__ == "__main__":
    main()
