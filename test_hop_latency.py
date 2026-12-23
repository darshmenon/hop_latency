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


class GuessChainTest(unittest.TestCase):
    def test_orders_by_arrival_not_by_name(self):
        records = [("/z", s, s + 1 * MS) for s in (10 * MS, 20 * MS)]
        records += [("/m", s, s + 5 * MS) for s in (10 * MS, 20 * MS)]
        records += [("/a", s, s + 9 * MS) for s in (10 * MS,)]
        records += [("/other", 77 * MS, 78 * MS), ("/unstamped", 0, 5)]
        chain, left_out = hl.guess_chain(records)
        self.assertEqual(chain, ["/z", "/m", "/a"])
        self.assertEqual(left_out, ["/other", "/unstamped"])

    def test_links_through_a_middle_topic(self):
        records = [("/a", s, s + 1) for s in (1, 2)]
        records += [("/b", s, s + 2) for s in (1, 2, 3, 4)]
        records += [("/c", s, s + 3) for s in (3, 4)]
        self.assertEqual(hl.guess_chain(records)[0], ["/a", "/b", "/c"])

    def test_nothing_shared(self):
        with self.assertRaises(ValueError):
            hl.guess_chain([("/a", 1, 2), ("/b", 3, 4)])


class RestampTest(unittest.TestCase):
    # /b writes a new stamp; /c copies the stamp of /b.
    RECORDS = [row for i in range(1, 4) for row in (
        ("/a", i * 100 * MS, i * 100 * MS + 2 * MS),
        ("/b", i * 100 * MS + 7 * MS, i * 100 * MS + 12 * MS),
        ("/c", i * 100 * MS + 7 * MS, i * 100 * MS + 15 * MS))]

    def test_estimates_the_hop_and_keeps_the_first_stamp(self):
        report = hl.analyze(self.RECORDS, ["/a", "/b", "/c"], estimate=True)
        self.assertEqual([s["p50_ms"] for s in report["stages"]], [2, 10, 3])
        self.assertEqual([s["estimated"] for s in report["stages"]], [False, True, False])
        self.assertEqual(report["end_to_end"]["p50_ms"], 15)
        self.assertIn("(estimated)", hl.format_report(report))

    def test_off_by_default(self):
        report = hl.analyze(self.RECORDS, ["/a", "/b", "/c"])
        self.assertEqual(report["stages"][1]["count"], 0)
        # Timing from the new stamp would read far too low.
        self.assertEqual(report["end_to_end"]["count"], 0)
        self.assertFalse(report["end_to_end"]["estimated"])

    def test_output_without_an_input_is_not_timed_end_to_end(self):
        records = self.RECORDS + [("/b", 1 * MS, 2 * MS), ("/c", 1 * MS, 3 * MS)]
        report = hl.analyze(records, ["/a", "/b", "/c"], estimate=True)
        self.assertEqual(report["end_to_end"]["count"], 3)
        self.assertEqual(report["stages"][2]["count"], 4)

    def test_each_input_is_used_once(self):
        self.assertEqual(hl.pair_by_arrival({1: 10, 2: 20}, {5: 15, 6: 16, 7: 25, 8: 5}),
                         {5: 1, 7: 2})


class BudgetAndCompareTest(unittest.TestCase):
    def test_budgets(self):
        chain = ["/a", "/b", "/c"]
        report = hl.analyze(chain_records([(1, 20, 2)] * 3), chain)
        budgets = [hl.parse_budget(t, chain) for t in ("23", "/b=19", "/c=2")]
        self.assertEqual(hl.check_budgets(report, budgets),
                         ["over budget: /a -> /b p95 20.00 ms > 19 ms"])

    def test_bad_budgets(self):
        for text in ("fast", "/nope=3", "-1", "nan"):
            with self.assertRaises(ValueError):
                hl.parse_budget(text, ["/a"])

    def test_names_the_stage_that_got_slower(self):
        chain = ["/a", "/b", "/c"]
        before = hl.analyze(chain_records([(1, 20, 2)] * 3), chain)
        after = hl.analyze(chain_records([(1, 18, 9)] * 3), chain)
        comparison = hl.compare(after, before)
        self.assertEqual(comparison["slower"], "/b -> /c")
        self.assertEqual(comparison["stages"][-1]["p50_ms"]["change"], 5)
        self.assertIn("got slower most", hl.format_comparison(comparison))
        self.assertIsNone(hl.compare(before, before)["slower"])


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

    def test_guesses_the_sample_chain(self):
        code, out, err = self.run_cli(SAMPLE, "--json")
        self.assertEqual(code, 0)
        self.assertIn("guessed chain: " + " ".join(CHAIN), err)
        self.assertEqual(out, self.run_cli(SAMPLE, "--chain", *CHAIN, "--json")[1])

    def test_over_budget_exits_1(self):
        self.assertEqual(self.run_cli(SAMPLE, "--max-p95", "200")[0], 0)
        code, _, err = self.run_cli(SAMPLE, "--max-p95", "40")
        self.assertEqual(code, 1)
        self.assertIn("over budget: end to end", err)

    def test_baseline_against_itself(self):
        code, out, _ = self.run_cli(SAMPLE, "--baseline", SAMPLE)
        self.assertEqual(code, 0)
        self.assertIn("got slower most (median): no stage", out)

    def test_estimate_needs_a_chain(self):
        self.assertEqual(self.run_cli(SAMPLE, "--estimate-restamped")[0], 2)

    def test_missing_file(self):
        code, _, err = self.run_cli("nope.jsonl", "--chain", "/a")
        self.assertEqual(code, 2)
        self.assertIn("error", err)

    def test_nothing_arrives(self):
        code, _, _ = self.run_cli(SAMPLE, "--chain", "/nope")
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
