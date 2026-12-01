"""Watch a token until its creator ("dev") has sold, then buy it.

The filter « n'acheter que si le dev a vendu » has two halves. The first one is
in :mod:`backend.analyzer`: if the creator still holds tokens when the call
arrives, the token is **not** rejected — it comes out of the analysis with the
decision ``watching``. This module is the second half: a small, deliberately
narrow loop that re-reads that one token's GMGN record until the creator has
sold out, then hands the token back for a fresh analysis (and therefore a fresh
decision) at that exact moment.

Three rules make the loop safe rather than merely persistent:

* **one token, one request every ``DEV_POLL_SECONDS``** — the wait costs one
  ``token info`` per watched token per tick, under the same global gate and
  cooldown as every other GMGN call, so it cannot get the IP banned;
* **the item is removed before the callback runs** — a slow purchase can never
  be triggered twice by the next tick;
* **a rate limit is not a failure** — the item stays armed and is retried, while
  repeated genuine errors or the deadline end the watch. Nothing is bought on a
  reading we could not obtain.

Nothing here decides to buy: it only says "the dev has sold, look again". The
purchase itself stays in :meth:`backend.bot.Bot._process`, with every guard the
bot already applies (real or paper, auto-snipe, position cap, one buy per token).
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any, Callable

from . import config
from .gmgn import GMGNRateLimited, gmgn
from .state import store

# One read per watched token per tick. GMGN's gate adds its own minimum spacing
# (1.5 s) and cooldown, so this is a ceiling, not a guarantee.
DEV_POLL_SECONDS = 5.0
# Consecutive hard errors (not rate limits) before a watch is abandoned: a token
# GMGN keeps refusing will not suddenly become readable by trying forever.
MAX_ERRORS = 5


def _f(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def dev_sold(info: dict) -> bool:
    """True only when GMGN proves the creator owns nothing any more.

    ``creator_close`` alone is not enough: the same payload carries the balance,
    and a status that says "closed" with tokens still reported is not proof. An
    unknown status (some launches return "") never counts as sold.
    """
    dev = (info or {}).get("dev") or {}
    status = str(dev.get("creator_token_status") or "").strip()
    balance = _f(dev.get("creator_token_balance"))
    return status == "creator_close" and balance <= 0.0


class DevWatch:
    """The application's single « waiting for the dev » loop."""

    def __init__(self) -> None:
        self._items: dict[str, dict] = {}
        self._task: asyncio.Task | None = None
        self._running = False
        self.lookups = 0
        self.expired = 0
        self.triggered = 0
        self.last_error = ""
        # Set by the bot: async (address, item) -> None / (address, item, reason)
        self.on_ready: Callable[[str, dict], Any] | None = None
        self.on_give_up: Callable[[str, dict, str], Any] | None = None

    # ------------------------------------------------------------------ state
    def has(self, address: str) -> bool:
        return address in self._items

    def count(self) -> int:
        return len(self._items)

    def snapshot(self) -> list[dict]:
        now = time.time()
        return [
            {
                "address": address,
                "symbol": item.get("symbol", ""),
                "call_id": item.get("call_id", ""),
                "armed_at": item.get("armed_at", 0),
                "until": item.get("until", 0),
                "remaining_s": max(0, int(item.get("until", 0) - now)),
                "checks": item.get("checks", 0),
                "errors": item.get("errors", 0),
            }
            for address, item in self._items.items()
        ]

    # ------------------------------------------------------------------- arming
    def arm(self, report: dict, *, call_id: str = "", minutes: float | None = None) -> dict:
        """Keep ``report``'s token under watch until its dev sells.

        Re-arming the same address updates the deadline instead of stacking a
        second watcher: two watchers on one token would mean two purchases.
        """
        address = report.get("address") or ""
        if not address:
            return {}
        limit = float(minutes if minutes is not None else config.get("dev_wait_minutes", 10.0))
        now = time.time()
        item = {
            "address": address,
            "symbol": report.get("symbol") or "?",
            "call_id": call_id or report.get("id") or "",
            "channel": report.get("channel") or "",
            "message": report.get("message") or "",
            "armed_at": now,
            "until": now + max(limit, 0.5) * 60.0,
            "minutes": max(limit, 0.5),
            "checks": 0,
            "errors": 0,
        }
        self._items[address] = item
        return item

    def drop(self, address: str) -> dict | None:
        return self._items.pop(address, None)

    def clear(self) -> None:
        self._items.clear()

    # -------------------------------------------------------------------- loop
    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        task, self._task = self._task, None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(DEV_POLL_SECONDS)
                if not self._items:
                    continue
                for address, item in list(self._items.items()):
                    if not self._running:
                        return
                    if address not in self._items:
                        continue
                    await self._check(address, item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the loop must survive a tick
                self.last_error = f"{type(exc).__name__}: {str(exc)[:90]}"
                await asyncio.sleep(DEV_POLL_SECONDS)

    async def _check(self, address: str, item: dict) -> None:
        if time.time() >= float(item.get("until") or 0):
            await self._expire(address, item, "délai dépassé")
            return

        item["checks"] = int(item.get("checks", 0)) + 1
        self.lookups += 1
        try:
            # ttl=0: the cached copy is exactly what must not be trusted here,
            # the whole point is to see the sale the moment it happens.
            info = await gmgn.token_info(address, ttl=0.0)
        except GMGNRateLimited as exc:
            # Not an error: GMGN is busy, the dev may still sell in a minute.
            self.last_error = f"rate limit: {str(exc)[:60]}"
            try:
                store.runtime["dev_watch"] = self.count()
            except Exception:  # noqa: BLE001
                pass
            return
        except Exception as exc:  # noqa: BLE001
            item["errors"] = int(item.get("errors", 0)) + 1
            self.last_error = f"{type(exc).__name__}: {str(exc)[:80]}"
            if item["errors"] >= MAX_ERRORS:
                await self._expire(
                    address, item, f"{item['errors']} lectures GMGN en échec"
                )
            return

        item["last_status"] = ((info or {}).get("dev") or {}).get("creator_token_status", "")
        if not dev_sold(info):
            return

        # Remove first, then hand over: the next tick can never fire a second
        # purchase on the same token, whatever the callback takes.
        self.drop(address)
        self.triggered += 1
        item["sold_at"] = time.time()
        with contextlib.suppress(Exception):
            store.runtime["dev_watch"] = self.count()
        if self.on_ready:
            await self.on_ready(address, item)

    async def _expire(self, address: str, item: dict, reason: str) -> None:
        self.drop(address)
        self.expired += 1
        with contextlib.suppress(Exception):
            store.runtime["dev_watch"] = self.count()
        if self.on_give_up:
            await self.on_give_up(address, item, reason)


dev_watch = DevWatch()
