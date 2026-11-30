# things-applescript-mcp

A small local [MCP](https://modelcontextprotocol.io) server for [Things 3](https://culturedcode.com/things/) that talks to Things only through `osascript` (JXA and AppleScript).

It never reads the Things SQLite database, so it doesn't need Full Disk Access. It needs only **Automation** permission to control Things3.

> This is an unofficial project. It isn't made, endorsed or supported by Cultured Code. Things is a trademark of Cultured Code GmbH & Co. KG.

## Tools

| Tool | Arguments | What it does |
| --- | --- | --- |
| `list_todos` | `list_name`: `Inbox`, `Today`, `Anytime`, `Upcoming` or `Someday` | Returns open to-dos with `id`, `title`, `notes`, `deadline`, `start_date`, `tags`, `project`, `area` |
| `move_todo` | `id`, `destination`: `Inbox`, `Today`, `Anytime`, `Someday` or a project name | Moves a to-do |
| `complete_todo` | `id` | Marks a to-do completed |
| `delete_todo` | `id` | Moves a to-do to the Things Trash |
| `add_todo` | `title`, `notes?`, `list_name` (default `Inbox`; also accepts a project name), `deadline?` as `YYYY-MM-DD` | Creates a to-do |

### How the tools behave

- **List and project names:** list names ignore case. Project names ignore case and leading or trailing spaces. If more than one project has the same name, the tool returns an error listing their ids.
- **Upcoming:** you can list it, but you can't move or add a to-do to it, because Things needs a start date for that.
- **Projects and lists:** moving a to-do to **Inbox** takes it out of its project. Moving it to **Today**, **Anytime** or **Someday** keeps it in its project. This is how Things itself works.
- **Open to-dos only:** `list_todos` skips completed and canceled to-dos. Things leaves them in Today until it logs them.
- **Area:** a to-do inside a project shows that project's area.
- **Dates:** `deadline` and `start_date` are local dates as `YYYY-MM-DD`, or `null`.

## Setup

Requires macOS, Things 3 and [uv](https://docs.astral.sh/uv/).

```sh
git clone <repo-url> ~/.mcp/things-applescript-mcp
cd ~/.mcp/things-applescript-mcp
uv sync
```

Add the server to `~/Library/Application Support/Claude/claude_desktop_config.json`, under `mcpServers`:

```json
"things": {
  "command": "/Users/<you>/.local/bin/uv",
  "args": ["--directory", "/Users/<you>/.mcp/things-applescript-mcp", "run", "server.py"]
}
```

Use absolute paths. Claude Desktop doesn't use your shell's `PATH`, and it doesn't expand `~`. Restart Claude afterwards.

### Automation permission

The first time a tool runs, macOS asks whether the app running the server (for example Claude) may control Things3. Allow it.

If you declined, or the tools return a permission error, open **System Settings → Privacy & Security → Automation**, find that app, and turn on **Things3**.

## Errors

Failures come back as MCP tool errors with a readable message, for example:

- Automation permission is missing (macOS error `-1743`), with steps to fix it
- Things isn't installed, isn't running, or didn't respond in time
- No to-do with that id, or no list or project with that name
- A deadline that isn't a valid `YYYY-MM-DD` date
- `osascript` timed out after 90 seconds, often because a permission prompt is waiting for an answer

## How it works

- **No user data in script text.** Every script is a fixed string. JXA scripts get their arguments as a single JSON-encoded argv entry. AppleScript scripts get positional argv entries. Both are passed after `--`, so a value like `-e` can't be read as an `osascript` option.
- **Bulk reads.** `list_todos` fetches each property for the whole list in one Apple Event (`toDos.name()`, `toDos.id()` and so on) instead of looping over to-dos. Each call takes about 0.25s.
- **JXA and AppleScript.** JXA handles reads, creating, completing and deleting to-dos, and finding a destination. Moving a to-do to a list uses a small fixed AppleScript, because JXA's `move` command fails against Things with error `-1700`. Moving into a project sets the to-do's `project` property.
- **Adding to a list other than Inbox.** `add_todo` checks the destination first, creates the to-do in the Inbox, then moves it. If the move fails, it moves the new to-do to the Trash so nothing half-done is left in the Inbox.
- **Locale-independent lists.** Built-in lists are looked up by their internal ids (`TMInboxListSource`, `TMTodayListSource`, `TMNextListSource`, `TMCalendarListSource`, `TMSomedayListSource`), not by their names, which change with the UI language.

## Dependencies

`mcp` is pinned to `>=1.2,<2`. Version 2 of the Python SDK renamed `FastMCP` to `MCPServer`.

## License

[MIT](LICENSE)
