"""Minimal Things 3 MCP server that talks to Things only through osascript (JXA + AppleScript).

It never reads the Things SQLite database, so it needs no Full Disk Access,
only Automation permission to control Things3.

User-supplied values are never interpolated into script text: every script is
a fixed string. JXA scripts get their arguments as one JSON-encoded argv entry;
AppleScript scripts get positional argv entries after "--".

JXA is used for reads and most writes. Moving a to-do to a list is done in
AppleScript, because JXA's `move` fails against Things with -1700.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import date, timedelta
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

mcp = MCPServer("things-applescript-mcp")

# Built-in list ids are stable regardless of the UI language.
LIST_IDS = {
    "Inbox": "TMInboxListSource",
    "Today": "TMTodayListSource",
    "Upcoming": "TMCalendarListSource",
    "Anytime": "TMNextListSource",
    "Someday": "TMSomedayListSource",
    "Logbook": "TMLogbookListSource",
    "Trash": "TMTrashListSource",
}
READABLE_LISTS = ("Inbox", "Today", "Anytime", "Upcoming", "Someday")
OSASCRIPT_TIMEOUT_S = 90

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

# ---------------------------------------------------------------------------
# JXA plumbing
# ---------------------------------------------------------------------------

# Shared prelude. `main(things, args)` is defined by each tool script.
# Never assign `undefined` to a Things property: JXA turns it into 1904-01-01.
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

// "YYYY-MM-DD" (validated in Python) -> local midnight
function mkDate(s) {
  const [y, m, d] = s.split("-").map(Number);
  return new Date(y, m - 1, d);
}

function splitTags(s) { return s ? s.split(", ").filter((x) => x.length) : []; }

// Search order: the first list a to-do appears in is the one reported.
const LISTS = [
  ["Inbox", "TMInboxListSource"],
  ["Today", "TMTodayListSource"],
  ["Upcoming", "TMCalendarListSource"],
  ["Anytime", "TMNextListSource"],
  ["Someday", "TMSomedayListSource"],
  ["Logbook", "TMLogbookListSource"],
  ["Trash", "TMTrashListSource"],
];

// Returns a reference that works for reads and writes. `t.toDos` only holds open to-dos;
// a logged or trashed to-do can be read through it but not changed or deleted, so those
// are addressed through the Logbook or Trash list instead.
function getTodo(t, id) {
  let todo = null;
  if (t.toDos.id().indexOf(id) !== -1) {
    todo = t.toDos.byId(id);
  } else {
    for (const lid of ["TMLogbookListSource", "TMTrashListSource"]) {
      const coll = t.lists.byId(lid).toDos;
      if (coll.id().indexOf(id) !== -1) { todo = coll.byId(id); break; }
    }
  }
  if (!todo) {
    // Projects are a kind of to-do in Things' scripting model; don't let a project id through.
    if (t.projects.id().indexOf(id) !== -1) {
      fail(JSON.stringify(id) + " is a project, not a to-do. This server only edits to-dos.");
    }
    fail("No to-do found with id " + JSON.stringify(id));
  }
  return {todo: todo, name: todo.name()};
}

// Case-insensitive, whitespace-trimmed project lookup. Returns a project reference.
function findProject(t, name) {
  const wanted = name.trim().toLowerCase();
  const names = t.projects.name();
  const ids = t.projects.id();
  const status = t.projects.status();
  const hits = [];
  for (let i = 0; i < names.length; i++) {
    if (status[i] === "open" && names[i].trim().toLowerCase() === wanted) hits.push(i);
  }
  if (hits.length === 0) {
    fail("No list or open project named " + JSON.stringify(name) +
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
    fail("A to-do can't be moved to Upcoming directly. " +
         "Use update_todo with when=YYYY-MM-DD (a future date) to schedule it.");
  }
  const b = BUILTIN_DESTINATIONS[key];
  if (b) return {kind: "list", id: b.id, name: b.name};
  const p = findProject(t, dest);
  return {kind: "project", id: p.id(), name: p.name()};
}

// Map requested tag names to existing tags (case-insensitive). Unknown tags are an error,
// because Things would silently create them.
function resolveTags(t, wanted) {
  const existing = t.tags.name();
  const byLower = {};
  existing.forEach((n) => { byLower[n.toLowerCase()] = n; });
  const out = [], unknown = [];
  wanted.forEach((w) => {
    const hit = byLower[w.trim().toLowerCase()];
    if (hit === undefined) unknown.push(w);
    else if (out.indexOf(hit) === -1) out.push(hit);
  });
  if (unknown.length) {
    fail("Unknown tag(s): " + unknown.map((u) => JSON.stringify(u)).join(", ") +
         ". Create them in Things first. Existing tags: " + existing.join(", "));
  }
  return out;
}

function projectAreas(t) {
  const map = {};
  const ids = t.projects.id();
  if (ids.length) {
    const areas = t.projects.area.name();
    for (let i = 0; i < ids.length; i++) map[ids[i]] = areas[i];
  }
  return map;
}

// Bulk-read every to-do in a collection: one Apple event per property, not per to-do.
function readRows(t, coll, pAreas) {
  const ids = coll.id();
  if (ids.length === 0) return [];
  const cols = {
    name: coll.name(),
    notes: coll.notes(),
    due: coll.dueDate(),
    start: coll.activationDate(),
    tags: coll.tagNames(),
    projectId: coll.project.id(),
    projectName: coll.project.name(),
    areaName: coll.area.name(),
    status: coll.status(),
  };
  for (const k in cols) {
    if (cols[k].length !== ids.length) fail("The list changed while it was being read. Try again.");
  }
  const rows = [];
  for (let i = 0; i < ids.length; i++) {
    const pid = cols.projectId[i];
    rows.push({
      id: ids[i],
      title: cols.name[i],
      notes: cols.notes[i] || "",
      deadline: ymd(cols.due[i]),
      start_date: ymd(cols.start[i]),
      tags: splitTags(cols.tags[i]),
      project: cols.projectName[i] || null,
      // To-dos inside a project have no area of their own; inherit the project's.
      area: cols.areaName[i] || (pid ? pAreas[pid] || null : null),
      status: cols.status[i],
    });
  }
  return rows;
}

function listNameFor(t, id) {
  for (const [name, lid] of LISTS) {
    if (t.lists.byId(lid).toDos.id().indexOf(id) !== -1) return name;
  }
  return null;
}

function readOne(t, id) {
  const {todo, name} = getTodo(t, id);
  const project = todo.project();
  const area = todo.area();
  let areaName = area ? area.name() : null;
  if (!areaName && project) {
    const pa = project.area();
    areaName = pa ? pa.name() : null;
  }
  return {
    id: id,
    title: name,
    notes: todo.notes() || "",
    deadline: ymd(todo.dueDate()),
    start_date: ymd(todo.activationDate()),
    tags: splitTags(todo.tagNames()),
    project: project ? project.name() : null,
    area: areaName,
    status: todo.status(),
    list: listNameFor(t, id),
  };
}

// Apply optional field changes to an existing to-do. Validates everything before writing.
function applyFields(t, todo, a) {
  const tags = a.tags != null ? resolveTags(t, a.tags) : null;
  if (a.title != null) todo.name = a.title;
  if (a.notes != null) todo.notes = a.notes;
  if (a.appendNotes != null) {
    const cur = todo.notes() || "";
    todo.notes = cur ? cur + "\n" + a.appendNotes : a.appendNotes;
  }
  if (a.deadline === "none") {
    if (todo.dueDate()) t.delete(todo.dueDate);
  } else if (a.deadline != null) {
    todo.dueDate = mkDate(a.deadline);
  }
  if (tags != null) todo.tagNames = tags.join(", ");
  if (a.schedule != null) t.schedule(todo, {for: mkDate(a.schedule)});
}
"""

_LIST_TODOS = r"""
function main(t, a) {
  const rows = readRows(t, t.lists.byId(a.listId).toDos, projectAreas(t));
  // Completed/canceled items linger in Today until Things logs them; skip them.
  return rows.filter((r) => r.status === "open").map((r) => { delete r.status; return r; });
}
"""

_GET_TODO = r"""
function main(t, a) { return readOne(t, a.id); }
"""

_SEARCH_TODOS = r"""
function norm(s) { return (s || "").normalize("NFC").toLowerCase(); }

function main(t, a) {
  const q = norm(a.query);
  const pAreas = projectAreas(t);
  const seen = {};
  const out = [];
  // Every open to-do is in one of the first five lists, except ones Things shows only
  // inside their project; the final pass over all to-dos catches those.
  const sources = LISTS.filter(([n]) => n !== "Trash" && (a.includeCompleted || n !== "Logbook"))
    .map(([n, id]) => [n, t.lists.byId(id).toDos]);
  sources.push([null, t.toDos]);

  for (const [listName, coll] of sources) {
    const ids = coll.id();
    if (!ids.length) continue;
    const names = coll.name(), notes = coll.notes();
    const hit = {};
    let any = false;
    for (let i = 0; i < ids.length; i++) {
      if (seen[ids[i]]) continue;
      if (norm(names[i]).indexOf(q) !== -1 || norm(notes[i]).indexOf(q) !== -1) { hit[ids[i]] = true; any = true; }
    }
    if (!any) continue;
    for (const r of readRows(t, coll, pAreas)) {
      if (!hit[r.id] || seen[r.id]) continue;
      seen[r.id] = true;
      if (!a.includeCompleted && r.status !== "open") continue;
      r.list = listName;
      out.push(r);
      if (out.length >= a.limit) return {results: out, truncated: true};
    }
  }
  return {results: out, truncated: false};
}
"""

_LIST_PROJECTS = r"""
function main(t, a) {
  const ids = t.projects.id();
  if (!ids.length) return [];
  const names = t.projects.name(), status = t.projects.status(), areas = t.projects.area.name();
  const out = [];
  for (let i = 0; i < ids.length; i++) {
    if (status[i] === "open") out.push({id: ids[i], title: names[i], area: areas[i] || null});
  }
  return out;
}
"""

_LIST_AREAS = r"""
function main(t, a) {
  const ids = t.areas.id(), names = t.areas.name();
  return ids.map((id, i) => ({id: id, title: names[i]}));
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

_UPDATE_TODO = r"""
function main(t, a) {
  const {todo} = getTodo(t, a.id);
  applyFields(t, todo, a);
  return true;
}
"""

_ADD_TODO = r"""
function main(t, a) {
  // Validate destination and tags before creating anything.
  const dest = resolveDestination(t, a.list);
  if (a.tags != null) resolveTags(t, a.tags);

  const props = {name: a.title};
  if (a.notes) props.notes = a.notes;
  const todo = t.ToDo(props);
  t.toDos.push(todo);  // new to-dos land in the Inbox
  const id = todo.id();
  const ref = t.toDos.byId(id);
  try {
    if (dest.kind === "project") ref.project = t.projects.byId(dest.id);
    applyFields(t, ref, {deadline: a.deadline, tags: a.tags, schedule: a.schedule});
  } catch (e) {
    t.delete(ref);
    throw e;
  }
  return {id: id, destination: dest};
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
    if "Application can't be found" in msg or (code == -2700 and "Things3" in msg):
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


def _parse_date(value: str, field: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ToolError(f"{field} must be YYYY-MM-DD, got {value!r}.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{field} {value!r} is not a valid date.")


def _parse_when(when: str) -> dict[str, str]:
    """-> {"schedule": "YYYY-MM-DD"} or {"list": list id}."""
    key = when.strip().lower()
    today = date.today()
    if key == "evening":
        raise ToolError(
            "when='evening' isn't supported: Things' AppleScript interface has no way to "
            "set This Evening. Use when='today', or move it to This Evening in Things."
        )
    if key == "today":
        return {"schedule": today.isoformat()}
    if key == "tomorrow":
        return {"schedule": (today + timedelta(days=1)).isoformat()}
    if key == "anytime":
        return {"list": LIST_IDS["Anytime"]}
    if key == "someday":
        return {"list": LIST_IDS["Someday"]}
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", key):
        d = _parse_date(key, "when")
        if d < today:
            raise ToolError(f"when {key!r} is in the past. Use 'today' or a date from today on.")
        return {"schedule": d.isoformat()}
    raise ToolError(
        f"when must be one of today, evening, tomorrow, anytime, someday, or YYYY-MM-DD; got {when!r}."
    )


def _check_tags(tags: list[str] | None) -> list[str] | None:
    if tags is None:
        return None
    for tag in tags:
        if not isinstance(tag, str) or not tag.strip():
            raise ToolError("tags must be non-empty strings.")
        if "," in tag:
            raise ToolError(f"Tag names can't contain commas: {tag!r}.")
    return [tag.strip() for tag in tags]


def _get(todo_id: str) -> dict[str, Any]:
    return _run(_GET_TODO, {"id": todo_id})


# ---------------------------------------------------------------------------
# Parameter types (the descriptions end up in each tool's input schema)
# ---------------------------------------------------------------------------

TodoId = Annotated[str, Field(description="The to-do's Things id, as returned by list_todos, search_todos, get_todo or add_todo.")]
When = Annotated[
    str | None,
    Field(
        description=(
            "When to schedule it: 'today', 'tomorrow', 'anytime', 'someday', or a date as YYYY-MM-DD "
            "(today or later; a future date puts it in Upcoming). 'evening' is not supported and returns an error."
        )
    ),
]
Tags = Annotated[
    list[str] | None,
    Field(
        description=(
            "Tag names. Must already exist in Things (matched case-insensitively); unknown tags are an error. "
            "Replaces all existing tags; [] removes all tags."
        )
    ),
]

# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool(annotations=READ_ONLY)
def list_todos(
    list_name: Annotated[str, Field(description="One of: Inbox, Today, Anytime, Upcoming, Someday (case-insensitive).")],
) -> list[dict[str, Any]]:
    """List the open to-dos in one Things list.

    Parameters: list_name (Inbox, Today, Anytime, Upcoming or Someday).
    Returns a list of {id, title, notes, deadline, start_date, tags, project, area}.
    Dates are YYYY-MM-DD or null.
    """
    match = next((n for n in READABLE_LISTS if n.lower() == (list_name or "").strip().lower()), None)
    if not match:
        raise ToolError(f"list_name must be one of: {', '.join(READABLE_LISTS)}.")
    return _run(_LIST_TODOS, {"listId": LIST_IDS[match]})


@mcp.tool(annotations=READ_ONLY)
def get_todo(id: TodoId) -> dict[str, Any]:
    """Get one to-do by id.

    Parameters: id.
    Returns {id, title, notes, deadline, start_date, tags, project, area, status, list}.
    status is open, completed or canceled. list is Inbox, Today, Upcoming, Anytime, Someday,
    Logbook or Trash (null if Things shows it only inside its project).
    """
    return _get(_require(id, "id"))


@mcp.tool(annotations=READ_ONLY)
def search_todos(
    query: Annotated[str, Field(description="Text to look for in to-do titles and notes (case-insensitive substring).")],
    include_completed: Annotated[bool, Field(description="Also search completed and canceled to-dos, including the Logbook.")] = False,
    limit: Annotated[int, Field(description="Maximum number of results (1-500).", ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """Search to-dos by title and notes, e.g. to check for a duplicate before add_todo.

    Parameters: query, include_completed (default false), limit (default 50).
    Returns {results, truncated}. Each result has the list_todos fields plus status and list
    (Inbox, Today, Upcoming, Anytime, Someday, Logbook, or null if Things shows it only inside
    its project). Trashed to-dos are never returned.
    """
    _require(query, "query")
    return _run(_SEARCH_TODOS, {"query": query.strip(), "includeCompleted": include_completed, "limit": limit})


@mcp.tool(annotations=READ_ONLY)
def list_projects() -> list[dict[str, Any]]:
    """List open projects.

    Parameters: none.
    Returns a list of {id, title, area}; area is the area's name or null.
    """
    return _run(_LIST_PROJECTS, {})


@mcp.tool(annotations=READ_ONLY)
def list_areas() -> list[dict[str, Any]]:
    """List areas.

    Parameters: none.
    Returns a list of {id, title}.
    """
    return _run(_LIST_AREAS, {})


@mcp.tool(annotations=WRITE)
def add_todo(
    title: Annotated[str, Field(description="The to-do's title.")],
    notes: Annotated[str | None, Field(description="Notes text.")] = None,
    list_name: Annotated[
        str,
        Field(description="Where to put it: Inbox (default), Today, Anytime, Someday, or the name of an open project (case-insensitive)."),
    ] = "Inbox",
    deadline: Annotated[str | None, Field(description="Deadline as YYYY-MM-DD.")] = None,
    when: When = None,
    tags: Tags = None,
) -> dict[str, Any]:
    """Create a to-do.

    Parameters: title; optional notes, list_name, deadline, when, tags.
    list_name: Inbox (default), Today, Anytime, Someday or a project name.
    when: today, tomorrow, anytime, someday or YYYY-MM-DD. Combine it with a project list_name
    or the default Inbox; with list_name Today/Anytime/Someday it is an error (they conflict).
    Returns the new to-do in the same shape as get_todo.
    """
    _require(title, "title")
    _require(list_name, "list_name")
    if deadline:
        _parse_date(deadline, "deadline")
    sched = _parse_when(when) if when else {}
    if sched and list_name.strip().lower() in {"today", "anytime", "someday"}:
        raise ToolError(f"Give either list_name={list_name!r} or when={when!r}, not both.")

    created = _run(
        _ADD_TODO,
        {
            "title": title,
            "notes": notes or "",
            "list": list_name,
            "deadline": deadline or None,
            "tags": _check_tags(tags),
            "schedule": sched.get("schedule"),
        },
    )
    todo_id, dest = created["id"], created["destination"]
    move_to = None
    if "list" in sched:
        move_to = {"kind": "list", "id": sched["list"]}
    elif not sched and dest["kind"] == "list" and dest["id"] != LIST_IDS["Inbox"]:
        move_to = dest
    if move_to:
        try:
            _move(todo_id, move_to)
        except ToolError as e:
            # Don't leave a half-done to-do behind in the Inbox.
            try:
                _run(_DELETE_TODO, {"id": todo_id})
            except ToolError:
                raise ToolError(f"{e} The new to-do {todo_id} was left in the Inbox.")
            raise
    return _get(todo_id)


@mcp.tool(annotations=WRITE)
def update_todo(
    id: TodoId,
    title: Annotated[str | None, Field(description="New title.")] = None,
    notes: Annotated[str | None, Field(description="Replace the notes with this text ('' clears them).")] = None,
    append_notes: Annotated[str | None, Field(description="Add this text to the end of the notes, on a new line.")] = None,
    when: When = None,
    deadline: Annotated[str | None, Field(description="New deadline as YYYY-MM-DD, or 'none' to remove it.")] = None,
    tags: Tags = None,
) -> dict[str, Any]:
    """Change an existing to-do. Only the fields you pass are changed.

    Parameters: id; optional title, notes, append_notes, when, deadline, tags.
    notes and append_notes can't be combined.
    when: today, tomorrow, anytime, someday or YYYY-MM-DD (future dates go to Upcoming).
    deadline: YYYY-MM-DD or 'none'. tags: replaces the tag list.
    Returns the updated to-do in the same shape as get_todo.
    """
    _require(id, "id")
    if all(v is None for v in (title, notes, append_notes, when, deadline, tags)):
        raise ToolError("Nothing to update: pass at least one of title, notes, append_notes, when, deadline, tags.")
    if notes is not None and append_notes is not None:
        raise ToolError("Pass notes (replace) or append_notes (add to the end), not both.")
    if title is not None:
        _require(title, "title")
    if deadline is not None and deadline.strip().lower() != "none":
        _parse_date(deadline, "deadline")
    sched = _parse_when(when) if when is not None else {}

    _run(
        _UPDATE_TODO,
        {
            "id": id,
            "title": title,
            "notes": notes,
            "appendNotes": append_notes,
            "deadline": "none" if deadline is not None and deadline.strip().lower() == "none" else deadline,
            "tags": _check_tags(tags),
            "schedule": sched.get("schedule"),
        },
    )
    if "list" in sched:
        _move(id, {"kind": "list", "id": sched["list"]})
    return _get(id)


@mcp.tool(annotations=WRITE)
def move_todo(
    id: TodoId,
    destination: Annotated[
        str, Field(description="Inbox, Today, Anytime, Someday, or the name of an open project (case-insensitive).")
    ],
) -> dict[str, Any]:
    """Move a to-do to a built-in list or into a project.

    Parameters: id, destination (Inbox, Today, Anytime, Someday or a project name).
    Upcoming isn't a valid destination; use update_todo with when=YYYY-MM-DD instead.
    As in Things itself, moving to Inbox takes the to-do out of its project, while
    Today/Anytime/Someday keep it in its project.
    Returns {id, title, destination, destination_type}.
    """
    info = _run(_RESOLVE_MOVE, {"id": _require(id, "id"), "destination": _require(destination, "destination")})
    dest = info["destination"]
    _move(id, dest)
    return {"id": id, "title": info["title"], "destination": dest["name"], "destination_type": dest["kind"]}


@mcp.tool(annotations=WRITE)
def complete_todo(id: TodoId) -> dict[str, Any]:
    """Mark a to-do as completed.

    Parameters: id.
    Returns {id, title, status}.
    """
    return _run(_COMPLETE_TODO, {"id": _require(id, "id")})


@mcp.tool(annotations=DESTRUCTIVE)
def delete_todo(id: TodoId) -> dict[str, Any]:
    """Delete a to-do by moving it to the Things Trash (it can be restored from there).

    Parameters: id.
    Returns {id, title, moved_to}.
    """
    return _run(_DELETE_TODO, {"id": _require(id, "id")})


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
