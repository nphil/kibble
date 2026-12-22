"""`splash.py`: one phone notice per splash session, named after the cat or "A cat"."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from kibble.const import CONF_NOTIFY_SERVICE, CONF_SPLASH_NOTIFY, DEFAULT_NOTIFY_SERVICE
from kibble.splash import (
    FRESH_S,
    SESSION_GAP_S,
    SplashNotifier,
    SplashSessions,
    message_for,
)

NOW = 1_000_000


def _notifier(options=None, names=(), has_service=True):
    hass = MagicMock()
    hass.services.has_service.return_value = has_service
    hass.services.async_call = AsyncMock()
    store = MagicMock()
    store.async_event_cat_names = AsyncMock(return_value=list(names))
    scheduled: list = []
    notifier = SplashNotifier(
        hass,
        SimpleNamespace(options=options or {}),
        store,
        schedule=lambda _h, _d, cb: scheduled.append(cb) or (lambda: None),
        now=lambda: NOW,
    )
    return notifier, hass, scheduled


def test_message_names_the_cat_or_says_a_cat():
    assert message_for(["Pancake"]) == "Pancake is playing in the fountain water"
    assert message_for([]) == "A cat is playing in the fountain water"
    assert message_for(["Kitty", "Pancake"]) == "Kitty and Pancake are playing in the fountain water"


def test_a_session_ends_after_thirty_quiet_minutes():
    sessions = SplashSessions()
    assert sessions.is_new_session(100) is True
    assert sessions.is_new_session(100 + 60) is False  # same visit re-polled / next splash
    assert sessions.is_new_session(100 + 60 + SESSION_GAP_S) is False  # exactly the gap: still one
    assert sessions.is_new_session(100 + 60 + 2 * SESSION_GAP_S + 1) is True
    assert sessions.is_new_session(50) is False  # out of order never reopens a session


def test_one_notice_per_session_to_the_default_phone():
    notifier, hass, scheduled = _notifier(names=["Pancake"])
    notifier.observe("e1", NOW - 5)
    notifier.observe("e2", NOW - 1)  # same session: silent
    assert len(scheduled) == 1
    asyncio.run(scheduled[0](None))
    domain, name, data = hass.services.async_call.call_args.args[:3]
    assert (domain, name) == tuple(DEFAULT_NOTIFY_SERVICE.split(".", 1))
    assert data["message"] == "Pancake is playing in the fountain water"


def test_unknown_cat_falls_back_to_a_cat():
    notifier, hass, scheduled = _notifier(names=[])
    notifier.observe("e1", NOW)
    asyncio.run(scheduled[0](None))
    assert hass.services.async_call.call_args.args[2]["message"].startswith("A cat is playing")


def test_option_off_sends_nothing_and_stale_visits_never_notify():
    notifier, _hass, scheduled = _notifier(options={CONF_SPLASH_NOTIFY: False})
    notifier.observe("e1", NOW)
    assert scheduled == []
    notifier, _hass, scheduled = _notifier()
    notifier.observe("old", NOW - FRESH_S - 1)  # a restart re-reading the journal
    assert scheduled == []


def test_custom_service_and_missing_service():
    notifier, hass, scheduled = _notifier(options={CONF_NOTIFY_SERVICE: "notify.mobile_app_other"})
    notifier.observe("e1", NOW)
    asyncio.run(scheduled[0](None))
    assert hass.services.async_call.call_args.args[:2] == ("notify", "mobile_app_other")
    notifier, hass, scheduled = _notifier(has_service=False)
    notifier.observe("e1", NOW)
    asyncio.run(scheduled[0](None))
    hass.services.async_call.assert_not_called()
