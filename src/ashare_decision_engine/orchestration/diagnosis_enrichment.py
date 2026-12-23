"""Collect one stock's two independent streams concurrently, keeping previews provisional."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from queue import SimpleQueue

from ashare_decision_engine.reporting.diagnosis_evidence import Row


def _events(streams: dict[str, Iterator[Row]]) -> Iterator[tuple[str, Row]]:
    if len(streams) < 2:
        for key, stream in streams.items():
            for event in stream:
                yield key, event
        return

    # Each source family enforces its own deadline. No worker writes to a CLI stream.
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
    """Single-security streaming interface used for explicit individual research."""
    results: dict[str, Row] = {}
    yield from _read(symbol, results, detail=detail, context=context)
    yield from apply_stock(symbol, center, inputs, results)


def collect_stock(
    symbol: str,
    emit: Callable[[Row], None],
    *,
    detail: Iterator[Row] | None,
    context: Iterator[Row] | None,
) -> dict[str, Row]:
    """Read one symbol into private storage. The caller is the sole writer of portfolio inputs."""
    results: dict[str, Row] = {}
    for preview in _read(symbol, results, detail=detail, context=context):
        emit(preview)
    return results


def _read(
    symbol: str,
    results: dict[str, Row],
    *,
    detail: Iterator[Row] | None,
    context: Iterator[Row] | None,
) -> Iterator[Row]:
    streams = {}
    if detail is not None:
        streams["detail"] = detail
    if context is not None:
        streams["context"] = context
    for key, item in _events(streams):
        if key in results or item.get("symbol", symbol) != symbol:
            raise ValueError("mixed or repeated stock evidence")
        if item["stage"] == "FINAL":
            results[key] = item
        else:
            yield {**item, "symbol": symbol}

    if results.keys() != streams.keys():
        raise ValueError("incomplete stock evidence stream")
    if "detail" in results and results["detail"]["detail"].get("symbol", symbol) != symbol:
        raise ValueError("stock review mismatch")


def apply_stock(symbol: str, center: Row, inputs: Row, results: dict[str, Row]) -> Iterator[Row]:
    """Pin verified detail before context, irrespective of source arrival order."""
    if "detail" in results:
        reviewed = results["detail"]["detail"]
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
