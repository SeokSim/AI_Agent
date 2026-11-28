from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from Agent.Common.display_numbers import DisplayNumbers


class DisplayNumberTest(unittest.TestCase):
    def test_one_number_per_source_under_replay_and_concurrent_registration(self):
        with TemporaryDirectory() as tmp:
            registry = DisplayNumbers(Path(tmp) / "numbers.db")
            when = datetime(2026, 11, 27, 16, tzinfo=timezone.utc)
            sources = ["project-one", "project-two"] * 4
            with ThreadPoolExecutor(max_workers=4) as pool:
                assigned = list(pool.map(lambda source: registry.assign("PJ", source, when), sources))
            self.assertEqual(len(set(assigned[::2])), 1)
            self.assertEqual(set(assigned), {"PJ-20261128-01", "PJ-20261128-02"})
            self.assertEqual(registry.projects()["project-one"], assigned[0])
            self.assertEqual(registry.assign("DF", "meeting-one", when), "DF-20261128-01")
            self.assertEqual(registry.assign("RV", "meeting-two", when), "RV-20261128-01")
            next_day = when.replace(day=28)
            self.assertEqual(registry.assign("OP", "meeting-one", next_day), "DF-20261128-01")
            self.assertEqual(registry.assign("PJ", assigned[0], next_day), assigned[0])
            self.assertEqual(registry.assign("PJ", "PJ-20261128-08", next_day), "PJ-20261128-08")
            self.assertEqual(registry.assign("PJ", "project-nine", when), "PJ-20261128-09")
