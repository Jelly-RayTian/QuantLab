#!/bin/zsh
set -e
cd -- "${0:A:h}"
port=8875
host="http://127.0.0.1:${port}"
if /usr/bin/curl -fsS --max-time 2 "${host}/api/state?group=A" | /usr/bin/grep -q '"paper_enabled"'; then
    /usr/bin/open "${host}"
    exit
fi
if [[ ! -x .venv/bin/python ]]; then
    python3 -m venv .venv
fi
if ! .venv/bin/python -c 'import websocket' 2>/dev/null; then
    .venv/bin/python -m pip install -r requirements.txt
fi
.venv/bin/python -m quantlab serve --group-b --port "${port}" &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true' EXIT INT TERM
for attempt in {1..25}; do
    if /usr/bin/curl -fsS --max-time 1 "${host}/api/state?group=A" 2>/dev/null | /usr/bin/grep -q '"paper_enabled"'; then
        /usr/bin/open "${host}"
        wait "$server_pid"
        exit
    fi
    kill -0 "$server_pid" 2>/dev/null || break
    sleep 0.2
done
print -u2 'QuantLab 无法启动，请查看上方错误。'
exit 1
