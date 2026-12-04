#!/bin/sh
set -eu
umask 077
cp /run/secrets/database_tunnel_key /tmp/database_tunnel_key
chmod 600 /tmp/database_tunnel_key
if [ -n "${DATABASE_SSH_HOST_KEY_ALIAS:-}" ]; then
  set -- -o "HostKeyAlias=${DATABASE_SSH_HOST_KEY_ALIAS}"
else
  set --
fi
exec ssh -C -N -T -i /tmp/database_tunnel_key \
  "$@" \
  -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile=/run/secrets/database_known_hosts \
  -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
  -o ConnectTimeout=10 \
  -L 0.0.0.0:5432:127.0.0.1:15432 \
  -L 0.0.0.0:5433:127.0.0.1:15433 \
  -L 0.0.0.0:5434:127.0.0.1:15434 \
  "${DATABASE_SSH_USER:-root}@${DATABASE_SSH_HOST:?required}"
