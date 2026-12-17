"""Сценарий защиты: заявка-заказ в боте и отображение статуса/результата в Mini App."""
from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

from bot import finance, stock
from bot.config import Settings
from bot.db import Database
from bot.handlers.cart import send_cart
from bot.handlers.checkout import choose_pickup, confirm_order, take_name
from bot.handlers.fallback import unknown_button, unknown_message
from bot.web import create_app

SETTINGS = Settings("123456:synthetic-defense-token", frozenset({900}), "", "", "")


def signed(uid: int) -> str:
    data = {
        "user": json.dumps({"id": uid}),
        "auth_date": str(int(time.time())),
        "query_id": "synthetic-defense",
    }
    secret = hmac.new(b"WebAppData", SETTINGS.bot_token.encode(), hashlib.sha256).digest()
    data["hash"] = hmac.new(
        secret,
        "\n".join(f"{k}={v}" for k, v in sorted(data.items())).encode(),
        hashlib.sha256,
    ).hexdigest()
    return urlencode(data)


class FakeState:
    def __init__(self) -> None:
        self.data: dict = {}
        self.state = None

    async def set_state(self, value) -> None:
        self.state = value

    async def update_data(self, **kwargs) -> None:
        self.data.update(kwargs)

    async def get_data(self) -> dict:
        return dict(self.data)

    async def clear(self) -> None:
        self.data.clear()
        self.state = None


class FakeMessage:
    def __init__(self, uid: int, text: str = "") -> None:
        self.from_user = SimpleNamespace(id=uid)
        self.text = text
        self.answers: list[dict] = []

    async def answer(self, text: str, **kwargs) -> None:
        self.answers.append({"text": text, **kwargs})


class FakeCallback:
    def __init__(self, data: str, uid: int, message: FakeMessage) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=uid)
        self.message = message
        self.answers: list[tuple[str | None, bool]] = []

    async def answer(self, text: str | None = None, show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))


class DefenseBotScenarioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "defense.db", reservation_seconds=120)
        stock.receive(self.db, 1, 5, "manager-900", "defense-opening-stock-1")

    async def test_valid_empty_unknown_and_repeated_order(self) -> None:
        buyer = 1001
        state = FakeState()

        # 1. Пустое значение имени: обработчик не создаёт заказ и объясняет ошибку.
        empty = FakeMessage(buyer, "   ")
        await take_name(empty, state)
        self.assertIn("Нужно имя или псевдоним", empty.answers[-1]["text"])
        self.assertEqual(state.data, {})

        # 2. Корректный ввод имени и выбор самовывоза.
        good = FakeMessage(buyer, "Учебный покупатель")
        await take_name(good, state)
        self.assertEqual(state.data["customer_name"], "Учебный покупатель")
        self.assertIn("Выберите способ получения", good.answers[-1]["text"])

        self.db.add_to_cart(buyer, 1)
        review_message = FakeMessage(buyer)
        pick = FakeCallback("pick", buyer, review_message)
        await choose_pickup(pick, self.db, state)
        review = review_message.answers[-1]
        self.assertIn("Проверьте заказ", review["text"])
        self.assertIn("Тихий переулок", review["text"])
        self.assertIn("Итого", review["text"])
        token = next(
            button.callback_data.split(":", 1)[1]
            for row in review["reply_markup"].inline_keyboard
            for button in row
            if (button.callback_data or "").startswith("ok:")
        )

        # 3. Подтверждение создаёт заявку-заказ; бот показывает ожидание и резерв.
        first = FakeCallback(f"ok:{token}", buyer, FakeMessage(buyer))
        await confirm_order(first, self.db, state)
        self.assertIn("Заказ № 1 оформлен", first.message.answers[0]["text"])
        order_card = first.message.answers[1]["text"]
        self.assertIn("Склад: Ожидает оплаты", order_card)
        self.assertIn("Резерв до", order_card)
        self.assertIn("осталось", order_card)
        cancel_buttons = [
            button.callback_data
            for row in first.message.answers[1]["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("cancel:1", cancel_buttons)
        self.assertEqual(len(self.db.list_all_orders()), 1)
        triple = next(r for r in stock.view(self.db)["inventory"] if r["product_id"] == 1)
        self.assertEqual((triple["on_hand"], triple["reserved"], triple["available"]), (5, 1, 4))

        # 4. Повторное действие с тем же подтверждением не создаёт второй заказ.
        second = FakeCallback(f"ok:{token}", buyer, FakeMessage(buyer))
        await confirm_order(second, self.db, state)
        self.assertIn("уже оформлен", second.message.answers[0]["text"])
        self.assertIn("Повторное подтверждение не создало новый заказ", second.message.answers[0]["text"])
        self.assertEqual(len(self.db.list_all_orders()), 1)

        # 5. Неизвестная команда и устаревшая кнопка дают понятный ответ.
        unknown = FakeMessage(buyer, "/unknown_command")
        await unknown_message(unknown)
        self.assertIn("Выберите кнопку меню", unknown.answers[-1]["text"])
        old_button = FakeCallback("old:action", buyer, FakeMessage(buyer))
        await unknown_button(old_button)
        self.assertIn("устарела", old_button.answers[-1][0])

        # 6. Пустая корзина: заказ не создаётся, бот объясняет причину.
        empty_cart = FakeMessage(buyer)
        await send_cart(empty_cart, self.db, buyer)
        self.assertIn("Корзина пуста", empty_cart.answers[-1]["text"])

    async def test_status_and_result_visible_in_miniapp_api(self) -> None:
        buyer = 1001
        self.db.add_to_cart(buyer, 1)
        draft = self.db.create_checkout(buyer, "Учебный покупатель")
        assert draft is not None
        created = self.db.confirm(buyer, draft.token, online=True)
        self.assertEqual(created.kind, "created")
        payment = finance.ensure_payment(self.db, created.order_id, "demo", buyer)

        client = TestClient(TestServer(create_app(self.db, SETTINGS)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        manager_headers = {"X-Telegram-Init-Data": signed(900)}
        today = time.strftime("%Y-%m-%d", time.gmtime())

        # Ожидание: в Mini App виден активный резерв и pending-платёж, дохода ещё нет.
        r = await client.get("/api/stock", headers=manager_headers)
        self.assertEqual(r.status, 200)
        view = await r.json()
        self.assertEqual(view["inventory"][0]["available"], 4)
        self.assertEqual(view["reservations"][0]["state"], "active")
        r = await client.get(f"/api/summary?start={today}&end={today}", headers=manager_headers)
        pending = await r.json()
        self.assertEqual(pending["receipt"], 0)
        self.assertEqual([p["status"] for p in pending["payments"]], ["pending"])

        # Без подписи менеджера Mini App API закрыт.
        r = await client.get("/api/stock")
        self.assertEqual(r.status, 403)
        r = await client.get("/api/stock", headers={"X-Telegram-Init-Data": signed(buyer)})
        self.assertEqual(r.status, 403)

        # Успешный результат: оплата подтверждена, склад списан, поступление в сводке.
        finance.demo_event(self.db, payment["id"], "succeeded", buyer)
        r = await client.get("/api/stock", headers=manager_headers)
        view = await r.json()
        self.assertEqual(view["inventory"][0]["on_hand"], 4)
        self.assertEqual(view["inventory"][0]["reserved"], 0)
        self.assertEqual(view["inventory"][0]["available"], 4)
        r = await client.get(f"/api/summary?start={today}&end={today}", headers=manager_headers)
        summary = await r.json()
        self.assertEqual(summary["receipt"], 64000)
        self.assertEqual(summary["cash_flow"], 64000)
        self.assertEqual(summary["educational_result"], 32000)
        self.assertEqual(summary["payments"][0]["status"], "succeeded")
        self.assertEqual([op["type"] for op in summary["operations"]], ["receipt"])

        # Повторное событие оплаты не создаёт второе поступление.
        finance.demo_event(self.db, payment["id"], "succeeded", buyer)
        r = await client.get(f"/api/summary?start={today}&end={today}", headers=manager_headers)
        repeated = await r.json()
        self.assertEqual(repeated["receipt"], 64000)
        self.assertEqual(len(repeated["operations"]), 1)

        # Бот показывает тот же результат после подтверждения оплаты.
        order = self.db.get_order_for_user(buyer, created.order_id)
        assert order is not None
        from bot.render import render_order
        text = render_order(order)
        self.assertIn("Склад: Оплачен: товар списан", text)
        self.assertIn("Оплата: Оплачено", text)


if __name__ == "__main__":
    unittest.main()
