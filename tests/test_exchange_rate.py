import asyncio

import pytest

from app.services import exchange_rate


def _run(coro):
    return asyncio.run(coro)


def test_same_currency_short_circuits_without_a_network_call(monkeypatch):
    async def fail_if_called():
        raise AssertionError("get_rub_per_usd should not be called for a same-currency conversion")

    monkeypatch.setattr(exchange_rate, "get_rub_per_usd", fail_if_called)
    assert _run(exchange_rate.convert(1000, "$", "$")) == 1000


def test_usd_to_rub(monkeypatch):
    async def fake_rate():
        return 90.0

    monkeypatch.setattr(exchange_rate, "get_rub_per_usd", fake_rate)
    assert _run(exchange_rate.convert(100, "$", "₽")) == 9000


def test_rub_to_usd(monkeypatch):
    async def fake_rate():
        return 90.0

    monkeypatch.setattr(exchange_rate, "get_rub_per_usd", fake_rate)
    assert _run(exchange_rate.convert(900, "₽", "$")) == 10


def test_unsupported_pair_raises(monkeypatch):
    async def fake_rate():
        return 90.0

    monkeypatch.setattr(exchange_rate, "get_rub_per_usd", fake_rate)
    with pytest.raises(ValueError):
        _run(exchange_rate.convert(100, "$", "€"))
