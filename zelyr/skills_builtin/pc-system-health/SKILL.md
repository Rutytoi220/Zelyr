---
name: pc-system-health
description: Check CPU, RAM, GPU VRAM, disk, systemd, and recent errors
triggers: [health, cpu, ram, memory, gpu, vram, disk, systemd, journal, temperature]
---

# PC System Health

Use this when the user asks whether the machine is healthy, hot, low on RAM/VRAM, or out of disk.

1. Inspect host facts with `execute_command`:
   - `uptime`
   - `free -h`
   - `df -h /`
   - `nvidia-smi --query-gpu=name,memory.used,memory.total,temperature.gpu --format=csv,noheader`
   - `systemctl --failed --no-pager`
2. Check recent errors with `query_system_journal` (priority `err`, limit 20).
3. For a specific service, inspect `systemctl status <unit> --no-pager -n 20`.
4. Report a compact table: CPU load, RAM used/total, GPU VRAM used/total, root disk, failed units.
5. If disk is above 90%, suggest inspect-first cleanup; do not delete files without explicit confirmation.
