---
name: pc-browser-research
description: Inspect active Chromium tabs and extract clean page content
triggers: [browser, chromium, chrome, zen, tab, webpage, research, article, extract, dom]
---

# PC Browser Research

Use `interact_with_browser` for every browser action. Never use GUI/vision tools on web pages.

1. Inspect tabs with `interact_with_browser` action `list_tabs`.
2. Switch to the requested existing tab:
   - `{"action": "switch_tab", "query": "<title or domain>"}`
3. Open a new site only with `open_tab` or `navigate_url`.
4. For reading:
   - `get_page_snapshot` to discover element IDs and page structure
   - `extract_page_content` with mode `readable` for article text
   - `scroll_page` with direction `down` and amount 600 when more content is needed
5. For page controls, call `get_page_snapshot` first, then `click_element` or `fill_element` by numeric `element_id`.
6. Summarize with source URL, key facts, and any uncertainty. Do not invent page contents.
