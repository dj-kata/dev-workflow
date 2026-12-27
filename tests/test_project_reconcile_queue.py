"""Both manual updates and scheduled/manual reconciliation share one queue."""
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


def concurrency(path):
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


class ReconciliationQueueTests(unittest.TestCase):
    def test_manual_and_scheduled_reconciliation_share_update_queue(self):
        expected = {
            "group": "project-automation",
            "cancel-in-progress": "false",
            "queue": "max",
        }
        for name in ("project-update.yml", "project-reconcile.yml"):
            with self.subTest(workflow=name):
                self.assertEqual(concurrency(ROOT / ".github/workflows" / name), expected)
