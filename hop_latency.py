#!/usr/bin/env python3
"""Per-hop and end-to-end latency for a chain of ROS 2 topics.

Works on a JSON Lines recording, one message per line:
    {"topic": "/scan", "stamp_ns": 1000, "recv_ns": 1500}
Messages are followed along the chain by their header stamp.
This file needs only the standard library. Recording is in hop_latency_record.py.
"""
import argparse
import json
import math
import sys

SOURCE = "source"


def load(lines):
    """Parse recording lines into (topic, stamp_ns, recv_ns) tuples."""
    records = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
            records.append((str(r["topic"]), int(r["stamp_ns"]), int(r["recv_ns"])))
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError(f"line {number}: bad record ({error!r})") from error
    return records


def percentile(values, q):
    """Percentile q (0-100) with linear interpolation."""
    ordered = sorted(values)
    position = (len(ordered) - 1) * q / 100.0
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(values_ns):
    if not values_ns:
        return {"count": 0}
    ms = [v / 1e6 for v in values_ns]
    return {
        "count": len(ms),
        "p50_ms": percentile(ms, 50),
        "p95_ms": percentile(ms, 95),
        "max_ms": max(ms),
    }


def guess_chain(records):
    """Order the topics that share header stamps by how late they arrive.

    Returns (chain, left_out). Topics are linked when they share at least half
    of the stamps of the smaller one. The largest linked group is the chain.
    Parallel branches cannot be told from a sequence, so check the result.
    """
    seen = {}
    for topic, stamp, recv in records:
        if stamp:
            stamps = seen.setdefault(topic, {})
            stamps[stamp] = min(stamps.get(stamp, recv), recv)

    groups = []
    for topic in sorted(seen):
        linked = [g for g in groups if any(
            2 * len(seen[topic].keys() & seen[other].keys())
            >= min(len(seen[topic]), len(seen[other])) for other in g)]
        groups = [g for g in groups if g not in linked]
        groups.append([topic] + [t for g in linked for t in g])

    best = max(groups, key=lambda g: (len(g), sum(len(seen[t]) for t in g)), default=[])
    if len(best) < 2:
        raise ValueError("no two topics share header stamps, so there is no chain to guess")
    chain = sorted(best, key=lambda t: (
        percentile([recv - stamp for stamp, recv in seen[t].items()], 50), t))
    return chain, sorted({topic for topic, _, _ in records} - set(chain))


def pair_by_arrival(inputs, outputs):
    """Guess which input each output came from, for a node that restamps.

    Both map stamp to arrival time. Each output takes the latest input that
    arrived before it, and each input is used once. Returns {output: input}.
    A node that holds more than one message looks faster than it is.
    """
    ordered = sorted(inputs, key=lambda s: (inputs[s], s))
    link, newest, used = {}, -1, set()
    for out in sorted(outputs, key=lambda s: (outputs[s], s)):
        while newest + 1 < len(ordered) and inputs[ordered[newest + 1]] <= outputs[out]:
            newest += 1
        if newest >= 0 and ordered[newest] not in used:
            link[out] = ordered[newest]
            used.add(ordered[newest])
    return link


def analyze(records, chain, estimate=False):
    """Latency report for the topics in `chain`, listed from first to last.

    With `estimate`, a hop with no shared stamp at all is paired by arrival
    time and marked as estimated.
    """
    if not chain:
        raise ValueError("the chain needs at least one topic")
    if len(set(chain)) != len(chain):
        raise ValueError("a topic appears twice in the chain")

    seen = {topic: {} for topic in chain}
    unstamped = dict.fromkeys(chain, 0)
    duplicates = dict.fromkeys(chain, 0)
    for topic, stamp, recv in records:
        if topic not in seen:
            continue
        if stamp == 0:
            unstamped[topic] += 1
        elif stamp in seen[topic]:
            duplicates[topic] += 1
            seen[topic][stamp] = min(seen[topic][stamp], recv)
        else:
            seen[topic][stamp] = recv

    names = [f"{SOURCE} -> {chain[0]}"]
    names += [f"{a} -> {b}" for a, b in zip(chain, chain[1:])]
    samples = [{stamp: recv - stamp for stamp, recv in seen[chain[0]].items()}]
    estimated = [False]
    lost = [0]
    # For each stamp on the current topic, the stamp the message started with.
    origin = {stamp: stamp for stamp in seen[chain[0]]}
    for a, b in zip(chain, chain[1:]):
        link = {s: s for s in seen[b] if s in seen[a]}
        guessed = bool(estimate and not link and seen[a] and seen[b])
        if guessed:
            link = pair_by_arrival(seen[a], seen[b])
        estimated.append(guessed)
        lost.append(len(seen[a].keys() - set(link.values())))

        following = {}
        for s in seen[b]:
            if s in link:
                following[s] = origin.get(link[s])
            elif not any(estimated):
                following[s] = s
        origin = following

        hop = {}
        for out, came_from in link.items():
            key = origin[out] if origin[out] is not None else ("orphan", out)
            hop[key] = seen[b][out] - seen[a][came_from]
        samples.append(hop)

    stages = []
    for index, (name, hop) in enumerate(zip(names, samples)):
        stage = {"name": name, **summarize(list(hop.values()))}
        stage["negative"] = sum(1 for v in hop.values() if v < 0)
        # Messages that entered this hop and never came out of it.
        stage["lost"] = lost[index]
        stage["estimated"] = estimated[index]
        stages.append(stage)

    # After a hop where no stamp matches, the first stamp of a message is unknown.
    broken = any(seen[a] and seen[b] and not hop
                 for a, b, hop in zip(chain, chain[1:], samples[1:]))
    end_to_end = [] if broken else [
        recv - origin[s] for s, recv in seen[chain[-1]].items() if origin.get(s) is not None]
    measured = [s for s in stages if s["count"]]
    slowest = max(measured, key=lambda s: s["p50_ms"])["name"] if measured else None

    return {
        "stages": stages,
        "end_to_end": {**summarize(end_to_end), "estimated": any(estimated)},
        "slowest": slowest,
        "tail": tail_blame(names, samples),
        "unstamped": unstamped,
        "duplicates": duplicates,
    }


def tail_blame(names, samples, fraction=0.05):
    """Which stage makes the slowest messages slow?

    Takes the slowest `fraction` of messages that were seen on every topic and
    compares each stage, on those messages, with its own median. The stage with
    the largest average excess is often not the stage with the largest median.
    """
    complete = set(samples[0])
    for hop in samples[1:]:
        complete &= set(hop)
    if len(complete) < 2:
        return None
    total = {s: sum(hop[s] for hop in samples) for s in complete}
    size = max(1, round(len(complete) * fraction))
    worst = sorted(complete, key=lambda s: (total[s], s), reverse=True)[:size]

    excess = []
    for hop in samples:
        typical = percentile([hop[s] for s in complete], 50)
        excess.append(sum(hop[s] - typical for s in worst) / len(worst))
    positive = sum(v for v in excess if v > 0)
    if positive <= 0:
        return None
    index = max(range(len(excess)), key=excess.__getitem__)
    return {
        "name": names[index],
        "messages": len(worst),
        "excess_ms": excess[index] / 1e6,
        "share": excess[index] / positive,
    }


def compare(report, baseline):
    """Change from `baseline` to `report` for every stage and end to end."""
    rows = []
    pairs = list(zip(report["stages"], baseline["stages"]))
    pairs.append(({"name": "end to end", **report["end_to_end"]}, baseline["end_to_end"]))
    for new, old in pairs:
        row = {"name": new["name"]}
        for key in ("p50_ms", "p95_ms"):
            both = key in new and key in old
            row[key] = {"before": old.get(key), "after": new.get(key),
                        "change": new[key] - old[key] if both else None}
        rows.append(row)
    grown = [r for r in rows[:-1] if (r["p50_ms"]["change"] or 0) > 0]
    worst = max(grown, key=lambda r: r["p50_ms"]["change"])["name"] if grown else None
    return {"stages": rows, "slower": worst}


def format_comparison(comparison):
    def cell(value, sign=""):
        return f"{'-':>8}" if value is None else f"{value:{sign}8.2f}"

    width = max(len(r["name"]) for r in comparison["stages"])
    out = [f"{'against baseline':<{width}}  {'p50 was':>8}  {'now':>8}  {'change':>8}  "
           f"{'p95 was':>8}  {'now':>8}  {'change':>8}"]
    for r in comparison["stages"]:
        cells = []
        for key in ("p50_ms", "p95_ms"):
            v = r[key]
            cells += [cell(v["before"]), cell(v["after"]), cell(v["change"], "+")]
        out.append(f"{r['name']:<{width}}  " + "  ".join(cells))
    out.append(f"got slower most (median): {comparison['slower'] or 'no stage'}")
    return "\n".join(out)


def parse_budget(text, chain):
    """`MS` limits end to end, `TOPIC=MS` the stage that ends at TOPIC."""
    topic, _, limit = text.rpartition("=")
    try:
        value = float(limit)
    except ValueError:
        raise ValueError(f"budget {text!r}: {limit!r} is not a number") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"budget {text!r}: need a number of 0 or more")
    if topic and topic not in chain:
        raise ValueError(f"budget {text!r}: {topic} is not in the chain")
    return (chain.index(topic) if topic else None), value


def check_budgets(report, budgets):
    """One message for every budget that is exceeded or cannot be checked."""
    failures = []
    for index, limit in budgets:
        stage = report["end_to_end"] if index is None else report["stages"][index]
        name = "end to end" if index is None else stage["name"]
        if not stage["count"]:
            failures.append(f"over budget: {name} has no measurements")
        elif stage["p95_ms"] > limit:
            failures.append(f"over budget: {name} p95 {stage['p95_ms']:.2f} ms > {limit:g} ms")
    return failures


def format_report(report):
    total = {"name": "end to end", "lost": "", **report["end_to_end"]}
    rows = [{**r, "name": r["name"] + (" (estimated)" if r["estimated"] else "")}
            for r in report["stages"] + [total]]
    width = max(len(r["name"]) for r in rows)
    out = [f"{'stage':<{width}}  {'count':>6}  {'p50 ms':>8}  {'p95 ms':>8}  "
           f"{'max ms':>8}  {'lost':>5}"]
    for r in rows:
        if r["count"]:
            numbers = "  ".join(f"{r[k]:8.2f}" for k in ("p50_ms", "p95_ms", "max_ms"))
        else:
            numbers = "  ".join(f"{'-':>8}" for _ in range(3))
        out.append(f"{r['name']:<{width}}  {r['count']:>6}  {numbers}  {r['lost']:>5}")

    out.append("")
    if report["end_to_end"]["estimated"]:
        out.append("estimated: paired by arrival time, not by stamp. A node holding more than"
                   " one message looks faster than it is.")
    out.append(f"slowest stage (median): {report['slowest'] or 'nothing measured'}")
    tail = report["tail"]
    if tail:
        out.append(
            f"slow tail ({tail['messages']} worst messages): {tail['name']} adds "
            f"{tail['excess_ms']:.2f} ms over its median, {tail['share']:.0%} of the extra delay")

    for stage in report["stages"]:
        if stage["negative"]:
            out.append(f"warning: {stage['negative']} negative latencies in {stage['name']}"
                       " (check clocks and use_sim_time)")
    for topic, count in report["unstamped"].items():
        if count:
            out.append(f"warning: {count} messages on {topic} had a zero stamp and were skipped")
    for topic, count in report["duplicates"].items():
        if count:
            out.append(f"warning: {count} repeated stamps on {topic}, earliest arrival used")
    for stage, previous in zip(report["stages"][1:], report["stages"]):
        if not stage["count"] and previous["count"]:
            out.append(f"warning: no matching stamps for {stage['name']}"
                       " (does that node copy the input header stamp?)")
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("recording", help="JSON Lines file, or - for stdin")
    parser.add_argument("--chain", nargs="+", metavar="TOPIC",
                        help="topics from first to last (default: guess from the recording)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--estimate-restamped", action="store_true",
                        help="pair by arrival time where a node writes a new stamp (needs --chain)")
    parser.add_argument("--baseline", metavar="FILE",
                        help="earlier recording to compare against")
    parser.add_argument("--max-p95", action="append", default=[], metavar="[TOPIC=]MS",
                        help="fail if p95 is above MS: end to end, or the stage ending at TOPIC;"
                             " repeatable")
    args = parser.parse_args(argv)

    def read(path):
        if path == "-":
            return load(sys.stdin)
        with open(path, encoding="utf-8") as handle:
            return load(handle)

    try:
        if args.estimate_restamped and not args.chain:
            raise ValueError("--estimate-restamped needs --chain")
        records = read(args.recording)
        chain = args.chain
        if not chain:
            chain, left_out = guess_chain(records)
            print(f"guessed chain: {' '.join(chain)}", file=sys.stderr)
            if left_out:
                print(f"left out: {' '.join(left_out)}", file=sys.stderr)
        budgets = [parse_budget(text, chain) for text in args.max_p95]
        report = analyze(records, chain, args.estimate_restamped)
        comparison = None
        if args.baseline:
            before = analyze(read(args.baseline), chain, args.estimate_restamped)
            comparison = compare(report, before)
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if args.json:
        extra = {"comparison": comparison} if comparison else {}
        print(json.dumps({**report, **extra}, indent=2))
    else:
        print(format_report(report))
        if comparison:
            print("\n" + format_comparison(comparison))

    failures = check_budgets(report, budgets)
    for failure in failures:
        print(failure, file=sys.stderr)
    if not report["end_to_end"]["count"]:
        print("error: end to end could not be measured", file=sys.stderr)
        return 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
