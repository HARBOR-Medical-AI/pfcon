"""A tiny plugin's limits, which the lifecycle tests send with their op jobs.

The op jobs must run with pfcon's own resources instead (#173).
"""

#: 10 millicores and 12 MiB: Kubernetes kills a copy or upload job that gets so little
TINY_PLUGIN = {"cpu_limit": "10", "memory_limit": "12"}
