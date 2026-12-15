"""Collect one stock's two independent streams concurrently, keeping previews provisional."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from queue import SimpleQueue

from ashare_decision_engine.reporting.diagnosis_evidence import Row


def _events(streams: dict[str, Iterator[Row]]) -> Iterator[tuple[str, Row]]:
    if len(streams) < 2:
        for key, stream in streams.items():
            for event in stream:
                yield key, event
        return

    # Provider races already enforce their own deadlines. Keep the outer race to one
    # security, and run callbacks on the caller so a CLI stream stays valid JSONL.
    out: SimpleQueue[tuple[str, Row | None]] = SimpleQueue()

    def collect(key: str, stream: Iterator[Row]) -> None:
        try:
            for item in stream:
                out.put((key, item))
        finally:
            out.put((key, None))

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {key: pool.submit(collect, key, stream) for key, stream in streams.items()}
        while jobs:
            key, item = out.get()
            if item is None:
                jobs.pop(key).result()
            else:
                yield key, item


def enrich_stock(
    symbol: str,
    center: Row,
    inputs: Row,
    *,
    detail: Iterator[Row] | None,
    context: Iterator[Row] | None,
) -> Iterator[Row]:
    """Stream first arrivals, then pin only the terminal, reconciled receipts in a stable order."""
    streams = {}
    if detail is not None:
        streams["detail"] = detail
    if context is not None:
        streams["context"] = context
    results: dict[str, Row] = {}
    for key, item in _events(streams):
        if key in results or item.get("symbol", symbol) != symbol:
            raise ValueError("mixed or repeated stock evidence")
        if item["stage"] == "FINAL":
            results[key] = item
        else:
            yield {**item, "symbol": symbol}

    if results.keys() != streams.keys():
        raise ValueError("incomplete stock evidence stream")
    if "detail" in results:
        reviewed = results["detail"]["detail"]
        if reviewed.get("symbol", symbol) != symbol:
            raise ValueError("stock review mismatch")
        inputs["reviews"].append(reviewed["sha"])
        # A detail can add issuer notices. Rebind the original public titles during
        # composition and discard dependent analysis rather than relabel it.
        old = center.get("research", {}).get(symbol, {})
        if "sentiment" in old:
            inputs["sentiments"].remove(old["sentiment"]["sha"])
        for name in ("agents", "documents"):
            if symbol in center.get(name, {}):
                inputs[name].remove(center[name][symbol]["sha"])
        yield dict(stage="REVIEW", symbol=symbol, sha=reviewed["sha"], status=reviewed["status"])
    if "context" in results:
        observations = results["context"]
        inputs.setdefault("contexts", []).append(observations["receipt"])
        yield {**observations, "stage": "CONTEXT", "symbol": symbol}
