#!/bin/bash
SSHPASS="${SSH_PASS:?请先设置环境变量 SSH_PASS}"
export SSHPASS
NAS="${SSH_USER:-ubuntu}@${NAS_HOST:?请先设置环境变量 NAS_HOST}"
SSHOPT="-p 10000 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=15"

echo "=== remote dirs ==="
sshpass -e ssh $SSHOPT $NAS "ls -la /data_7HKERMAF/minrigs/ ; echo '--- data ---'; ls -la /data_7HKERMAF/minrigs/data/ ; echo '--- downloads ---'; ls -la /data_7HKERMAF/minrigs/data/downloads/ ; echo '--- kernels ---'; ls -la /data_7HKERMAF/minrigs/data/kernels/"

echo "=== rsync available? ==="
sshpass -e ssh $SSHOPT $NAS "which rsync tar || echo NO_RSYNC"
