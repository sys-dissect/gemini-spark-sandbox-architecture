#!/usr/bin/env bash
# One-command fresh-session bootstrap on /dev/vdb.
# Idempotent: safe to run on every new conversation or after a container restart.
set -u

ENV_FILE="$HOME/.local/env.sh"
[ -r "$ENV_FILE" ] && . "$ENV_FILE"

mkdir -p "$HOME/spark-inbox" "$HOME/.ssh" "$HOME/.config/tailcat/keys" "$HOME/logs" "$HOME/tmp"

# 1. Start tailscaled-ws watchdog (primary tailnet via DERP oc1) if not already running
TS_WD_SCRIPT="$HOME/.local/bin/tailscaled-ws-watchdog.py"
TS_WD_PID=$(ps -eo pid,args | awk '/^[[:space:]]*[0-9]+[[:space:]]+python3[[:space:]].*tailscaled-ws-watchdog\.py/ && !/awk/ && !/be-child/{print $1; exit}')

if [ -z "${TS_WD_PID:-}" ]; then
  if [ -r "$TS_WD_SCRIPT" ]; then
    nohup python3 "$TS_WD_SCRIPT" >"$HOME/logs/tailscaled_ws_watchdog_boot.log" 2>&1 </dev/null &
    sleep 2
    TS_WD_PID=$(ps -eo pid,args | awk '/^[[:space:]]*[0-9]+[[:space:]]+python3[[:space:]].*tailscaled-ws-watchdog\.py/ && !/awk/ && !/be-child/{print $1; exit}')
    echo "[init] started tailscaled-ws-watchdog.py (pid=${TS_WD_PID:-?})"
  else
    echo "[warn] $TS_WD_SCRIPT not found"
  fi
else
  echo "[init] tailscaled-ws-watchdog.py already running (pid=$TS_WD_PID)"
fi

# 2. Start tailcat-serve watchdog (backup transport) if not already running
WD_SCRIPT="$HOME/.local/bin/tailcat-serve-watchdog.py"
WD_PID=$(ps -eo pid,args | awk '/^[[:space:]]*[0-9]+[[:space:]]+python3[[:space:]].*tailcat-serve-watchdog\.py/ && !/awk/ && !/be-child/{print $1; exit}')

if [ -z "${WD_PID:-}" ]; then
  if [ -r "$WD_SCRIPT" ]; then
    nohup python3 "$WD_SCRIPT" >"$HOME/logs/tailcat_watchdog_boot.log" 2>&1 </dev/null &
    sleep 2
    WD_PID=$(ps -eo pid,args | awk '/^[[:space:]]*[0-9]+[[:space:]]+python3[[:space:]].*tailcat-serve-watchdog\.py/ && !/awk/ && !/be-child/{print $1; exit}')
    echo "[init] started tailcat-serve-watchdog.py (pid=${WD_PID:-?})"
  else
    echo "[warn] $WD_SCRIPT not found"
  fi
else
  echo "[init] tailcat-serve-watchdog.py already running (pid=$WD_PID)"
fi

# 3. Start heartbeat (freeze-gap log + TTL atime sentinel) unless ACE_HEARTBEAT=0
if [ "${ACE_HEARTBEAT:-1}" != "0" ] && [ -r "$HOME/.local/bin/ace-heartbeat.py" ]; then
  HB_PID=$(ps -eo pid,args | awk '/^[[:space:]]*[0-9]+[[:space:]]+python3[[:space:]].*ace-heartbeat\.py/ && !/awk/ && !/be-child/{print $1; exit}')
  if [ -z "${HB_PID:-}" ]; then
    nohup python3 "$HOME/.local/bin/ace-heartbeat.py" >"$HOME/logs/heartbeat_boot.log" 2>&1 </dev/null &
    echo "[init] started ace-heartbeat.py"
  else
    echo "[init] ace-heartbeat.py already running (pid=$HB_PID)"
  fi
fi

# 4. Show listening tailcat address if available
if [ -r /tmp/spark_tc_addr ]; then
  echo "[init] spark-ssh addr: $(cat /tmp/spark_tc_addr)"
fi

# 5. Optional drift check
if [ "${1:-}" = "--check" ] && [ -x "$HOME/.local/bin/drift-check.sh" ]; then
  echo ""
  "$HOME/.local/bin/drift-check.sh"
fi
