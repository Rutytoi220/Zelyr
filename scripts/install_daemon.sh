#!/usr/bin/env bash
set -e

if [ "$EUID" -ne 0 ]; then
  echo "Error: This script must be run as root (e.g., sudo ./scripts/install_daemon.sh)"
  exit 1
fi

if [ -n "$SUDO_USER" ]; then
    RUN_USER=$SUDO_USER
    RUN_GROUP=$(id -gn "$SUDO_USER")
else
    RUN_USER=$(whoami)
    RUN_GROUP=$(id -gn "$RUN_USER")
fi

echo "Installing Zelyr Node daemon to run as user: $RUN_USER"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
NODE_SCRIPT="$PROJECT_ROOT/zelyr-node.py"

if [ ! -f "$NODE_SCRIPT" ]; then
    echo "Error: Could not find zelyr-node.py at $NODE_SCRIPT"
    exit 1
fi

if [ -x "$PROJECT_ROOT/.venv/bin/python" ]; then
    EXEC_START="$PROJECT_ROOT/.venv/bin/python $NODE_SCRIPT"
    echo "Found uv virtual environment at $PROJECT_ROOT/.venv"
else
    if command -v uv >/dev/null 2>&1; then
        UV_PATH=$(command -v uv)
        EXEC_START="$UV_PATH run $NODE_SCRIPT"
        echo "Using global uv at $UV_PATH"
    else
        echo "Error: Could not find .venv directory or global uv executable."
        exit 1
    fi
fi

RUN_HOME=$(getent passwd "$RUN_USER" | cut -d: -f6)
if [ -z "$RUN_HOME" ] || [ ! -d "$RUN_HOME" ]; then
    echo "Error: Could not resolve home directory for $RUN_USER."
    exit 1
fi

# Match zelyr.compat.state_file(): prefer an existing ~/.zelyr, otherwise an
# existing legacy ~/.axiom directory, otherwise create ~/.zelyr.
if [ -e "$RUN_HOME/.zelyr" ]; then
    STATE_DIR="$RUN_HOME/.zelyr"
elif [ -e "$RUN_HOME/.axiom" ]; then
    STATE_DIR="$RUN_HOME/.axiom"
else
    STATE_DIR="$RUN_HOME/.zelyr"
fi
TOKEN_FILE="$STATE_DIR/remote_shell.token"

install -d -m 700 -o "$RUN_USER" -g "$RUN_GROUP" "$STATE_DIR"

if [ -e "$TOKEN_FILE" ]; then
    echo "Existing remote shell token found; leaving it unchanged."
    TOKEN_MODE=$(stat -c '%a' "$TOKEN_FILE" 2>/dev/null || echo "unknown")
    TOKEN_OWNER=$(stat -c '%U' "$TOKEN_FILE" 2>/dev/null || echo "unknown")
    if [ "$TOKEN_MODE" != "600" ] || [ "$TOKEN_OWNER" != "$RUN_USER" ]; then
        echo "Warning: $TOKEN_FILE must be owned by $RUN_USER with mode 0600."
        echo "         The endpoint will refuse this token until permissions are fixed:"
        echo "         sudo chown $RUN_USER:$RUN_GROUP $TOKEN_FILE && sudo chmod 600 $TOKEN_FILE"
    fi
else
    echo "Provisioning a random remote shell bearer token (mode 0600)..."
    if ( umask 077; set -C; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$TOKEN_FILE" ); then
        chown "$RUN_USER:$RUN_GROUP" "$TOKEN_FILE"
        chmod 600 "$TOKEN_FILE"
    fi
    if [ ! -s "$TOKEN_FILE" ]; then
        rm -f "$TOKEN_FILE"
        echo "Error: Failed to provision remote shell token."
        exit 1
    fi
fi

SERVICE_FILE="/etc/systemd/system/zelyr-node.service"

echo "Generating systemd service file at $SERVICE_FILE..."

cat <<EOF > "$SERVICE_FILE"
[Unit]
Description=Zelyr Headless Remote Swarm Node
After=network.target

[Service]
Type=simple
User=$RUN_USER
Group=$RUN_GROUP
WorkingDirectory=$PROJECT_ROOT
ExecStart=$EXEC_START
Restart=on-failure
RestartSec=5
Environment=PYTHONUNBUFFERED=1
# Keep files created by remote commands owner-only by default.
UMask=0077

[Install]
WantedBy=multi-user.target
EOF

echo "Reloading systemd daemon..."
systemctl daemon-reload

echo "Enabling zelyr-node.service..."
systemctl enable zelyr-node.service

echo "Starting zelyr-node.service..."
systemctl restart zelyr-node.service

echo ""
echo "Zelyr Node daemon installed and started successfully!"
echo "Remote shell bearer token: $TOKEN_FILE (mode 0600)"
echo "Retrieve it with: sudo -u $RUN_USER cat $TOKEN_FILE"
echo "The node runs with exactly one Uvicorn worker; do not add --workers."
echo "Check status with: sudo systemctl status zelyr-node.service"
echo "View logs with: sudo journalctl -u zelyr-node.service -f"
