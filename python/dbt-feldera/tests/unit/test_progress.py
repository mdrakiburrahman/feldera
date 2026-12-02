from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from feldera.rest.errors import FelderaAPIError, FelderaCommunicationError
from requests import Response

from dbt.adapters.feldera import progress


def _descriptor(program="Success", deployment="Bootstrapping", error=None):
    return SimpleNamespace(
        program_status=program,
        deployment_status=deployment,
        deployment_id="deployment",
        deployment_error=error,
    )


def _stats(records=0, clock=0, **metrics):
    return {
        "global_metrics": {"incarnation_uuid": "instance", **metrics},
        "inputs": [
            {"endpoint_name": "events", "metrics": {"total_records": records}},
            {"endpoint_name": "now", "metrics": {"total_records": clock}},
        ],
    }


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(progress.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(progress.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    return now


def test_progress_extends_wait_past_original_deadline(clock):
    pipeline = Mock(name="pipeline")
    pipeline.name = "p"
    pipeline.client.get_pipeline.side_effect = [
        _descriptor("Pending", "Stopped"),
        _descriptor("CompilingSql", "Stopped"),
        _descriptor("CompilingRust", "Stopped"),
        _descriptor("Success", "Stopped"),
    ]
    progress.wait_for_pipeline(pipeline, 2, "compilation")
    assert clock[0] == 3
    pipeline.refresh.assert_called_once()


def test_real_input_progress_extends_start_and_clock_does_not(clock):
    pipeline = Mock()
    pipeline.name = "p"
    pipeline.client.get_pipeline.return_value = _descriptor()
    pipeline.client.get_pipeline_stats.side_effect = [
        _stats(1, 0), _stats(2, 1), _stats(3, 2), _stats(3, 3), _stats(3, 4)
    ]
    with pytest.raises(TimeoutError, match="no progress"):
        progress.wait_for_pipeline(pipeline, 2, "running")
    assert clock[0] == 4


def test_transient_errors_do_not_reset_the_stall_clock(clock):
    pipeline = Mock()
    pipeline.name = "p"
    response = Response()
    response.status_code = 503
    pipeline.client.get_pipeline.side_effect = [
        _descriptor("CompilingRust", "Stopped"),
        FelderaAPIError("unavailable", response),
        FelderaCommunicationError("reset"),
    ]
    with pytest.raises(TimeoutError, match="no progress"):
        progress.wait_for_pipeline(pipeline, 2, "compilation")
    assert clock[0] == 2


@pytest.mark.parametrize(
    "descriptor",
    [_descriptor({"SqlError": {"message": "bad SQL"}}, "Stopped"), _descriptor(error={"message": "failed"})],
)
def test_terminal_errors_fail_immediately(clock, descriptor):
    pipeline = Mock()
    pipeline.name = "p"
    pipeline.client.get_pipeline.return_value = descriptor
    with pytest.raises(RuntimeError, match="bad SQL|failed"):
        progress.wait_for_pipeline(pipeline, 10, "running")
    assert clock[0] == 0


def test_stats_progress_survives_temporary_missing_samples():
    tracker = progress._Progress()
    descriptor = _descriptor()
    assert tracker.observe(descriptor, _stats(10, transaction_id=1))
    assert not tracker.observe(descriptor, None)
    assert not tracker.observe(descriptor, _stats(9, clock=4, transaction_id=1))
    assert tracker.observe(descriptor, _stats(11, clock=5, transaction_id=1))


@pytest.mark.parametrize("target", ["clock", "idle"])
def test_stopped_pipeline_fails_while_waiting_for_work(clock, target):
    pipeline = Mock()
    pipeline.name = "p"
    pipeline.client.get_pipeline.return_value = _descriptor(deployment="Stopped")
    with pytest.raises(RuntimeError, match="stopped"):
        progress.wait_for_pipeline(pipeline, 10, target)
    assert clock[0] == 0


def test_running_wait_accepts_initial_stopped_and_then_running(clock):
    pipeline = Mock()
    pipeline.name = "p"
    pipeline.client.get_pipeline.side_effect = [
        _descriptor(deployment="Stopped"),
        _descriptor(deployment="Provisioning"),
        _descriptor(deployment="Running"),
    ]
    pipeline.client.get_pipeline_stats.return_value = _stats()
    progress.wait_for_pipeline(pipeline, 2, "running")
    assert clock[0] == 2


def test_paused_idle_accounts_for_buffered_non_ingress_input(clock):
    pipeline = Mock()
    pipeline.name = "p"
    pipeline.client.get_pipeline.return_value = _descriptor(deployment="Paused")
    pipeline.client.get_pipeline_stats.return_value = {
        "global_metrics": {
            "state": "Paused",
            "total_input_records": 3,
            "total_processed_records": 1,
            "buffered_input_records": 2,
        },
        "inputs": [{"endpoint_name": "events", "metrics": {"buffered_records": 2}}],
    }
    progress.wait_for_idle(pipeline, 10)
    assert clock[0] >= 5


def test_checkpoint_phase_and_commit_counters_are_progress():
    tracker = progress._Progress()
    descriptor = _descriptor()
    stats = _stats(commit_progress={"completed": 1, "in_progress_processed_records": 5})
    stats["checkpoint_activity"] = {"InProgress": {"started_at": "one"}}
    assert tracker.observe(descriptor, stats)
    stats["checkpoint_activity"] = {"InProgress": {"started_at": "two"}}
    assert not tracker.observe(descriptor, stats)
    stats["global_metrics"]["commit_progress"]["in_progress_processed_records"] = 6
    assert tracker.observe(descriptor, stats)
    stats["checkpoint_activity"] = "Idle"
    assert tracker.observe(descriptor, stats)
