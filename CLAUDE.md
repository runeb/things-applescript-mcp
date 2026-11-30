# CLAUDE.md

Guidance for agents working on things-applescript-mcp: a local MCP server for Things 3 that talks to Things only through `osascript`.

## Hard rules

- **AppleScript/JXA only.** Never read the Things SQLite database or use the `things:///` URL scheme. The whole point of this server is that it needs only Automation permission, not Full Disk Access.
- **User values go in as argv, never into script text.** Every script in `server.py` is a fixed string. JXA scripts take one JSON argument (`_run`); AppleScript takes positional arguments (`_run_applescript`). Both pass arguments after `--`. Don't build scripts with f-strings or concatenation.
- **Test every change against the real Things app** with `scripts/live_test.py` (see Testing). Unit tests can't tell you how Things behaves; most bugs in this project were Things quirks found only by live runs.
- **Keep the user's data private.** Never commit or print their to-dos, project, area or tag names, local paths, config files or tokens. Test output must stay free of them too (the harness redacts failure details for this reason).
- **Git:** work on a feature branch off `main`; don't push unless asked.

## Layout

- `src/things_applescript_mcp/server.py` – the whole server: JXA/AppleScript sources as string constants, the osascript runner, and the MCP tools. Entry point `main()`, exposed as the `things-applescript-mcp` console script.
- `scripts/live_test.py` – end-to-end tests over a real MCP stdio session against the real Things app.
- `server.json` – MCP Registry metadata. `README.md` – user docs; it's also the PyPI description and must keep the `mcp-name` comment (see Releasing).

## Commands

```sh
uv sync                                   # set up .venv
uv run things-applescript-mcp             # run the stdio server
uv run python scripts/live_test.py        # live tests (changes real Things data, cleans up)
uv build && uvx twine check dist/*        # build and check the package
```

Requires macOS, Things 3 and uv. The first osascript call from a new host app triggers the macOS Automation prompt.

## Code conventions

- **Tools that act on one to-do take `id`.** Every parameter gets a `Field(description=...)` stating accepted values, and every docstring has a `Parameters:` line, so clients never guess. Read-only tools get the `READ_ONLY` annotation; `delete_todo` is `DESTRUCTIVE`.
- **Validate everything before writing.** Parse dates and `when` in Python; resolve destinations and tags in JXA before the first write. A bad argument must leave the to-do untouched.
- **Errors:** raise `ToolError` with a message a person can act on. In JXA, call `fail(msg)` for expected errors; it sets `errorNumber = "user"` so `_explain` passes the message through unchanged. `_explain` maps macOS error codes (-1743 permission, -600 not running, -1712 timeout) to fixes.
- **Bulk reads:** fetch one property for a whole collection per Apple event (`coll.name()`, `coll.id()`, ...), never loop over to-dos with per-item calls. `readRows` does this; reuse it.
- **mcp SDK v2:** the server class is `MCPServer` (FastMCP was renamed). A tool returning a list is wrapped as `{"result": [...]}` in structured content.

## Things scripting quirks (verified by live runs)

Learned the hard way; check here before assuming Things behaves sensibly.

- **Use the bundle id** `com.culturedcode.ThingsMac`, and built-in list **ids** (`TMInboxListSource`, `TMTodayListSource`, `TMCalendarListSource` = Upcoming, `TMNextListSource` = Anytime, `TMSomedayListSource`, `TMLogbookListSource`, `TMTrashListSource`, `tomorrow`). List names are localized.
- **Moving to a list:** JXA `move` always fails with -1700, so moves go through AppleScript `move to do id X to list id Y`. Moving into Tomorrow fails with error 301. `move ... to project` also fails with 301: set the to-do's `project` property instead (works in JXA too).
- **Creating:** push a new `t.ToDo({...})` onto `t.toDos`; it lands in the Inbox, then schedule or move it. Pushing onto a specific list's `toDos` fails with -1728 (and still creates the to-do in the Inbox).
- **Scheduling:** `t.schedule(todo, {for: date})` works in JXA. Today's date → Today; a future date → Upcoming; a past date → Today but keeps the old start date (so the server rejects past dates). `activation date` is read-only; `schedule` is the only way to set it. Moving to Anytime/Someday clears it.
- **No This Evening.** Nothing in the scripting dictionary can set or read it. Return an error; don't fake it.
- **Deadlines:** set `todo.dueDate = new Date(y, m-1, d)`. Clear with `t.delete(todo.dueDate)`; assigning `null` or AppleScript `missing value` fails. **Never assign `undefined`**: JXA turns it into 1904-01-01.
- **Tags:** `tagNames` is a `", "`-separated string; matching is case-insensitive. Setting a tag that doesn't exist silently creates it, so the server rejects unknown tags.
- **Which to-dos are where:** `t.toDos` holds only open, non-trashed to-dos. A logged to-do can be read through `t.toDos.byId` but not deleted or changed through it; address it via the Logbook (or Trash) list collection. `getTodo` handles this.
- **Projects are to-dos in the scripting model:** `t.toDos.byId(projectId)` resolves, so `getTodo` rejects project ids (otherwise `complete_todo` could complete a whole project). List collections never contain projects. `t.projects` includes completed projects; filter on `status`.
- **Project to-dos** keep their project when moved to Today/Anytime/Someday or scheduled; moving to Inbox removes it. A project's Someday to-dos aren't in the Someday list at all, so their `list` is `null`.
- **Completed to-dos linger in Today** until Things logs them (often within seconds), so filter on `status`.
- Bulk `coll.class()` fails with -1728; don't use it.
- `osascript -e ... -- args` passes args literally, even ones like `-e`. With a script **file**, `--` is passed through as an argument, so don't add it there.
- The hidden `_private_experimental_ json` properties exist in the dictionary; don't depend on them.

## Testing

`scripts/live_test.py` drives every tool through a real MCP session and checks the results in Things. It:

- creates to-dos titled exactly `MCP TEST`, a project `MCP TEST project` and tags `MCP TEST tag A/B`, and trashes or deletes them all at the end (and checks nothing was left);
- never empties the Trash, force-logs completed items (`logCompletedNow`), or touches the user's own items or tags;
- redacts failure output: no user tags, project/area lists or search hits other than its own to-dos;
- exits non-zero on any failure.

Add a check to it for every behaviour you add or change. If you probe Things by hand with `osascript`, use `MCP TEST` items and trash them afterwards. To test the packaged build: `SERVER_CMD="uvx --no-cache --from $PWD/dist/<wheel>.whl things-applescript-mcp" uv run python scripts/live_test.py`.

## Releasing (PyPI + MCP Registry)

Published as `things-applescript-mcp` on PyPI and `io.github.runeb/things-applescript-mcp` on the official MCP Registry (registry.modelcontextprotocol.io, still in preview).

1. Bump the version in `pyproject.toml` and in **both** `version` fields of `server.json`.
2. `rm -rf dist && uv build && uvx twine check dist/*`, then run the live tests against the wheel (above).
3. Merge to `main`, tag `vX.Y.Z`, push both.
4. **The owner publishes to PyPI** in their own terminal: `read -s UV_PUBLISH_TOKEN && export UV_PUBLISH_TOKEN && uv publish`. Never ask for a PyPI token in chat or put one in a command line.
5. `mcp-publisher validate` then `mcp-publisher publish` (Homebrew `mcp-publisher`; login is `mcp-publisher login github`, a device flow the owner completes). The PyPI release must exist first.
6. Verify: `curl "https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.runeb/things-applescript-mcp"`.

Registry requirements: the README published to PyPI must contain `<!-- mcp-name: io.github.runeb/things-applescript-mcp -->` (that's how ownership is verified, so it has to be in the uploaded version), and `server.json`'s `description` is limited to 100 characters. PyPI versions are immutable: a mistake means a new version.
