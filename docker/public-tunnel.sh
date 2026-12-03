#!/bin/sh
set -eu
umask 077
cp /run/secrets/public_tunnel_key /tmp/public_tunnel_key
chmod 600 /tmp/public_tunnel_key
exec ssh -C -N -T -i /tmp/public_tunnel_key \
  -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile=/run/secrets/public_known_hosts \
  -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
  -o ConnectTimeout=10 \
  -R 127.0.0.1:18082:vercel-gateway:8080 \
  "${PUBLIC_SSH_USER:-root}@${PUBLIC_SSH_HOST:?required}"
