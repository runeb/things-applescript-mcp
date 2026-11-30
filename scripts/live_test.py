"""Live tests for every tool, through a real MCP stdio session against the real Things app.

Usage (from the repo root, with Things 3 installed and Automation permission granted):

    uv run python scripts/live_test.py

To test a built wheel the way users run it:

    uv build
    SERVER_CMD="uvx --no-cache --from $PWD/dist/<wheel>.whl things-applescript-mcp" uv run python scripts/live_test.py

This changes your real Things data: it creates to-dos titled "MCP TEST" and a project
named "MCP TEST project", and moves them all to the Trash at the end. It never empties
the Trash or force-logs completed items, because that would affect the user's own items.
Exits non-zero if any check fails.
"""

import asyncio
import os
import re
import random
import shlex
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER_DIR = Path(__file__).resolve().parent.parent
TEST_PROJECT = "MCP TEST project"
# The run creates its own tags so it never depends on, or reveals, the user's tags.
TAG_A, TAG_B = "MCP TEST tag A", "MCP TEST tag B"
TOKEN = f"mcptesttoken{random.randint(10**6, 10**7)}"
NASTY = 'quote " apostrophe \' backslash \\ newline\n"); Application.currentApplication().beep(); ("'
TODAY = date.today()
TOMORROW = TODAY + timedelta(days=1)
FUTURE = TODAY + timedelta(days=12)
ROW_KEYS = {"id", "title", "notes", "deadline", "start_date", "tags", "project", "area"}
FULL_KEYS = ROW_KEYS | {"status", "list"}

results = []
OURS = set()  # ids of to-dos this run created; only these may appear in failure output


def scrub(detail):
    """Keep the user's own Things data out of failure output (it often gets pasted into issues)."""
    text = str(detail)
    return re.sub(r"Existing tags: [^'\"]*", "Existing tags: <redacted>", text)


def ours_only(search_result):
    """Summarise search results without exposing to-dos this run didn't create."""
    if not isinstance(search_result, dict):
        return scrub(search_result)
    rows = search_result.get("results", [])
    return {
        "truncated": search_result.get("truncated"),
        "results": [x if x["id"] in OURS else "<not a test to-do>" for x in rows],
    }


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  -- {scrub(detail)}" if not cond else ""))


async def call(s, tool, **args):
    r = await s.call_tool(tool, args)
    text = r.content[0].text if r.content else ""
    if r.is_error:
        return None, text
    sc = r.structured_content or {}
    return (sc["result"] if set(sc) == {"result"} else sc), None


def jxa(script):
    return subprocess.run(["osascript", "-l", "JavaScript", "-e", script], capture_output=True, text=True, check=True).stdout.strip()


def count_open_mcp_test():
    return int(jxa('const t=Application("com.culturedcode.ThingsMac"); String(t.toDos.whose({name:"MCP TEST"}).id().length)'))


async def main():
    cmd = os.environ.get("SERVER_CMD")
    cmd = shlex.split(cmd) if cmd else ["uv", "--directory", str(SERVER_DIR), "run", "things-applescript-mcp"]
    print("server command:", cmd)
    params = StdioServerParameters(command=cmd[0], args=cmd[1:])
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        tools = {t.name: t for t in (await s.list_tools()).tools}
        expected = {"list_todos", "get_todo", "search_todos", "list_projects", "list_areas",
                    "add_todo", "update_todo", "move_todo", "complete_todo", "delete_todo"}
        check("all 10 tools registered", set(tools) == expected, sorted(tools))
        todo_tools = [n for n, t in tools.items() if "id" in t.input_schema.get("properties", {})]
        check("todo tools all use 'id'", set(todo_tools) == {"get_todo", "update_todo", "move_todo", "complete_todo", "delete_todo"}, todo_tools)
        undocumented = [f"{n}.{p}" for n, t in tools.items() for p, spec in t.input_schema.get("properties", {}).items() if not spec.get("description")]
        check("every parameter has a description", not undocumented, undocumented)
        check("every description lists Parameters", all("Parameters:" in (t.description or "") for t in tools.values()))
        check("read tools are annotated read-only",
              all(tools[n].annotations and tools[n].annotations.read_only_hint for n in ["list_todos", "get_todo", "search_todos", "list_projects", "list_areas"]))

        # ---------- list_todos (unchanged behaviour)
        for name in ["Inbox", "Today", "Anytime", "Upcoming", "Someday"]:
            t0 = time.time()
            data, err = await call(s, "list_todos", list_name=name)
            check(f"list_todos {name} ({len(data or [])} items, {time.time()-t0:.2f}s)",
                  err is None and all(set(d) == ROW_KEYS for d in data), err)

        # ---------- lookups
        areas, err = await call(s, "list_areas")
        check(f"list_areas ({len(areas or [])})", areas and all(set(a) == {"id", "title"} for a in areas), err or f"{len(areas or [])} areas returned")
        pid = jxa(f'const t=Application("com.culturedcode.ThingsMac"); const p=t.Project({{name:"{TEST_PROJECT}"}}); t.projects.push(p); p.id()')
        for tag in (TAG_A, TAG_B):
            jxa(f'const t=Application("com.culturedcode.ThingsMac"); t.tags.push(t.Tag({{name:"{tag}"}})); "ok"')
        try:
            projects, err = await call(s, "list_projects")
            mine = [p for p in (projects or []) if p["id"] == pid]
            check("list_projects includes new project with id/title/area",
                  mine == [{"id": pid, "title": TEST_PROJECT, "area": None}], err or {"test_project_rows": mine, "projects_returned": len(projects or [])})
            for tool in ["get_todo", "complete_todo", "delete_todo"]:
                _, err = await call(s, tool, id=pid)
                check(f"{tool} refuses a project id", err and "is a project" in err, err)
            _, err = await call(s, "update_todo", id=pid, title="nope")
            check("update_todo refuses a project id", err and "is a project" in err, err)

            # ---------- add_todo
            before = count_open_mcp_test()
            a, err = await call(s, "add_todo", title="MCP TEST", notes=NASTY + " " + TOKEN, deadline="2026-12-24")
            check("add_todo inbox returns full row", a and set(a) == FULL_KEYS and a["list"] == "Inbox"
                  and a["deadline"] == "2026-12-24" and a["notes"] == NASTY + " " + TOKEN, err or a)
            tid = a["id"]
            OURS.add(tid)

            b, err = await call(s, "add_todo", title="MCP TEST", list_name="today")
            OURS.add((b or {}).get("id"))
            check("add_todo list_name=Today", b and b["list"] == "Today", err or b)

            c, err = await call(s, "add_todo", title="MCP TEST", when="tomorrow", tags=[TAG_A.lower(), TAG_B.upper()])
            OURS.add((c or {}).get("id"))
            check("add_todo when=tomorrow + tags", c and c["list"] == "Upcoming" and c["start_date"] == TOMORROW.isoformat()
                  and set(c["tags"]) == {TAG_A, TAG_B}, err or c)

            d, err = await call(s, "add_todo", title="MCP TEST", list_name=TEST_PROJECT, when="someday")
            OURS.add((d or {}).get("id"))
            # Things shows a project's Someday to-dos only inside the project, not in the Someday list.
            anytime, _ = await call(s, "list_todos", list_name="Anytime")
            check("add_todo into project with when=someday keeps project", d and d["list"] is None and d["project"] == TEST_PROJECT
                  and not any(x["id"] == d["id"] for x in anytime), err or d)

            e, err = await call(s, "add_todo", title="MCP TEST", when=FUTURE.isoformat(), list_name=TEST_PROJECT)
            OURS.add((e or {}).get("id"))
            check("add_todo into project with future date", e and e["list"] == "Upcoming" and e["project"] == TEST_PROJECT
                  and e["start_date"] == FUTURE.isoformat(), err or e)

            f, err = await call(s, "add_todo", title="MCP TEST", when="today")
            OURS.add((f or {}).get("id"))
            check("add_todo when=today", f and f["list"] == "Today", err or f)

            n_before_bad = count_open_mcp_test()
            _, err = await call(s, "add_todo", title="MCP TEST", tags=[TAG_A, "definitely-not-a-tag"])
            check("add_todo unknown tag errors", err and "Unknown tag" in err and "definitely-not-a-tag" in err, err)
            _, err2 = await call(s, "add_todo", title="MCP TEST", when="today", list_name="Someday")
            check("add_todo when + built-in list_name conflict errors", err2 and "not both" in err2, err2)
            _, err3 = await call(s, "add_todo", title="MCP TEST", when="evening")
            check("add_todo when=evening errors clearly", err3 and "evening" in err3 and "AppleScript" in err3, err3)
            _, err4 = await call(s, "add_todo", title="MCP TEST", list_name="Upcoming")
            check("add_todo list_name=Upcoming errors", err4 and "Upcoming" in err4, err4)
            _, err5 = await call(s, "add_todo", title="MCP TEST", deadline="2026-02-30")
            check("add_todo invalid deadline errors", err5 and "not a valid date" in err5, err5)
            check("failed add_todo calls created nothing", count_open_mcp_test() == n_before_bad)
            check("successful adds created 6 to-dos", count_open_mcp_test() == before + 6)

            # ---------- get_todo
            g, err = await call(s, "get_todo", id=tid)
            check("get_todo", g and set(g) == FULL_KEYS and g["status"] == "open" and g["list"] == "Inbox", err or g)
            _, err = await call(s, "get_todo", id="doesNotExist123")
            check("get_todo unknown id errors", err and "No to-do found" in err, err)

            # ---------- update_todo: text fields
            u, err = await call(s, "update_todo", id=tid, title="MCP TEST", notes="first line")
            check("update_todo replace notes", u and u["notes"] == "first line", err or u)
            u, err = await call(s, "update_todo", id=tid, append_notes="second line")
            check("update_todo append_notes", u and u["notes"] == "first line\nsecond line", err or u)
            u, err = await call(s, "update_todo", id=tid, notes="")
            u2, err2 = await call(s, "update_todo", id=tid, append_notes="only line")
            check("append_notes to empty notes has no leading newline", u2 and u2["notes"] == "only line", err2 or u2)
            _, err = await call(s, "update_todo", id=tid, notes="x", append_notes="y")
            check("notes + append_notes errors", err and "not both" in err, err)
            _, err = await call(s, "update_todo", id=tid)
            check("update with nothing errors", err and "Nothing to update" in err, err)

            # ---------- update_todo: deadline
            u, err = await call(s, "update_todo", id=tid, deadline="2027-01-15")
            check("update_todo set deadline", u and u["deadline"] == "2027-01-15", err or u)
            u, err = await call(s, "update_todo", id=tid, deadline="none")
            check("update_todo deadline=none clears it", u and u["deadline"] is None, err or u)
            u, err = await call(s, "update_todo", id=tid, deadline="none")
            check("deadline=none on a to-do without one is fine", u and u["deadline"] is None, err or u)
            _, err = await call(s, "update_todo", id=tid, deadline="15/01/2027")
            check("bad deadline format errors", err and "YYYY-MM-DD" in err, err)

            # ---------- update_todo: tags
            u, err = await call(s, "update_todo", id=tid, tags=[TAG_A])
            check("update_todo set tags", u and u["tags"] == [TAG_A], err or u)
            _, err = await call(s, "update_todo", id=tid, title="MCP TEST changed", tags=["nope-not-a-tag"])
            g, _ = await call(s, "get_todo", id=tid)
            check("unknown tag errors and changes nothing", err and "Unknown tag" in err and g["title"] == "MCP TEST" and g["tags"] == [TAG_A], (err, g))
            _, err = await call(s, "update_todo", id=tid, tags=["a,b"])
            check("comma in tag errors", err and "commas" in err, err)
            u, err = await call(s, "update_todo", id=tid, tags=[])
            check("tags=[] clears tags", u and u["tags"] == [], err or u)

            # ---------- update_todo: when
            for when, want_list, want_start in [
                ("today", "Today", TODAY.isoformat()),
                ("tomorrow", "Upcoming", TOMORROW.isoformat()),
                (FUTURE.isoformat(), "Upcoming", FUTURE.isoformat()),
                ("anytime", "Anytime", None),
                ("someday", "Someday", None),
                (TODAY.isoformat(), "Today", TODAY.isoformat()),
            ]:
                u, err = await call(s, "update_todo", id=tid, when=when)
                check(f"update_todo when={when} -> {want_list}", u and u["list"] == want_list and u["start_date"] == want_start, err or u)
            listed, _ = await call(s, "list_todos", list_name="Today")
            check("rescheduled to-do shows in list_todos Today", any(x["id"] == tid for x in listed))
            _, err = await call(s, "update_todo", id=tid, when="evening")
            check("when=evening errors clearly", err and "evening" in err and "AppleScript" in err, err)
            _, err = await call(s, "update_todo", id=tid, when=(TODAY - timedelta(days=3)).isoformat())
            check("past date errors", err and "in the past" in err, err)
            _, err = await call(s, "update_todo", id=tid, when="next week")
            check("unknown when errors", err and "when must be one of" in err, err)
            u, err = await call(s, "update_todo", id=d["id"], when="today")
            check("when=today keeps project", u and u["list"] == "Today" and u["project"] == TEST_PROJECT, err or u)

            # ---------- search_todos
            sr, err = await call(s, "search_todos", query=TOKEN.upper())
            # tid's notes were replaced above, so put the token back in the title of another one
            check("search_todos no false hits after notes changed", sr and sr["results"] == [], err or ours_only(sr))
            await call(s, "update_todo", id=b["id"], append_notes=f"has {TOKEN} inside")
            await call(s, "update_todo", id=c["id"], title=f"MCP TEST {TOKEN}")
            sr, err = await call(s, "search_todos", query=TOKEN.upper())
            got = {x["id"]: x for x in (sr or {}).get("results", [])}
            check("search_todos matches notes and title, case-insensitive", set(got) == {b["id"], c["id"]}, err or ours_only(sr))
            check("search results have list + status", got and all(set(x) == FULL_KEYS for x in got.values())
                  and got[b["id"]]["list"] == "Today" and got[c["id"]]["list"] == "Upcoming", ours_only(sr))
            await call(s, "update_todo", id=c["id"], title="MCP TEST")

            await call(s, "complete_todo", id=b["id"])
            sr, _ = await call(s, "search_todos", query=TOKEN)
            check("completed to-do hidden by default", sr["results"] == [], ours_only(sr))
            sr, _ = await call(s, "search_todos", query=TOKEN, include_completed=True)
            check("include_completed finds it", [x["id"] for x in sr["results"]] == [b["id"]] and sr["results"][0]["status"] == "completed", ours_only(sr))
            sr, _ = await call(s, "search_todos", query="mcp test", limit=2)
            check("limit truncates", len(sr["results"]) == 2 and sr["truncated"] is True, ours_only(sr))
            t0 = time.time()
            sr, _ = await call(s, "search_todos", query="zzqqxx-nothing", include_completed=True)
            check(f"search incl. Logbook with no hits ({time.time()-t0:.2f}s)", sr == {"results": [], "truncated": False}, ours_only(sr))
            _, err = await call(s, "search_todos", query="  ")
            check("empty query errors", err and "non-empty" in err, err)

            # ---------- move / complete / delete still work
            m, err = await call(s, "move_todo", id=tid, destination="mcp test PROJECT")
            check("move_todo -> project", m and m["destination_type"] == "project", err or m)
            m, err = await call(s, "move_todo", id=tid, destination="Inbox")
            g, _ = await call(s, "get_todo", id=tid)
            check("move_todo -> Inbox clears project", g["list"] == "Inbox" and g["project"] is None, g)
            _, err = await call(s, "move_todo", id=tid, destination="Upcoming")
            check("move_todo Upcoming points to update_todo", err and "update_todo" in err, err)
            cpl, err = await call(s, "complete_todo", id=tid)
            check("complete_todo", cpl and cpl["status"] == "completed", err or cpl)

            # ---------- a to-do that Things has already moved to the Logbook
            # Wait for Things to log it on its own (don't force-log: that would log the user's items too).
            for _ in range(60):
                g, err = await call(s, "get_todo", id=tid)
                if g and g["list"] == "Logbook":
                    break
                await asyncio.sleep(1)
            check("get_todo on logged to-do", g and g["list"] == "Logbook" and g["status"] == "completed", err or g)
            u, err = await call(s, "update_todo", id=tid, append_notes="edited after logging")
            check("update_todo on logged to-do", u and u["notes"].endswith("edited after logging"), err or u)

            # ---------- cleanup: trash every MCP TEST to-do created here
            for x in (a, b, c, d, e, f):
                dl, err = await call(s, "delete_todo", id=x["id"])
                check(f"delete_todo {x['id']}", dl and dl["moved_to"] == "Trash", err or dl)
            g, _ = await call(s, "get_todo", id=tid)
            check("get_todo reports Trash", g and g["list"] == "Trash", g)
        finally:
            jxa(f'const t=Application("com.culturedcode.ThingsMac"); t.delete(t.projects.byId("{pid}")); "ok"')
            for tag in (TAG_A, TAG_B):
                jxa(f'const t=Application("com.culturedcode.ThingsMac"); t.tags.whose({{name:"{tag}"}}).id().forEach(i => t.delete(t.tags.byId(i))); "ok"')

    check("no open MCP TEST to-dos left behind", count_open_mcp_test() == 0)
    leftover_tags = jxa('const t=Application("com.culturedcode.ThingsMac"); String(t.tags.name().filter(n => n.startsWith("MCP TEST")).length)')
    check("no MCP TEST tags left behind", leftover_tags == "0", leftover_tags)

    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    if failed:
        print("FAILED:", failed)
        sys.exit(1)


asyncio.run(main())
