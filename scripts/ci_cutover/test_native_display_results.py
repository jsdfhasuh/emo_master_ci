"""Native Display reports must satisfy the original coverage gate without a private verifier."""
from io import BytesIO
from pathlib import Path
import sys
from unittest import TestCase
from zipfile import Path as ZipPath, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_native_display_results import validate


class DisplayReports(TestCase):
    sha = "a" * 40

    def results(self):
        cases = "".join(f'<testcase classname="display" name="case{i}"/>' for i in range(72))
        files = {"source-sha.txt": self.sha, "junit.xml": f'<testsuite tests="72">{cases}</testsuite>'}
        for name in ("five-sessions.json", "changing-96.json", "full-lifecycle/five-native-sessions.json",
                     "close-while-running/five-native-sessions.json"):
            files[name] = '{"fixture":true}'
        for i in range(5):
            files[f"full-lifecycle/tab-{i}.png"] = b"\x89PNG\r\n\x1a\nfixture"
        return files

    def check(self, files):
        with ZipFile(BytesIO(), "w") as archive:
            for path, data in files.items():
                archive.writestr(path, data)
            validate(ZipPath(archive), self.sha)

    def test_original_coverage(self):
        self.check(self.results())

    def test_incomplete_reports_fail(self):
        sample = self.results()
        for name, bad_value in (
            ("source-sha.txt", "b" * 40),
            ("five-sessions.json", "{}"),
            ("full-lifecycle/tab-4.png", b"not a PNG"),
            ("junit.xml", sample["junit.xml"].replace('name="case71"', 'name="case0"')),
            ("junit.xml", sample["junit.xml"].replace('name="case71"/>', 'name="case71"><skipped/></testcase>')),
            ("junit.xml", sample["junit.xml"].replace('tests="72"', 'tests="71"')),
        ):
            with self.subTest(name=name, variant=str(bad_value)[-50:]), self.assertRaises(ValueError):
                self.check({**sample, name: bad_value})
