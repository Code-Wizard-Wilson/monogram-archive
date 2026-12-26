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
        if str(code) == "409":
            detail = str(result.get("message", "")).casefold()
            if "no numbers" in detail or "нет номеров" in detail:
                code = "NO_NUMBERS"
            elif "insufficient balance" in detail or "недостаточно средств" in detail:
                code = "INSUFFICIENT_BALANCE"
            elif "in progress" in detail or "выполняется покупка" in detail:
                code = "ACTIVATION_IN_PROGRESS"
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
entry_mode = None
chosen_service = "tg"
labels = {"tg": "Telegram"}
cached = {}
conflicts = {
    "NO_NUMBERS": "Нет номера по этому лимиту. Попробуй другой лимит или проверь позже.",
    "INSUFFICIENT_BALANCE": "На балансе не хватает средств.",
    "ACTIVATION_IN_PROGRESS": "Покупка уже обрабатывается. Проверь активации перед повтором.",
    "API_PURCHASE_ATTEMPT_CONFLICT": "Слишком много незавершённых покупок. Проверь активации перед повтором.",
    "409": "Greedy SMS отклонил действие, но не указал причину. Проверь активации перед повтором.",
}

def button(label, action):
    return {"text": label, "callback_data": action}

def home():
    return [[button("💳 Баланс", "balance"), button("📱 Купить", "catalog")],
            [button("🔎 Найти сервис", "find_service"), button("🌍 Найти страну", "find_country:" + chosen_service)]]

def say(text, rows=None):
    tg("sendMessage", {"chat_id": OWNER, "text": text,
                       "reply_markup": {"inline_keyboard": home() if rows is None else rows}})

def catalog_rows(kind):
    saved = cached.get(kind)
    if saved and saved[0] > time.monotonic():
        return saved[1]
    key = "services" if kind == "getServices" else "countries"
    records = []
    for page in range(1, 16):
        data = greedy("/activations/" + kind, {"page": page, "pageSize": 100})
        records.extend(data[key])
        if page >= int(data.get("totalPages", page)):
            break
    if kind == "getServices":
        for item in records:
            if isinstance(item.get("name"), str):
                labels[str(item["id"])] = item["name"]
    cached[kind] = (time.monotonic() + 600, records)
    return records

def norm(value):
    return str(value).casefold().replace("ё", "е")

def search_services(term):
    q = norm(term)
    if q in ("телеграм", "телега"):
        q = "telegram"
    matches = []
    for row in catalog_rows("getServices"):
        key, name = str(row["id"]), row.get("name") or str(row["id"])
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,18}", key) and (q in norm(name) or q == norm(key)):
            matches.append((norm(name).find(q) != 0, len(str(name)), str(name), key))
    rows = [[button(name[:55], f"service:{key}")] for _, _, name, key in sorted(matches)[:10]]
    say("Подходящие сервисы:" if rows else "Ничего не нашёл. Попробуй название по-английски или код сервиса.", [*rows, *home()])

def names_for_countries():
    return {int(x["id"]): x.get("title", {}) for x in catalog_rows("getCountries")}

def country_name(names, code):
    value = names.get(code, {})
    return value.get("rus") or value.get("eng") or str(code)

def search_countries(service, term):
    q = norm(term)
    names = names_for_countries()
    matches = [(k, v) for k, v in names.items()
               if q == str(k) or any(q in norm(label) for label in v.values())]
    rows = [[button(country_name(names, code)[:55], f"country:{service}:{code}")]
            for code, _ in sorted(matches, key=lambda row: country_name(names, row[0]))[:12]]
    say("Подходящие страны:" if rows else "Страну не нашёл. Попробуй другое написание или код.", [*rows, *home()])

def show_catalog(service, cutoff=None):
    prices = greedy("/activations/getListOfTopCountriesByService", {"service": service})
    names = names_for_countries()
    rows = [[button(f"{country_name(names, int(x['country']))} · от {x['price']:g} ₽",
                    f"country:{service}:{x['country']}")]
            for x in sorted(prices, key=lambda x: (x["price"], x["country"]))
            if cutoff is None or x["price"] <= cutoff]
    filters = [[button(f"До {n} ₽", f"filter:{service}:{n}") for n in (5, 6, 10, 25)]]
    line = "Цены из каталога, от дешёвых. Остаток проверю перед покупкой." if rows else "В этом списке нет стран с такой ценой."
    say(f"{labels.get(service, service)}: {line}", [*filters, *rows, *home()])

def live_price(service, country):
    data = greedy("/activations/getPrices", {"country": country, "service": service, "page": 1, "pageSize": 100})
    available = []
    for entry in data["countries"]:
        if int(entry["country"]) != country:
            continue
        # getPrices is already filtered by service; the API may describe it by code or display name.
        for item in entry["services"]:
            if norm(item.get("name", "")).strip() not in {norm(service), norm(labels.get(service, service)).strip()} and len(entry["services"]) != 1:
                continue
            for offer in item.get("priceRange") or [item]:
                try:
                    price = Decimal(str(offer["price"]))
                    if price.is_finite() and price > 0 and int(offer["count"]) > 0:
                        available.append(price)
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    continue
    return min(available, default=None)

def choose_limit(service, country, cap):
    global pending, entry_mode
    pending = None
    entry_mode = None
    actual = live_price(service, country)
    retry = [[button("Проверить снова", f"recheck:{service}:{country}:{cap:g}"),
              button("Другой лимит", f"country:{service}:{country}")], *home()]
    if actual is None:
        say("Greedy SMS не показывает доступных номеров для этой пары. Ничего не куплено.", retry)
        return
    if actual > cap:
        say(f"Цена с остатком от {actual:g} ₽, выше лимита {cap:g} ₽. Ничего не куплено.", retry)
        return
    nonce = secrets.token_hex(8)
    body = {"service": service, "country": country, "verificationType": 1,
            "max": True, "maxPrice": float(cap)}
    pending = (nonce, time.monotonic() + 180, body)
    say(f"{labels.get(service, service)} · {country_name(names_for_countries(), country)}\n"
        f"API показывает от {actual:g} ₽. Один номер, лимит {cap:g} ₽.",
        [[button(f"Купить до {cap:g} ₽", "confirm:" + nonce)], *home()])

def launch_confirm(nonce):
    global pending
    if not pending or not hmac.compare_digest(pending[0], nonce) or pending[1] <= time.monotonic():
        say("Подтверждение уже использовано или истекло. Начни новую покупку.")
        return
    body = pending[2]
    pending = None
    order = greedy("/activations/getNumber", body)
    order_id = str(order["activationId"])
    if len(last_orders) >= 32:
        last_orders.pop(next(iter(last_orders)))
    last_orders[order_id] = body
    say(f"Номер: +{str(order['phone']).lstrip('+')}\nЦена: {order['price']} ₽\nАктивация: {order_id}",
        [[button("Отменить этот номер", "cancel:" + order_id)],
         [button(f"Купить ещё до {body['maxPrice']:g} ₽", "again:" + order_id)], *home()])

def menu(update):
    global entry_mode, chosen_service
    query = update.get("callback_query")
    msg = query.get("message", {}) if query else update.get("message", {})
    actor = (query or msg).get("from", {})
    chat = msg.get("chat", {})
    if not OWNER or actor.get("id") != OWNER or chat.get("id") != OWNER or chat.get("type") != "private":
        return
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
            if text.startswith("/start") or not entry_mode:
                entry_mode = None
                say("Личный кабинет Greedy SMS")
            elif not text or len(text) > 60:
                say("Введи короткое название, код или сумму.")
            elif entry_mode[0] == "service":
                search_services(text)
            elif entry_mode[0] == "country":
                search_countries(entry_mode[1], text)
            elif re.fullmatch(r"\d{1,3}(?:[.,]\d{1,2})?", text):
                cap = Decimal(text.replace(",", "."))
                if 0 < cap <= 100:
                    choose_limit(entry_mode[1], entry_mode[2], cap)
                else:
                    say("Введи лимит от 0,01 до 100 ₽.")
            else:
                say("Пришли цену числом, например 6 или 5,90.")
            return
        try:
            tg("answerCallbackQuery", {"callback_query_id": query["id"]})
        except ApiError:
            pass
        action = query.get("data", "")
        service_pattern = r"[a-zA-Z0-9_-]{1,18}"
        if action == "balance":
            entry_mode = None
            say(f"Баланс: {greedy('/users/getMe')['balance']} ₽")
        elif action == "find_service":
            entry_mode = ("service",)
            say("Введи часть названия сервиса, например Telegram или tg.")
        elif re.fullmatch(r"find_country:" + service_pattern, action):
            entry_mode = ("country", action.split(":")[1])
            say("Введи часть названия страны по-русски или по-английски, либо код страны.")
        elif action == "catalog":
            entry_mode = None
            show_catalog(chosen_service)
        elif re.fullmatch(r"service:" + service_pattern, action):
            entry_mode = None
            chosen_service = action.split(":")[1]
            show_catalog(chosen_service)
        elif re.fullmatch(r"filter:" + service_pattern + r":(5|6|10|25)", action):
            _, service, cap = action.split(":")
            show_catalog(service, int(cap))
        elif re.fullmatch(r"country:" + service_pattern + r":\d{1,4}", action):
            _, service, country = action.split(":")
            entry_mode = None
            rows = [[button(f"{n} ₽", f"cap:{service}:{country}:{n}") for n in row] for row in ((5, 6, 10), (15, 25, 50))]
            say("Выбери предел цены за один номер:", [*rows, [button("Своя цена", f"custom:{service}:{country}")], *home()])
        elif re.fullmatch(r"custom:" + service_pattern + r":\d{1,4}", action):
            _, service, country = action.split(":")
            entry_mode = ("price", service, int(country))
            say("Пришли лимит числом, например 6 или 5,90.")
        elif re.fullmatch(r"(cap|recheck):" + service_pattern + r":\d{1,4}:\d{1,3}(?:\.\d{1,2})?", action):
            _, service, country, cap = action.split(":")
            if 0 < Decimal(cap) <= 100:
                choose_limit(service, int(country), Decimal(cap))
        elif re.fullmatch(r"confirm:[0-9a-f]{16}", action):
            launch_confirm(action.split(":")[1])
        elif re.fullmatch(r"(cancel|again):\d{1,20}", action):
            verb, order_id = action.split(":")
            body = last_orders.get(order_id)
            if verb == "cancel":
                result = greedy("/activations/setStatus", {"activationId": order_id, "status": "Cancel"})
                rows = [[button(f"Купить ещё до {body['maxPrice']:g} ₽", "again:" + order_id)], *home()] if body else home()
                say("Активация отменена." if result["status"] == "ACCESS_CANCEL" else f"Greedy SMS: {result['status']}", rows)
            elif body:
                choose_limit(body["service"], body["country"], Decimal(str(body["maxPrice"])))
            else:
                say("Старая цена больше не сохранена. Выбери новый лимит.")
        else:
            say("Это кнопка из старого меню. Открой новое через «Купить».")
    except ApiError as exc:
        say(conflicts.get(str(exc), f"Greedy SMS: {exc}"))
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
