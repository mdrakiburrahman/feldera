import logging
import time
from collections.abc import Callable
from typing import Any

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout as RequestsTimeout

from feldera.enums import PipelineFieldSelector
from feldera.rest.errors import FelderaAPIError, FelderaCommunicationError, FelderaTimeoutError

logger = logging.getLogger(__name__)

_COMPILE_ERRORS = {"SqlError", "RustError", "SystemError"}
_COUNTERS = (
    "transaction_id",
    "total_completed_steps",
    "total_initiated_steps",
    "total_completed_records",
)


def _status_name(value):
    return next(iter(value)) if isinstance(value, dict) and value else value


class _Progress:
    def __init__(self, include_ingress=False):
        self.values = {}
        self.high_water = {}
        self.incarnation = None
        self.include_ingress = include_ingress

    def observe(self, descriptor, stats):
        changed = False
        states = {
            "program": _status_name(getattr(descriptor, "program_status", None)),
            "deployment": getattr(descriptor, "deployment_status", None),
            "deployment_id": getattr(descriptor, "deployment_id", None),
            "resources": getattr(descriptor, "deployment_resources_status", None),
            "runtime": getattr(descriptor, "deployment_runtime_status", None),
        }
        details = getattr(descriptor, "deployment_runtime_status_details", None) or {}
        if isinstance(details, dict):
            states["initialization_reason"] = details.get("reason")
        metrics = stats.get("global_metrics", {}) if stats else {}
        for key in ("state", "bootstrap_in_progress", "transaction_status", "incarnation_uuid"):
            states[key] = metrics.get(key)
        if stats:
            states["checkpoint_phase"] = _status_name(stats.get("checkpoint_activity"))
        incarnation = states.get("incarnation_uuid")
        if incarnation is not None and incarnation != self.incarnation:
            self.high_water.clear()
            self.incarnation = incarnation
        transaction_id = metrics.get("transaction_id")
        if transaction_id is not None and self.values.get("transaction_id") != transaction_id:
            for key in list(self.high_water):
                if key.startswith(("commit_progress.", "concurrent_bootstrap_progress.")):
                    del self.high_water[key]
            self.values["transaction_id"] = transaction_id
            changed = True
        for key, value in states.items():
            if value is not None and self.values.get(key) != value:
                self.values[key] = value
                changed = True

        counters = {key: metrics.get(key) for key in _COUNTERS}
        for group in ("commit_progress", "concurrent_bootstrap_progress"):
            progress = metrics.get(group) or {}
            for key in ("completed", "in_progress_processed_records"):
                counters[f"{group}.{key}"] = progress.get(key)
        for endpoint in stats.get("inputs", []) if stats else []:
            name = endpoint.get("endpoint_name") or ""
            if name.lower() == "now" or (not self.include_ingress and ".api-ingress-" in name.lower()):
                continue
            counters[f"input.{name}"] = (endpoint.get("metrics") or {}).get("total_records")
            frontier = (endpoint.get("completed_frontier") or {}).get("completed_at")
            if frontier is not None:
                key = f"frontier.{name}"
                if self.values.get(key) != frontier:
                    self.values[key] = frontier
                    changed = True
        for key, value in counters.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if key not in self.high_water or value > self.high_water[key]:
                    self.high_water[key] = value
                    changed = True
        return changed


def _transient(error):
    return (
        isinstance(error, (FelderaCommunicationError, FelderaTimeoutError, RequestsConnectionError, RequestsTimeout))
        or isinstance(error, FelderaAPIError)
        and error.status_code is not None
        and 500 <= error.status_code < 600
    )


def wait_for_pipeline(
    pipeline,
    timeout: float,
    target: str,
    poll_interval: float = 1.0,
    condition: Callable[[dict], bool] | None = None,
) -> None:
    """Wait for a state or stats condition, timing out only when progress stops."""
    if timeout <= 0:
        raise ValueError("no-progress timeout must be positive")
    progress = _Progress(include_ingress=target == "seed ingress")
    last_progress = last_log = time.monotonic()
    seen_start = False
    while True:
        try:
            descriptor = pipeline.client.get_pipeline(pipeline.name, PipelineFieldSelector.STATUS)
            program = _status_name(descriptor.program_status)
            status = descriptor.deployment_status
            if program in _COMPILE_ERRORS:
                error = getattr(descriptor, "program_error", None) or descriptor.program_status
                raise RuntimeError(f"Pipeline '{pipeline.name}' failed to compile: {program}: {error}")
            error = getattr(descriptor, "deployment_error", None)
            if error:
                raise RuntimeError(f"Pipeline '{pipeline.name}' deployment failed: {error}")
            if target == "running":
                if status not in (None, "Stopped"):
                    seen_start = True
                if seen_start and status in ("Stopped", "Stopping"):
                    raise RuntimeError(f"Pipeline '{pipeline.name}' stopped while starting: {status}")
            elif target in ("clock", "idle", "seed ingress") and status in ("Stopped", "Stopping"):
                raise RuntimeError(f"Pipeline '{pipeline.name}' stopped while waiting for {target}: {status}")
            stats = None
            if target != "compilation" and status not in (None, "Stopped"):
                try:
                    stats = pipeline.client.get_pipeline_stats(pipeline.name)
                except FelderaAPIError as exc:
                    if exc.status_code != 404 and not _transient(exc):
                        raise
                except (FelderaCommunicationError, FelderaTimeoutError, RequestsConnectionError, RequestsTimeout):
                    pass
            now = time.monotonic()
            if progress.observe(descriptor, stats):
                last_progress = now
            if target == "sql" and program in ("SqlCompiled", "CompilingRust", "Success"):
                return
            if target == "compilation" and program == "Success":
                pipeline.refresh(PipelineFieldSelector.ALL)
                return
            if target == "running" and status == "Running":
                return
            if condition is not None and stats is not None and now - last_progress < timeout and condition(stats):
                return
        except (
            FelderaAPIError,
            FelderaCommunicationError,
            FelderaTimeoutError,
            RequestsConnectionError,
            RequestsTimeout,
        ) as exc:
            if not _transient(exc):
                raise
            now = time.monotonic()
            logger.debug("Transient error while waiting for pipeline '%s': %s", pipeline.name, exc)
        if now - last_progress >= timeout:
            raise TimeoutError(
                f"Pipeline '{pipeline.name}' made no progress for {timeout:g}s while waiting for {target}"
            )
        if now - last_log >= 60:
            logger.info(
                "Waiting for pipeline '%s' (%s); last progress %.0fs ago", pipeline.name, target, now - last_progress
            )
            last_log = now
        time.sleep(poll_interval)


def wait_for_idle(pipeline, timeout: float) -> None:
    previous = None
    idle_since = None

    def idle(stats: dict[str, Any]) -> bool:
        nonlocal previous, idle_since
        metrics = stats["global_metrics"]
        total_input = metrics["total_input_records"]
        processed = metrics["total_processed_records"]
        if total_input is None or processed is None:
            raise RuntimeError("Pipeline input or processed record metrics are missing")
        buffered = metrics.get("buffered_input_records") or 0
        held = 0
        if metrics.get("state") == "Paused":
            held = sum(
                (endpoint.get("metrics") or {}).get("buffered_records") or 0
                for endpoint in stats.get("inputs", [])
                if ".api-ingress-" not in (endpoint.get("endpoint_name") or "")
            )
        current = (total_input, processed, buffered)
        now = time.monotonic()
        if current == previous and total_input == processed + held:
            if idle_since is None:
                idle_since = now
        else:
            idle_since = None
        previous = current
        return idle_since is not None and now - idle_since >= 5

    wait_for_pipeline(pipeline, timeout, "idle", poll_interval=0.2, condition=idle)
