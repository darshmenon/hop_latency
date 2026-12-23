#!/usr/bin/env python3
"""Per-hop and end-to-end latency for a chain of ROS 2 topics.

Works on a JSON Lines recording, one message per line:
    {"topic": "/scan", "stamp_ns": 1000, "recv_ns": 1500}
Messages are followed along the chain by their header stamp.
This file needs only the standard library. Recording is in recorder.py.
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


def analyze(records, chain):
    """Latency report for the topics in `chain`, listed from first to last."""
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
    for a, b in zip(chain, chain[1:]):
        samples.append({s: seen[b][s] - seen[a][s] for s in seen[b] if s in seen[a]})

    stages = []
    for index, (name, hop) in enumerate(zip(names, samples)):
        stage = {"name": name, **summarize(list(hop.values()))}
        stage["negative"] = sum(1 for v in hop.values() if v < 0)
        # Messages that entered this hop and never came out of it.
        stage["lost"] = 0 if index == 0 else len(
            seen[chain[index - 1]].keys() - seen[chain[index]].keys())
        stages.append(stage)

    end_to_end = {s: recv - s for s, recv in seen[chain[-1]].items()}
    measured = [s for s in stages if s["count"]]
    slowest = max(measured, key=lambda s: s["p50_ms"])["name"] if measured else None

    return {
        "stages": stages,
        "end_to_end": summarize(list(end_to_end.values())),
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


def format_report(report):
    rows = report["stages"] + [{"name": "end to end", "lost": "", **report["end_to_end"]}]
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
    args = parser.parse_args(argv)

    try:
        if args.recording == "-":
            records = load(sys.stdin)
        else:
            with open(args.recording, encoding="utf-8") as handle:
                records = load(handle)
        chain = args.chain
        if not chain:
            chain, left_out = guess_chain(records)
            print(f"guessed chain: {' '.join(chain)}", file=sys.stderr)
            if left_out:
                print(f"left out: {' '.join(left_out)}", file=sys.stderr)
        report = analyze(records, chain)
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    print(json.dumps(report, indent=2) if args.json else format_report(report))
    if not report["end_to_end"]["count"]:
        print("error: no messages reached the last topic", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
