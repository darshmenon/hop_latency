# hop_latency

Find the slow stage in a ROS 2 pipeline. `hop_latency` follows each message through a chain of topics by its header stamp, then reports the latency of every hop, the end-to-end latency, and the stage to fix first.

No changes to your nodes and no special tracing build.

## Install

```bash
pip install git+https://github.com/darshmenon/hop_latency
hop_latency --help
```

## Try it

The sample is synthetic data, so this needs only Python 3, not ROS:

```bash
python3 hop_latency.py sample_chain.jsonl \
  --chain /scan /scan_filtered /local_costmap/costmap /cmd_vel_stamped
```

```
stage                                        count    p50 ms    p95 ms    max ms   lost
source -> /scan                                120      2.91      3.88      3.99      0
/scan -> /scan_filtered                        120      4.35      5.88      5.98      0
/scan_filtered -> /local_costmap/costmap       118     27.00     31.36     31.71      2
/local_costmap/costmap -> /cmd_vel_stamped     118      7.92      9.94     95.81      0
end to end                                     118     42.46     49.36    130.47

slowest stage (median): /scan_filtered -> /local_costmap/costmap
slow tail (6 worst messages): /local_costmap/costmap -> /cmd_vel_stamped adds 65.67 ms over its median, 99% of the extra delay
```

Leave `--chain` out and it is guessed: topics that share header stamps, ordered by how late they arrive. The guess is printed. Two parallel branches look like a sequence to it, so give `--chain` when your pipeline forks.

The last two lines answer different questions. The costmap stage costs the most on a typical message, but the rare spikes come from the stage after it.

## Record your own robot

With ROS 2 sourced (tried on Humble):

```bash
python3 recorder.py /scan /scan_filtered -o run.jsonl -d 30
python3 hop_latency.py run.jsonl --chain /scan /scan_filtered
```

Add `--sim-time` if your stamps come from `/clock`. Sim time only moves in `/clock` steps, so delays shorter than one step read as 0. Messages that arrive before the first `/clock` are skipped. Add `--json` to the report for machine-readable output.

A recording is one JSON object per line, so you can also produce it from your own logs:

```json
{"topic": "/scan", "stamp_ns": 1000000000, "recv_ns": 1002900000}
```

## Check a budget

```bash
python3 hop_latency.py run.jsonl --chain /scan /scan_filtered \
  --max-p95 50 --max-p95 /scan_filtered=10
```

A bare number limits end to end, `TOPIC=MS` limits the stage that ends at that topic. The exit code is 1 when a p95 is over its limit or cannot be measured, so it can gate CI.

## Compare two runs

```bash
python3 hop_latency.py after.jsonl --baseline before.jsonl --chain /scan /scan_filtered
```

Adds the change in p50 and p95 for every stage and names the one that got slower most.

## What the numbers mean

- A hop is the time between the recorder receiving a stamp on one topic and receiving the same stamp on the next. It includes the node's processing, its queueing and the transport.
- `source -> first topic` is arrival time minus header stamp.
- `lost` counts stamps seen before a hop and not after it. A node that drops or throttles messages shows up here. One or two can also come from the start or end of a recording.

## Limits

- Matching needs each node to copy the input header stamp to its output. A node that writes a new stamp breaks the match: the report warns you and leaves end to end empty. `--estimate-restamped` (with `--chain`) then pairs each output with the latest earlier input and marks the hop as estimated. It is too optimistic when the node holds more than one message.
- Every topic needs a `std_msgs/Header`.
- Times are measured at the recorder, so its own load is included. It subscribes best effort, and can miss large messages on a busy machine.
- The stamping machine and the recording machine need synchronised clocks.

## Tests

```bash
python3 -m unittest
```

## Credits

Inspired by [ROS 2 tracing](https://docs.ros.org/en/humble/Tutorials/Advanced/ROS2-Tracing-Trace-and-Analyze.html) and [ros2_tracing](https://github.com/ros2/ros2_tracing), and by the chain-level latency analysis in [CARET](https://github.com/tier4/caret). Those trace inside the middleware and see far more. `hop_latency` is the quick check from the outside, using only what messages already carry.
