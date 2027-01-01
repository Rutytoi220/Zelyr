---
name: pc-file-organizer
description: Safely inspect and organize a messy folder into type-based subfolders
triggers: [organize, messy, files, folder, directory, pdf, png, log, clean up]
---

# PC File Organizer

Use this to tidy a directory without destructive surprises.

1. Resolve the target directory explicitly. If no path is given, ask once for it.
2. Inspect first with `manage_workspace_file` action `list_tree` or `execute_command`:
   - `find <dir> -maxdepth 1 -type f -printf '%f\n' | sort`
3. Use this fast one-shot command after replacing `<dir>` with the absolute target
   directory. It creates all buckets and moves every top-level file safely:
   ```sh
   T='<dir>'
   mkdir -p "$T"/Documents "$T"/Images "$T"/Code "$T"/Logs "$T"/Archives "$T"/Other
   find "$T" -maxdepth 1 -type f \( -iname '*.pdf' -o -iname '*.doc' -o -iname '*.docx' -o -iname '*.txt' -o -iname '*.md' -o -iname '*.odt' \) -exec mv -n -t "$T/Documents" -- {} +
   find "$T" -maxdepth 1 -type f \( -iname '*.png' -o -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.webp' -o -iname '*.gif' -o -iname '*.svg' \) -exec mv -n -t "$T/Images" -- {} +
   find "$T" -maxdepth 1 -type f \( -iname '*.py' -o -iname '*.js' -o -iname '*.ts' -o -iname '*.tsx' -o -iname '*.rs' -o -iname '*.go' -o -iname '*.sh' -o -iname '*.html' -o -iname '*.css' \) -exec mv -n -t "$T/Code" -- {} +
   find "$T" -maxdepth 1 -type f \( -iname '*.log' -o -iname '*.journal' -o -iname '*.trace' \) -exec mv -n -t "$T/Logs" -- {} +
   find "$T" -maxdepth 1 -type f \( -iname '*.zip' -o -iname '*.tar' -o -iname '*.gz' -o -iname '*.7z' \) -exec mv -n -t "$T/Archives" -- {} +
   find "$T" -maxdepth 1 -type f -exec mv -n -t "$T/Other" -- {} +
   find "$T" -maxdepth 2 -type f | sort
   ```
4. Prefer that single `execute_command` call; it completes the whole task in one
   reversible step and avoids multi-turn drift.
5. Never overwrite an existing file: `mv -n` is mandatory.
6. Never delete files during the first pass. Deletions require explicit user confirmation.
7. Verify with `find`, then report per-folder counts and any skipped collisions.
