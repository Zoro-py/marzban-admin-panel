"""Regression: a payment screen must reach the customer even when a dynamic
piece (service label, uniquified username, card holder) contains Markdown
characters. Live incident 2026-11-30: label ``name_2`` -> Telegram "can't parse
entities" -> generic error x3 instead of the card number.

Run (from shopbot/):  ../bot/venv/Scripts/python test_markdown_safe_payment.py
"""
from __future__ import annotations

import asyncio
import os
import sys

os.environ.setdefault("SHOP_BOT_TOKEN", "")
os.environ.setdefault("SHOP_BOT_API_KEY", "k")
os.environ.setdefault("API_BASE_URL", "https://panel.test")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from telegram.error import BadRequest  # noqa: E402
import texts  # noqa: E402
import handlers.shop as shop  # noqa: E402

failures: list[str] = []


def check(label, cond, detail=""):
    print(f"[{'OK' if cond else 'FAIL'}] {label}" + (f" - {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(label)


class StrictMessage:
    """Rejects like Telegram: legacy Markdown with an unescaped _ or * pair
    that never closes, or a stray [ , raises BadRequest."""
    def __init__(self):
        self.sent = []

    async def reply_text(self, text, parse_mode=None, reply_markup=None, **kw):
        if parse_mode:
            import re
            stripped = re.sub(r"\.", "", text)          # drop escaped chars
            stripped = re.sub(r"`[^`]*`", "", stripped)   # code spans are opaque
            if stripped.count("_") % 2 or stripped.count("*") % 2 or "[" in stripped:
                raise BadRequest("Can't parse entities: can't find end of the entity starting at byte offset 19")
        self.sent.append((text, parse_mode))


intent = {"data_limit_gb": 30, "duration_days": 30, "price": 150000, "balance": 0,
          "shortfall": 150000, "card_number": "6037991234567890",
          "card_holder": "A_B", "target_label": "name_2", "approval_eta_minutes": 30}


async def main():
    # 1. normal path escapes the label -> sent as Markdown, label intact
    m = StrictMessage()
    await shop._reply_markdown(m, shop._payment_request_text(intent, 150000))
    check("escaped label goes out as Markdown", m.sent and m.sent[0][1] is not None)

    # 2. an UNescaped dynamic piece still reaches the customer (fallback)
    m = StrictMessage()
    await shop._reply_markdown(m, "تمدید «name_2» `6037991234567890`")
    check("unescaped text falls back to plain text, not an error", len(m.sent) == 1 and m.sent[0][1] is None)
    check("fallback keeps the card number, strips markup",
          "6037991234567890" in m.sent[0][0] and "`" not in m.sent[0][0])

    # 3. other BadRequests are NOT swallowed
    class Boom:
        async def reply_text(self, *a, **k):
            raise BadRequest("Chat not found")
    try:
        await shop._reply_markdown(Boom(), "x")
        check("non-parse BadRequest still raises", False)
    except BadRequest:
        check("non-parse BadRequest still raises", True)

    # 4. debt-receipt holder escaped
    t = texts.debt_receipt_instructions(1000, "6037991234567890", "A_B", 30)
    check("debt receipt escapes holder underscore", "A\_B" in t)

asyncio.run(main())
print("\nFAILED:" if failures else "\nALL OK", failures or "")
sys.exit(1 if failures else 0)
