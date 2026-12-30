## aiotractive
[![Continuous Integration](https://img.shields.io/github/actions/workflow/status/zhulik/aiotractive/ci.yml?branch=main&label=Continuous%20Integration&logo=github&style=popout)](https://github.com/zhulik/aiotractive/actions/workflows/ci.yml?query=branch%3Amain)

**Unofficial** Asynchronous Python client for the [Tractive](https://tractive.com) REST API.

**This project and its author are not affiliated with Tractive GmbH**

This project is a result of reverse engineering of the Tractive web app.

Inspired by [home_assistant_tractive](https://github.com/Danielhiversen/home_assistant_tractive).

Initially some code was borrowed from home_assistant_tractive, but in the end all of it was replaced with my own implementations.

The package is in active development. **Not all features available in the Tractive web app are implemented.**

Important notes:

- In order to use Tractive devices and their service you need to have an active subscription.
- Tractive may change their API at any point of time and this project will be broken. Please, report any issues.

## Installation

`pip install aiotractive`

## Usage

```python
import asyncio

from aiotractive import Tractive


async def main():
    async with Tractive("email", "password") as client:
        # interact with the client here
        pass


if __name__ == "__main__":
    asyncio.run(main())
```


### Tractive

Tractive is the entrypoint class, it acts as an async context manager and provides access to API endpoints.

#### Trackers

```python
tracker = client.tracker("TRACKER_ID")

# Retrieve details
# Includes device capabilities, battery status (not level), charging state and so on
await tracker.details()

await tracker.hw_info()  # Includes battery level, firmware version, model and so on

# Retrieve current location
await tracker.pos_report()  # Includes coordinates, latitude, speed and so on

# Control the buzzer
await tracker.set_buzzer_active(True)  # or False

# Control the LED
await tracker.set_led_active(True)  # or False

# Control the live tracking
await tracker.set_live_tracking_active(True)  # or False
```

#### Trackable objects (usually pets)
```python
objects = await client.trackable_objects()
obj = objects[0]

# Or get a specific trackable object by ID
obj = client.trackable_object("TRACKABLE_ID")

# Retrieve details
await obj.details()  # Includes pet's name, pet's tracker id and so on

# Retrieve health overview (activity, sleep, rest, and health metrics)
await obj.health_overview()
```

#### Status and push updates

The client can keep a typed, merged status of every tracker and pet, filled from REST and kept
current by the event channel.

```python
async with Tractive("email", "password") as client:
    trackables = await client.async_fetch_trackables()  # pets with an owned tracker
    for trackable in trackables:
        print(trackable.name, trackable.pet_id, trackable.tracker_id)

    def on_update(error: Exception | None) -> None:
        if error is None:
            print("status changed or channel (re)connected", client.status)
        else:
            print("channel error", error)

    client.subscribe_updates(on_update)
    listener = asyncio.create_task(client.listen())

    # Waits up to 10 s for the channel; REST only for what it did not deliver
    status = await client.async_fetch_status(channel_timeout=10)
    tracker_status = status.trackers[trackables[0].tracker_id]
    print(tracker_status.battery_level, tracker_status.latitude)

    # Create health sensors/UI only for pets with health data
    for trackable in trackables:
        if trackable.health_available is True:
            ...
    ...
    listener.cancel()
```

- `async_fetch_trackables()` returns a list of `Trackable` (`pet_id`, `tracker_id`, `pet_details`,
  `tracker_details`, `name`, `weight` in grams) and caches it. Pets without a tracker and shared
  trackers (no details) are skipped; a tracker without an `_id` raises `TractiveError`.
- `async_fetch_status(channel_timeout=0)` refreshes every trackable (fetching trackables first
  if needed) and returns `client.status`. Values are merged, so switch states received from
  events are kept. The hardware report (battery, power saving zone) and the position report are
  requested via REST only for trackers whose hardware or position the event channel has not
  delivered since its last (re)connect; while the channel retries internally, the data it
  delivered last still counts as current until it reconnects or gives up. Where the channel
  delivered hardware (also while the REST requests were waiting), tracker state, charging state
  and power saving (derived from `state_reason`) are not taken from the tracker details either,
  as the channel pushes every state change. The health overview is always requested via REST.
  With `channel_timeout > 0` the call first waits up to that many seconds until the channel
  has delivered both for every tracker. Recommended order:
  `async_fetch_trackables()`, start `listen()`, then `async_fetch_status(channel_timeout=10)`:
  the channel sends the state of every tracker right after connecting, which saves two REST
  requests per tracker. Without a running `listen()` a positive timeout is simply waited out
  before falling back to REST.
  It also sets `Trackable.health_available`, so a renewed subscription is picked up on the next
  refresh.
- `Trackable.health_available` is `None` until checked (no `async_fetch_status()` call has run
  and no health event arrived), `True` when the last health overview request returned a response
  (even an empty one) or a `health_overview` event arrived for the pet, and `False` when the API
  answered 400 or 403 (tracker without health features, or inactive subscription). The flag only
  changes on `async_fetch_status()` or when a health event arrives; a lapsed subscription is
  noticed on the next refresh.
- `async_refresh_pet_details()` re-requests the details of every cached trackable
  (sequentially), updates `Trackable.pet_details` and
  `status.pets[pet_id].weight`, and returns `client.status`. Fetches trackables first if
  none are cached. Raises `TractiveError` or `UnauthorizedError` like other fetchers.
- `client.status` is a `TractiveStatus` with `trackers: dict[str, TrackerStatus]` and
  `pets: dict[str, PetStatus]`, keyed by tracker ID and pet ID.
  - `TrackerStatus`: `battery_level`, `tracker_state`, `battery_charging`, `power_saving`,
    `power_saving_zone`, `latitude`, `longitude`, `accuracy`, `sensor_used`, `buzzer`, `led`,
    `live_tracking`.
  - `PetStatus`: `daily_goal`, `minutes_active`, `minutes_day_sleep`, `minutes_night_sleep`,
    `minutes_rest`, `weight` (in grams).
  - Unknown values are `None`. Switch states (`buzzer`, `led`, `live_tracking`) are only
    available from events.
- `subscribe_updates(listener)` registers a callback. It is called with `None` when the status
  changed or the channel (re)connected, and with an exception on a channel error: a
  `TractiveError` is transient and the channel reconnects automatically after 10 seconds, an
  `UnauthorizedError` is terminal and stops listening.
- `listen()` consumes events and updates `client.status` until cancelled. The Tractive API
  does not push pet profile changes (a weight edited in the app produces no event), so while
  `listen()` runs, pet details are refreshed via `async_refresh_pet_details()` every 30 minutes
  (`PET_DETAILS_REFRESH_INTERVAL`, 1800 seconds), counted from the last fetch
  (`async_fetch_trackables()` / `async_refresh_pet_details()`) or from the start of `listen()`,
  whichever is later. The update listener is called with `None` after a successful refresh. A
  `TractiveError` during refresh is logged as a warning, previous values are kept, the cached
  trackables are dropped so the next refresh fetches them again, and the attempt counts toward
  the interval; `UnauthorizedError` stops listening. Run it as a task and cancel it to stop.
- To avoid HTTP 429 (too many requests) responses, requests to `graph.tractive.com` pass a
  client-side token bucket: `rate_limit_burst` requests (default `10`) can go at once, then one
  every `rate_limit_interval` seconds (default `6.0`). Both are keyword arguments of `Tractive`
  (and `API`); a non-positive `rate_limit_burst` or `rate_limit_interval` disables the
  limiter. The bucket is drained after a 429. The health overview host
  (`aps-api.tractive.com`) is not limited.
- A request answered with 429 is retried after the `Retry-After` delay when the server sends
  one, otherwise after the `retry_delay` backoff, which starts at 12 seconds; either delay,
  including one returned by a custom `retry_delay`, is capped at 60 seconds. `retry_delay` also
  paces the event channel's reconnect attempts; there a custom `retry_delay` is used as is.
- Events without a known message type or `tracker_id` are ignored and logged at debug level
  (`Ignoring event ...`). Supported events and the bodies of REST responses are logged at
  debug level by the `aiotractive.tractive` and `aiotractive.api` loggers.
- Trackers returned by `client.tracker()` are bound to `client.status`:
  when a `set_buzzer_active`, `set_led_active` or `set_live_tracking_active` command is
  accepted, the switch state is updated optimistically before the confirming event arrives.

## Exceptions

The library raises the following exceptions:

- `TractiveError` - Base exception class
- `UnauthorizedError` - When authentication fails or token is invalid
- `ForbiddenError` - When access to a resource is denied (403). Authentication and the event channel report 403 as `UnauthorizedError`
- `BadRequestError` - When the server rejects the request (400)
- `NotFoundError` - When the requested resource is not found (404)
- `DisconnectedError` - When the event channel disconnects

## Type Hints

This library is fully typed and includes a `py.typed` marker for [PEP 561](https://peps.python.org/pep-0561/) compliance. Type checkers like `mypy` will recognize the inline type hints.

## Creating a development environment

Requires [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
python3 -m venv .venv
source .venv/bin/activate
uv sync --all-groups
uv run prek install
```

## Contribution
You know;)
