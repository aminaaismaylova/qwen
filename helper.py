#!/usr/bin/env python3
"""Helper for the world cuisine database (cuisine.db).

Commands:
  init               create tables and seed the queue (safe to re-run)
  next               show the next pending queue item + known IDs
  save <file.json>   validate and save a run's JSON, mark item done
  save <file.json> --id N   same, but mark queue item N done (out of order)
  plan [n]           next n normal COUNTRY items + big countries met on the way
  patch <file.json>  apply a correction file (same keys as save, plus
                     remove_people_country, remove_queue, set_needs_split)
                     without touching the current queue item
  unverified         list every row whose basis is general_knowledge
  batch [n]          Pass A: the next n PEOPLE items in Pass A order
  later              list peoples found during Pass A (not queued)
  pass [A|B]         show or set the current pass
  export             export every table to CSV in ./export
  status             show done / pending counts
"""
import csv
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "cuisine.db")
EXPORT_DIR = os.path.join(ROOT, "export")
SEED = os.path.join(ROOT, "countries_seed.txt")

MOVES = {"chop", "boil", "stir", "fry", "pour", "crack", "season", "serve",
         "knead", "bake", "grill", "steam", "mix", "wrap", "rest", "roll",
         "stuff", "fold", "pound", "ferment"}
PC_TYPES = {"majority", "minority", "indigenous", "diaspora"}
CONFIDENCE = {"high", "medium", "low"}
BASIS = {"source", "general_knowledge"}

# table -> (columns, primary key columns). List/object fields are stored as JSON text.
TABLES = {
    "countries": (["id", "name", "region", "staples", "key_flavours",
                   "food_customs", "sources"], ["id"]),
    "peoples": (["id", "name_english", "name_own_language", "also_known_as",
                 "language", "religion_main", "history_short",
                 "food_philosophy", "meal_customs", "festival_foods",
                 "confidence", "sources", "needs_split", "parent_id", "basis"], ["id"]),
    "people_country": (["people_id", "country_id", "region_in_country",
                        "type", "basis"], ["people_id", "country_id"]),
    "dishes": (["id", "name_english", "name_local", "name_local_script",
                "category", "occasion", "story", "origin_claimed_by",
                "confidence", "sources", "basis"], ["id"]),
    "dish_people": (["dish_id", "people_id", "is_origin_claim", "basis"],
                    ["dish_id", "people_id"]),
    "variants": (["id", "dish_id", "people_id", "what_is_different",
                  "ingredients", "steps", "time_min", "difficulty_1to3",
                  "diet_tags", "basis"], ["id"]),
}

ID_PATTERNS = {
    "people": re.compile(r"^people:[a-z0-9]+(-[a-z0-9]+)*$"),
    "dish": re.compile(r"^dish:[a-z0-9]+(-[a-z0-9]+)*$"),
    "variant": re.compile(r"^variant:[a-z0-9]+(-[a-z0-9]+)*@[a-z0-9]+(-[a-z0-9]+)*$"),
    # ISO codes are conventionally upper case (country:RU); a few
    # non-ISO entities (Kosovo = XK) still fit this pattern.
    "country": re.compile(r"^country:[A-Z]{2}$"),
}


def connect():
    con = sqlite3.connect(DB)
    con.execute("PRAGMA foreign_keys = OFF")
    return con


def init():
    con = connect()
    for table, (cols, pk) in TABLES.items():
        coldefs = ", ".join(f"{c} TEXT" for c in cols)
        con.execute(f"CREATE TABLE IF NOT EXISTS {table} ({coldefs}, "
                    f"PRIMARY KEY ({', '.join(pk)}))")
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for c in cols:
            if c not in have:  # migrate older databases
                con.execute(f"ALTER TABLE {table} ADD COLUMN {c} TEXT")
    con.execute("""CREATE TABLE IF NOT EXISTS queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        mode TEXT NOT NULL,
        item TEXT NOT NULL,
        reason TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        added_at TEXT NOT NULL,
        UNIQUE (mode, item))""")
    con.execute("""CREATE TABLE IF NOT EXISTS later (
        item TEXT PRIMARY KEY, mode TEXT, reason TEXT, found_while TEXT,
        needs_split INTEGER DEFAULT 0, parent_id TEXT, added_at TEXT)""")
    con.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    qcols = {r[1] for r in con.execute("PRAGMA table_info(queue)")}
    if "needs_split" not in qcols:
        con.execute("ALTER TABLE queue ADD COLUMN needs_split INTEGER NOT NULL DEFAULT 0")
    if "parent_id" not in qcols:
        con.execute("ALTER TABLE queue ADD COLUMN parent_id TEXT")
    added = 0
    with open(SEED, encoding="utf-8") as f:
        for line in f:
            name = line.strip()
            if not name:
                continue
            cur = con.execute(
                "INSERT OR IGNORE INTO queue (mode, item, reason, status, added_at) "
                "VALUES ('COUNTRY', ?, 'seed: UN member / observer / partially recognised', "
                "'pending', ?)", (name, now()))
            added += cur.rowcount
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM queue").fetchone()[0]
    print(f"Database ready: {DB}\nSeeded {added} new queue items ({total} total).")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_pass(con):
    try:
        r = con.execute("SELECT value FROM meta WHERE key='pass'").fetchone()
    except sqlite3.OperationalError:
        return None
    return r[0] if r else None


# Pass A order: non-umbrella first, then most countries linked, then most
# majority links, then queue order.
PASS_A_ORDER = """
SELECT q.id, q.item FROM queue q
LEFT JOIN (SELECT people_id, COUNT(*) n,
                  SUM(type='majority') m FROM people_country GROUP BY people_id) l
       ON l.people_id = q.item
WHERE q.status='pending' AND q.mode='PEOPLE'
ORDER BY q.needs_split ASC, COALESCE(l.n,0) DESC, COALESCE(l.m,0) DESC, q.id ASC"""


def pending_people(con, n=None):
    rows = con.execute(PASS_A_ORDER).fetchall()
    return rows if n is None else rows[:n]


def known(con, table):
    return [r[0] for r in con.execute(f"SELECT id FROM {table} ORDER BY id")]


def cmd_next():
    con = connect()
    row = con.execute("SELECT id, mode, item, reason, needs_split, parent_id FROM queue "
                      "WHERE status='pending' ORDER BY id LIMIT 1").fetchone()
    if get_pass(con) == "A":
        nxt = pending_people(con, 1)
        if nxt:
            row = con.execute("SELECT id, mode, item, reason, needs_split, parent_id "
                              "FROM queue WHERE id=?", (nxt[0][0],)).fetchone()
    if not row:
        print("Queue empty: nothing pending.")
        return
    qid, mode, item, reason, split, parent = row
    print(f"QUEUE_ID: {qid}")
    print(f"MODE: {mode}")
    print(f"ITEM: {item}")
    if reason:
        print(f"REASON: {reason}")
    if mode == "PEOPLE":
        print(f"NEEDS_SPLIT: {'true' if split else 'false'}")
        print(f"PARENT_ID: {parent or ''}")
        kids = [r[0] for r in con.execute("SELECT item FROM queue WHERE parent_id=? "
                                          "ORDER BY item", (item,))]
        print("CHILDREN: " + json.dumps(kids))
        links = [list(r) for r in con.execute(
            "SELECT country_id, type, region_in_country FROM people_country "
            "WHERE people_id=? ORDER BY country_id", (item,))]
        print("KNOWN_LINKS: " + json.dumps(links, ensure_ascii=False))
        if get_pass(con) == "A":
            print("PASS: A (light: culture card + 10 dishes, no variants)")
    print("KNOWN_PEOPLES: " + json.dumps(known(con, "peoples")))
    print("KNOWN_DISHES: " + json.dumps(known(con, "dishes")))


PATCH_KEYS = ("add_country_sources", "remove_people_country", "remove_queue", "set_needs_split", "set_basis",
              "set_parent", "merge_people")


def validate(data, known_dishes, extra_keys=()):
    errors, warnings = [], []
    if not isinstance(data, dict):
        return ["top level must be a JSON object"], warnings
    allowed = set(TABLES) | {"new_queue"} | set(extra_keys)
    for k in data:
        if k not in allowed:
            errors.append(f"unknown top-level key: {k}")
    for k in allowed:
        if k in data and not isinstance(data[k], list):
            errors.append(f"{k} must be a list")
    if errors:
        return errors, warnings

    def check_id(kind, value, where):
        if not isinstance(value, str) or not ID_PATTERNS[kind].match(value):
            errors.append(f"{where}: bad {kind} id {value!r}")

    for table, (cols, pk) in TABLES.items():
        for i, row in enumerate(data.get(table, [])):
            where = f"{table}[{i}]"
            if not isinstance(row, dict):
                errors.append(f"{where}: must be an object")
                continue
            for c in pk:
                if not row.get(c):
                    errors.append(f"{where}: missing {c}")
            extra = set(row) - set(cols)
            if extra:
                warnings.append(f"{where}: ignoring unknown fields {sorted(extra)}")
            if "basis" in cols and row.get("basis") not in BASIS:
                errors.append(f"{where}: basis must be source|general_knowledge")
            if "confidence" in cols and row.get("confidence") not in CONFIDENCE:
                errors.append(f"{where}: confidence must be high|medium|low")
            if "sources" in cols:
                src = row.get("sources")
                if not isinstance(src, list) or not src:
                    errors.append(f"{where}: sources must be a non-empty list")
    for i, r in enumerate(data.get("countries", [])):
        check_id("country", r.get("id"), f"countries[{i}]")
    for i, r in enumerate(data.get("peoples", [])):
        check_id("people", r.get("id"), f"peoples[{i}]")
        if r.get("needs_split") not in (None, True, False):
            errors.append(f"peoples[{i}]: needs_split must be true or false")
        if r.get("parent_id"):
            check_id("people", r["parent_id"], f"peoples[{i}].parent_id")
    for i, r in enumerate(data.get("people_country", [])):
        check_id("people", r.get("people_id"), f"people_country[{i}]")
        check_id("country", r.get("country_id"), f"people_country[{i}]")
        if r.get("type") not in PC_TYPES:
            errors.append(f"people_country[{i}]: type must be one of {sorted(PC_TYPES)}")
    new_dish_ids = set()
    for i, r in enumerate(data.get("dishes", [])):
        check_id("dish", r.get("id"), f"dishes[{i}]")
        if r.get("id") in known_dishes:
            warnings.append(f"dishes[{i}]: {r.get('id')} already known, will be skipped")
        new_dish_ids.add(r.get("id"))
    for i, r in enumerate(data.get("dish_people", [])):
        where = f"dish_people[{i}]"
        check_id("dish", r.get("dish_id"), where)
        check_id("people", r.get("people_id"), where)
        if r.get("is_origin_claim") not in (True, False):
            errors.append(f"{where}: is_origin_claim must be true or false")
        if r.get("dish_id") not in known_dishes and r.get("dish_id") not in new_dish_ids:
            errors.append(f"{where}: dish {r.get('dish_id')} is neither known nor in this file")
    for i, r in enumerate(data.get("variants", [])):
        where = f"variants[{i}]"
        check_id("variant", r.get("id"), where)
        check_id("dish", r.get("dish_id"), where)
        check_id("people", r.get("people_id"), where)
        vid, did, pid = r.get("id", ""), r.get("dish_id", ""), r.get("people_id", "")
        if isinstance(vid, str) and isinstance(did, str) and isinstance(pid, str):
            expected = f"variant:{did.removeprefix('dish:')}@{pid.removeprefix('people:')}"
            if vid != expected:
                errors.append(f"{where}: id should be {expected}")
        if did not in known_dishes and did not in new_dish_ids:
            errors.append(f"{where}: dish {did} is neither known nor in this file")
        d = r.get("difficulty_1to3")
        if d is not None and d not in (1, 2, 3):
            errors.append(f"{where}: difficulty_1to3 must be 1, 2 or 3")
        for j, ing in enumerate(r.get("ingredients") or []):
            if not isinstance(ing, dict) or "item" not in ing:
                errors.append(f"{where}.ingredients[{j}]: needs item/qty/unit")
        for j, st in enumerate(r.get("steps") or []):
            if not isinstance(st, dict):
                errors.append(f"{where}.steps[{j}]: must be an object")
                continue
            mv = st.get("move", "")
            if mv not in MOVES and not (isinstance(mv, str) and mv.startswith("NEW_MOVE:")):
                errors.append(f"{where}.steps[{j}]: invalid move {mv!r}")
    for i, q in enumerate(data.get("new_queue", [])):
        if not isinstance(q, dict) or q.get("mode") not in ("COUNTRY", "PEOPLE") \
                or not q.get("item"):
            errors.append(f"new_queue[{i}]: needs mode COUNTRY|PEOPLE and item")
        elif q["mode"] == "PEOPLE":
            check_id("people", q["item"], f"new_queue[{i}]")
        if isinstance(q, dict) and q.get("needs_split") not in (None, True, False):
            errors.append(f"new_queue[{i}]: needs_split must be true or false")
        if isinstance(q, dict) and q.get("parent_id"):
            check_id("people", q["parent_id"], f"new_queue[{i}].parent_id")
    return errors, warnings


def to_cell(v):
    if v is None:
        return None
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def load_json(path):
    with open(path, encoding="utf-8") as f:
        try:
            return json.load(f)
        except json.JSONDecodeError as e:
            sys.exit(f"INVALID JSON: {e}")


def check_or_exit(con, data, extra_keys=()):
    errors, warnings = validate(data, set(known(con, "dishes")), extra_keys)
    for w in warnings:
        print("WARN:", w)
    if errors:
        print("VALIDATION FAILED, nothing saved:")
        for e in errors:
            print("  -", e)
        sys.exit(1)


def write_rows(con, data):
    """Insert table rows and queue items (inside caller's transaction)."""
    report = {}
    for table, (cols, _pk) in TABLES.items():
        ins = skip = 0
        for row in data.get(table, []):
            row = dict(row)
            if table == "peoples":
                q = con.execute("SELECT needs_split, parent_id FROM queue WHERE "
                                "mode='PEOPLE' AND item=?", (row["id"],)).fetchone()
                if row.get("needs_split") is None:
                    row["needs_split"] = bool(q and q[0])
                if not row.get("parent_id") and q and q[1]:
                    row["parent_id"] = q[1]
            if isinstance(row.get("is_origin_claim"), bool):
                row["is_origin_claim"] = "true" if row["is_origin_claim"] else "false"
            if isinstance(row.get("needs_split"), bool):
                row["needs_split"] = "true" if row["needs_split"] else "false"
            vals = [to_cell(row.get(c)) for c in cols]
            cur = con.execute(
                f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})", vals)
            if cur.rowcount:
                ins += 1
            else:
                skip += 1
        report[table] = (ins, skip)
    qi = qs = 0
    pass_a = get_pass(con) == "A"
    for q in data.get("new_queue", []):
        split = 1 if q.get("needs_split") else 0
        if pass_a:
            inq = con.execute("SELECT 1 FROM queue WHERE mode=? AND item=?",
                              (q["mode"], q["item"])).fetchone()
            if not inq:  # queue is capped during Pass A
                cur = con.execute(
                    "INSERT OR IGNORE INTO later (item, mode, reason, found_while, "
                    "needs_split, parent_id, added_at) VALUES (?,?,?,?,?,?,?)",
                    (q["item"], q["mode"], q.get("reason"), data.get("_item"), split,
                     q.get("parent_id"), now()))
                report.setdefault("later", [0, 0])
                report["later"][0 if cur.rowcount else 1] += 1
                continue
        cur = con.execute(
            "INSERT OR IGNORE INTO queue (mode, item, reason, status, added_at, "
            "needs_split) VALUES (?, ?, ?, 'pending', ?, ?)",
            (q["mode"], q["item"], q.get("reason"), now(), split))
        if cur.rowcount:
            qi += 1
        else:
            qs += 1
            if split:
                set_split(con, q["item"])
        if q.get("parent_id"):
            set_parent(con, q["item"], q["parent_id"])
    report["new_queue"] = (qi, qs)
    if "later" in report:
        report["later"] = tuple(report["later"])
    return report


def set_split(con, people_id):
    con.execute("UPDATE queue SET needs_split=1 WHERE mode='PEOPLE' AND item=?",
                (people_id,))
    con.execute("UPDATE peoples SET needs_split='true' WHERE id=?", (people_id,))


def set_parent(con, people_id, parent_id):
    """Set a people's parent in queue and peoples; make sure the parent is queued."""
    con.execute("UPDATE queue SET parent_id=? WHERE mode='PEOPLE' AND item=?",
                (parent_id, people_id))
    con.execute("UPDATE peoples SET parent_id=? WHERE id=?", (parent_id, people_id))
    con.execute("INSERT OR IGNORE INTO queue (mode, item, reason, status, added_at) "
                "VALUES ('PEOPLE', ?, 'parent entry (shared culture of its children)', "
                "'pending', ?)", (parent_id, now()))


def merge_people(con, old, new):
    """Move everything from people id `old` onto `new`, then drop `old`."""
    for (cid,) in con.execute("SELECT country_id FROM people_country WHERE people_id=?",
                              (old,)).fetchall():
        clash = con.execute("SELECT 1 FROM people_country WHERE people_id=? AND "
                            "country_id=?", (new, cid)).fetchone()
        if clash:
            con.execute("DELETE FROM people_country WHERE people_id=? AND country_id=?",
                        (old, cid))
        else:
            con.execute("UPDATE people_country SET people_id=? WHERE people_id=? AND "
                        "country_id=?", (new, old, cid))
    con.execute("UPDATE variants SET people_id=? WHERE people_id=?", (new, old))
    con.execute("UPDATE queue SET parent_id=? WHERE parent_id=?", (new, old))
    con.execute("UPDATE peoples SET parent_id=? WHERE parent_id=?", (new, old))
    old_q = con.execute("SELECT needs_split FROM queue WHERE mode='PEOPLE' AND item=?",
                        (old,)).fetchone()
    if old_q and old_q[0]:
        set_split(con, new)
    con.execute("DELETE FROM queue WHERE mode='PEOPLE' AND item=? AND status='pending'",
                (old,))
    con.execute("DELETE FROM peoples WHERE id=?", (old,))


def print_report(report):
    for k, (i, s) in report.items():
        print(f"  {k:15s} added {i:3d}  skipped (duplicate) {s:3d}")


BIG_COUNTRIES = {"India", "Indonesia", "Nigeria", "Russia", "United States",
                 "Ethiopia", "Democratic Republic of the Congo", "Iran",
                 "Pakistan", "Mexico"}


def cmd_plan(n=10):
    """Next batch: n normal COUNTRY items, then each big country met on the way."""
    con = connect()
    rows = con.execute("SELECT id, item FROM queue WHERE status='pending' AND "
                       "mode='COUNTRY' ORDER BY id").fetchall()
    normal, big = [], []
    for qid, item in rows:
        if len(normal) >= n:
            break
        (big if item in BIG_COUNTRIES else normal).append((qid, item))
    print("NORMAL BATCH:")
    for qid, item in normal:
        print(f"  #{qid} {item}")
    print("BIG (one batch each, after it):")
    for qid, item in big:
        print(f"  #{qid} {item}")


def cmd_save(path, queue_id=None):
    data = load_json(path)
    con = connect()
    if queue_id is not None:
        current = con.execute("SELECT id, mode, item FROM queue WHERE status='pending' "
                              "AND id=?", (queue_id,)).fetchone()
    else:
        current = con.execute("SELECT id, mode, item FROM queue WHERE status='pending' "
                              "ORDER BY id LIMIT 1").fetchone()
        names = [c.get("name") for c in data.get("countries", [])]
        if current and current[1] == "COUNTRY" and names and current[2] not in names:
            # file is for a country further down the queue (e.g. a big one skipped)
            match = con.execute("SELECT id, mode, item FROM queue WHERE status='pending' "
                                "AND mode='COUNTRY' AND item=?", (names[0],)).fetchone()
            if match:
                current = match
    pids = [p.get("id") for p in data.get("peoples", [])]
    if queue_id is None and pids and (not current or current[2] not in pids):
        match = con.execute("SELECT id, mode, item FROM queue WHERE status='pending' "
                            "AND mode='PEOPLE' AND item=?", (pids[0],)).fetchone()
        if match:
            current = match
    if not current:
        sys.exit("No pending queue item to mark done.")
    if current[1] == "PEOPLE" and pids and current[2] not in pids:
        sys.exit(f"File is for {pids}, which is not a pending PEOPLE item "
                 f"(already done?). Nothing saved.")
    if current[1] == "COUNTRY":
        names = [c.get("name") for c in data.get("countries", [])]
        if names and current[2] not in names:
            sys.exit(f"File is for {names}, but queue item is {current[2]!r}. "
                     "Use: save <file> --id <queue id>")
    if current[1] == "PEOPLE" and get_pass(con) == "A" and data.get("variants"):
        sys.exit("Pass A: no variants yet (they come in Pass B).")
    data.pop("_item", None)
    check_or_exit(con, data)
    data["_item"] = current[2]
    with con:
        report = write_rows(con, data)
        con.execute("UPDATE queue SET status='done' WHERE id=?", (current[0],))
    print(f"Saved for queue #{current[0]} {current[1]} {current[2]}:")
    print_report(report)
    print("Item marked done.")


def cmd_patch(path):
    data = load_json(path)
    con = connect()
    check_or_exit(con, data, PATCH_KEYS)
    with con:
        report = write_rows(con, data)
        removed_pc = removed_q = flagged = 0
        for r in data.get("remove_people_country", []):
            removed_pc += con.execute(
                "DELETE FROM people_country WHERE people_id=? AND country_id=?",
                (r["people_id"], r["country_id"])).rowcount
        for item in data.get("remove_queue", []):
            removed_q += con.execute(
                "DELETE FROM queue WHERE item=? AND status='pending'", (item,)).rowcount
        for b in data.get("set_basis", []):
            if b.get("basis") not in BASIS:
                sys.exit(f"bad basis in set_basis: {b}")
            if b.get("table", "people_country") == "people_country":
                n = con.execute("UPDATE people_country SET basis=? WHERE people_id=? "
                                "AND country_id LIKE ?", (b["basis"], b["people_id"],
                                b.get("country_id", "%"))).rowcount
            else:
                n = con.execute(f"UPDATE {b['table']} SET basis=? WHERE id=?",
                                (b["basis"], b["id"])).rowcount
            if not n:
                print("WARN: set_basis matched nothing:", b)
        for a in data.get("add_country_sources", []):
            row = con.execute("SELECT sources FROM countries WHERE id=?",
                              (a["country_id"],)).fetchone()
            if not row:
                print("WARN: add_country_sources: unknown country", a["country_id"])
                continue
            cur = json.loads(row[0] or "[]")
            cur += [u for u in a["sources"] if u not in cur]
            con.execute("UPDATE countries SET sources=? WHERE id=?",
                        (json.dumps(cur, ensure_ascii=False), a["country_id"]))
        for m in data.get("merge_people", []):
            merge_people(con, m["from"], m["into"])
        for sp in data.get("set_parent", []):
            set_parent(con, sp["people_id"], sp["parent_id"])
        for pid in data.get("set_needs_split", []):
            set_split(con, pid)
            flagged += 1
    print(f"Patch {path} applied:")
    print_report(report)
    print(f"  removed people_country {removed_pc}, removed pending queue items "
          f"{removed_q}, flagged needs_split {flagged}")


def cmd_unverified():
    con = connect()
    total = 0
    for table, (cols, pk) in TABLES.items():
        if "basis" not in cols:
            continue
        rows = con.execute(f"SELECT {', '.join(pk)} FROM {table} WHERE "
                           f"basis='general_knowledge' ORDER BY {', '.join(pk)}").fetchall()
        if rows:
            print(f"{table} ({len(rows)}):")
            for r in rows:
                if table == "people_country":
                    reg = con.execute("SELECT region_in_country FROM people_country "
                                      "WHERE people_id=? AND country_id=?", r).fetchone()[0]
                    print(f"  {r[0]:32s} {r[1]:12s} {reg or ''}")
                else:
                    print("  " + " ".join(r))
        total += len(rows)
    missing = sum(con.execute(f"SELECT COUNT(*) FROM {t} WHERE basis IS NULL").fetchone()[0]
                  for t, (c, _) in TABLES.items() if "basis" in c)
    print(f"Total general_knowledge rows: {total}" +
          (f"   (rows with no basis set: {missing})" if missing else ""))


def cmd_batch(n=20):
    con = connect()
    rows = pending_people(con, n)
    for qid, item in rows:
        q = con.execute("SELECT needs_split, parent_id FROM queue WHERE id=?",
                        (qid,)).fetchone()
        links = con.execute("SELECT country_id, type FROM people_country WHERE "
                            "people_id=? ORDER BY country_id", (item,)).fetchall()
        lk = ", ".join(f"{c.removeprefix('country:')}:{t[:3]}" for c, t in links)
        flags = (" [needs_split]" if q[0] else "") + (f" parent={q[1]}" if q[1] else "")
        print(f"#{qid} {item}{flags}  ({len(links)}) {lk}")
    print(f"{len(rows)} shown; {len(pending_people(con))} PEOPLE pending in Pass A order")


def cmd_later():
    con = connect()
    rows = con.execute("SELECT item, found_while, reason FROM later ORDER BY item").fetchall()
    for r in rows:
        print(f"  {r[0]:36s} found while {r[1] or '?':30s} {r[2] or ''}")
    print(f"{len(rows)} peoples on the later list")


def cmd_pass(value=None):
    con = connect()
    if value:
        with con:
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('pass', ?)",
                        (value,))
    print("PASS:", get_pass(con) or "(none)")


def cmd_export():
    os.makedirs(EXPORT_DIR, exist_ok=True)
    con = connect()
    for table in list(TABLES) + ["queue", "later"]:
        cur = con.execute(f"SELECT * FROM {table}")
        cols = [d[0] for d in cur.description]
        out = os.path.join(EXPORT_DIR, f"{table}.csv")
        with open(out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(cols)
            n = 0
            for r in cur:
                w.writerow(r)
                n += 1
        print(f"  export/{table}.csv  ({n} rows)")


def cmd_status():
    con = connect()
    print("Queue:")
    for mode, status, n in con.execute(
            "SELECT mode, status, COUNT(*) FROM queue GROUP BY mode, status "
            "ORDER BY mode, status"):
        print(f"  {mode:8s} {status:8s} {n}")
    done = con.execute("SELECT COUNT(*) FROM queue WHERE status='done'").fetchone()[0]
    pend = con.execute("SELECT COUNT(*) FROM queue WHERE status='pending'").fetchone()[0]
    print(f"  TOTAL    done {done} / pending {pend}")
    print("Tables:")
    for table in TABLES:
        n = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        print(f"  {table:15s} {n}")


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    cmd = args[0]
    if cmd == "init":
        init()
    elif cmd == "next":
        cmd_next()
    elif cmd == "save" and len(args) == 2:
        cmd_save(args[1])
    elif cmd == "save" and len(args) == 4 and args[2] == "--id":
        cmd_save(args[1], int(args[3]))
    elif cmd == "plan":
        cmd_plan(int(args[1]) if len(args) > 1 else 10)
    elif cmd == "patch" and len(args) == 2:
        cmd_patch(args[1])
    elif cmd == "batch":
        cmd_batch(int(args[1]) if len(args) > 1 else 20)
    elif cmd == "later":
        cmd_later()
    elif cmd == "pass":
        cmd_pass(args[1] if len(args) > 1 else None)
    elif cmd == "unverified":
        cmd_unverified()
    elif cmd == "export":
        cmd_export()
    elif cmd == "status":
        cmd_status()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
