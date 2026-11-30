"""Minimal Things 3 MCP server that talks to Things only through osascript (JXA + AppleScript).

It never reads the Things SQLite database, so it needs no Full Disk Access,
only Automation permission to control Things3.

User-supplied values are never interpolated into script text: every script is
a fixed string. JXA scripts get their arguments as one JSON-encoded argv entry;
AppleScript scripts get positional argv entries after "--".

JXA is used for bulk reads and most writes. Moving a to-do between lists is
done in AppleScript, because JXA's `move` fails against Things with -1700.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import date
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

mcp = MCPServer("things-applescript-mcp")

# Built-in list ids are stable regardless of the UI language.
READABLE_LISTS = {
    "Inbox": "TMInboxListSource",
    "Today": "TMTodayListSource",
    "Anytime": "TMNextListSource",
    "Upcoming": "TMCalendarListSource",
    "Someday": "TMSomedayListSource",
}
OSASCRIPT_TIMEOUT_S = 90

# ---------------------------------------------------------------------------
# JXA plumbing
# ---------------------------------------------------------------------------

# Shared prelude. `main(things, args)` is defined by each tool script.
_PRELUDE = r"""
function run(argv) {
  let args;
  try {
    args = JSON.parse(argv[0]);
  } catch (e) {
    return JSON.stringify({ok: false, error: "Invalid arguments: " + e.message, code: null});
  }
  try {
    const things = Application("com.culturedcode.ThingsMac");
    return JSON.stringify({ok: true, result: main(things, args)});
  } catch (e) {
    return JSON.stringify({
      ok: false,
      error: String((e && e.message) || e),
      code: (e && e.errorNumber !== undefined) ? e.errorNumber : null,
    });
  }
}

function fail(msg) { const e = new Error(msg); e.errorNumber = "user"; throw e; }

function ymd(d) {
  if (!d) return null;
  const p = (n) => String(n).padStart(2, "0");
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
}

function getTodo(t, id) {
  const todo = t.toDos.byId(id);
  let name;
  try { name = todo.name(); } catch (e) {
    if (e.errorNumber === -1743) throw e;
    fail("No to-do found with id " + JSON.stringify(id));
  }
  return {todo: todo, name: name};
}

// Case-insensitive, whitespace-trimmed project lookup. Returns a project reference.
function findProject(t, name) {
  const wanted = name.trim().toLowerCase();
  const names = t.projects.name();
  const ids = t.projects.id();
  const hits = [];
  for (let i = 0; i < names.length; i++) {
    if (names[i].trim().toLowerCase() === wanted) hits.push(i);
  }
  if (hits.length === 0) {
    fail("No list or project named " + JSON.stringify(name) +
         ". Built-in destinations: Inbox, Today, Anytime, Someday.");
  }
  if (hits.length > 1) {
    fail("More than one project is named " + JSON.stringify(name) + " (ids: " +
         hits.map((i) => ids[i]).join(", ") + "). Rename one in Things to disambiguate.");
  }
  return t.projects.byId(ids[hits[0]]);
}

const BUILTIN_DESTINATIONS = {
  inbox: {name: "Inbox", id: "TMInboxListSource"},
  today: {name: "Today", id: "TMTodayListSource"},
  anytime: {name: "Anytime", id: "TMNextListSource"},
  someday: {name: "Someday", id: "TMSomedayListSource"},
};

// -> {kind: "list"|"project", id, name}
function resolveDestination(t, dest) {
  const key = dest.trim().toLowerCase();
  if (key === "upcoming") {
    fail("Things can't put a to-do in Upcoming without a start date. " +
         "Use Today, Anytime or Someday, or set a date in Things.");
  }
  const b = BUILTIN_DESTINATIONS[key];
  if (b) return {kind: "list", id: b.id, name: b.name};
  const p = findProject(t, dest);
  return {kind: "project", id: p.id(), name: p.name()};
}
"""

_LIST_TODOS = r"""
function main(t, a) {
  const td = t.lists.byId(a.listId).toDos;
  const ids = td.id();
  if (ids.length === 0) return [];

  const cols = {
    name: td.name(),
    notes: td.notes(),
    due: td.dueDate(),
    start: td.activationDate(),
    tags: td.tagNames(),
    projectId: td.project.id(),
    projectName: td.project.name(),
    areaName: td.area.name(),
    status: td.status(),
  };
  for (const k in cols) {
    if (cols[k].length !== ids.length) fail("The list changed while it was being read. Try again.");
  }

  // To-dos inside a project have no area of their own; inherit the project's.
  const projectArea = {};
  const pIds = t.projects.id();
  if (pIds.length) {
    const pAreas = t.projects.area.name();
    for (let i = 0; i < pIds.length; i++) projectArea[pIds[i]] = pAreas[i];
  }

  const out = [];
  for (let i = 0; i < ids.length; i++) {
    // Completed/canceled items linger in Today until Things logs them; skip them.
    if (cols.status[i] !== "open") continue;
    const pid = cols.projectId[i];
    out.push({
      id: ids[i],
      title: cols.name[i],
      notes: cols.notes[i] || "",
      deadline: ymd(cols.due[i]),
      start_date: ymd(cols.start[i]),
      tags: cols.tags[i] ? cols.tags[i].split(", ").filter((s) => s.length) : [],
      project: cols.projectName[i] || null,
      area: cols.areaName[i] || (pid ? projectArea[pid] || null : null),
    });
  }
  return out;
}
"""

_RESOLVE_MOVE = r"""
function main(t, a) {
  const {name} = getTodo(t, a.id);
  return {title: name, destination: resolveDestination(t, a.destination)};
}
"""

# AppleScript: argv = {todo id, "list" | "project", destination id}
_APPLESCRIPT_MOVE = r"""
on run argv
  set todoId to item 1 of argv
  set destKind to item 2 of argv
  set destId to item 3 of argv
  tell application id "com.culturedcode.ThingsMac"
    set theTodo to to do id todoId
    if destKind is "list" then
      move theTodo to list id destId
    else if destKind is "project" then
      set project of theTodo to project id destId
    else
      error "Unknown destination kind: " & destKind
    end if
  end tell
  return "ok"
end run
"""

_COMPLETE_TODO = r"""
function main(t, a) {
  const {todo, name} = getTodo(t, a.id);
  todo.status = "completed";
  return {id: a.id, title: name, status: todo.status()};
}
"""

_DELETE_TODO = r"""
function main(t, a) {
  const {todo, name} = getTodo(t, a.id);
  t.delete(todo);
  return {id: a.id, title: name, moved_to: "Trash"};
}
"""

_ADD_TODO = r"""
function main(t, a) {
  const props = {name: a.title};
  if (a.notes) props.notes = a.notes;
  if (a.deadline) {
    const [y, m, d] = a.deadline.split("-").map(Number);
    props.dueDate = new Date(y, m - 1, d);
  }

  // Resolve first so a bad destination creates nothing.
  const dest = resolveDestination(t, a.list);
  const todo = t.ToDo(props);
  t.toDos.push(todo);  // new to-dos land in the Inbox; the caller moves it if needed
  return {
    id: todo.id(),
    title: todo.name(),
    deadline: ymd(todo.dueDate()),
    destination: dest,
  };
}
"""


def _explain(message: str, code: Any) -> str:
    """Turn an osascript/JXA error into something a person can act on."""
    msg = (message or "").strip()
    if code == -1743 or "Not authorized to send Apple events" in msg or "-1743" in msg:
        return (
            "Automation permission for Things is missing. Open System Settings > "
            "Privacy & Security > Automation, find the app running this MCP server "
            "(e.g. Claude), and turn on 'Things3'. If it isn't listed, call a tool again "
            "and accept the macOS prompt."
        )
    if code == -600 or "-600" in msg:
        return "Things 3 isn't running and couldn't be launched. Open Things and try again."
    if "Application can't be found" in msg or code == -2700 and "Things3" in msg:
        return "Things 3 doesn't appear to be installed (no app named 'Things3')."
    if code == -1712 or "timed out" in msg.lower():
        return "Things didn't respond in time. It may be busy or showing a dialog; try again."
    if code == "user":
        return msg
    return f"Things/AppleScript error: {msg}" + (f" (code {code})" if code is not None else "")


def _osascript(argv: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", *argv],
            capture_output=True,
            text=True,
            timeout=OSASCRIPT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise ToolError(
            f"osascript timed out after {OSASCRIPT_TIMEOUT_S}s. macOS may be waiting for you "
            "to answer an Automation permission prompt, or Things is unresponsive."
        )
    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        m = re.search(r"\((-?\d+)\)\s*$", stderr)
        # Strip "<script>:12:34: execution error: " noise.
        stderr = re.sub(r"^.*?execution error:\s*", "", stderr)
        raise ToolError(_explain(stderr, int(m.group(1)) if m else None))
    return proc.stdout


def _run(script: str, args: dict[str, Any]) -> Any:
    """Run a JXA script. Arguments go in as one JSON argv entry after "--"."""
    stdout = _osascript(["-l", "JavaScript", "-e", _PRELUDE + script, "--", json.dumps(args)])
    try:
        out = json.loads(stdout)
    except json.JSONDecodeError:
        raise ToolError(f"Unexpected osascript output: {stdout[:500]!r}")
    if not out.get("ok"):
        raise ToolError(_explain(out.get("error", ""), out.get("code")))
    return out["result"]


def _run_applescript(script: str, *args: str) -> str:
    """Run an AppleScript with positional argv entries after "--"."""
    return _osascript(["-l", "AppleScript", "-e", script, "--", *args]).strip()


def _move(todo_id: str, dest: dict[str, str]) -> None:
    _run_applescript(_APPLESCRIPT_MOVE, todo_id, dest["kind"], dest["id"])


def _require(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{field} must be a non-empty string.")
    return value


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def list_todos(list_name: str) -> list[dict[str, Any]]:
    """List open to-dos in a Things list.

    list_name: one of Inbox, Today, Anytime, Upcoming, Someday.
    Returns id, title, notes, deadline, start_date (YYYY-MM-DD or null), tags, project, area.
    """
    match = next((n for n in READABLE_LISTS if n.lower() == (list_name or "").strip().lower()), None)
    if not match:
        raise ToolError(f"list_name must be one of: {', '.join(READABLE_LISTS)}.")
    return _run(_LIST_TODOS, {"listId": READABLE_LISTS[match]})


@mcp.tool()
def move_todo(id: str, destination: str) -> dict[str, Any]:
    """Move a to-do to a built-in list (Inbox, Today, Anytime, Someday) or to a project by name.

    Project names match case-insensitively. As in Things itself, moving to Inbox takes the
    to-do out of its project, while Today/Anytime/Someday keep it in its project.
    """
    info = _run(_RESOLVE_MOVE, {"id": _require(id, "id"), "destination": _require(destination, "destination")})
    dest = info["destination"]
    _move(id, dest)
    return {"id": id, "title": info["title"], "destination": dest["name"], "destination_type": dest["kind"]}


@mcp.tool()
def complete_todo(id: str) -> dict[str, Any]:
    """Mark a to-do as completed."""
    return _run(_COMPLETE_TODO, {"id": _require(id, "id")})


@mcp.tool()
def delete_todo(id: str) -> dict[str, Any]:
    """Delete a to-do (moves it to the Things Trash)."""
    return _run(_DELETE_TODO, {"id": _require(id, "id")})


@mcp.tool()
def add_todo(
    title: str,
    notes: str | None = None,
    list_name: str = "Inbox",
    deadline: str | None = None,
) -> dict[str, Any]:
    """Create a to-do.

    list_name: Inbox (default), Today, Anytime, Someday, or a project name.
    deadline: optional, YYYY-MM-DD.
    """
    _require(title, "title")
    _require(list_name, "list_name")
    if deadline:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline):
            raise ToolError("deadline must be in YYYY-MM-DD format.")
        try:
            date.fromisoformat(deadline)
        except ValueError:
            raise ToolError(f"deadline {deadline!r} is not a valid date.")
    created = _run(
        _ADD_TODO,
        {"title": title, "notes": notes or "", "list": list_name, "deadline": deadline or None},
    )
    dest = created.pop("destination")
    if dest["id"] != READABLE_LISTS["Inbox"]:
        try:
            _move(created["id"], dest)
        except ToolError as e:
            # Don't leave a half-done to-do behind in the Inbox.
            try:
                _run(_DELETE_TODO, {"id": created["id"]})
            except ToolError:
                raise ToolError(f"{e} The new to-do {created['id']} was left in the Inbox.")
            raise
    created["list"] = dest["name"]
    return created


if __name__ == "__main__":
    mcp.run()
