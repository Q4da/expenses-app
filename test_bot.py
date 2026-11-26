import re
import unittest
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

import bot


def whole_rubles(text):
    return int(text.replace(" ", ""))


document = (Path(__file__).parent / "examples.md").read_text()
daily_text, category_text = document.split("## Итоги по категориям")
days = re.split(r"^## День \d+\s*$", daily_text, flags=re.M)[1:]
EXPECTED_CATEGORIES = dict(
    (category, whole_rubles(total))
    for category, total in re.findall(r"^\| ([^|]+?) \| [^|]+ \| ([\d ]+) \|$", category_text, re.M)
)
assert len(days) == 8


class ExamplesTest(unittest.TestCase):
    def check_days(self, day_count):
        with patch.object(bot.DATA.__class__, "exists", return_value=False):
            tracker = bot.Bot({"USD_RATE": "82.5", "MONTHLY_BUDGET": "150000"})
        account = {"expenses": {}, "budgets": {}}
        expected = defaultdict(int)
        total = 0
        for day, section in enumerate(days[:day_count], 1):
            expenses = re.findall(r"^\| ([^|]+?) \| ([^|]+?) \| (.+?) ₽ \|$", section, re.M)
            self.assertTrue(expenses)
            daily = 0
            for index, (description, category, price) in enumerate(expenses):
                if " USD " in price:
                    value, _, ignored_rate, converted = price.split(maxsplit=3)
                    reference = whole_rubles(converted.split("= ", 1)[1])
                    currency = "USD"
                else:
                    reference = whole_rubles(price)
                    value, currency = str(reference), "RUB"
                calculated = tracker.cost({"value": value, "currency": currency})
                self.assertEqual(calculated, reference * 100, description)
                account["expenses"][day, index] = {
                    "category": category, "date": f"2026-11-{day:02d}", "kopecks": calculated
                }
                expected[category] += reference
                daily += calculated
            day_total, balance = [
                whole_rubles(number) for number in re.findall(r"= \*\*([\d ]+) ₽\*\*", section)
            ]
            self.assertEqual(daily, day_total * 100)
            total += day_total

        def display(rubles):
            return format(rubles, ",").replace(",", " ") + ",00 ₽"

        if day_count == 8:
            self.assertEqual(expected, EXPECTED_CATEGORIES)
        with patch.object(tracker, "send") as send:
            tracker.report(123, account, "2026-11")
        chat, message = send.call_args.args
        self.assertEqual(chat, 123)
        month, *lines = message.splitlines()
        self.assertEqual(month, "2026-11")
        self.assertEqual(dict(line.split(": ", 1) for line in lines), {
            **{category: display(value) for category, value in expected.items()},
            "Потрачено": display(total),
            "Бюджет": display(150000),
            "Остаток": display(balance),
        })

    def test_day_1(self):
        self.check_days(1)

    def test_day_2(self):
        self.check_days(2)

    def test_day_3(self):
        self.check_days(3)

    def test_day_4(self):
        self.check_days(4)

    def test_day_5(self):
        self.check_days(5)

    def test_day_6(self):
        self.check_days(6)

    def test_day_7(self):
        self.check_days(7)

    def test_day_8(self):
        self.check_days(8)



class ModelQuotaTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name) / "expenses.json"
        state = patch.object(bot, "DATA", self.data)
        state.start()
        self.addCleanup(state.stop)
        root = patch.object(bot, "ROOT", Path(self.directory.name))
        # The bot reads categories at startup, before redirecting file writes.
        self.tracker = bot.Bot({})
        root.start()
        self.addCleanup(root.stop)

    def update(self, text):
        return {"message": {"text": text, "date": 1795700000, "message_id": 1,
                            "chat": {"id": 1, "type": "private"}, "from": {"id": 1}}}

    def test_simple_expense_skips_model_even_at_limit(self):
        self.tracker.data["_llm_usage"] = {"day": self.tracker.today(), "count": 50}
        with patch.object(bot, "parse_model") as model, patch.object(self.tracker, "send") as send:
            self.tracker.handle(self.update("кофе 450"))
            model.assert_not_called()
            self.assertIn("149 550,00 ₽", send.call_args.args[1])
            self.assertEqual(self.tracker.data["_llm_usage"]["count"], 50)

    def test_fiftieth_request_is_persisted_and_next_one_refused(self):
        import json
        self.tracker.data["_llm_usage"] = {"day": self.tracker.today(), "count": 49}
        update = self.update("Вчера потратил 450 рублей на кофе")
        with patch.object(bot, "parse_model", side_effect=RuntimeError), patch.object(self.tracker, "send") as send:
            self.tracker.handle(update)
            self.tracker.data = json.loads(self.data.read_text())
            self.assertEqual(self.tracker.data["_llm_usage"]["count"], 50)
            with patch.object(bot, "parse_model") as model:
                self.tracker.handle(update)
                model.assert_not_called()
            self.assertIn("все 50 запросов", send.call_args.args[1])

    def test_limit_resets_on_next_day(self):
        self.tracker.data["_llm_usage"] = {"day": "2000-01-01", "count": 50}
        self.assertTrue(self.tracker.reserve_llm_request())
        self.assertEqual(self.tracker.data["_llm_usage"], {"day": self.tracker.today(), "count": 1})
