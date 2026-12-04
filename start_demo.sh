#!/bin/bash
# Start (or restart) the public BAM chess demo on port 8000, detached from any terminal.
#   bash /Covert_Chess/start_demo.sh         # after a pod restart, a git pull, or to change settings
#   tail -f /workspace/demo-server.log       # watch it
#   curl -s localhost:8000/health            # seats, lobby, turn queue, average turn time
# Override any setting on the command line, e.g.  MAX_SESSIONS=12 bash /Covert_Chess/start_demo.sh
#
# The server is started with setsid, so closing the RunPod web terminal (or losing
# the connection) does not stop it; no screen session is needed.
# Restarting drops the games in progress; visitors reconnect from the page.
cd "$(dirname "$0")/backend" || exit 1

export HF_HOME=/workspace/hf-cache HF_HUB_OFFLINE=1
export MAX_SESSIONS=${MAX_SESSIONS:-8}           # games open at once
export GEN_SLOTS=${GEN_SLOTS:-1}                 # turns generated at the same time (2 measured slower)
export BUSY_TURN_CAP=${BUSY_TURN_CAP:-5}         # while people wait for a seat, a game ends after this many turns
export BUSY_IDLE_SEC=${BUSY_IDLE_SEC:-90}        # ... or after this many idle seconds
export IDLE_TIMEOUT_SEC=${IDLE_TIMEOUT_SEC:-600} # idle limit when nobody is waiting
export MAX_LOBBY=${MAX_LOBBY:-300}               # people allowed to wait for a seat

pkill -f "uvicorn server:app --host 0.0.0.0 --port 8000" && sleep 3
echo "=== $(date -u) start: seats=$MAX_SESSIONS slots=$GEN_SLOTS cap=$BUSY_TURN_CAP" >> /workspace/demo-server.log
setsid nohup uvicorn server:app --host 0.0.0.0 --port 8000 --workers 1 \
    >> /workspace/demo-server.log 2>&1 < /dev/null &
echo "started pid $!"
for _ in $(seq 60); do
    sleep 2
    if curl -sf -m 2 localhost:8000/health; then echo; exit 0; fi
done
echo "server did not come up; see /workspace/demo-server.log" >&2
exit 1
