#!/usr/bin/env python3
"""Record header stamps and arrival times from a running ROS 2 graph."""
import argparse
import json
import sys
import time


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("topics", nargs="+", help="topics with a std_msgs/Header")
    parser.add_argument("-o", "--output", required=True, help="JSON Lines file to write")
    parser.add_argument("-d", "--duration", type=float, default=10.0, help="seconds")
    parser.add_argument("--sim-time", action="store_true", help="use /clock")
    argv = sys.argv[1:] if argv is None else argv
    if "-h" in argv or "--help" in argv:   # works without ROS
        parser.parse_args(argv)
    try:
        import rclpy
        from rclpy.executors import ExternalShutdownException
        from rclpy.parameter import Parameter
        from rclpy.qos import QoSProfile, ReliabilityPolicy
        from rclpy.utilities import remove_ros_args
        from rosidl_runtime_py.utilities import get_message
    except ImportError as exc:
        print(f"error: {exc}. Source your ROS 2 setup first.", file=sys.stderr)
        return 2

    args = parser.parse_args(remove_ros_args(["recorder", *argv])[1:])

    rclpy.init(args=argv)
    node = rclpy.create_node(
        "hop_latency_recorder",
        parameter_overrides=[Parameter("use_sim_time", value=args.sim_time)])
    # Best effort is compatible with both reliable and best effort publishers.
    qos = QoSProfile(depth=100, reliability=ReliabilityPolicy.BEST_EFFORT)
    pending = set(args.topics)
    counts = dict.fromkeys(args.topics, 0)
    no_clock = 0

    with open(args.output, "w", encoding="utf-8") as out:
        def on_message(topic, message):
            nonlocal no_clock
            recv_ns = node.get_clock().now().nanoseconds
            header = getattr(message, "header", None)
            if header is None:
                return
            if recv_ns == 0:  # use_sim_time, and no /clock received yet
                no_clock += 1
                return
            stamp_ns = header.stamp.sec * 1_000_000_000 + header.stamp.nanosec
            out.write(json.dumps(
                {"topic": topic, "stamp_ns": stamp_ns, "recv_ns": recv_ns}) + "\n")
            counts[topic] += 1

        deadline = time.monotonic() + args.duration
        try:
            while rclpy.ok() and time.monotonic() < deadline:
                if pending:
                    known = dict(node.get_topic_names_and_types())
                    for topic in list(pending):
                        name = node.resolve_topic_name(topic)
                        if name in known:
                            node.create_subscription(
                                get_message(known[name][0]), name,
                                lambda m, t=topic: on_message(t, m), qos)
                            pending.remove(topic)
                rclpy.spin_once(node, timeout_sec=0.1)
        except (KeyboardInterrupt, ExternalShutdownException):
            pass

    for topic, count in counts.items():
        note = "  (topic never appeared)" if topic in pending else ""
        print(f"{topic}: {count} messages{note}", file=sys.stderr)
    if no_clock:
        print(f"skipped {no_clock} messages that arrived before /clock"
              " (is something publishing it?)", file=sys.stderr)
    node.destroy_node()
    rclpy.try_shutdown()
    return 0 if all(counts.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
