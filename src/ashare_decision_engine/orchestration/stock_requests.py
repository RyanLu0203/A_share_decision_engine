"""Bound the number of securities being checked. Providers keep their own exact deadlines."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from itertools import islice
from queue import SimpleQueue

from ashare_decision_engine.reporting.diagnosis_evidence import Row

type Notice = Callable[[Row], None]
# Each security already runs multiple source races in isolated processes.
MAX_ACTIVE = 2


def collect[T](symbols: list[str], fetch: Callable[[str, Notice], T], emit: Notice) -> dict[str, T]:
    """Forward previews on the caller immediately. Return terminal evidence in plan order.

    The same issuer can appear on two independently selected peer lists. It has exactly
    one observation at a given close. A failed worker cancels the backlog and returns
    no partial set. Previously written source receipts are still available for audit.
    """
    plan = list(dict.fromkeys(symbols))
    if not plan:
        return {}

    def forward(symbol: str, event: Row) -> None:
        if event.get("symbol", symbol) != symbol:
            raise ValueError("inconsistent progress symbol")
        emit(event)

    if len(plan) == 1:
        return {plan[0]: fetch(plan[0], lambda item: forward(plan[0], item))}

    events: SimpleQueue[tuple[str, Row | None]] = SimpleQueue()

    def run(symbol: str) -> T:
        try:
            return fetch(symbol, lambda item: events.put((symbol, item)))
        finally:
            events.put((symbol, None))

    pending = iter(plan)
    results: dict[str, T] = {}
    with ThreadPoolExecutor(max_workers=MAX_ACTIVE, thread_name_prefix="stock") as pool:
        active: dict[str, Future[T]] = {s: pool.submit(run, s) for s in islice(pending, MAX_ACTIVE)}
        while active:
            symbol, event = events.get()
            if event is not None:
                forward(symbol, event)
                continue
            results[symbol] = active.pop(symbol).result()
            following = next(pending, None)
            if following is not None:
                active[following] = pool.submit(run, following)
    return {s: results[s] for s in plan}
