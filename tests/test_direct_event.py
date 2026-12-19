from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from direct_event import resolve


class DirectEventTests(unittest.TestCase):
    def test_manual_web_inputs(self):
        for product, web in [("", "a"*40), ("b"*40, "a"*40), ("b"*40, "")]:
            result = resolve("web", "workflow_dispatch", {"inputs": dict(product_sha=product, web_sha=web)})
            self.assertEqual((result["execution"], result["web"], result["formal"]), (product, web, "false"))
        for inputs in ({}, {"web_sha": "0"*40}, {"web_sha": "bad", "product_sha": "b"*40},
                       {"product_sha": "0"*40, "web_sha": "a"*40}):
            with self.assertRaises(ValueError):
                resolve("web", "workflow_dispatch", {"inputs": inputs})
        for route in ("source", "package"):
            with self.assertRaises(ValueError):
                resolve(route, "workflow_dispatch", {"inputs": {"web_sha": "a"*40}})
        with self.assertRaises(ValueError):
            resolve("web", "repository_dispatch", {"action": "emo-web", "client_payload":
                    dict(event="push", target="b"*40, ref="refs/heads/main", web_sha="a"*40)})

    def testPrExecutesMergeExceptDesignerBuildsHeadAndReportsToMerge(self):
        payload = dict(event="pull_request", pr=42, base="a" * 40, head="b" * 40, target="c" * 40,
                       merge="c" * 40, ref="refs/pull/42/merge")
        for route in ("source", "web", "package"):
            event = {"action": "emo-" + route, "client_payload": payload}
            result = resolve(route, "repository_dispatch", event)
            self.assertEqual(result["execution"], payload["head" if route == "package" else "target"])
            self.assertEqual(result["target"], payload["merge"])
            self.assertEqual(result["formal"], "true")
        missing = dict(payload)
        del missing["base"]
        wide = resolve("source", "repository_dispatch", {"action": "emo-source", "client_payload": missing})
        self.assertEqual((wide["execution"], wide["force_full"]), (payload["merge"], "true"))
        bad = dict(payload, target="d" * 40)
        with self.assertRaises(ValueError):
            resolve("web", "repository_dispatch", {"action": "emo-web", "client_payload": bad})

    def testManualAndFallbackRoutes(self):
        target = "b" * 40
        self.assertEqual(resolve("package", "workflow_dispatch", {"inputs": {"product_sha": target}})["formal"], "false")
        payload = dict(event="push", target=target, before="0" * 40, ref="refs/heads/main")
        self.assertEqual(resolve("source", "repository_dispatch", {"action": "emo-source", "client_payload": payload})["force_full"], "true")
        with self.assertRaises(ValueError):
            resolve("package", "repository_dispatch", {"action": "emo-package", "client_payload": payload})
