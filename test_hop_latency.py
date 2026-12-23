import contextlib
import io
import json
import os
import unittest

import hop_latency as hl

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "sample_chain.jsonl")
CHAIN = ["/scan", "/scan_filtered", "/local_costmap/costmap", "/cmd_vel_stamped"]
MS = 1_000_000


def chain_records(hops_ms):
    """One message per row; each row holds the delay of every stage in ms."""
    records = []
    for i, delays in enumerate(hops_ms, 1):
        stamp = i * 1000 * MS
        now = stamp
        for topic, delay in zip(["/a", "/b", "/c"], delays):
            now += delay * MS
            records.append((topic, stamp, now))
    return records


class AnalyzeTest(unittest.TestCase):
    def test_hops_and_end_to_end(self):
        report = hl.analyze(chain_records([(1, 10, 2), (1, 30, 2)]), ["/a", "/b", "/c"])
        self.assertEqual([s["p50_ms"] for s in report["stages"]], [1, 20, 2])
        self.assertEqual(report["end_to_end"]["p50_ms"], 23)
        self.assertEqual(report["end_to_end"]["max_ms"], 33)
        self.assertEqual(report["slowest"], "/a -> /b")

    def test_record_order_does_not_matter(self):
        records = chain_records([(1, 10, 2), (3, 5, 9)])
        self.assertEqual(hl.analyze(records, ["/a", "/b", "/c"]),
                         hl.analyze(records[::-1], ["/a", "/b", "/c"]))

    def test_lost_messages(self):
        records = chain_records([(1, 2, 3), (1, 2, 3), (1, 2)])
        stages = hl.analyze(records, ["/a", "/b", "/c"])["stages"]
        self.assertEqual([s["lost"] for s in stages], [0, 0, 1])
        self.assertEqual(stages[2]["count"], 2)

    def test_tail_blames_the_spiky_stage_not_the_slowest(self):
        rows = [(1, 20, 2)] * 38 + [(1, 20, 80)] * 2
        report = hl.analyze(chain_records(rows), ["/a", "/b", "/c"])
        self.assertEqual(report["slowest"], "/a -> /b")
        self.assertEqual(report["tail"]["name"], "/b -> /c")
        self.assertAlmostEqual(report["tail"]["excess_ms"], 78)
        self.assertAlmostEqual(report["tail"]["share"], 1.0)

    def test_no_tail_when_every_message_is_alike(self):
        report = hl.analyze(chain_records([(1, 2, 3)] * 5), ["/a", "/b", "/c"])
        self.assertIsNone(report["tail"])

    def test_zero_duplicate_and_negative(self):
        records = [("/a", 0, 5), ("/a", 10 * MS, 12 * MS), ("/a", 10 * MS, 11 * MS),
                   ("/b", 10 * MS, 9 * MS)]
        report = hl.analyze(records, ["/a", "/b"])
        self.assertEqual(report["unstamped"]["/a"], 1)
        self.assertEqual(report["duplicates"]["/a"], 1)
        self.assertEqual(report["stages"][0]["p50_ms"], 1)
        self.assertEqual(report["stages"][1]["negative"], 1)
        self.assertIn("negative latencies", hl.format_report(report))

    def test_restamping_node_is_reported(self):
        records = [("/a", 10 * MS, 11 * MS), ("/b", 12 * MS, 13 * MS)]
        report = hl.analyze(records, ["/a", "/b"])
        self.assertEqual(report["stages"][1]["count"], 0)
        self.assertIn("copy the input header stamp", hl.format_report(report))

    def test_bad_chain(self):
        for chain in ([], ["/a", "/a"]):
            with self.assertRaises(ValueError):
                hl.analyze([], chain)

    def test_percentile_interpolates(self):
        self.assertEqual(hl.percentile([4, 1, 3, 2], 50), 2.5)
        self.assertEqual(hl.percentile([7], 95), 7)

    def test_bad_line_is_named(self):
        with self.assertRaisesRegex(ValueError, "line 2"):
            hl.load(["", '{"topic": "/a"}'])


class CommandLineTest(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = hl.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_sample_report(self):
        code, out, _ = self.run_cli(SAMPLE, "--chain", *CHAIN, "--json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["slowest"], "/scan_filtered -> /local_costmap/costmap")
        self.assertEqual(report["tail"]["name"], "/local_costmap/costmap -> /cmd_vel_stamped")

    def test_missing_file(self):
        code, _, err = self.run_cli("nope.jsonl", "--chain", "/a")
        self.assertEqual(code, 2)
        self.assertIn("error", err)

    def test_nothing_arrives(self):
        code, _, _ = self.run_cli(SAMPLE, "--chain", "/nope")
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
