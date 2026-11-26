"""Telegram expense tracker. Run with Python 3.9 or newer."""
import fcntl
import json
import os
import re
import secrets
import sys
import tempfile
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".expenses.json"
DEFAULT_BUDGET = "150000"
DEFAULT_RATE = "82.5"
DAILY_LLM_LIMIT = 50
FIELDS = {"сумма", "валюта", "категория", "описание"}


def settings():
    values = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep:
            values[key.strip()] = value.strip().strip("\"'")
    return values


def categories():
    rows = re.findall(r"^\| ([^|]+?) \| ([^|]+?) \|$", (ROOT / "categories.md").read_text(), re.M)
    return {name: examples for name, examples in rows if name != "Категория" and not name.startswith("-")}


def amount(value):
    try:
        number = Decimal(str(value).replace(",", "."))
        if number.is_finite() and 0 < number <= 999999999 and number == number.quantize(Decimal(".01")):
            return number
    except InvalidOperation:
        pass
    raise ValueError("invalid amount")


def kopecks(value, rate=1):
    return int((value * rate * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def rub(value):
    return f"{Decimal(value) / 100:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def request(url, payload, key=None, timeout=35):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = Request(url, json.dumps(payload).encode(), headers)
    try:
        with urlopen(req, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from None


def save(data):
    fd, name = tempfile.mkstemp(prefix=".expenses-", dir=ROOT)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, DATA)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def parse_model(text, config, allowed):
    prompt = """Извлеки расходы. Ответ — только JSON-массив объектов с ровно четырьмя ключами:
сумма (число или исходная числовая строка, null если не указана),
валюта (RUB по умолчанию, USD для долларов, иначе исходная валюта),
категория (точное название, массив вероятных названий при неоднозначности,
null если вариантов нет), описание (краткая строка).
Если это не расход, верни []. Не вычисляй и не конвертируй. Не выдумывай.
При сомнении перечисли варианты. Например, такси по работе: [«Транспорт», «Работа»].
Компьютер без уточнения относится к «Дом», рабочий компьютер — к «Работа». Категории и примеры: """ + json.dumps(allowed, ensure_ascii=False)
    base = config.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    result = request(base + "/chat/completions", {
        "model": config.get("LLM_MODEL", "gpt-4o-mini"),
        "messages": [{"role": "system", "content": prompt},
                     {"role": "user", "content": text}],
    }, config["LLM_API_KEY"])
    return validate(json.loads(result["choices"][0]["message"]["content"], parse_float=Decimal), allowed)


def category_for(description, allowed):
    text = description.casefold().replace("ё", "е")
    matches = [
        name for name, examples in allowed.items()
        if any(re.search(r"(?<!\w)" + re.escape(example.strip().casefold().replace("ё", "е"))
                         + r"(?!\w)", text) for example in examples.split(","))
    ]
    work = re.search(r"\b(?:работ\w*|офис\w*|командиров\w*)\b", text)
    if re.search(r"\b(?:компьютер\w*|ноутбук\w*)\b", text):
        matches.append("Работа" if work else "Дом")
    if re.search(r"\bкофе\b", text) and not re.search(r"\b(?:зерн\w*|молот\w*)\b", text):
        matches.append("Кафе и доставка")
    if re.search(r"\bоблако\b", text):
        matches.append("Подписки")
    if work:
        matches.append("Работа")
    choices = [name for name in allowed if name in matches]
    return choices[0] if len(choices) == 1 else choices or None


def parse_manual(text, allowed):
    """Read an explicit amount and leave the category to the user."""
    text = re.sub(r"\b(?:\d{4}-\d{2}-\d{2}|сегодня|вчера|позавчера)\b", "", text, flags=re.I).strip()
    match = re.fullmatch(
        r"(.+?)\s+(\d+(?:[.,]\d{1,2})?)\s*(USD|RUB|₽|\$)?", text, flags=re.I
    )
    if not match:
        return []
    description, value, currency = match.groups()
    if re.search(r"\d|[?;\n]|\b(?:не|сколько|удали|исправь|отмени|или)\b", description, re.I):
        return []
    return validate([{
        "описание": description,
        "сумма": value,
        "валюта": "USD" if (currency or "").upper() in ("USD", "$") else "RUB",
        "категория": category_for(description, allowed),
    }], allowed)


def validate(raw, allowed):
    if not isinstance(raw, list) or len(raw) > 8:
        raise ValueError("invalid list")
    rows = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != FIELDS:
            raise ValueError("invalid fields")
        currency = item["валюта"]
        description = item["описание"]
        if currency not in ("RUB", "USD") or not isinstance(description, str) or not description.strip():
            raise ValueError("invalid expense")
        value = item["сумма"]
        category = item["категория"]
        candidates = category if isinstance(category, list) else list(allowed)
        if isinstance(category, str) and category not in allowed:
            category = None
        choices = list(dict.fromkeys(x for x in candidates if isinstance(x, str) and x in allowed))
        rows.append({"value": str(amount(value)) if value is not None else None,
                     "currency": currency, "description": description.strip()[:120],
                     "category": category if isinstance(category, str) else None,
                     "choices": choices or list(allowed)})
    return rows


class Bot:
    def __init__(self, config):
        self.config = config
        self.allowed = categories()
        self.rate = amount(config.get("USD_RATE", DEFAULT_RATE))
        self.budget = kopecks(amount(config.get("MONTHLY_BUDGET", DEFAULT_BUDGET)))
        self.zone = ZoneInfo(config.get("TIMEZONE", "Europe/Moscow"))
        self.data = json.loads(DATA.read_text()) if DATA.exists() else {}
        self.pending = {}

    def telegram(self, method, **payload):
        result = request("https://api.telegram.org/bot" + self.config["TELEGRAM_TOKEN"] + "/" + method, payload)
        if not result.get("ok"):
            raise RuntimeError("Telegram response failed")
        return result["result"]

    def send(self, chat, text, buttons=()):
        markup = {"inline_keyboard": [[{"text": label, "callback_data": action}]
                                      for label, action in buttons]} if buttons else {}
        self.telegram("sendMessage", chat_id=chat, text=text, reply_markup=markup)

    def account(self, owner):
        return self.data.setdefault(owner, {"expenses": {}, "budgets": {}, "seen": []})

    def today(self):
        return datetime.now(self.zone).date().isoformat()

    def cost(self, row):
        return kopecks(amount(row["value"]), self.rate if row["currency"] == "USD" else 1)

    def reserve_llm_request(self):
        day = self.today()
        usage = self.data.get("_llm_usage", {})
        count = usage["count"] if usage.get("day") == day else 0
        if count >= DAILY_LLM_LIMIT:
            return False
        updated = {"day": day, "count": count + 1}
        save({**self.data, "_llm_usage": updated})
        self.data["_llm_usage"] = updated
        return True

    def report(self, chat, account, month, budget_only=False):
        sums = dict.fromkeys(self.allowed, 0)
        for row in account["expenses"].values():
            if row["date"].startswith(month):
                key = row["category"]
                sums[key] = sums.get(key, 0) + row["kopecks"]
        budget = account["budgets"].get(month, self.budget)
        total = sum(sums.values())
        lines = [] if budget_only else [f"{k}: {rub(v)}" for k, v in sums.items() if v]
        self.send(chat, "\n".join([month, *lines, f"Потрачено: {rub(total)}",
                                  f"Бюджет: {rub(budget)}", f"Остаток: {rub(budget-total)}"]))

    def draft(self, chat, state):
        token = state["token"]
        cancel = ("Отмена", token + ":cancel")
        for row in state["rows"]:
            if row["value"] is None:
                return self.send(chat, f"Сколько стоило «{row['description']}» ({row['currency']})?", [cancel])
            if row["category"] is None:
                choices = row["choices"]
                question = ("это " + " или ".join(choices).lower() + "?"
                            if len(choices) == 2 else "Какая категория подходит?")
                return self.send(chat, f"«{row['description']}» — {question}",
                                 [(name, token + ":cat:" + str(i)) for i, name in enumerate(choices)] + [cancel])
        return self.record(chat, state)

    def record(self, chat, state):
        owner = state["owner"]
        account = self.account(owner)
        if state["source"] in account["seen"]:
            self.pending.pop(owner, None)
            return
        updated = {**account, "expenses": dict(account["expenses"]),
                   "seen": [*account["seen"], state["source"]]}
        lines = []
        total = 0
        for index, row in enumerate(state["rows"], 1):
            value = self.cost(row)
            total += value
            original = f"{row['value']} USD → " if row["currency"] == "USD" else ""
            lines.append(f"{row['description']} · {row['category']} · {original}{rub(value)}")
            key = f"{state['source']}-{index}"
            updated["expenses"][key] = {**row, "date": state["date"], "kopecks": value}
        try:
            save({**self.data, owner: updated})
        except OSError:
            return self.send(chat, "Не удалось сохранить расход. Пришлите его ещё раз.")
        self.data[owner] = updated
        self.pending.pop(owner, None)
        month = state["date"][:7]
        spent = sum(row["kopecks"] for row in updated["expenses"].values()
                    if row["date"].startswith(month))
        budget = updated["budgets"].get(month, self.budget)
        self.send(chat, "\n".join([f"Записано за {state['date']}", *lines, f"Итого: {rub(total)}",
                                    f"Потрачено за месяц: {rub(spent)}",
                                    f"Остаток бюджета: {rub(budget - spent)}"]))

    def callback(self, chat, owner, query, account):
        self.telegram("answerCallbackQuery", callback_query_id=query["id"])
        token, _, action = query.get("data", "").partition(":")
        state = self.pending.get(owner)
        if not state or state["token"] != token or state["expires"] < time.monotonic():
            return self.send(chat, "Эта кнопка уже не активна.")
        if action == "cancel":
            self.pending.pop(owner, None)
            return self.send(chat, "Отменено.")
        if action == "correct":
            self.pending.pop(owner, None)
            return self.send(chat, "Пришлите исправленное сообщение целиком.")
        if action.startswith("cat:"):
            row = next((r for r in state["rows"] if r["category"] is None), None)
            if row is None:
                return
            index = int(action.split(":")[1])
            if not 0 <= index < len(row["choices"]):
                return
            row["category"] = row["choices"][index]
            state["token"] = secrets.token_hex(8)
            return self.draft(chat, state)
        if action == "reset" and state.get("reset"):
            account["expenses"] = {k: v for k, v in account["expenses"].items()
                                   if not v["date"].startswith(state["month"])}
            save(self.data)
            self.pending.pop(owner, None)
            return self.send(chat, "Траты за месяц удалены. Бюджет сохранён.")
    def handle(self, update):
        query = update.get("callback_query")
        msg = query.get("message", {}) if query else update.get("message", {})
        if msg.get("chat", {}).get("type") != "private":
            return
        chat = msg["chat"]["id"]
        owner = str((query or msg)["from"]["id"])
        account = self.account(owner)
        if query:
            return self.callback(chat, owner, query, account)
        text = msg.get("text", "").strip()
        if not text:
            return
        greeting = re.sub(r"[.!?\s]+$", "", text.casefold())
        if greeting in {"привет", "здравствуйте", "здравствуй", "добрый день",
                        "доброе утро", "добрый вечер", "приветик"}:
            return self.send(chat, "Привет! Пришли расход, например «кофе 450». "
                             "Чтобы посмотреть итоги за месяц, отправь /month.")
        month = self.today()[:7]
        command, _, arg = text.partition(" ")
        command = command.split("@")[0]
        token = secrets.token_hex(8)
        deadline = time.monotonic() + 900
        if command == "/start":
            return self.send(chat, "Напишите «кофе 450» или «облако 6 USD».\n"
                             "/month — итоги · /budget [сумма] — бюджет · /reset — очистить месяц.")
        if command == "/month":
            if arg and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", arg.strip()):
                return self.send(chat, "Формат периода: /month ГГГГ-ММ")
            return self.report(chat, account, arg.strip() or month)
        if command == "/budget":
            if arg:
                try:
                    account["budgets"][month] = kopecks(amount(arg.strip()))
                except ValueError:
                    return self.send(chat, "Введите положительную сумму: /budget 150000")
                save(self.data)
            return self.report(chat, account, month, True)
        reset_phrase = re.sub(r"[.!?\s]+$", "", " ".join(text.casefold().split()))
        if command == "/reset" or reset_phrase in {
            "обнули расходы", "сбрось расходы", "очисти расходы",
        }:
            self.pending[owner] = {"token": token, "expires": deadline, "reset": True, "month": month}
            return self.send(chat, f"Удалить все расходы за {month}?",
                             [("Удалить", token + ":reset"), ("Отмена", token + ":cancel")])
        if command.startswith("/"):
            return self.send(chat, "Доступные команды: /start, /month, /budget, /reset.")
        state = self.pending.get(owner, {})
        missing = next((r for r in state.get("rows", []) if r["value"] is None), None)
        if missing is not None and state["expires"] >= time.monotonic():
            try:
                missing["value"] = str(amount(text))
            except ValueError:
                return self.send(chat, "Введите сумму числом, например 450 или 450,50.")
            return self.draft(chat, state)
        if len(text) > 1500:
            return self.send(chat, "Сократите сообщение до 1500 символов.")
        source = str(msg["message_id"])
        if source in account["seen"]:
            return
        stamp = datetime.fromtimestamp(msg["date"], self.zone).date()
        explicit = set(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", text))
        relative = set(re.findall(r"\b(?:сегодня|вчера|позавчера)\b", text, re.I))
        if len(explicit) + len(relative) > 1:
            return self.send(chat, "Укажите одну дату на сообщение или пришлите траты отдельно.")
        try:
            if explicit:
                stamp = datetime.strptime(next(iter(explicit)), "%Y-%m-%d").date()
            elif relative:
                stamp -= timedelta(days={"сегодня": 0, "вчера": 1, "позавчера": 2}[next(iter(relative)).lower()])
            elif re.search(r"\b(?:в|во|на) (?:понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)\b", text, re.I):
                return self.send(chat, "Уточните дату в формате ГГГГ-ММ-ДД.")
        except ValueError:
            return self.send(chat, "Проверьте дату расхода. Формат: ГГГГ-ММ-ДД.")
        try:
            manual = parse_manual(text, self.allowed)
        except ValueError:
            return self.send(chat, "Проверьте сумму расхода.")
        rows = manual if manual and manual[0]["category"] is not None else []
        if not rows:
            try:
                permitted = self.reserve_llm_request()
            except OSError:
                return self.send(chat, "Не удалось проверить лимит запросов. Попробуйте чуть позже.")
            if not permitted:
                return self.send(chat, "На сегодня использованы все 50 запросов к модели. "
                                 "Новые запросы будут доступны завтра. "
                                 "Простые записи вроде «кофе 450» работают и сейчас.")
            try:
                rows = parse_model(text, self.config, self.allowed)
            except Exception:
                rows = manual
                if not rows:
                    return self.send(chat, "Разбор текста сейчас недоступен. "
                                     "Пришлите одну трату: «кофе 450» или «облако 6 USD».")
        if not rows:
            return self.send(chat, "Расход не найден. Например: «кофе 450». Для отчёта — /month.")
        state = {"token": token, "expires": deadline, "date": stamp.isoformat(), "rows": rows, "source": source, "owner": owner}
        self.pending[owner] = state
        self.draft(chat, state)

    def run(self):
        identity = self.telegram("getMe")
        print("Telegram подключён: @" + identity["username"], flush=True)
        offset = 0
        while True:
            try:
                updates = self.telegram("getUpdates", offset=offset, timeout=25,
                                        allowed_updates=["message", "callback_query"])
            except Exception as exc:
                if str(exc) == "HTTP 409":
                    raise
                print("Сбой соединения с Telegram. Повтор через 5 секунд.", flush=True)
                time.sleep(5)
                continue
            for update in updates:
                try:
                    self.handle(update)
                except Exception:
                    print("Не удалось обработать событие Telegram.", flush=True)
                offset = update["update_id"] + 1


def main():
    config = settings()
    if not all(config.get(k) for k in ("TELEGRAM_TOKEN", "LLM_API_KEY")):
        raise ValueError("missing settings")
    bot = Bot(config)
    if "--check-llm" in sys.argv:
        result = parse_model("Кофе 450 рублей", config, bot.allowed)
        if len(result) != 1 or result[0]["value"] != "450":
            raise ValueError("unexpected model result")
        print("LLM: разбор JSON проверен.")
        return
    with (ROOT / ".expense-bot.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        bot.run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Бот остановлен.")
    except Exception as exc:
        status = str(exc) if isinstance(exc, RuntimeError) and re.fullmatch(r"HTTP \d{3}", str(exc)) else type(exc).__name__
        print("Ошибка запуска: " + status, file=sys.stderr)
        sys.exit(1)
