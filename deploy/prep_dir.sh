#!/bin/sh
PW="${SSH_PASS:?请先设置环境变量 SSH_PASS}"
USER_NAME="${SSH_USER:-ubuntu}"
export PW
echo "$PW" | sudo -S -p '' mkdir -p /data_7HKERMAF/minrigs
echo "$PW" | sudo -S -p '' chown -R "$USER_NAME:$USER_NAME" /data_7HKERMAF/minrigs
ls -ld /data_7HKERMAF/minrigs
