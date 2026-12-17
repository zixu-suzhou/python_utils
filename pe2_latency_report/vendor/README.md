# Bundled helper provenance

bag_reader.py is copied unchanged from the shared pe-bag-analysis/scripts/bag_reader.py. It retains the proven ROS1 LZ4 and dynamic-message handling. The tool imports it by a folder-relative module path; no Hermes installation is required.

Input resolution and COS gateway routing follow the established arena-cos-download helpers, but the packaged input module implements strict decimal tag association and environment-only credentials. It has no SSH credential fallback.

The timing contract and HTML layout derive from e2e_latency_calculate v0.2.1 and the independently verified 1117 real-vehicle adapters. Supported current writer contract: PR57 ModelInstance pre/run/post, ROS debug-to-model slot permutation [0,1,2,3,4,7,5,6], and native MOT provenance cross-checks.

Hashes and exact implementation files are included in each run manifest and the delivery verification.
