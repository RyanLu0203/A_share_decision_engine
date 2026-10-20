import json
import logging
from io import StringIO

from ashare_decision_engine.observability import configure_json_logging


def _remove_handlers(logger: logging.Logger) -> None:
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def test_repeated_configuration_keeps_one_json_handler() -> None:
    stream = StringIO()
    logger = logging.getLogger("tests.structured.idempotent")
    _remove_handlers(logger)

    try:
        configured = configure_json_logging(logger.name, stream=stream)
        configured_again = configure_json_logging(logger.name, stream=stream)

        assert configured_again is configured
        assert len(logger.handlers) == 1
        assert logger.propagate is False

        logger.info(
            "provider run accepted",
            extra={"run_id": "run-001", "accepted_rows": 12},
        )

        payload = json.loads(stream.getvalue())
        assert payload["timestamp"].endswith("Z")
        assert payload["level"] == "INFO"
        assert payload["logger"] == logger.name
        assert payload["message"] == "provider run accepted"
        assert payload["run_id"] == "run-001"
        assert payload["accepted_rows"] == 12
    finally:
        _remove_handlers(logger)


def test_reconfiguration_moves_the_managed_handler_to_the_requested_stream() -> None:
    old_stream = StringIO()
    new_stream = StringIO()
    logger = logging.getLogger("tests.structured.stream")
    _remove_handlers(logger)

    try:
        configure_json_logging(logger.name, stream=old_stream)
        configure_json_logging(logger.name, stream=new_stream)
        logger.warning("degraded", extra={"degradation_level": "AMBER"})

        assert old_stream.getvalue() == ""
        assert len(new_stream.getvalue().splitlines()) == 1
        assert json.loads(new_stream.getvalue())["degradation_level"] == "AMBER"
    finally:
        _remove_handlers(logger)
