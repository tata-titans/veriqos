#!/usr/bin/env bash
# Developer helper: run lab commands WITHOUT sudo, inside a private user + network namespace.
# Works on kernels that allow unprivileged user namespaces (e.g. Ubuntu 22.04). Everything
# (namespaces, CAKE, netem) disappears when the command ends. Normal users: use sudo instead.
#   ./tools/userns.sh python3 run_experiment.py drop --quick --modes veriqos
exec unshare -rnm --propagation private bash -c 'mount -t tmpfs none /run && mkdir -p /run/netns && ip link set lo up && exec "$@"' _ "$@"
