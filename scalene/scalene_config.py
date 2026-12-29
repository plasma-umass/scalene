"""Current version of Scalene; reported by --version."""

scalene_version = "2.4.0"
scalene_date = "2026.10.23"

# Port to use for Scalene UI
SCALENE_PORT = 11235

# Must equal src/include/sampleheap.hpp NEWLINE *minus 1*
NEWLINE_TRIGGER_LENGTH = 98820  # SampleHeap<...>::NEWLINE-1

# Maximum number of points to retain in each memory timeline, whole-program and
# per-line (see timeline_reservoir.py).
MEMORY_FOOTPRINT_RESERVOIR_SIZE = 200

# Maximum number of CPU wallclock timestamp samples to retain per line
# (via reservoir sampling). Bounds memory when CPU profiling runs for
# a long time. See https://github.com/plasma-umass/scalene/issues/991
CPU_SAMPLES_RESERVOIR_SIZE = 500
