---
name: pc-port-debug
description: Debug listening ports, owning processes, logs, and dev servers
triggers: [port, listen, process, pid, log, journal, dev server, 3000, 8000, conflict]
---

# PC Port Debug

Use this when a port is occupied, a dev server fails, or a process needs inspection.

1. Identify listeners:
   - `ss -ltnp` or `ss -ltnp 'sport = :<port>'`
   - `lsof -iTCP:<port> -sTCP:LISTEN`
2. Resolve the owning process:
   - `ps -fp <pid>`
   - `systemctl status <unit> --no-pager` when it is a service
3. Inspect project dev servers with `manage_dev_server` action `status` and `logs`.
4. Start a local server only on loopback by default:
   - prefer `manage_dev_server` action `start` with the project command
5. Stop or restart only the specific server/process the user requested.
6. Tail recent logs with `query_system_journal` or the dev-server `logs` action.
7. Report port, PID, command, health, and the smallest safe next action.
