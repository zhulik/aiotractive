"""Tests for the Tractive client status handling."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import logging
import time
from collections.abc import AsyncGenerator, Iterator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aiotractive import PetStatus, TrackerStatus, Tractive
from aiotractive.exceptions import (
    BadRequestError,
    ForbiddenError,
    TractiveError,
    UnauthorizedError,
)
from aiotractive.models import Trackable
from aiotractive.tractive import PET_DETAILS_REFRESH_INTERVAL

from .conftest import load_fixture

TRACKER_ID = "tracker_abc123"
OTHER_TRACKER_ID = "tracker_def456"
PET_ID = "pet_id_123"

BASE_STATUS = TrackerStatus(
    battery_level=50,
    tracker_state="operational",
    battery_charging=False,
    power_saving=False,
    power_saving_zone=None,
    latitude=10.0,
    longitude=20.0,
    accuracy=5,
    sensor_used="KNOWN_WIFI",
    buzzer=False,
    led=True,
    live_tracking=False,
)

FULL_EVENT: dict[str, Any] = {
    "message": "tracker_status",
    "tracker_id": TRACKER_ID,
    "tracker_state": "NOT_REPORTING",
    "tracker_state_reason": "POWER_SAVING",
    "charging_state": "CHARGING",
    "hardware": {"time": 1, "battery_level": 80, "power_saving_zone_id": "zone"},
    "position": {
        "time": 1,
        "latlong": [1.5, 2.5],
        "accuracy": 10,
        "sensor_used": "GPS",
    },
    "buzzer_control": {"active": True},
    "led_control": {"active": False},
    "live_tracking": {"active": True},
}

HEALTH_OVERVIEW: dict[str, Any] = {
    "petId": PET_ID,
    "sleep": {"minutesDaySleep": 100, "minutesNightSleep": 300, "minutesCalm": 122},
    "activity": {"minutesGoal": 200, "minutesActive": 150},
    "bark": {"status": "NORMAL", "dayOffset": -1},
    "restingHeartRate": {"status": "ELEVATED", "dayOffset": 0},
    "restingRespiratoryRate": {"status": "NOT_ENOUGH_DATA_TODAY", "dayOffset": 0},
    "scratch": {"status": "INFREQUENT", "dayOffset": 0},
}

FULL_PET_STATUS = PetStatus(
    daily_goal=200,
    minutes_active=150,
    minutes_day_sleep=100,
    minutes_night_sleep=300,
    minutes_rest=122,
    bark_status="normal",
    resting_heart_rate_status="elevated",
    resting_respiratory_rate_status="not_enough_data_today",
    scratch_status="infrequent",
)


@pytest.fixture
def client() -> Tractive:
    """Create a Tractive client with a known tracker status."""
    tractive = Tractive("test@example.com", "password", session=MagicMock())
    tractive.status.trackers[TRACKER_ID] = dataclasses.replace(BASE_STATUS)
    return tractive


def mock_channel(*generators: AsyncGenerator[dict[str, Any]]) -> MagicMock:
    """Return a Channel class mock whose instances listen with the generators."""
    channel_cls = MagicMock()
    channel_cls.side_effect = [
        MagicMock(listen=MagicMock(return_value=gen)) for gen in generators
    ]
    return channel_cls


async def events_then_raise(
    events: list[dict[str, Any]], error: Exception
) -> AsyncGenerator[dict[str, Any]]:
    """Yield the events, then raise the error."""
    for event in events:
        yield event
    raise error


async def wait_forever() -> AsyncGenerator[dict[str, Any]]:
    """Never yield anything."""
    await asyncio.Event().wait()
    yield {}


@pytest.fixture
def fake_time() -> Iterator[tuple[list[float], AsyncMock]]:
    """Patch monotonic time and asyncio.sleep; sleeping advances the clock."""
    now = [1000.0]
    real_sleep = asyncio.sleep

    async def advance(delay: float) -> None:
        now[0] += delay
        # Yield so a loop that only sleeps cannot block the event loop forever.
        await real_sleep(0)

    with (
        patch("aiotractive.tractive.time", MagicMock(monotonic=lambda: now[0])),
        patch(
            "aiotractive.tractive.asyncio.sleep", AsyncMock(side_effect=advance)
        ) as sleep,
    ):
        yield now, sleep


@pytest.fixture
def idle_refresh(client: Tractive) -> Iterator[None]:
    """Keep the refresh loop idle in tests that mock asyncio.sleep."""

    async def idle() -> None:
        await asyncio.Event().wait()

    with patch.object(client, "_refresh_pet_details_periodically", idle):
        yield


@pytest.mark.parametrize(
    ("event", "changes"),
    [
        (
            FULL_EVENT,
            {
                "battery_level": 80,
                "tracker_state": "not_reporting",
                "battery_charging": True,
                "power_saving": True,
                "power_saving_zone": True,
                "latitude": 1.5,
                "longitude": 2.5,
                "accuracy": 10,
                "sensor_used": "GPS",
                "buzzer": True,
                "led": False,
                "live_tracking": True,
            },
        ),
        ({"tracker_id": TRACKER_ID}, {}),
        ({"message": "tracker_status", "tracker_id": TRACKER_ID}, {}),
    ],
)
def test_update_status_tracker(
    client: Tractive,
    event: dict[str, Any],
    changes: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that tracker events update only the fields they carry."""
    with caplog.at_level(logging.DEBUG, logger="aiotractive.tractive"):
        client._update_status(event)

    assert [r.getMessage() for r in caplog.records if TRACKER_ID in r.getMessage()] == [
        f"Event {event.get('message')} for tracker {TRACKER_ID}: {event}"
    ]

    assert client.status.trackers[TRACKER_ID] == dataclasses.replace(
        BASE_STATUS, **changes
    )


def test_update_status_clears_charging_and_power_saving(client: Tractive) -> None:
    """Test that non-matching charging state and reason set the flags to False."""
    client.status.trackers[TRACKER_ID] = dataclasses.replace(
        BASE_STATUS, battery_charging=True, power_saving=True
    )

    client._update_status(
        {
            "tracker_id": TRACKER_ID,
            "hardware": {"time": 1},
            "charging_state": "NOT_CHARGING",
            "tracker_state_reason": "OUT_OF_BATTERY",
            "tracker_state": "NOT_REPORTING",
        }
    )

    assert client.status.trackers[TRACKER_ID] == dataclasses.replace(
        BASE_STATUS, tracker_state="not_reporting"
    )


def test_update_status_clears_power_saving_when_reason_omitted(
    client: Tractive,
) -> None:
    """Test fresh hardware events leaving power saving without an explicit reason."""
    client._update_status(
        {
            "message": "tracker_status",
            "tracker_id": TRACKER_ID,
            "tracker_state": "OPERATIONAL",
            "tracker_state_reason": "POWER_SAVING",
            "hardware": {
                "time": 1758615993,
                "battery_level": 98,
                "power_saving_zone_id": "zone",
            },
        }
    )
    status = client.status.trackers[TRACKER_ID]
    assert status.power_saving is True
    assert status.power_saving_zone is True

    client._update_status(
        {
            "message": "tracker_status",
            "tracker_id": TRACKER_ID,
            "tracker_state": "OPERATIONAL",
            "hardware": {
                "time": 1758645110,
                "battery_level": 97,
                "power_saving_zone_id": None,
            },
        }
    )

    assert status.tracker_state == "operational"
    assert status.battery_level == 97
    assert status.power_saving is False
    assert status.power_saving_zone is False


def test_update_status_new_tracker(client: Tractive) -> None:
    """Test that an event for an unknown tracker creates its status."""
    client._update_status({**FULL_EVENT, "tracker_id": OTHER_TRACKER_ID})

    assert client.status.trackers[OTHER_TRACKER_ID].battery_level == 80


def test_update_status_dedup_per_tracker(client: Tractive) -> None:
    """Test that the same timestamps on different trackers are both applied."""
    client._update_status(FULL_EVENT)
    client._update_status({**FULL_EVENT, "tracker_id": OTHER_TRACKER_ID})

    assert client.status.trackers[TRACKER_ID].battery_level == 80
    assert client.status.trackers[OTHER_TRACKER_ID].battery_level == 80
    assert client.status.trackers[OTHER_TRACKER_ID].latitude == 1.5


def test_update_status_dedup_same_tracker(client: Tractive) -> None:
    """Test that repeated timestamps are ignored, switches still applied."""
    client._update_status(FULL_EVENT)
    client._update_status(
        {
            **FULL_EVENT,
            "hardware": {"time": 1, "battery_level": 10},
            "position": {"time": 1, "latlong": [7, 8]},
            "buzzer_control": {"active": False},
        }
    )

    status = client.status.trackers[TRACKER_ID]
    assert status.battery_level == 80
    assert status.latitude == 1.5
    assert status.buzzer is False


@pytest.mark.parametrize(
    ("event", "expected", "expected_power_saving"),
    [
        (
            {
                "tracker_state": "NOT_REPORTING",
                "tracker_state_reason": "SHUTDOWN_BY_USER",
            },
            "system_shutdown_user",
            False,
        ),
        (
            {
                "tracker_state": "NOT_REPORTING",
                "tracker_state_reason": "SHUTDOWN_BY_USER",
                "hardware": {"time": 1, "battery_level": 10},
                "charging_state": "NOT_CHARGING",
                "position": {"time": 1, "latlong": [7, 8]},
            },
            "system_shutdown_user",
            False,
        ),
        ({"tracker_state": "NOT_REPORTING"}, "not_reporting", False),
        (
            {"tracker_state": "NOT_REPORTING", "tracker_state_reason": "NO_SIGNAL"},
            "not_reporting",
            False,
        ),
        (
            {
                "tracker_state": "OPERATIONAL",
                "tracker_state_reason": "SHUTDOWN_BY_USER",
            },
            "operational",
            False,
        ),
        ({"tracker_state": "SYSTEM_SHUTDOWN_USER"}, "system_shutdown_user", False),
        ({"tracker_state_reason": "SHUTDOWN_BY_USER"}, "operational", False),
        (
            {
                "tracker_id": OTHER_TRACKER_ID,
                "tracker_state": "NOT_REPORTING",
                "tracker_state_reason": "SHUTDOWN_BY_USER",
            },
            "operational",
            True,
        ),
        (
            {"tracker_state": None, "tracker_state_reason": "SHUTDOWN_BY_USER"},
            "operational",
            False,
        ),
        (
            {"tracker_state": "NOT_REPORTING", "tracker_state_reason": None},
            "not_reporting",
            False,
        ),
    ],
)
async def test_listen_tracker_state_events(
    client: Tractive, event: dict[str, Any], expected: str, expected_power_saving: bool
) -> None:
    """Apply raw state events and notify without repeating hardware/GPS samples."""
    listener = MagicMock()
    client.subscribe_updates(listener)
    terminal = UnauthorizedError("bye")
    channel_cls = mock_channel(
        events_then_raise(
            [
                {**FULL_EVENT, "tracker_state": "OPERATIONAL"},
                {"message": "tracker_status", "tracker_id": TRACKER_ID, **event},
            ],
            terminal,
        )
    )

    with patch("aiotractive.tractive.Channel", channel_cls):
        await client.listen()

    status = client.status.trackers[TRACKER_ID]
    assert status.tracker_state == expected
    assert status.battery_level == 80
    assert status.battery_charging is True
    assert (status.latitude, status.longitude) == (1.5, 2.5)
    assert status.power_saving is expected_power_saving
    assert [c.args for c in listener.call_args_list] == [(None,), (None,), (terminal,)]
    if event.get("tracker_id") == OTHER_TRACKER_ID:
        assert client.status.trackers[OTHER_TRACKER_ID] == TrackerStatus(
            tracker_state="system_shutdown_user", power_saving=False
        )


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"tracker_state": "OPERATIONAL"}, "operational"),
        ({"tracker_state": "NOT_REPORTING"}, "not_reporting"),
        ({"tracker_state_reason": "SHUTDOWN_BY_USER"}, "system_shutdown_user"),
        ({"hardware": {"time": 1, "battery_level": 10}}, "system_shutdown_user"),
        ({}, "system_shutdown_user"),
        ({"tracker_state": None}, "system_shutdown_user"),
        ({"tracker_state": None, "tracker_state_reason": None}, "system_shutdown_user"),
        (
            {"tracker_state": "NOT_REPORTING", "tracker_state_reason": None},
            "not_reporting",
        ),
        (
            {"hardware": {"time": 2, "battery_level": 80}, "tracker_state": None},
            "system_shutdown_user",
        ),
    ],
)
def test_update_status_after_shutdown(
    client: Tractive, event: dict[str, Any], expected: str
) -> None:
    """Preserve missing/null states and use only the current event's reason."""
    client._update_status(FULL_EVENT)
    client._update_status(
        {
            "tracker_id": TRACKER_ID,
            "tracker_state": "NOT_REPORTING",
            "tracker_state_reason": "SHUTDOWN_BY_USER",
        }
    )
    status = client.status.trackers[TRACKER_ID]
    assert status.tracker_state == "system_shutdown_user"

    client._update_status(
        {"message": "tracker_status", "tracker_id": TRACKER_ID, **event}
    )

    assert status.tracker_state == expected
    assert status.battery_level == 80
    assert (status.latitude, status.longitude) == (1.5, 2.5)


@pytest.mark.parametrize(
    ("fields", "fresh"),
    [
        ({}, False),
        ({"hardware": None}, False),
        ({"hardware": {}}, False),
        ({"hardware": {"battery_level": 10}}, False),
        ({"hardware": {"time": None, "battery_level": 10}}, False),
        ({"hardware": {"time": 1, "battery_level": 10}}, False),
        ({"hardware": {"time": 2, "battery_level": 10}}, True),
    ],
)
def test_update_status_state_transitions_independent_of_hardware(
    client: Tractive, fields: dict[str, Any], fresh: bool
) -> None:
    """Normalize shutdown and apply subsequent states regardless of hardware time."""
    client._update_status({**FULL_EVENT, "tracker_state": "OPERATIONAL"})
    status = client.status.trackers[TRACKER_ID]

    for state, reason, expected in [
        ("NOT_REPORTING", "SHUTDOWN_BY_USER", "system_shutdown_user"),
        ("OPERATIONAL", "SHUTDOWN_BY_USER", "operational"),
        ("NOT_REPORTING", "NO_SIGNAL", "not_reporting"),
        ("OPERATIONAL", None, "operational"),
    ]:
        client._update_status(
            {
                "tracker_id": TRACKER_ID,
                "tracker_state": state,
                "tracker_state_reason": reason,
                **fields,
            }
        )
        assert status.tracker_state == expected
        assert status.battery_level == (10 if fresh else 80)
        assert status.power_saving is False
        assert (status.latitude, status.longitude) == (1.5, 2.5)


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"hardware": None},
        {"hardware": {}},
        {"hardware": {"battery_level": 10}},
        {"hardware": {"time": None, "battery_level": 10}},
        {"hardware": {"time": 1, "battery_level": 10}},
    ],
)
def test_update_status_power_saving_without_new_hardware(
    client: Tractive, fields: dict[str, Any]
) -> None:
    """Enter and leave power saving without another hardware sample."""
    client._update_status(FULL_EVENT)
    status = client.status.trackers[TRACKER_ID]
    assert status.power_saving is True

    for event, state, power_saving in [
        ({"tracker_state": "OPERATIONAL"}, "operational", False),
        ({"tracker_state_reason": "POWER_SAVING"}, "operational", True),
        ({}, "operational", True),
        ({"tracker_state": None}, "operational", True),
        ({"tracker_state_reason": None}, "operational", False),
        (
            {"tracker_state": "NOT_REPORTING", "tracker_state_reason": "POWER_SAVING"},
            "not_reporting",
            True,
        ),
        ({"tracker_state_reason": "OTHER"}, "not_reporting", False),
        (
            {"tracker_state": None, "tracker_state_reason": "POWER_SAVING"},
            "not_reporting",
            True,
        ),
        (
            {
                "tracker_state": "NOT_REPORTING",
                "tracker_state_reason": "SHUTDOWN_BY_USER",
            },
            "system_shutdown_user",
            False,
        ),
    ]:
        client._update_status({"tracker_id": TRACKER_ID, **fields, **event})
        assert status.tracker_state == state
        assert status.power_saving is power_saving
        assert status.battery_level == 80
        assert status.battery_charging is True
        assert (status.latitude, status.longitude) == (1.5, 2.5)


def test_update_status_state_transitions_per_tracker(client: Tractive) -> None:
    """Keep states and hardware deduplication independent for interleaved trackers."""
    for tracker_id in (TRACKER_ID, OTHER_TRACKER_ID):
        client._update_status(
            {**FULL_EVENT, "tracker_id": tracker_id, "tracker_state": "OPERATIONAL"}
        )
    for tracker_id in (TRACKER_ID, OTHER_TRACKER_ID):
        client._update_status(
            {
                "tracker_id": tracker_id,
                "tracker_state": "NOT_REPORTING",
                "tracker_state_reason": "SHUTDOWN_BY_USER",
                "hardware": {"time": 1, "battery_level": 10},
            }
        )
    client._update_status({"tracker_id": TRACKER_ID, "tracker_state": "OPERATIONAL"})

    assert client.status.trackers[TRACKER_ID].tracker_state == "operational"
    assert (
        client.status.trackers[OTHER_TRACKER_ID].tracker_state == "system_shutdown_user"
    )
    assert client.status.trackers[TRACKER_ID].battery_level == 80
    assert client.status.trackers[OTHER_TRACKER_ID].battery_level == 80


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"message": "health_overview", **HEALTH_OVERVIEW}, FULL_PET_STATUS),
        ({"message": "health_overview", "content": HEALTH_OVERVIEW}, FULL_PET_STATUS),
        (
            {
                "message": "health_overview",
                "content": {"petId": PET_ID, "activity": HEALTH_OVERVIEW["activity"]},
            },
            PetStatus(daily_goal=200, minutes_active=150),
        ),
        (
            {"message": "health_overview", "petId": PET_ID, "sleep": None},
            PetStatus(),
        ),
    ],
)
def test_update_status_health_overview(
    client: Tractive,
    event: dict[str, Any],
    expected: PetStatus,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that health overview events update the pet status."""
    client.status.pets[PET_ID] = dataclasses.replace(FULL_PET_STATUS)

    with caplog.at_level(logging.DEBUG, logger="aiotractive.tractive"):
        client._update_status(event)

    assert [r.getMessage() for r in caplog.records if PET_ID in r.getMessage()] == [
        f"Health overview event for pet {PET_ID}: {event.get('content', event)}"
    ]

    assert client.status.pets[PET_ID] == expected


@pytest.mark.parametrize(
    "event",
    [
        {"message": "health_overview", "sleep": HEALTH_OVERVIEW["sleep"]},
        {"message": "health_overview", "content": {"activity": {}}},
    ],
)
def test_update_status_health_overview_without_pet_id(
    client: Tractive, event: dict[str, Any]
) -> None:
    """Test that a health overview without petId is ignored."""
    client._update_status(event)

    assert client.status.pets == {}


@pytest.mark.parametrize(
    "event",
    [
        {"message": "activity_data_updated", "pet_id": "x"},
        {"message": "command_confirmed", "device_id": "y"},
        {"message": "tracker_status"},
    ],
)
def test_update_status_ignores_unknown_event(
    client: Tractive, event: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Test that an event without a known message or tracker_id is logged only."""
    before = copy.deepcopy(client.status)

    with caplog.at_level(logging.DEBUG, logger="aiotractive.tractive"):
        client._update_status(event)

    assert client.status == before
    assert any(
        r.levelno == logging.DEBUG
        and r.getMessage() == f"Ignoring event {event['message']}"
        for r in caplog.records
    )
    assert not any(" for tracker " in m for m in caplog.messages)


@pytest.mark.parametrize(
    "malformed",
    [
        {"tracker_id": TRACKER_ID, "hardware": "oops"},
        {"tracker_id": TRACKER_ID, "led_control": 5},
    ],
)
async def test_listen_skips_malformed_event(
    client: Tractive, malformed: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Test that a malformed event is skipped and later events still notify."""
    listener = MagicMock()
    client.subscribe_updates(listener)
    error = UnauthorizedError("bye")
    channel_cls = mock_channel(events_then_raise([malformed, FULL_EVENT], error))

    with (
        patch("aiotractive.tractive.Channel", channel_cls),
        caplog.at_level(logging.DEBUG, logger="aiotractive.tractive"),
    ):
        await client.listen()

    assert [c.args for c in listener.call_args_list] == [(None,), (error,)]
    assert client.status.trackers[TRACKER_ID].battery_level == 80
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert TRACKER_ID not in warnings[0].getMessage()
    debugs = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert any(TRACKER_ID in r.getMessage() for r in debugs)


@pytest.mark.usefixtures("idle_refresh")
async def test_listen_listener_error_is_logged(
    client: Tractive, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that a raising listener is logged and not treated as a channel error."""
    listener = MagicMock(side_effect=[RuntimeError("listener bug"), None, None])
    client.subscribe_updates(listener)
    error = UnauthorizedError("bye")
    channel_cls = mock_channel(events_then_raise([FULL_EVENT, FULL_EVENT], error))

    with (
        patch("aiotractive.tractive.Channel", channel_cls),
        patch("aiotractive.tractive.asyncio.sleep", AsyncMock()) as sleep,
    ):
        await client.listen()

    assert [c.args for c in listener.call_args_list] == [(None,), (None,), (error,)]
    assert channel_cls.call_count == 1
    sleep.assert_not_called()
    assert any(
        r.levelno == logging.ERROR and "listener" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.usefixtures("idle_refresh")
async def test_listen_reconnects_after_error(client: Tractive) -> None:
    """Test that a transient error is reported, dedup reset and reconnected."""
    states: list[str | None] = []
    listener = MagicMock(
        side_effect=lambda _: states.append(
            client.status.trackers[TRACKER_ID].tracker_state
        )
    )
    client.subscribe_updates(listener)
    transient = TractiveError("boom")
    terminal = UnauthorizedError("bye")
    first = {**FULL_EVENT, "tracker_state_reason": "SHUTDOWN_BY_USER"}
    second = {
        **FULL_EVENT,
        "tracker_state": "OPERATIONAL",
        "hardware": {"time": 1, "battery_level": 30},
        "position": {"time": 1, "latlong": [7, 8]},
    }
    channel_cls = mock_channel(
        events_then_raise([first], transient),
        events_then_raise([second], terminal),
    )

    with (
        patch("aiotractive.tractive.Channel", channel_cls),
        patch("aiotractive.tractive.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        await client.listen()

    sleep.assert_awaited_once_with(10)
    assert channel_cls.call_count == 2
    assert [c.args for c in listener.call_args_list] == [
        (None,),
        (transient,),
        (None,),
        (terminal,),
    ]
    assert client.status.trackers[TRACKER_ID].battery_level == 30
    assert client.status.trackers[TRACKER_ID].latitude == 7
    assert states == [
        "system_shutdown_user",
        "system_shutdown_user",
        "operational",
        "operational",
    ]


@pytest.mark.usefixtures("idle_refresh")
async def test_listen_reconnects_after_unexpected_error(client: Tractive) -> None:
    """Test that an unexpected error is reported and reconnected."""
    listener = MagicMock()
    client.subscribe_updates(listener)
    unexpected = RuntimeError("boom")
    terminal = UnauthorizedError("bye")
    channel_cls = mock_channel(
        events_then_raise([], unexpected), events_then_raise([], terminal)
    )

    with (
        patch("aiotractive.tractive.Channel", channel_cls),
        patch("aiotractive.tractive.asyncio.sleep", new_callable=AsyncMock),
    ):
        await client.listen()

    assert [c.args for c in listener.call_args_list] == [(unexpected,), (terminal,)]


async def test_listen_on_connected_clears_channel_data(client: Tractive) -> None:
    """Test that every channel (re)connect forgets the channel data, then notifies."""
    snapshots: list[tuple[Exception | None, set[str], set[str]]] = []
    client.subscribe_updates(
        lambda exc: snapshots.append(
            (exc, set(client._last_hw_time), set(client._last_pos_time))
        )
    )
    channel_cls = mock_channel(events_then_raise([], UnauthorizedError("bye")))

    with patch("aiotractive.tractive.Channel", channel_cls):
        await client.listen()
    client._update_status(FULL_EVENT)
    snapshots.clear()
    channel_cls.call_args.kwargs["on_connected"]()

    assert snapshots == [(None, set(), set())]


@pytest.mark.parametrize("fetched_ago", [None, 2 * PET_DETAILS_REFRESH_INTERVAL])
async def test_listen_refreshes_pet_details_periodically(
    client: Tractive,
    fake_time: tuple[list[float], AsyncMock],
    fetched_ago: float | None,
) -> None:
    """Test that pet details are refreshed every interval from the loop start."""
    now, sleep = fake_time
    if fetched_ago is not None:
        client._pet_details_fetched = now[0] - fetched_ago
    listener = MagicMock()
    client.subscribe_updates(listener)
    error = UnauthorizedError("bye")
    client.async_refresh_pet_details = AsyncMock(side_effect=[None, error])

    with patch("aiotractive.tractive.Channel", mock_channel(wait_forever())):
        await client.listen()

    assert [c.args[0] for c in sleep.await_args_list] == [
        PET_DETAILS_REFRESH_INTERVAL,
        PET_DETAILS_REFRESH_INTERVAL,
    ]
    assert client.async_refresh_pet_details.await_count == 2
    assert [c.args for c in listener.call_args_list] == [(None,), (error,)]
    assert client._pet_details_fetched == now[0]
    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_listen_manual_fetch_postpones_refresh(
    client: Tractive, fake_time: tuple[list[float], AsyncMock]
) -> None:
    """Test that a fetch during the wait pushes the next refresh out."""
    now, sleep = fake_time

    async def wait_with_manual_fetch(delay: float) -> None:
        now[0] += delay
        if client._pet_details_fetched is None:
            client._pet_details_fetched = now[0] - 300

    sleep.side_effect = wait_with_manual_fetch
    client.async_refresh_pet_details = AsyncMock(side_effect=UnauthorizedError("bye"))

    with patch("aiotractive.tractive.Channel", mock_channel(wait_forever())):
        await client.listen()

    assert [c.args[0] for c in sleep.await_args_list] == [
        PET_DETAILS_REFRESH_INTERVAL,
        PET_DETAILS_REFRESH_INTERVAL - 300,
    ]
    client.async_refresh_pet_details.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("raised", "level", "message", "trackables_dropped"),
    [
        (
            TractiveError("boom"),
            logging.WARNING,
            "Failed to refresh pet details: boom",
            True,
        ),
        (KeyError("_id"), logging.ERROR, "Failed to refresh pet details", False),
    ],
)
async def test_listen_refresh_error_is_logged(
    client: Tractive,
    fake_time: tuple[list[float], AsyncMock],
    caplog: pytest.LogCaptureFixture,
    raised: Exception,
    level: int,
    message: str,
    trackables_dropped: bool,
) -> None:
    """Test that a failed refresh is logged and counts toward the interval."""
    now, sleep = fake_time
    client._trackables = [make_trackable(PET_ID)]
    listener = MagicMock()
    client.subscribe_updates(listener)
    error = UnauthorizedError("bye")
    client.async_refresh_pet_details = AsyncMock(side_effect=[raised, error])

    with patch("aiotractive.tractive.Channel", mock_channel(wait_forever())):
        await client.listen()

    assert [c.args[0] for c in sleep.await_args_list] == [
        PET_DETAILS_REFRESH_INTERVAL,
        PET_DETAILS_REFRESH_INTERVAL,
    ]
    assert client.async_refresh_pet_details.await_count == 2
    assert [c.args for c in listener.call_args_list] == [(error,)]
    assert client._pet_details_fetched == now[0]
    assert any(r.levelno == level and r.getMessage() == message for r in caplog.records)
    assert (client._trackables is None) is trackables_dropped


async def test_listen_task_error_cancels_other_task(client: Tractive) -> None:
    """Test that an unexpected task error propagates without leaking tasks."""

    async def fail() -> None:
        raise RuntimeError("boom")

    with (
        patch.object(client, "_refresh_pet_details_periodically", fail),
        patch("aiotractive.tractive.Channel", mock_channel(wait_forever())),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await client.listen()

    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_listen_cancel(client: Tractive) -> None:
    """Test that cancelling listen propagates CancelledError."""
    with patch("aiotractive.tractive.Channel", mock_channel(wait_forever())):
        task = asyncio.create_task(client.listen())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert asyncio.all_tasks() == {asyncio.current_task()}


async def test_close_closes_api(client: Tractive) -> None:
    """Test that leaving the context manager closes the API."""
    client._api.close = AsyncMock()

    async with client:
        pass

    client._api.close.assert_awaited_once()


def test_tracker_bound_to_status(client: Tractive) -> None:
    """Test that tracker() returns a Tracker bound to the live status."""
    tracker = client.tracker(TRACKER_ID)

    assert tracker._status is client.status.trackers[TRACKER_ID]


def mock_request(responses: dict[str, Any]) -> AsyncMock:
    """Return an API request mock that answers (or raises) by URL."""

    async def request(url: str, **_kwargs: Any) -> Any:  # noqa: ANN401
        response = responses[url]
        if isinstance(response, Exception):
            raise response
        return response

    return AsyncMock(side_effect=request)


def trackable_object_mock(data: dict[str, Any]) -> MagicMock:
    """Return a trackable object mock whose details return the data."""
    return MagicMock(details=AsyncMock(return_value=data))


async def test_fetch_trackables(client: Tractive) -> None:
    """Test that only pets with an owned tracker become trackables."""
    pet = load_fixture("trackable_object")
    other_pet = {**pet, "_id": "pet_2", "device_id": "device_2"}
    client.trackable_objects = AsyncMock(
        return_value=[
            trackable_object_mock({"_id": "no_tracker", "device_id": None}),
            trackable_object_mock({**pet, "details": None}),
            trackable_object_mock(pet),
            trackable_object_mock(other_pet),
        ]
    )
    client._api.request = mock_request(
        {
            "tracker/device_id_123": load_fixture("tracker_details"),
            "tracker/device_2": {"_id": "device_2"},
        }
    )

    trackables = await client.async_fetch_trackables()

    assert [(t.pet_id, t.tracker_id, t.name) for t in trackables] == [
        (PET_ID, "device_id_123", "Test Pet"),
        ("pet_2", "device_2", "Test Pet"),
    ]
    assert trackables[0].tracker_details == load_fixture("tracker_details")
    assert client._trackables is trackables
    assert client.status.pets[PET_ID].weight == 23700
    assert client._pet_details_fetched is not None


async def test_fetch_trackables_incomplete_tracker(client: Tractive) -> None:
    """Test that a tracker without an id raises TractiveError."""
    client.trackable_objects = AsyncMock(
        return_value=[trackable_object_mock(load_fixture("trackable_object"))]
    )
    client._api.request = mock_request({"tracker/device_id_123": {}})

    with pytest.raises(TractiveError, match="device_id_123"):
        await client.async_fetch_trackables()


@pytest.mark.parametrize(
    ("health", "expected_pet", "expected_available"),
    [
        (load_fixture("health_overview"), FULL_PET_STATUS, True),
        ({}, PetStatus(), True),
        (ForbiddenError(), PetStatus(), False),
        (BadRequestError(), PetStatus(), False),
    ],
)
async def test_fetch_status(
    client: Tractive,
    health: dict[str, Any] | Exception,
    expected_pet: PetStatus,
    expected_available: bool,
) -> None:
    """Test that the REST refresh fills the status and keeps switch states."""
    client._api.user_id = AsyncMock(return_value="user_1")
    client._api.request = mock_request(
        {
            "user/user_1/trackable_objects": [{"_id": PET_ID}],
            "trackable_object/pet_id_123": load_fixture("trackable_object"),
            "tracker/device_id_123": load_fixture("tracker_details"),
            "device_hw_report/device_id_123/": load_fixture("tracker_hw_info"),
            "device_pos_report/device_id_123": load_fixture("tracker_pos_report"),
            "pet/pet_id_123/health/overview": health,
        }
    )
    client._update_status(
        {"tracker_id": "device_id_123", "buzzer_control": {"active": True}}
    )

    status = await client.async_fetch_status()

    assert status is client.status
    assert status.trackers["device_id_123"] == TrackerStatus(
        battery_level=96,
        tracker_state="operational",
        battery_charging=False,
        power_saving=True,
        power_saving_zone=True,
        latitude=33.222222,
        longitude=44.555555,
        accuracy=30,
        sensor_used="KNOWN_WIFI",
        buzzer=True,
        led=None,
        live_tracking=None,
    )
    assert status.pets == {PET_ID: dataclasses.replace(expected_pet, weight=23700)}
    assert client._trackables is not None
    assert client._trackables[0].health_available is expected_available


async def test_fetch_status_health_becomes_available(client: Tractive) -> None:
    """Test that the flag flips to True once the health overview is served."""
    client._api.user_id = AsyncMock(return_value="user_1")
    responses = fetch_status_responses()
    responses["pet/pet_id_123/health/overview"] = BadRequestError()
    client._api.request = mock_request(responses)

    await client.async_fetch_status()

    assert client._trackables is not None
    assert client._trackables[0].health_available is False
    assert client.status.pets[PET_ID] == PetStatus(weight=23700)

    responses["pet/pet_id_123/health/overview"] = load_fixture("health_overview")

    await client.async_fetch_status()

    assert client._trackables[0].health_available is True
    assert client.status.pets[PET_ID] == dataclasses.replace(
        FULL_PET_STATUS, weight=23700
    )


@pytest.mark.parametrize(
    ("pet_id", "expected_available"), [(PET_ID, True), ("other_pet", None)]
)
async def test_update_status_health_overview_marks_trackable_available(
    client: Tractive, pet_id: str, expected_available: bool | None
) -> None:
    """Test that a health overview event flags only the matching trackable."""
    client._api.user_id = AsyncMock(return_value="user_1")
    client._api.request = mock_request(fetch_status_responses())
    await client.async_fetch_trackables()
    assert client._trackables is not None
    assert client._trackables[0].health_available is None

    client._update_status(
        {"message": "health_overview", "content": {**HEALTH_OVERVIEW, "petId": pet_id}}
    )

    assert client._trackables[0].health_available is expected_available
    assert client.status.pets[pet_id].daily_goal == 200


def fetch_status_responses() -> dict[str, Any]:
    """Return REST responses for one pet with one tracker."""
    return {
        "user/user_1/trackable_objects": [{"_id": PET_ID}],
        "trackable_object/pet_id_123": load_fixture("trackable_object"),
        "tracker/device_id_123": load_fixture("tracker_details"),
        "device_hw_report/device_id_123/": load_fixture("tracker_hw_info"),
        "device_pos_report/device_id_123": load_fixture("tracker_pos_report"),
        "pet/pet_id_123/health/overview": {},
    }


async def test_fetch_status_uses_fresh_details(client: Tractive) -> None:
    """Test that each refresh uses fresh tracker details, not the cached ones."""
    client._api.user_id = AsyncMock(return_value="user_1")
    responses = fetch_status_responses()
    client._api.request = mock_request(responses)
    await client.async_fetch_status()
    client._update_status(
        {
            "tracker_id": "device_id_123",
            "hardware": {"time": 99},
            "charging_state": "CHARGING",
            "tracker_state": "NOT_REPORTING",
        }
    )
    fresh = {
        **load_fixture("tracker_details"),
        "charging_state": "CHARGING",
        "state": "NOT_REPORTING",
    }
    responses["tracker/device_id_123"] = fresh

    status = await client.async_fetch_status()

    assert status.trackers["device_id_123"].battery_charging is True
    assert status.trackers["device_id_123"].tracker_state == "not_reporting"
    assert client._trackables is not None
    assert client._trackables[0].tracker_details == fresh


async def test_fetch_status_reuses_trackables(client: Tractive) -> None:
    """Test that a second refresh does not fetch the trackable objects again.

    Tracker details from the implicit trackables fetch are reused once.
    """
    client._api.user_id = AsyncMock(return_value="user_1")
    client._api.request = mock_request(fetch_status_responses())

    await client.async_fetch_status()
    await client.async_fetch_status()

    urls = [c.args[0] for c in client._api.request.await_args_list]
    assert urls.count("user/user_1/trackable_objects") == 1
    assert urls.count("tracker/device_id_123") == 2


async def test_fetch_status_reuses_details_after_fetch_trackables(
    client: Tractive,
) -> None:
    """Test that only the first refresh after fetching trackables reuses details."""
    client._api.user_id = AsyncMock(return_value="user_1")
    client._api.request = mock_request(fetch_status_responses())

    await client.async_fetch_trackables()
    status = await client.async_fetch_status()

    urls = [c.args[0] for c in client._api.request.await_args_list]
    assert urls.count("tracker/device_id_123") == 1
    assert status.trackers["device_id_123"].tracker_state == "operational"
    assert status.trackers["device_id_123"].battery_charging is False

    await client.async_fetch_status()

    urls = [c.args[0] for c in client._api.request.await_args_list]
    assert urls.count("tracker/device_id_123") == 2
    assert client._trackables is not None
    assert client._trackables[0].tracker_details == load_fixture("tracker_details")


async def test_fetch_status_error_clears_details_reuse(client: Tractive) -> None:
    """Test that an error in the first refresh does not keep reusing cached details."""
    client._api.user_id = AsyncMock(return_value="user_1")
    request = mock_request(fetch_status_responses())
    client._api.request = request

    await client.async_fetch_trackables()
    client._api.request = AsyncMock(side_effect=TractiveError("boom"))
    with pytest.raises(TractiveError):
        await client.async_fetch_status()
    client._api.request = request
    await client.async_fetch_status()

    urls = [c.args[0] for c in request.await_args_list]
    assert urls.count("tracker/device_id_123") == 2


def make_trackable(pet_id: str) -> Trackable:
    """Return a cached trackable with outdated pet details."""
    return Trackable(
        pet_id=pet_id,
        tracker_id="device_id_123",
        pet_details={"_id": pet_id, "details": {"name": "Old", "weight": 1}},
        tracker_details={"_id": "device_id_123"},
    )


async def test_refresh_pet_details(client: Tractive) -> None:
    """Test that the refresh updates cached pet details, weight and timestamp."""
    trackable = make_trackable(PET_ID)
    client._trackables = [trackable]
    client._api.request = mock_request(
        {"trackable_object/pet_id_123": load_fixture("trackable_object")}
    )
    started = time.monotonic()

    status = await client.async_refresh_pet_details()

    assert status is client.status
    assert trackable.pet_details == load_fixture("trackable_object")
    assert status.pets[PET_ID].weight == 23700
    assert client._pet_details_fetched is not None
    assert client._pet_details_fetched >= started


async def test_refresh_pet_details_sequential(client: Tractive) -> None:
    """Test that pet details are requested sequentially without sleeping."""
    client._trackables = [make_trackable(PET_ID), make_trackable("pet_2")]
    client._api.request = mock_request(
        {
            "trackable_object/pet_id_123": load_fixture("trackable_object"),
            "trackable_object/pet_2": {"_id": "pet_2", "details": {"weight": 5000}},
        }
    )

    with patch("aiotractive.tractive.asyncio.sleep", new_callable=AsyncMock) as sleep:
        status = await client.async_refresh_pet_details()

    sleep.assert_not_called()
    assert [c.args[0] for c in client._api.request.await_args_list] == [
        "trackable_object/pet_id_123",
        "trackable_object/pet_2",
    ]
    assert status.pets[PET_ID].weight == 23700
    assert status.pets["pet_2"].weight == 5000


async def test_refresh_pet_details_fetches_trackables_first(client: Tractive) -> None:
    """Test that without cached trackables the refresh fetches the trackables."""
    client.async_fetch_trackables = AsyncMock()
    client._api.request = AsyncMock()

    status = await client.async_refresh_pet_details()

    assert status is client.status
    client.async_fetch_trackables.assert_awaited_once_with()
    client._api.request.assert_not_called()


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (TractiveError("boom"), TractiveError),
        (UnauthorizedError("bye"), UnauthorizedError),
        ({"_id": PET_ID}, TractiveError),
        ({"details": None}, TractiveError),
    ],
)
async def test_refresh_pet_details_error(
    client: Tractive, response: dict[str, Any] | Exception, expected: type[Exception]
) -> None:
    """Test that bad responses raise and leave details and timestamp untouched."""
    trackable = make_trackable(PET_ID)
    old_details = copy.deepcopy(trackable.pet_details)
    client._trackables = [trackable]
    client._api.request = mock_request({"trackable_object/pet_id_123": response})

    with pytest.raises(expected):
        await client.async_refresh_pet_details()

    assert trackable.pet_details == old_details
    assert client._pet_details_fetched is None


def multi_pet_responses(count: int) -> dict[str, Any]:
    """Return REST responses for pets pet_<i> with trackers device_<i>."""
    pet = load_fixture("trackable_object")
    responses: dict[str, Any] = {
        "user/user_1/trackable_objects": [{"_id": f"pet_{i}"} for i in range(count)]
    }
    for i in range(count):
        responses |= {
            f"trackable_object/pet_{i}": {
                **pet,
                "_id": f"pet_{i}",
                "device_id": f"device_{i}",
            },
            f"tracker/device_{i}": {
                **load_fixture("tracker_details"),
                "_id": f"device_{i}",
            },
            f"device_hw_report/device_{i}/": load_fixture("tracker_hw_info"),
            f"device_pos_report/device_{i}": load_fixture("tracker_pos_report"),
            f"pet/pet_{i}/health/overview": {},
        }
    return responses


def channel_event(tracker_id: str, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
    """Return a full tracker_status event for the tracker, with overrides."""
    return {**FULL_EVENT, "tracker_id": tracker_id, **fields}


def requested_urls(client: Tractive) -> list[str]:
    """Return the URLs requested so far."""
    return [c.args[0] for c in cast("AsyncMock", client._api.request).await_args_list]


@pytest.mark.parametrize(
    ("events", "channel_timeout", "expected_urls"),
    [
        (
            [channel_event("device_0"), channel_event("device_1")],
            10,
            ["pet/pet_0/health/overview", "pet/pet_1/health/overview"],
        ),
        (
            [channel_event("device_0")],
            0.01,
            [
                "pet/pet_0/health/overview",
                "device_hw_report/device_1/",
                "device_pos_report/device_1",
                "pet/pet_1/health/overview",
            ],
        ),
        (
            [
                channel_event("device_0"),
                {"message": "tracker_status", "tracker_id": "device_1"},
                channel_event("device_1", hardware=None, position=None),
            ],
            0.01,
            [
                "pet/pet_0/health/overview",
                "device_hw_report/device_1/",
                "device_pos_report/device_1",
                "pet/pet_1/health/overview",
            ],
        ),
        (
            [channel_event("device_0"), channel_event("device_1", position=None)],
            0.01,
            [
                "pet/pet_0/health/overview",
                "device_pos_report/device_1",
                "pet/pet_1/health/overview",
            ],
        ),
        (
            [],
            0,
            [
                "device_hw_report/device_0/",
                "device_pos_report/device_0",
                "pet/pet_0/health/overview",
                "device_hw_report/device_1/",
                "device_pos_report/device_1",
                "pet/pet_1/health/overview",
            ],
        ),
    ],
)
async def test_fetch_status_skips_reports_from_channel(
    client: Tractive,
    events: list[dict[str, Any]],
    channel_timeout: float,
    expected_urls: list[str],
) -> None:
    """Request only the reports the channel has not delivered in this connection."""
    client._api.user_id = AsyncMock(return_value="user_1")
    client._api.request = mock_request(multi_pet_responses(2))
    await client.async_fetch_trackables()
    for event in events:
        client._update_status(event)
    client._api.request.reset_mock()

    await client.async_fetch_status(channel_timeout=channel_timeout)

    assert requested_urls(client) == expected_urls


async def test_fetch_status_stops_waiting_on_channel_event(client: Tractive) -> None:
    """Stop waiting as soon as the missing tracker event arrives."""
    client._api.user_id = AsyncMock(return_value="user_1")
    client._api.request = mock_request(multi_pet_responses(2))
    await client.async_fetch_trackables()
    client._update_status(channel_event("device_0"))
    client._api.request.reset_mock()

    task = asyncio.create_task(client.async_fetch_status(channel_timeout=3600))
    await asyncio.sleep(0)
    assert not task.done()
    client._update_status(channel_event("device_1", hardware=None, position=None))
    await asyncio.sleep(0)
    assert not task.done()
    client._update_status(channel_event("device_1"))
    await asyncio.wait_for(task, 1)

    assert requested_urls(client) == [
        "pet/pet_0/health/overview",
        "pet/pet_1/health/overview",
    ]


async def test_fetch_status_waits_after_implicit_trackables_fetch(
    client: Tractive,
) -> None:
    """Fetch the trackables first, then wait for the channel."""
    client._api.user_id = AsyncMock(return_value="user_1")
    client._api.request = mock_request(multi_pet_responses(1))

    fetched = asyncio.Event()
    fetch_trackables = client.async_fetch_trackables

    async def fetch_and_signal() -> list[Trackable]:
        trackables = await fetch_trackables()
        fetched.set()
        return trackables

    client.async_fetch_trackables = fetch_and_signal
    task = asyncio.create_task(client.async_fetch_status(channel_timeout=3600))
    await fetched.wait()
    assert not task.done()
    client._update_status(channel_event("device_0"))
    await asyncio.wait_for(task, 1)

    assert requested_urls(client) == [
        "user/user_1/trackable_objects",
        "trackable_object/pet_0",
        "tracker/device_0",
        "pet/pet_0/health/overview",
    ]


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            channel_event("device_id_123"),
            TrackerStatus(
                battery_level=80,
                tracker_state="not_reporting",
                battery_charging=True,
                power_saving=True,
                power_saving_zone=True,
                latitude=1.5,
                longitude=2.5,
                accuracy=10,
                sensor_used="GPS",
                buzzer=True,
                led=False,
                live_tracking=True,
            ),
        ),
        (
            channel_event("device_id_123", position=None),
            TrackerStatus(
                battery_level=80,
                tracker_state="not_reporting",
                battery_charging=True,
                power_saving=True,
                power_saving_zone=True,
                latitude=33.222222,
                longitude=44.555555,
                accuracy=30,
                sensor_used="KNOWN_WIFI",
                buzzer=True,
                led=False,
                live_tracking=True,
            ),
        ),
    ],
)
async def test_fetch_status_keeps_channel_values(
    client: Tractive, event: dict[str, Any], expected: TrackerStatus
) -> None:
    """Keep channel values over tracker details and REST reports."""
    client._api.user_id = AsyncMock(return_value="user_1")
    responses = fetch_status_responses()
    responses["device_hw_report/device_id_123/"] = {
        **load_fixture("tracker_hw_info"),
        "battery_level": 5,
    }
    # Unlike the channel event, these details would clear power_saving.
    details = {**load_fixture("tracker_details"), "state_reason": "NO_SIGNAL"}
    responses["tracker/device_id_123"] = details
    client._api.request = mock_request(responses)
    await client.async_fetch_trackables()
    client._update_status(event)

    # The second call requests fresh tracker details instead of reusing them.
    await client.async_fetch_status()
    status = await client.async_fetch_status()

    assert status.trackers["device_id_123"] == expected
    assert client._trackables is not None
    assert client._trackables[0].tracker_details == details


async def test_fetch_status_keeps_channel_values_delivered_during_requests(
    client: Tractive,
) -> None:
    """Keep channel values that arrive while the REST requests are waiting."""
    client._api.user_id = AsyncMock(return_value="user_1")
    responses = fetch_status_responses()
    responses["device_hw_report/device_id_123/"] = {
        **load_fixture("tracker_hw_info"),
        "battery_level": 5,
    }
    client._api.request = mock_request(responses)
    await client.async_fetch_trackables()

    async def health_overview_with_event() -> dict[str, Any]:
        client._update_status(channel_event("device_id_123"))
        return {}

    with patch(
        "aiotractive.tractive.TrackableObject.health_overview",
        side_effect=health_overview_with_event,
    ):
        status = await client.async_fetch_status()

    assert requested_urls(client)[-2:] == [
        "device_hw_report/device_id_123/",
        "device_pos_report/device_id_123",
    ]
    assert status.trackers["device_id_123"] == TrackerStatus(
        battery_level=80,
        tracker_state="not_reporting",
        battery_charging=True,
        power_saving=True,
        power_saving_zone=True,
        latitude=1.5,
        longitude=2.5,
        accuracy=10,
        sensor_used="GPS",
        buzzer=True,
        led=False,
        live_tracking=True,
    )


async def events_then_wait(
    events: list[dict[str, Any]],
) -> AsyncGenerator[dict[str, Any]]:
    """Yield the events, then never yield anything else."""
    for event in events:
        yield event
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    ("events", "channel_timeout", "expected_requests"),
    [
        (
            [channel_event(f"device_{i}") for i in range(4)],
            3600,
            [
                "user/user_1/trackable_objects",
                *[
                    url
                    for i in range(4)
                    for url in (f"trackable_object/pet_{i}", f"tracker/device_{i}")
                ],
                *[f"aps:pet/pet_{i}/health/overview" for i in range(4)],
            ],
        ),
        (
            [],
            0,
            [
                "user/user_1/trackable_objects",
                *[
                    url
                    for i in range(4)
                    for url in (f"trackable_object/pet_{i}", f"tracker/device_{i}")
                ],
                *[
                    url
                    for i in range(4)
                    for url in (
                        f"device_hw_report/device_{i}/",
                        f"device_pos_report/device_{i}",
                        f"aps:pet/pet_{i}/health/overview",
                    )
                ],
            ],
        ),
    ],
)
async def test_startup_requests(
    client: Tractive,
    events: list[dict[str, Any]],
    channel_timeout: float,
    expected_requests: list[str],
) -> None:
    """Startup for 4 pets: 9 graph requests after auth with channel data."""
    client._api.user_id = AsyncMock(return_value="user_1")
    client._api.request = mock_request(multi_pet_responses(4))

    await client.async_fetch_trackables()
    with patch("aiotractive.tractive.Channel", mock_channel(events_then_wait(events))):
        listener = asyncio.create_task(client._listen_channel())
        await asyncio.wait_for(
            client.async_fetch_status(channel_timeout=channel_timeout), 1
        )
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener

    assert [
        ("aps:" if c.kwargs.get("base_url") else "") + c.args[0]
        for c in client._api.request.await_args_list
    ] == expected_requests


@pytest.mark.parametrize("error", [TractiveError("boom"), UnauthorizedError("bye")])
@pytest.mark.usefixtures("idle_refresh")
async def test_listen_clears_channel_data_on_error(
    client: Tractive, error: Exception
) -> None:
    """Forget the channel data as soon as the connection fails."""
    snapshots: list[tuple[Exception | None, set[str], set[str]]] = []
    client.subscribe_updates(
        lambda exc: snapshots.append(
            (exc, set(client._last_hw_time), set(client._last_pos_time))
        )
    )
    channel_cls = mock_channel(
        events_then_raise([FULL_EVENT], error),
        events_then_raise([], UnauthorizedError("bye")),
    )

    with (
        patch("aiotractive.tractive.Channel", channel_cls),
        patch("aiotractive.tractive.asyncio.sleep", new_callable=AsyncMock),
    ):
        await client.listen()

    assert snapshots[:2] == [
        (None, {TRACKER_ID}, {TRACKER_ID}),
        (error, set(), set()),
    ]


async def test_listen_clears_channel_data_on_cancel(client: Tractive) -> None:
    """Forget the channel data when listening is cancelled."""
    applied = asyncio.Event()
    client.subscribe_updates(lambda _: applied.set())
    with patch(
        "aiotractive.tractive.Channel", mock_channel(events_then_wait([FULL_EVENT]))
    ):
        task = asyncio.create_task(client._listen_channel())
        await applied.wait()
        assert set(client._last_hw_time) == set(client._last_pos_time) == {TRACKER_ID}
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert client._last_hw_time == {}
    assert client._last_pos_time == {}
