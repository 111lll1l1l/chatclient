# Sidebar polish and interaction layer

Status: approved and implemented 2026-12-16.

## Goal

Make the left panel quieter and more discoverable, remove the ambiguity between
the open chat and ticked chats in select mode, and add three interactions that
make managing many chats faster: drag-to-group, a resizable sidebar, and
collapse/expand all groups. All existing behaviour (search, groups, select mode,
move menu, drawer on narrow windows) stays.

## Design

### Header, search, footer

- Header: **Chats**, then icon buttons for **collapse/expand all groups** (only
  shown when groups exist; glyph flips between ▾ and ▸; title says "Collapse all
  groups" or "Expand all groups"), **select mode** (checkbox glyph, accented
  while active, `aria-pressed`), and **New chat** as the single primary button.
- Footer: quiet. **New group** is a ghost button; **Settings** is a gear icon
  button with a tooltip and aria-label.
- Search: keeps its clear button and gets a small magnifier icon inside the
  field.

### Groups

- The count becomes a small pill; the chevron rotates instead of swapping glyphs.
- **+ / ✎ / ×** are always visible at low contrast (transparent background),
  stronger on hover/focus, full strength on touch.
- An empty group shows a muted "No chats yet" row; its **+** header button is the
  action.
- Collapse/expand all folds every rendered group key, including Ungrouped,
  through the same remembered collapsed set.

### Selection vs. open chat

- Open chat: accent bar + raised background (unchanged).
- Ticked row (list or search result): blue-tinted background + filled checkbox,
  no accent bar — so the two states never look alike.

### Phone drawer

- A dimmed scrim behind the open drawer; tapping it closes the list.
- A **×** close button in the sidebar header only on narrow windows.
- Scrim and close button follow the existing open/closed state, including when a
  chat is picked.

### Interaction layer

1. **Drag a chat to move it** — chat rows are draggable outside select mode; any
   group section (including Ungrouped, which ungroups) accepts the drop and gets
   a highlight. Uses the existing per-chat move endpoint, then rerenders. The ⇥
   menu stays for keyboard and touch.
2. **Resizable sidebar** — a thin drag handle on the sidebar's right edge; drag
   between 200 and 420 px, width remembered in `localStorage`, double-click
   resets to 260 px, hidden on narrow windows.
3. **Collapse/expand all** as above.

### Empty state

- With no chats and no groups, the sidebar body shows "No chats yet" with a
  **New chat** button.
- With groups but no chats, groups still render with their "No chats yet" rows.
- Search keeps its loading, empty and error lines.

## Verification

- Puppeteer: header buttons, tooltips and aria states; pill counts; chevron
  rotation; always-visible group actions; collapse-all folding; drag into a group
  and onto Ungrouped (with highlight); resize, persistence and double-click
  reset; distinct selected/open styling; empty states; phone scrim and close.
- `uv run pytest -q` stays green (server untouched).
- Screenshots of the sidebar states reviewed.

## Follow-up: group sort toggle

Added after the approved pass, at the user's request:

- A **⇅** button in the sidebar footer (shown when groups exist, `aria-pressed`
  reflects the mode, remembered in `localStorage`) toggles between creation order
  and sorting groups by the update time of each group's latest chat, newest
  first. Empty groups go last, ties keep creation order, and Ungrouped stays at
  the bottom.
- While fixing that, the storage-key constants used to seed `state` were moved
  above it: they had been declared below `state`, so the initial read of the
  saved collapsed groups (and now the sort preference) hit the temporal dead zone
  and silently fell back to the default. Folded groups now survive a reload too.

## Follow-up: group header redesign

The header no longer carries the New chat pill. To stop long group names
colliding with it, the header is a flex row (chevron, truncated name with a
full-name tooltip, count pill, quiet rename/delete icons), and each expanded
group gets a full-width soft-accent **+ New chat** row between its header and
its chats. Folded groups hide the row. Tested at 260 px and the 200 px minimum
sidebar width for truncation, no overlap and no overflow.

That full-width row read as too heavy and repetitive, so the final layout folds
the action back into the header as a compact round accent **+** button at the
far right of the row (tooltip and aria-label: "New chat in this group"), with
rename and delete between the count and the **+**, hidden until the header is
hovered or focused and taking no layout space while hidden (so names get their
full width; they appear in flow on hover, narrowing only the hovered group, and
are always shown on touch). Because the row is now real flex layout (not absolute
overlays), long names truncate cleanly before the controls with the full name
in a tooltip, and no extra row is added per group. It works at the 200 px
minimum sidebar width too and from a folded group, unfolding it on click. The
count and the controls keep clear gaps and the toggle clips its content, so the
count cannot spill into them; the page and static files are served
`Cache-Control: no-cache` so refreshed browsers never mix old CSS with new
markup.
