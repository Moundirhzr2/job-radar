#!/bin/sh
# Start PostgreSQL inside the container (no network access to it), then load or serve the demo.
set -e
pg_ctl start --wait --silent --log=/tmp/postgres.log \
  -o "-c listen_addresses='' -c unix_socket_directories=/tmp"
if [ "$1" = load ]; then
  createdb --host=/tmp --username=demo demo
  python -m job_radar.demo load
  exec pg_ctl stop --wait --silent
fi
exec python -m job_radar.demo serve
