"""A job waiting for its window must not hold concurrency slots or block other jobs."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from pypnm.api.routes.signal_quality import worker as worker_module
from pypnm.api.routes.signal_quality.worker import SignalQualityWorker

NOW_HOUR = datetime.now().astimezone().hour
CLOSED = {"window_start": f"{(NOW_HOUR + 3) % 24:02d}:00", "window_end": f"{(NOW_HOUR + 4) % 24:02d}:00", "override_window": 0}
OPEN = {**CLOSED, "override_window": 1}


class Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, total: int = 2) -> None:
        self.worker = SignalQualityWorker()
        self.worker._total = asyncio.Semaphore(total)
        self.flags: dict[int, dict[str, Any]] = {}
        self.cancelled: set[int] = set()
        self.marks: list[tuple[int, str]] = []
        self.statuses: list[tuple[str, str]] = []
        self.flag_reads: dict[int, int] = {}
        self.gate: asyncio.Event | None = None
        self.collected: list[int] = []
        svc = worker_module.svc

        def job_flags(job_id: int) -> dict[str, Any]:
            self.flag_reads[job_id] = self.flag_reads.get(job_id, 0) + 1
            flags = dict(self.flags[job_id])
            if job_id in self.cancelled:
                flags["cancel_requested_at"] = "2026-11-27"
            return flags

        monkeypatch.setattr(svc, "job_flags", job_flags)
        monkeypatch.setattr(svc, "mark_target", lambda target_id, state, error=None: self.marks.append((target_id, state)))
        monkeypatch.setattr(svc, "refresh_counts", lambda job_id: None)
        monkeypatch.setattr(svc, "write_record", lambda public_id, record: None)
        monkeypatch.setattr(svc, "set_status", lambda public_id, status, error=None: self.statuses.append((public_id, status)))
        monkeypatch.setattr(worker_module, "WINDOW_POLL_SECONDS", 0.01)

        async def collect(public_id: str, job_id: int, target: dict[str, Any]):
            if self.gate is not None and target["id"] == 900:
                await self.gate.wait()
            self.collected.append(target["id"])
            return {"mac": target["mac"], "measurements": {}, "files": []}, None

        monkeypatch.setattr(self.worker, "_collect", collect)

    def targets(self, job_id: int, count: int, first_id: int = 0) -> list[dict[str, Any]]:
        return [{"id": first_id + i, "mac": f"aa:00:00:00:{job_id:02x}:{i:02x}", "fiber_node": f"FN{i % 3}"} for i in range(count)]

    def start(self, public_id: str, job_id: int, targets: list[dict[str, Any]]) -> asyncio.Future:
        nodes: dict[str, asyncio.Semaphore] = {}
        return asyncio.gather(*(self.worker._run_target(public_id, job_id, t, nodes) for t in targets))

    def completed(self, ids: range | list[int]) -> bool:
        done = {target_id for target_id, state in self.marks if state == "complete"}
        return all(i in done for i in ids)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(monkeypatch)


async def settle(seconds: float = 0.25) -> None:
    await asyncio.sleep(seconds)


async def test_a_job_waiting_for_its_window_does_not_block_another_job(harness: Harness) -> None:
    harness.flags = {1: CLOSED, 2: OPEN}
    waiting = harness.start("job-closed", 1, harness.targets(1, 8, first_id=0))
    running = harness.start("job-open", 2, harness.targets(2, 4, first_id=100))
    await asyncio.wait_for(running, 2)   # the open job finishes although the other one is still waiting
    assert harness.completed(range(100, 104)) and not any(t < 100 for t, _ in harness.marks)
    assert harness.worker._total._value == 2, "the waiting job must hold no concurrency slot"
    harness.cancelled.add(1)
    await asyncio.wait_for(waiting, 2)


async def test_waiting_job_reports_waiting_then_runs_once_the_window_opens(harness: Harness) -> None:
    harness.flags = {1: dict(CLOSED)}
    job = harness.start("job-closed", 1, harness.targets(1, 3))
    await settle()
    assert ("job-closed", "waiting_window") in harness.statuses and harness.marks == []
    harness.flags[1] = dict(OPEN)   # the window opens (or an admin chose "run now")
    await asyncio.wait_for(job, 2)
    assert harness.completed(range(3)) and harness.statuses[-1] == ("job-closed", "running")
    assert harness.statuses.count(("job-closed", "waiting_window")) == 1   # reported once, not on every poll


async def test_cancelling_a_waiting_job_releases_every_waiter_without_running_anything(harness: Harness) -> None:
    harness.flags = {1: dict(CLOSED)}
    job = harness.start("job-closed", 1, harness.targets(1, 12))
    await settle()
    harness.cancelled.add(1)
    await asyncio.wait_for(job, 2)
    assert harness.marks == [] and harness.collected == []


async def test_only_one_waiter_polls_the_database_per_job(harness: Harness) -> None:
    harness.flags = {1: dict(CLOSED)}
    job = harness.start("job-closed", 1, harness.targets(1, 60))
    await settle(0.3)
    reads = harness.flag_reads[1]
    harness.cancelled.add(1)
    await asyncio.wait_for(job, 3)
    # 60 waiters polling every 10 ms for 0.3 s would be ~1800 reads; a single poller needs about 30.
    assert reads < 120, f"{reads} database reads while waiting"


async def test_a_target_queued_for_a_slot_waits_again_when_the_window_closes_meanwhile(harness: Harness) -> None:
    harness.worker._total = asyncio.Semaphore(1)
    harness.flags = {1: dict(OPEN)}
    harness.gate = asyncio.Event()
    blocker = harness.start("job", 1, [{"id": 900, "mac": "aa:00:00:00:01:ff", "fiber_node": "FN0"}])
    await settle(0.05)                                   # 900 holds the only slot
    queued = harness.start("job", 1, [{"id": 901, "mac": "aa:00:00:00:01:fe", "fiber_node": "FN1"}])
    await settle(0.05)                                   # 901 passed the window check and queues for the slot
    harness.flags[1] = {**CLOSED}                        # the window closes while 901 is queued
    harness.gate.set()
    await asyncio.wait_for(blocker, 2)
    await settle()
    assert not harness.completed([901]), "a target must not start after its window closed"
    assert harness.worker._total._value == 1
    harness.flags[1] = dict(OPEN)
    await asyncio.wait_for(queued, 2)
    assert harness.completed([901])


async def test_open_window_runs_every_target_and_frees_the_slots(harness: Harness) -> None:
    harness.flags = {1: dict(OPEN)}
    await asyncio.wait_for(harness.start("job", 1, harness.targets(1, 25)), 3)
    assert harness.completed(range(25)) and sorted(harness.collected) == list(range(25))
    assert harness.worker._total._value == 2 and harness.statuses == []   # no waiting status when the window is open
