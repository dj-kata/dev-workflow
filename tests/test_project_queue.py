"""Regression for the documented GitHub concurrency queue contract.

No workflow or Project request is dispatched. The queue model reflects the
documented limits; it is not a substitute for the real Actions pilot.
"""
from collections import deque
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


def concurrency_settings(path):
    """Read this repository's deliberately flat top-level concurrency block."""
    rows = path.read_text(encoding="utf-8").splitlines()
    start = rows.index("concurrency:")
    settings = {}
    for row in rows[start + 1:]:
        if not row.strip() or row.lstrip().startswith("#"):
            continue
        if not row.startswith("  "):
            break
        key, value = row.strip().split(":", 1)
        if key in settings:
            raise ValueError("duplicate concurrency property")
        settings[key] = value.strip()
    return settings


class QueueModel:
    """Documented pending capacity and no cancellation of active operations."""

    def __init__(self, settings):
        self.capacity = 100 if settings.get("queue") == "max" else 1
        self.running = None
        self.pending = deque()
        self.canceled = []

    def submit(self, request):
        if self.running is None:
            self.running = request
        elif len(self.pending) == self.capacity:
            if self.capacity == 1:
                self.canceled.append(self.pending.popleft())
                self.pending.append(request)
            else:
                self.canceled.append(request)
        else:
            self.pending.append(request)

    def finish(self):
        request = self.running
        self.running = self.pending.popleft() if self.pending else None
        return request


class ProjectQueueTests(unittest.TestCase):
    def setUp(self):
        self.settings = concurrency_settings(ROOT / ".github/workflows/project-update.yml")

    def test_shared_queue_is_max_with_active_run_preserved(self):
        self.assertEqual(self.settings, {
            "group": "project-automation",
            "cancel-in-progress": "false",
            "queue": "max",
        })

    def test_burst_of_distinct_and_same_items_and_repositories(self):
        # Request identity distinguishes two transitions of the same item.
        requests = [
            ("update", "repo-a", 1, "A"),
            ("reconcile", "scheduled", 0, "B"),
            ("update", "repo-a", 2, "C"),
            ("update", "repo-a", 1, "D"),
            ("update", "repo-b", 1, "E"),
            ("reconcile", "manual", 0, "F"),
        ]
        queue = QueueModel(self.settings)
        for request in requests:
            queue.submit(request)
        self.assertEqual(queue.running, requests[0])
        self.assertEqual(queue.canceled, [])
        self.assertEqual([queue.finish() for _ in requests], requests)
        self.assertIsNone(queue.running)

    def test_queue_capacity_and_overflow_as_cancellation(self):
        queue = QueueModel(self.settings)
        for request in range(102):
            queue.submit(request)
        self.assertEqual(queue.running, 0)
        self.assertEqual(len(queue.pending), 100)
        self.assertEqual(queue.canceled, [101])
        self.assertEqual([queue.finish() for _ in range(101)], list(range(101)))
