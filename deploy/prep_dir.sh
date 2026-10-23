#!/bin/sh
export PW='<REDACTED_PASS>'
echo "$PW" | sudo -S -p '' mkdir -p /data_7HKERMAF/minrigs
echo "$PW" | sudo -S -p '' chown -R <REDACTED_USER>:<REDACTED_USER> /data_7HKERMAF/minrigs
ls -ld /data_7HKERMAF/minrigs
