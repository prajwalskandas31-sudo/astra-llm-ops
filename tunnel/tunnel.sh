#!/bin/sh
# Forwards 127.0.0.1:${LOCAL_PORT} (inside the console's network) to the agent on the model server, over SSH.
# Needs /keys/id (private key) and /keys/known_hosts (the model server's host key). Docker restarts it if it drops.
set -eu
: "${TUNNEL_TARGET:?set TUNNEL_TARGET=user@host}"
LOCAL_PORT="${LOCAL_PORT:-8090}"
REMOTE_PORT="${REMOTE_PORT:-8090}"
cp /keys/id /tmp/id && chmod 600 /tmp/id
exec ssh -N -i /tmp/id \
  -o IdentitiesOnly=yes -o BatchMode=yes \
  -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/keys/known_hosts \
  -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 -o ServerAliveCountMax=3 \
  -p "${TUNNEL_SSH_PORT:-22}" \
  -L "127.0.0.1:${LOCAL_PORT}:127.0.0.1:${REMOTE_PORT}" "$TUNNEL_TARGET"
