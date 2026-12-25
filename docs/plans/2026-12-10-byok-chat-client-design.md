# BYOK LLM chat client — design

Date: 2026-12-10
Status: approved

## Goal

A local chat client for OpenAI-compatible LLM providers where the user brings their own API key.
A Python service serves a web UI, talks to the provider, and stores every session as one JSON file.

## Decisions

| Topic | Decision |
|---|---|
| Provider protocol | OpenAI-compatible only (`/chat/completions`, `/models`) |
| API key storage | Server-side `data/config.json`; never sent to the browser |
| Streaming | Server-Sent Events, with a Stop button that keeps the partial reply |
| Stack | uv, Python 3.12, FastAPI, uvicorn, httpx |
| Frontend | Vanilla HTML/CSS/JS with vendored `marked`, `highlight.js`, `KaTeX` and `DOMPurify`; no build step |
| Session ownership | The server owns session files; the browser only renders |
| Model fields | Top-level `model` is the setting for the next reply; each assistant message records the model that produced it |
| Provider profiles | Stored in config; a session references one by `profile_id` |
| Custom headers | Per-profile name/value headers sent with every request; a value may contain `{session_id}`, which becomes the chat's session id (OpenCode Go needs `x-opencode-session` this way) |
| Grouping | One folder per chat; group names and membership live in `data/groups.json`, so sessions keep their own files |
| Theme | Light |

## Architecture

```
browser (vanilla JS)  --HTTP/SSE-->  FastAPI (127.0.0.1:8001)  --HTTPS-->  OpenAI-compatible API
                                        |
                                        +-- data/config.json            profiles + API keys
                                        +-- data/sessions/<uuid>.json   one file per session
```

Modules:

- `src/chatclient/app.py` — FastAPI routes and static file serving.
- `src/chatclient/store.py` — session JSON read and write (atomic, one lock per session).
- `src/chatclient/llm.py` — upstream client: builds the request, parses the provider's SSE stream.
- `src/chatclient/config.py` — profiles and API key loading and saving.
- `src/chatclient/static/` — `index.html`, `style.css`, `app.js`, `vendor/`.

The server binds `127.0.0.1` only. There is no authentication and no CORS; it is a single-user local tool.

## Data on disk

### Session file: `data/sessions/<uuid>.json`

```json
{
  "id": "0f3c...",
  "title": "Explain SSE",
  "created_at": "2026-12-10T14:20:00+08:00",
  "updated_at": "2026-12-10T14:23:11+08:00",
  "profile_id": "deepseek",
  "model": "deepseek-chat",
  "system_prompt": "",
  "temperature": null,
  "reasoning_effort": null,
  "messages": [
    {"role": "user", "content": "Explain SSE", "created_at": "..."},
    {"role": "assistant", "content": "Server-Sent Events...", "created_at": "...", "model": "deepseek-chat", "reasoning": "First, the browser opens..."}
  ]
}
```

Field notes:

- `model` (top level) is a setting: the model used for the next reply. It changes when the user switches models mid-session.
- `messages[].model` on assistant messages is a record: the model that produced that reply. It is written once and never changes.
- `messages[].reasoning` is the thinking text the provider streamed alongside that reply, or null when the provider sent none or only whitespace.
- `profile_id` references a profile in `data/config.json`. It keeps API keys out of session files (one copy of the key, in one place) and keeps a session tied to its provider even when the active profile changes. If the referenced profile is deleted, the session falls back to the active profile on the next send.
- `title` is set from the first user message (first 40 characters) while it is still the default.
- `temperature` is a number from 0 to 2, or `null` for **auto**: no `temperature` is sent at all, so the provider applies its own default (several reasoning models reject the parameter). New sessions start on auto; the Auto checkbox in the panel switches between the two.
- `reasoning_effort` is `"none"`, `"minimal"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`, or `null` for the provider's own default (nothing sent). It is forwarded as `reasoning_effort` in the request body; providers that support it adjust how much the model thinks, and others may ignore or reject the field or a particular level. Sessions saved by an older version with `"off"` are read as `"none"`.
- A rename changes only `title` and leaves `updated_at` alone, so the session list does not reorder.

### Config file: `data/config.json`
```json
{
  "active_profile_id": "deepseek",
  "profiles": [
    {
      "id": "deepseek",
      "name": "DeepSeek",
      "base_url": "https://api.deepseek.com/v1",
      "api_key": "sk-...",
      "default_model": "deepseek-chat",
      "headers": {}
    }
  ]
}
```

API responses expose `has_key: true` instead of the key itself, and the profile's
`headers` (they are settings the user edits, not secrets).

`headers` are sent with every request that uses the profile. A value may contain
`{session_id}`, replaced with the chat's session id; outside a chat (model lists)
a header that is nothing but the placeholder is left out. OpenCode Go rejects
chat requests without a stable session id per conversation, so its profile
carries `"x-opencode-session": "{session_id}"`. Profiles saved by an older
version with the `opencode_session` flag are read as if they had that header.
Every upstream request also sends `User-Agent: chatclient/<version>`.

### Model list cache: `data/models/<profile>.json`

```json
{
  "profile_id": "deepseek",
  "base_url": "https://api.deepseek.com/v1",
  "fetched_at": "2026-12-11T09:20:00+08:00",
  "models": [{"id": "deepseek-chat", "reasoning_efforts": null}]
}
```

The provider's model list is saved the first time it is read and reused from
disk afterwards, so opening a chat fills the model picker and the thinking
levels without a network round trip. Fetch refreshes it. A saved list is
ignored when the profile's `base_url` has changed, and removed with the
profile. If a refresh fails, the saved list is returned with a `warning`
instead of an error.

### Groups: `data/groups.json`

```json
{
  "groups": [{"id": "work", "name": "Work"}],
  "assignments": {"6f1c2b7e0d9a4c3f8b5a1e2d3c4b5a6f": "work"}
}
```

A chat is in at most one group. Renaming a group touches only this file; a
deleted group's chats become ungrouped, and a deleted chat loses its entry. A
corrupt file is set aside like the config file, and the app starts with no
groups.

## HTTP API

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | the web UI |
| GET / POST | `/api/profiles` | list (keys masked) / create |
| PUT / DELETE | `/api/profiles/{id}` | update / remove |
| POST | `/api/profiles/{id}/activate` | set the active profile |
| GET | `/api/profiles/{id}/models` | the provider's `/models`: `{"models": [{"id", "reasoning_efforts"}], "cached", "fetched_at", "warning"?}`; `?refresh=1` asks the provider again |
| GET / POST | `/api/sessions` | list summaries / create |
| GET / PATCH / DELETE | `/api/sessions/{id}` | load / edit title, model, system prompt, temperature (null = auto), reasoning_effort (null = auto), profile / delete |
| POST | `/api/sessions/{id}/duplicate` | copy a session: same settings, messages, title and timestamps; only the id is new |
| POST | `/api/sessions/{id}/branch` | copy a session through message index `up_to` (0-based, inclusive): same title/settings and `created_at`; copied messages keep their timestamps; the copy's `updated_at` is that message's `created_at` |
| GET / POST | `/api/groups` | list groups and assignments / create a group |
| PUT | `/api/groups/order` | reorder groups; body `{"ids": [...]}` must list every group exactly once |
| PATCH / DELETE | `/api/groups/{id}` | rename / delete (its chats become ungrouped) |
| PUT | `/api/sessions/{id}/group` | put a chat in a group, or pass `null` to ungroup it |
| POST | `/api/sessions/bulk/group` | put several chats in one group (or ungroup them) in one write |
| POST | `/api/sessions/bulk/delete` | delete several chats; unknown ids are skipped |
| GET | `/api/search?q=` | search titles and messages of every session; returns hits with snippets |
| POST | `/api/sessions/{id}/chat` | send a message; the reply is an SSE stream |

## Chat flow

1. The browser posts `{"content": "..."}`. The server appends the user message to the session file immediately, so a crash mid-stream keeps the question.
2. The server sends the system prompt (if any) plus all messages to `{base_url}/chat/completions` with `stream: true`, the profile's key, and `temperature` / `reasoning_effort` only when the session sets them.
3. Thinking text that providers send outside the answer (`reasoning_content`, or `reasoning` on some gateways) is forwarded as `event: reasoning`; the answer follows as `event: token`. The reply ends with `event: done` carrying the saved assistant message.
4. When the stream ends, or the user clicks Stop (the browser aborts the fetch), the server cancels the upstream call and saves whatever text arrived as the assistant message, with any reasoning alongside it.
5. The first user message sets the title if the title is still the default.
6. `{"retry": true}` resends the trailing user message without duplicating it.

Each reply is a stream of its own and is tied to its session. The browser keeps reading a reply after the user opens or starts another chat; the sidebar marks that chat as generating, and the reply is there (complete or still growing) when the user returns. Only one reply at a time may run per session, so the server answers a second chat request for the same session with 409.

## Error handling

- Provider errors (bad key, unknown model, rate limit) and network failures are returned as `event: error` with the status and the provider's message. No assistant message is saved, unless tokens had already arrived, in which case the partial reply is kept. The UI shows the error, with a Retry button when the last message is the unanswered question. An error from a reply that ran in another chat is shown when the user opens that chat. A connection that never reached the provider is described plainly: an unresolvable host, a timeout or a refused connection.
- A stream that ends without a finish marker (`finish_reason` or `data: [DONE]`) is treated as cut short: the partial reply is saved and an error event says so, instead of passing the fragment off as a complete answer.
- The browser tells a deliberate Stop apart from a dropped connection: an unexpected abort is reported, while Stop keeps the partial reply quietly.
- A second chat request for a session that is still streaming gets 409. Deleting a chat stops its reply first.
- Writes are atomic (temporary file plus replace) and serialised per session, so a file is never half-written. A failure to save is reported as an error event.
- A missing session gives 404. An unreadable file is skipped in the session list and reported as a warning rather than breaking the page. An unreadable config file is moved aside as `config.json.corrupt-<timestamp>` and the app starts with no profiles.

## UI

Three areas:

- **Left sidebar** — header with the title, a collapse/expand-all button (when groups exist), a select-mode checkbox icon and a New chat button whose label never wraps; below 250 px sidebar width the header tightens its icons and padding so all of it still fits on one row; footer with a quiet New group button, a sort toggle (⇅, shown when groups exist) and a gear for Settings. A search box over every chat's title and messages sits below (magnifier icon, Ctrl+K focuses it; results replace the groups while a query is active). Groups are foldable sections: the header is a flex row with the chevron, name (truncated with a tooltip), count pill, **✎** (rename) and **×** (delete) which stay hidden and take no space until the header is hovered or focused (always shown on touch), and at the far right a compact round accent **+** button (new chat in group; tooltip and accessible name spell it out); an empty group shows "No chats yet", and an empty sidebar offers New chat. Groups are listed in a saved manual order by default (drag a group's header — the fold button is the drag handle, shown with a grab cursor — to move it before/after another group, or onto Ungrouped to put it last; the order is persisted through the API and dragging is disabled while activity sorting is on); the sort toggle orders them by the update time of their latest chat (newest first), with empty groups last, Ungrouped always at the bottom and the manual order breaking ties; the sort choice is remembered in the browser (folded groups now are too, after fixing a startup storage-key ordering bug). Creating, duplicating or opening a chat (including from search) unfolds the section it lives in and scrolls the sidebar just enough to put its row in view, leaving other folded sections alone; clearing a search scrolls the open chat's row into view again. A page refresh restores the chat that was open (its id is kept in this tab's sessionStorage, so tabs do not follow each other; if it was deleted the newest chat opens), unfolds its section and scrolls to its row. Chats outside any group appear under **Ungrouped**. Each chat row shows its title and relative time and has one **⋯** button (hidden until the row is hovered or focused, always shown on touch) opening a compact (176 px) fixed, viewport-aware menu right-aligned with the ⋯ button and directly below its row (or directly above when there is no room below) with **Rename**, **Duplicate**, a **Move to group ▸** submenu that opens beside the menu (to the right, flipping left when there is no room; hover or click) listing **No group** / each group / **New group…**, and folds again when the pointer leaves the submenu, trigger or parent menu (below or to the sides, after a short grace so it can cross the gap) or moves onto another action, and a red **Delete**; the row can still be dragged onto any group section (or Ungrouped) to move it — the target highlights during the drag. The sidebar's right edge can be dragged to resize it (200–420 px, remembered, double-click resets to 260 px). The select-mode icon turns the list into a multi-select (tick boxes, search hits included; ticked rows tinted blue with a filled box, unlike the open chat's accent bar): the bar between the list and the footer can move every selected chat to a group, **No group**, or a new group, or delete them; Cancel or the header icon leaves the mode. Chats with a reply still generating are marked. New chat copies the settings of the chat on screen (provider, model, system prompt, temperature, thinking level) and starts with no messages; with no chat open it uses the active profile's defaults.
- **Chat header** — ☰ toggles the chat list, the title is renameable by double-click, ⚙ toggles chat settings. Enter saves a rename, Escape cancels.
- **Narrow windows** — the list and the settings panel become drawers over the chat, starting closed. The open list dims the chat behind it; picking a chat, its **×** close button, or tapping the dimmed area puts it away. The settings panel has its own close button.
- **Conversation** — Markdown replies with highlighted code, styled links, tables, task lists, quotes and keycaps; formulas in `$…$`, `$$…$$`, `\(…\)` or `\[…\]` render through KaTeX (code blocks are left alone; the backslash forms are converted to dollar delimiters before Markdown parsing because Markdown eats backslashes). A code block shows its language and both messages and code blocks copy on hover. Messages are labelled by role, with the model shown as a small pill chip next to the assistant; clicking that chip copies the model name (it briefly reads "Copied", then returns to the name). Every saved message has a hover **Branch** button that copies the chat up to and including it into a new session (same title, settings and group; copied messages keep their timestamps; the copy keeps the source `created_at` and gets the chosen message's time as `updated_at`) and opens the copy. When a chat ends on an unanswered user message (for example a branch at a user message), pressing **Send** or Enter with the empty composer resends that question via `{"retry": true}` instead of appending another user message — the placeholder says "Send to answer the last question, or type a follow-up…" — while typing a follow-up appends it as usual. The Send button is disabled with an explicit grey look (not a faded blue) when there is nothing to send — empty input and no trailing user question — and only becomes the blue primary button when the box has text or an unanswered question can be resent; it updates on every input and whenever the chat/run state changes. While a reply arrives the header shows a Generating marker and a caret follows the text. Reasoning appears in a collapsible block above the answer: open while it streams and while it is all that has arrived, folded once the answer starts, and from then on left as the reader sets it (a click while the answer is still arriving stays). The list follows the bottom while a reply streams only when the reader is already there; scrolling up holds the view still, and a floating ↓ returns to the newest message. The conversation column uses the full width of the chat area (only the message area's 16 px side padding, 10 px on narrow screens) while the settings panel is open; with the panel hidden it is capped at 92% and centered, leaving a modest margin on each side instead of touching the edges or returning to the old 860 px cap. The user bubble stays capped at 80%. Composer with Enter to send and Shift+Enter for a new line; Send and Stop.
- **Right panel** — the session's profile, model (a combobox: text field plus the list fetched from the provider; clicking the field selects its current name so typing replaces it), system prompt, temperature (a slider with an Auto checkbox), thinking level (Default, None, Minimal, Low, Medium, High, Xhigh, Max). Its hidden/shown state (set by ⚙ or the panel's ×) is remembered in browser `localStorage` (`chatclient.panelClosed`) and restored on refresh; on a narrow window the drawer still starts closed without overwriting that saved choice.

  Fetching models also reads each model's `capabilities.reasoning.effort` and offers only the levels that model reports; a provider that reports nothing gets all seven, and a level already saved on the chat is never hidden.

  Each profile keeps its own saved list. Switching the profile in the panel switches the list with it, and a slow answer for a profile the user has already left is discarded rather than applied to the new one.
- **Settings dialog** — manage profiles and choose the active one. It is a column with a fixed header: only the profile list scrolls (the form scrolls internally if the window is too short); a click outside, Escape, or × closes it. The profile form is hidden until **Add profile** or **Edit** is clicked (Cancel or saving hides it), keeping the dialog compact; the empty list says "No profiles yet." Errors appear in a red notice at the top of the dialog outside the scrolling list and form, so they stay visible without scrolling.
- **Destructive actions** — deleting a chat, selected chats, a group or a profile opens a compact in-app confirmation card (title, message, Cancel, red Delete) instead of the browser's default dialog. Cancel has focus, and Escape or a backdrop click cancels.

## Testing

`pytest` with a fake upstream (`httpx` mock transport):

- token streaming and saving of the assistant message;
- reasoning text streamed as its own event and saved with the reply;
- Stop mid-stream saves a partial reply;
- a 401 from the provider produces an error event and saves no assistant message;
- two chats streaming at the same time against a real server;
- session store round-trips and corrupt-file handling.

The UI logic is exercised during development with jsdom scripts driving the real page (streaming, Stop, model picker, temperature, background replies); layout is checked by eye in a browser.

## Out of scope for v1

Editing, regenerating or deleting individual messages; attachments; tool calls; multiple users; cloud sync.
