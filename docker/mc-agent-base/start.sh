#!/bin/sh
# start.sh — starts poll.sh in a tmux session
# A PTY terminal can attach to it via "tmux attach-session -t $AGENT_NAME"
# The container stays alive via "tail -f /dev/null" as PID 1

SESSION="${AGENT_NAME:-agent}"

# Start poll.sh in a detached tmux session (sh explicitly — the agent user has /sbin/nologin)
tmux new-session -d -s "$SESSION" "sh /home/agent/poll.sh"

# Keep the container alive (PID 1 stays stable)
exec tail -f /dev/null
