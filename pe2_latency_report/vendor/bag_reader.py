#!/usr/bin/env python3
"""Generic reader for perception_engine ROS bags (often LZ4-compressed mt.bag).

This is the shared, analysis-agnostic layer: locate bags, open them despite LZ4
compression (no roslz4 build needed), list topics, iterate messages. Specific
analyses (encode recording, future ones) import from here instead of re-deriving
the monkey-patch and topic plumbing.

Import:
    from bag_reader import find_bags, open_bag, list_topics, iter_messages

CLI (quick inspection, no analysis):
    python3 bag_reader.py <bag_or_dir> [--topics] [--prefix /C/Camera/]
"""
import sys, os, glob, argparse

# --- LZ4 / genpy monkey-patch so rosbag reads these compressed bags ---
# These recordings are LZ4-compressed but the host usually has no roslz4 build.
# Inject a fake roslz4 backed by python-lz4, and patch genpy.dynamic to tolerate
# the 0xa0 byte that shows up in some message-definition blobs.
import lz4.frame


class _FakeRosLZ4:
    @staticmethod
    def decompress(data):
        return lz4.frame.decompress(data)


sys.modules["roslz4"] = _FakeRosLZ4()
import genpy.dynamic

_orig_gen = genpy.dynamic.generate_dynamic


def _patched_gen(cat, d):
    if isinstance(d, bytes):
        d = d.replace(b"\xa0", b" ").decode("latin1", "replace").encode("utf-8", "replace").decode("utf-8")
    elif isinstance(d, str):
        d = d.replace("\xa0", " ").encode("utf-8", "replace").decode("utf-8")
    return _orig_gen(cat, d)


genpy.dynamic.generate_dynamic = _patched_gen
import rosbag  # noqa: E402  (must come after the monkey-patch)


def find_bags(path):
    """Return a sorted list of bag files. A directory recurses for *_mt.bag,
    falling back to *.bag; a file path is returned as-is."""
    if os.path.isdir(path):
        return (sorted(glob.glob(os.path.join(path, "**", "*_mt.bag"), recursive=True))
                or sorted(glob.glob(os.path.join(path, "**", "*.bag"), recursive=True)))
    return [path]


def open_bag(bag_path):
    return rosbag.Bag(bag_path, "r", allow_unindexed=True)


def list_topics(bag, prefix=None):
    """Sorted topic names in the bag, optionally filtered by prefix."""
    info = bag.get_type_and_topic_info()
    topics = sorted(info[1])
    if prefix:
        topics = [t for t in topics if t.startswith(prefix)]
    return topics


def topic_types(bag):
    """Map topic -> message type string."""
    info = bag.get_type_and_topic_info()
    return {t: v.msg_type for t, v in info[1].items()}


def iter_messages(bag, topics=None):
    """Yield (topic, msg, t) for the given topics (or all)."""
    yield from bag.read_messages(topics=topics)


def _main():
    ap = argparse.ArgumentParser(description="Inspect bag topics (no analysis).")
    ap.add_argument("path")
    ap.add_argument("--topics", action="store_true", help="list topics + types + counts")
    ap.add_argument("--prefix", default=None, help="filter topics by prefix")
    args = ap.parse_args()

    bags = find_bags(args.path)
    if not bags:
        print("no bags found")
        sys.exit(1)
    for bp in bags:
        sz = os.path.getsize(bp) / 1e6
        print(f"=== {os.path.basename(bp)} ({sz:.0f}MB) ===")
        bag = open_bag(bp)
        info = bag.get_type_and_topic_info()
        for t in list_topics(bag, args.prefix):
            ti = info[1][t]
            print(f"  {t}\t{ti.msg_type}\tmsgs={ti.message_count}")
        bag.close()
        print()


if __name__ == "__main__":
    _main()
