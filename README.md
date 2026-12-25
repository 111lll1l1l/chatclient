# chatclient

A local BYOK (bring your own key) chat client for OpenAI-compatible LLM providers.
A small Python service serves the web UI, talks to the provider and stores every
session as one JSON file.

## Requirements

- [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 or newer and the dependencies for you)

## Run

```powershell
uv run chatclient
```

Then open <http://127.0.0.1:8001>.

Options:

```powershell
uv run chatclient --port 9000 --data-dir D:\some\folder
```

| Option | Default | Meaning |
|---|---|---|
| `--host` | `127.0.0.1` | Bind address. Keep the default: the service has no login. |
| `--port` | `8001` | Port to listen on. |
| `--data-dir` | `./data`, or `$CHATCLIENT_DATA_DIR` | Where config and sessions are stored. |

If `uv run` fails with "Access denied" or "Permission denied" for its cache folder (some locked-down environments), point the cache into the project:

```powershell
$env:UV_CACHE_DIR = "$PWD\.uv\cache"
$env:UV_PYTHON_INSTALL_DIR = "$PWD\.uv\python"
uv run chatclient
```

## First run

Open **Settings**, add a profile and save it:

| Field | Example |
|---|---|
| Name | `DeepSeek` |
| Base URL | `https://api.deepseek.com/v1` |
| API key | `sk-...` |
| Default model | `deepseek-chat` |

The base URL must include `/v1` when the provider requires it. Local providers
such as Ollama (`http://localhost:11434/v1`) work without an API key.

The Settings dialog keeps its title and close button in place while the profile
list scrolls. The profile form is hidden by default so the dialog stays compact;
**Add profile** opens it blank and **Edit** opens it filled in, while **Cancel**
(or saving) hides it again. The form scrolls on its own when the window is too
short. Click outside the dialog, press Escape, or use its **×** to close it.
Errors (such as a Base URL without `http://` or `https://`) show in a red notice
at the top of the dialog, above the list and form, so they are always visible
without scrolling.

Deleting a chat, a group of chats, or a provider profile uses an in-app
confirmation card rather than the browser's default `confirm` box: Cancel is
focused first, Delete is red, and Escape or clicking the backdrop cancels.

A profile can send **custom headers** with every request. In *Settings*, add a
name/value row; a value may contain `{session_id}`, which becomes that chat's
session id. Nothing is sent for other profiles.

For an [OpenCode Go](https://opencode.ai/docs/console/go/) profile that service
requires a stable session id per conversation, so add one header:

| Name | Value |
|---|---|
| `x-opencode-session` | `{session_id}` |

Headers are stored in plain text in `config.json` and shown in Settings, so keep
secrets in the **API key** field, not in a header.

To pick a model from what the provider offers, use **Fetch** in *Session
settings*. It loads the provider's model list into a dropdown under the model
field; click or arrow-key to choose, or keep typing a name of your own. Clicking
the model field selects its current name, so typing replaces it directly.

**Thinking level** in *Session settings* is sent as `reasoning_effort`: **None**,
**Minimal**, **Low**, **Medium**, **High**, **Xhigh** or **Max**, for providers
and models that support it — OpenAI's o-series and GPT-5, and gateways that pass
it through. It defaults to **Default**, which sends nothing and lets the provider
decide.

**Fetch** under Model reads each model's `capabilities.reasoning.effort` from the
provider's model list and then offers only the levels that model reports (all of
them when the provider says nothing). A level already saved on the chat stays
selectable even if the model does not list it.

Each chat row has a single **⋯** button (shown on hover, always on touch) that
opens its actions menu:

- **Rename** edits the title inline; Enter saves, Escape cancels. A rename does
  not change the chat's update time, so the list does not reorder. (You can also
  double-click the title of the open chat.)
- **Duplicate** creates a copy with the same settings, messages, title and
  timestamps and opens it; the original is left as it was. Only the id differs,
  so the two rows look alike in the list.
- **Move to group ▸** opens a submenu beside the menu — to the right, flipping
  left when there is no room — with **No group**, every group and
  **New group…**, the current group marked. It opens on hover or click, and
  folds again when the pointer leaves it or its trigger (below or to the sides),
  moves to another main action, or the menu closes; a short grace lets the
  pointer cross the small gap from **Move to group** into the submenu.
  **Delete** (shown in red) removes the chat after a confirmation.

The row menu is a compact 176 px wide. It is right-aligned with its **⋯** button
and opens directly below the row (or directly above it when there is no room
below), staying inside the sidebar.

You can also drag a chat row onto a group section (or onto **Ungrouped**) to move
it; the target highlights while you drag.

Every saved message in an open chat gets a **Branch** button on hover (always
shown on touch). It creates and opens a new session with the same title,
settings and group, containing the conversation up to and including that
message; the original is untouched. The copy keeps the source's creation time
and takes the chosen message's time as its update time, so it shows that
earlier time in the list; copied messages keep their own timestamps. Branching
at an assistant message keeps that answer. Branching at a user message leaves
that question unanswered at the end of the copy: press **Send** (or Enter) with
the empty box to ask it again without adding a second user message — the input
placeholder says so — or type a follow-up to append one. Any chat that ends on
an unanswered user message behaves the same way. The **Send** button is grey and
disabled while there is nothing to send, and turns blue as soon as there is text
in the box or an unanswered question it can resend.

Chats can be organised into **groups** (folders):

- **New group** in the sidebar footer creates one; Enter saves, Escape cancels.
- Click a group's header to fold or unfold it; the folded state is remembered in
  the browser. The **▾/▸** icon in the sidebar header folds or unfolds every
  group at once (including Ungrouped). Creating, duplicating or opening a chat
  (search results included) unfolds the section it lives in and scrolls the
  list so its row is in view; other folded sections stay folded. A refresh
  returns to the chat you had open (remembered per tab, so another tab opening
  a different chat does not move this one; if the chat was deleted, the newest
  chat opens), unfolding its section and scrolling to its row. Clearing a
  search scrolls the open chat's row into view again.
- A group's header holds the fold arrow, its name and count, then **✎** and
  **×** (hidden until the header is hovered or focused, taking no space while
  hidden so the name gets its full width; always shown on touch), and at the
  far right a compact round blue **+** button (tooltip and screen-reader name:
  "New chat in this group"). The flex row lets a long name truncate with an
  ellipsis (full name on hover) so it never collides with the controls, and the
  count keeps a clear gap before them. The **+** starts a new chat directly in
  that group (even when the group is folded, in which case it unfolds); **✎**
  renames the group; **×** deletes it — deleting it leaves its chats ungrouped.
- An empty group says "No chats yet"; with no chats and no groups at all, the
  sidebar offers a **New chat** button.
- The **⇅** button in the sidebar footer toggles the group order: your manual
  order (default) or by the update time of each group's latest chat, newest
  first. In manual order, drag a group's header to move it above or below
  another group (or onto **Ungrouped** to put it last); the order is saved on
  the server. Empty groups go last when activity-sorted, and **Ungrouped**
  stays at the bottom; the sort choice is remembered in the browser.
- Chats outside any group appear under **Ungrouped**, which folds and unfolds
  like a group (and remembers it in the browser too).
- Drag the sidebar's right edge to resize it (200–420 px, remembered in the
  browser); double-click the edge to reset it to 260 px. **New chat** stays on
  one line: below 250 px the header tightens its paddings and icons so the
  title, icon buttons and **New chat** still fit on the row.

**Search** sits at the top of the sidebar (or press <kbd>Ctrl</kbd>+<kbd>K</kbd>).
It looks through every chat's title and messages, case-insensitively, and shows
the matching chats with highlighted snippets: the role next to each snippet, and
a count of matching messages (or `title` when only the name matched). Clicking a
result opens that chat; the **×** in the box or **Escape** clears the search and
brings the groups back.

The checkbox icon in the sidebar header turns the chat list into a multi-select:
rows get tick boxes and clicking one ticks it instead of opening it (search
results too). Ticked rows are tinted blue; the open chat keeps its accent bar,
so the two never look alike. The bar above the footer shows how many are
selected and offers **Move to…** — a group, **No group**, or **New group…**
(which creates it and puts every selected chat there) — and **Delete**.
**Cancel** or the header icon (which becomes a check) leaves select mode.

**New chat** starts from the chat you are looking at: the same provider, model,
system prompt, temperature and thinking level, with an empty conversation. With
no chat open it uses the active profile and its default model.

## Where the data lives

```
data/
  config.json            provider profiles and API keys
  groups.json            chat groups and which chat is in which
  models/<profile>.json  the last model list each provider reported
  sessions/<id>.json     one file per session
```

All are plain, indented JSON, safe to read, back up or edit by hand.

The model list of each profile is saved the first time it is fetched and reused
after that: opening a chat fills the model picker and the thinking levels
without asking the provider. **Fetch** refreshes the saved list; if the provider
cannot be reached, the saved list is used and the error is shown.

A session file looks like this:

```json
{
  "id": "6f1c2b7e0d9a4c3f8b5a1e2d3c4b5a6f",
  "title": "Explain SSE",
  "created_at": "2026-12-10T14:20:00+08:00",
  "updated_at": "2026-12-10T14:23:11+08:00",
  "profile_id": "deepseek",
  "model": "deepseek-chat",
  "system_prompt": "",
  "temperature": null,
  "reasoning_effort": null,
  "messages": [
    {"role": "user", "content": "Explain SSE", "created_at": "2026-12-10T14:20:00+08:00", "model": null},
    {"role": "assistant", "content": "Server-Sent Events ...", "created_at": "2026-12-10T14:23:11+08:00", "model": "deepseek-chat", "reasoning": "First the browser opens a connection ..."}
  ]
}
```

- `model` at the top is the model used for the **next** reply.
- `updated_at` moves when the conversation changes or a setting actually
  changes. Renaming a chat, or a settings save that sends back the values it
  already has (for example typing and deleting a character in the system
  prompt), leaves it — and the chat's place in the list — alone.
- `model` on an assistant message records which model produced **that** reply.
- `reasoning` on an assistant message is the thinking text the provider streamed
  with that reply (DeepSeek's `reasoning_content`, or `reasoning` on some
  gateways), or `null` when there was none. The UI shows it in a collapsible
  block above the answer.
- `profile_id` points at a profile in `config.json`, so the API key is stored once
  and never inside a session file.
- `temperature` is `null` for **auto**: no `temperature` is sent, so the provider
  uses its own default. A number from 0 to 2 sends that value. New chats start
  on auto; untick **Auto** in *Session settings* to choose a number.
- `reasoning_effort` is `null` by default (nothing sent), or one of `"none"`,
  `"minimal"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`, sent as
  `reasoning_effort` with each chat request. Sessions saved by an older version
  with `"off"` are read as `"none"`.

A reply keeps arriving while you look at another chat: the sidebar marks it
**generating**, and opening it again shows the answer, complete or still
growing. Press **Stop** in that chat to end it early and keep what arrived.

While a reply streams, the list follows the bottom only if you are already
there. Scroll up and it stays where you put it; scroll back down and it follows
again. A floating **↓** jumps back to the newest message whenever you are not at
the bottom.

While a reply is being generated, the header shows a **Generating** marker and a
blinking caret follows the text as it arrives.

Switching chats never interrupts a reply: it keeps arriving in the background.
If a provider ends a stream early, the partial reply is kept and an error banner
says so, rather than presenting the fragment as a finished answer.

Every message has a **Copy** button on hover: the answer copies its Markdown
source, the question its text, and a reply still streaming copies what has
arrived so far. Code blocks show their language and have a copy button too. The
model name chip beside **Assistant** is a copy button of its own: click it (or
press Enter on it) to copy the model name, with a brief **Copied** label before
the name returns.

Formulas are rendered with KaTeX from `$…$`, `$$…$$`, `\(…\)` and `\[…\]`
delimiters; code blocks are left as written. The Reasoning block opens while the
model thinks and folds once the answer starts — click it at any time, including
while the answer is still arriving, and it stays the way you set it.

Chat settings (the right panel) stay hidden or shown the way you left them: the
choice is remembered by the browser and restored on refresh. With the panel
hidden the conversation keeps a small margin (about 4%) on each side instead of
touching the edges or shrinking to a narrow centered column.

On a narrow window the chat list and chat settings become drawers: **☰** opens
the list, **⚙** opens settings, and **×** closes either. The open list dims the
chat behind it — pick a chat, press its **×**, or tap outside to put it away.

## Security notes

- The API key is stored in plain text in `data/config.json` and is never sent to
  the browser; the API reports only whether a key is set.
- Custom headers are ordinary settings: they are stored in plain text and sent
  to the browser so they can be edited. Put credentials in the API key field.
- The service binds `127.0.0.1` and has no authentication. Do not expose it to a
  network.

## Development

```powershell
uv run pytest
```

The design is in [docs/plans/2026-12-10-byok-chat-client-design.md](docs/plans/2026-12-10-byok-chat-client-design.md).
