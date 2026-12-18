"""A plugin's limits, as CUBE sends them with a copy or upload job.

The tests send them with op jobs, which must run with pfcon's own resources (#173).
"""

#: 10 millicores and 12 MiB: too little for an op job, which Kubernetes would kill
TINY_PLUGIN = {"cpu_limit": "10", "memory_limit": "12"}
