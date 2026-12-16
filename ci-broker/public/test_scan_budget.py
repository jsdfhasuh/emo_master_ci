"""Offline regression through the protected entry with the pinned helper fixtures."""
import json
import os
import unittest
from unittest.mock import patch

import controller as c
import test_retry_control as fixture
from scan_budget import Scan, batch


class ScanTests(unittest.TestCase):
    def test_rotation_admits_old_work_despite_arrivals_and_reordered_pages(self):
        original = [(i, 1) for i in range(1, 19)]
        for first in (1, 13, 115, 378):
            queue = original.copy()
            seen = set()
            for turn in range(first, first + 96):
                queue.append((1000 + turn, 1))
                chosen = batch(reversed(queue + queue[:2]), turn)
                self.assertEqual(chosen[0], queue[-1])
                self.assertEqual(len(set(chosen)), 3)
                seen.update(chosen)
            self.assertTrue(set(original) <= seen)

    def test_rotation_advances_between_common_controller_events(self):
        for count in (4, 13, 18):
            queue = [(i, 1) for i in range(1, count + 1)]
            # Callbacks and owner operations also increment GITHUB_RUN_NUMBER.
            # Only ordinary sweeps get to settle unrelated queue entries.
            for step in (1, 2, 3, 4, 6, 8):
                for first in (1, 2):
                    with self.subTest(count=count, step=step, first=first):
                        seen = set()
                        for turn in range(first, first + 18 * step, step):
                            chosen = batch(queue, turn)
                            self.assertEqual(chosen[0], queue[-1])
                            self.assertEqual(len(set(chosen)), 3)
                            seen.update(chosen)
                        self.assertEqual(seen, set(queue))

        # Clearing a verified old item between alternating sweeps does not
        # consume a slot or stop the remaining entries from rotating.
        queue.remove(batch(queue, 1)[1])
        seen = set().union(*(batch(queue, turn) for turn in range(3, 39, 2)))
        self.assertEqual(seen, set(queue))

    def setUp(self):
        f = fixture.RetryTests()
        f.reset()
        self.gh, self.store, self.journal = f.gh, f.store, f.journal
        self.store.items.pop(f.key)
        self.gh.status.clear()
        worker = fixture.Evidence(failed=(), key=f.prev.binding, pin=c.SOURCE_REVISION)
        summary = worker.jobs["Source shard coverage"]
        worker.run["conclusion"] = summary["conclusion"] = "success"
        for step in summary["steps"]:
            step["conclusion"] = "success"
        self.worker = worker
        self.marker = c.marker(fixture.ORIGIN, 1)
        for number in [fixture.ORIGIN, *range(70, 87)]:
            name = c.marker(number, 1)
            self.gh.variables[name] = dict(name=name, value="pending")
        self.product = c.IDS[c.PRODUCT]
        self.tree = dict(truncated=False, tree=[dict(type="blob",
            path=c.journal_path((self.product, i, 1, "source"))) for i in range(1, 52)])
        self.journal.tip = lambda: self.journal.read(fixture.ORIGINAL)[0]
        self.journal.check_anchor = lambda tip: self.assertEqual(tip, self.journal.tip())
        self.journal._data = lambda method, path: self.tree
        self.journal._member = c.journal_path
        self.now, self.calls = 0, []
        self.enterContext(patch("scan_budget.monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.multiple(c, monotonic=lambda: 0, time=lambda: 1,
            GitHub=lambda token: self.gh, preflight=lambda gh: self.api, anchor=lambda: fixture.PIN,
            StatusStore=lambda *args: self.store))
        self.enterContext(patch.object(c, "Admissions", wraps=c.Admissions, return_value=self.journal))
        self.dispatch = self.enterContext(patch.object(c, "dispatch_direct"))

    def api(self, path):
        if path == f"{c.P}/actions/runs/{fixture.ORIGIN}/attempts/1":
            self.calls.append("origin")
            return self.gh.origin
        if path == c.C + "/actions/runs/123/attempts/1":
            return self.worker.run
        if path.endswith("/attempts/1/jobs?per_page=100"):
            return self.worker.api(path) if self.worker.jobs else dict(total_count=7, jobs=[])
        if path == c.P:
            self.calls.append("discover")
            return dict(id=self.product, full_name=c.PRODUCT)
        if path == c.C + "/actions/variables/EMO_CI_PUBLIC_CONTROL_SINCE":
            return dict(value="2026-01-01T00:00:00Z")
        if path.startswith(c.P + "/actions/variables/") and not path.endswith("_SOURCE"):
            raise c.Rejected("read HTTP 404")
        if path.startswith(c.P + "/actions/workflows/15/runs?"):
            self.assertIn("per_page=50", path)
            actor = dict(login="jsdfhasuh")
            rows = [dict(self.gh.origin, id=i, actor=actor, triggering_actor=actor,
                         event="pull_request" if i < 31 else "push") for i in range(52, 0, -1)]
            return dict(total_count=len(rows), workflow_runs=rows[:50] if path.endswith("page=1") else rows[50:])
        return self.gh.get(path)

    def run_event(self, event="workflow_run", turn="2", **changes):
        payload = dict(workflow_run=dict(self.worker.run, **changes))
        with (patch.dict(os.environ, EMO_CI_TOKEN="fixture", GITHUB_EVENT_NAME=event, GITHUB_RUN_NUMBER=turn,
                         GITHUB_EVENT_PATH="event"),
              patch.object(c.Path, "read_text", return_value=json.dumps(payload))):
            c.main()

    def test_callback_settles_exact_old_worker_then_discovers_new_native_event(self):
        # Worker 123 is linked to marker 31 outside the ordinary three-marker batch.
        self.run_event()
        self.assertEqual(self.calls, ["origin", "discover"])
        self.assertEqual(self.gh.posts, ["success"])
        self.assertTrue(self.gh.status[0]["target_url"].endswith("/123"))
        self.assertNotIn(self.marker, self.gh.variables)
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.args[4]["product_origin_id"], 52)

    def test_just_cleared_marker_is_not_a_dispatch_candidate(self):
        def locate(api, origin, attempt):
            return self.gh.origin if origin == fixture.ORIGIN else None

        with patch.object(c, "live_origin", side_effect=locate) as read:
            self.run_event("schedule", turn="1")
        self.assertEqual([call.args[1] for call in read.call_args_list], [86, fixture.ORIGIN, 70])
        self.assertNotIn(self.marker, self.gh.variables)
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.args[4]["product_origin_id"], 52)

    def test_title_hint_cannot_replace_worker_identity_or_missing_job_evidence(self):
        self.run_event(id=999)
        self.worker.jobs.clear()
        self.run_event()
        self.assertFalse(self.gh.posts)
        self.assertIn(self.marker, self.gh.variables)

    def test_expensive_old_lookup_yields_to_new_event_without_clearing_queue(self):
        def delayed(*args):
            self.now += 181
            raise c.Refused("read HTTP 403")

        with patch.object(c, "live_origin", side_effect=delayed) as old:
            self.run_event("schedule")
        old.assert_called_once()
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.args[4]["product_origin_id"], 52)
        self.assertEqual(len(self.gh.variables), 18)

    def test_index_is_only_a_hint_and_preserves_attempts_pending_and_budget(self):
        scan = Scan([(31, 1)], 2, 0)
        scan.index(self.journal)
        events = {(i, 1): i for i in range(1, 52)}
        events[31, 2] = 100
        self.assertEqual(scan.select(self.product, "source", events), [100, 31])
        self.tree["truncated"] = True
        fallback = Scan([], 2, 0)
        fallback.index(self.journal)
        self.assertEqual(len(fallback.select(self.product, "source", events)), 3)
        self.now = 421
        self.run_event("schedule")
        self.assertFalse(self.dispatch.called)
        self.assertFalse(self.gh.posts)


if __name__ == "__main__":
    unittest.main()
