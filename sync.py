"""Assignment Recording helper. GET-only against Canvas.
Usage:
  CANVAS_TOKEN=... python3 -I sync.py scan rows.json   -> compact JSON plan
  CANVAS_TOKEN=... python3 -I sync.py detail KEY       -> properties + Notion-markdown body for one item
rows.json = {"rows":[{"db":"A"|"B","url":notion_url,"name":..,"course":code|null,
             "link":canvas_url|null,"due":"YYYY-MM-DD"|null,"done":bool}]}
KEY = assignment:COURSE:ID | quiz:COURSE:ID | discussion_topic:COURSE:ID | planner_note:0:ID
"""
import json, os, re, sys, difflib, html, urllib.request, urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = "https://kingsacademy.instructure.com"
TOK = os.environ.get("CANVAS_TOKEN", "")
ET = ZoneInfo("America/New_York")
TODAY = str(datetime.now(ET).date())


def get(path, paged=False):
    url = path if path.startswith("http") else BASE + path
    out = []
    while url:
        r = urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer " + TOK}), timeout=60)
        data = json.load(r)
        if not paged:
            return data
        out += data
        url = None
        for part in (r.headers.get("Link") or "").split(","):
            if 'rel="next"' in part:
                url = part[part.find("<") + 1:part.find(">")]
    return out


def local(ts):
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(ET)


def ldate(ts):
    d = local(ts)
    return str(d.date()) if d else None


def code_for(name):
    n = (name or "").lower()
    if any(k in n for k in ("calculus", "algebra", "precalculus")): return "MATH"
    if "engineering design and dev" in n: return "DESIGN"
    if "civil engineering" in n: return "CIVIL"
    if "environmental science" in n: return "APES"
    if "english" in n: return "ENG"
    if "federal government" in n or "us history" in n: return "HISTORY"
    return "NONE"


def type_for(title):
    t = title.lower()
    if "test" in t or "exam" in t: return "TEST"
    if "quiz" in t: return "QUIZ"
    return "HW"


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def name_match(a, b):
    a, b = norm(a), norm(b)
    if not a or not b: return False
    return a.startswith(b) or b.startswith(a) or difflib.SequenceMatcher(None, a, b).ratio() >= 0.85


def score(a, b):
    a, b = norm(a), norm(b)
    if not a or not b: return 0.0
    ta, tb = set(a.split()), set(b.split())
    return round(max(difflib.SequenceMatcher(None, a, b).ratio(), len(ta & tb) / len(ta | tb)), 2)


UNCHECKABLE = {"none", "on_paper", "not_graded"}
def verdict(a):
    """Apply the submitted rule to an assignment object that includes its submission."""
    s = a.get("submission") or {}
    st = set(a.get("submission_types") or [])
    if st and not (st - UNCHECKABLE): return "uncheckable_type", None
    if s.get("submitted_at") and s.get("workflow_state") in ("submitted", "graded", "pending_review"):
        return "submitted", str(local(s["submitted_at"]))[:16]
    if s.get("excused") or (s.get("score") is not None and not s.get("submitted_at")):
        return "excused_or_graded_unsubmitted", None
    return "not_submitted", None


def maybe_existing(rows, code, title, due):
    """Linkless Notion rows in the same course that might already be this Canvas item."""
    out = []
    for r in rows:
        if parse_link(r.get("link")) or r.get("course") not in (code, None): continue
        sc = score(r["name"], title)
        if sc >= 0.4 or (due and r.get("due") == due):
            out.append({"url": r.get("url"), "name": r["name"], "due": r.get("due"), "done": r.get("done"), "similarity": sc})
    return sorted(out, key=lambda x: -x["similarity"])[:3]


def parse_link(link):
    link = urllib.parse.unquote(urllib.parse.unquote(link or ""))
    m = re.search(r"/courses/(\d+)/(assignments|quizzes|discussion_topics)/(\d+)", link)
    if not m: return None
    kind = {"assignments": "assignment", "quizzes": "quiz", "discussion_topics": "discussion_topic"}[m.group(2)]
    return kind, int(m.group(1)), int(m.group(3))


_courses = None
def courses():
    global _courses
    if _courses is None:
        _courses = {c["id"]: c.get("name", "") for c in get("/api/v1/courses?enrollment_state=active&per_page=50", True) if c.get("id")}
    return _courses


_assign = {}
def course_assignments(cid):
    if cid not in _assign:
        try:
            _assign[cid] = get(f"/api/v1/courses/{cid}/assignments?per_page=100&include[]=submission", True)
        except Exception:
            _assign[cid] = []
    return _assign[cid]


def assignment_id_for(kind, cid, pid):
    if kind == "assignment": return pid
    if kind == "quiz": return get(f"/api/v1/courses/{cid}/quizzes/{pid}").get("assignment_id")
    if kind == "discussion_topic":
        t = get(f"/api/v1/courses/{cid}/discussion_topics/{pid}")
        return t.get("assignment_id") or (t.get("assignment") or {}).get("id")
    return None


def scan(rows):
    out = {"today": TODAY, "new_A": [], "new_B": [], "mark_done": [], "cannot_check": [],
           "report_excused_or_graded_unsubmitted": [], "date_mismatch": [], "edd_past_due_not_added": [], "needs_match": [], "add_link": [],
           "errors": []}
    crs = courses()
    A = [r for r in rows if r["db"] == "A"]
    B = [r for r in rows if r["db"] == "B"]
    resolved = {}  # row index -> (cid, aid, canvas_due)

    # ---- Part A: planner items not yet logged ----
    try:
        items = get(f"/api/v1/planner/items?per_page=50&start_date={TODAY}", True)
    except Exception as e:
        items = []; out["errors"].append(f"planner: {e}")
    for it in items:
        p = it.get("plannable") or {}
        kind, pid, cid = it.get("plannable_type"), it.get("plannable_id"), it.get("course_id") or 0
        title = (p.get("title") or "").strip()
        cname = it.get("context_name") or crs.get(cid, "")
        code = code_for(cname)
        hit = False
        for r in A:
            pl = parse_link(r.get("link"))
            if pl and ((pl[0], pl[2]) == (kind, pid) or (pl[0] == "assignment" and pl[2] == p.get("assignment_id"))):
                hit = True; break
            if not pl and r.get("course") in (code, None) and name_match(r["name"], title):
                hit = True; break
        if not hit:
            due = ldate(p.get("due_at") or it.get("plannable_date"))
            e = {"key": f"{kind}:{cid}:{pid}", "title": title, "course": code, "type": type_for(title), "due": due}
            me = maybe_existing(A, code, title, due)
            if me: e["maybe_existing"] = me
            out["new_A"].append(e)

    # ---- Part B: EDD assignments ----
    edd = next((i for i, n in crs.items() if n.strip().lower() == "engineering design and dev"), None)
    if edd is None:
        out["errors"].append("EDD course not found among active courses")
    else:
        for a in course_assignments(edd):
            if not a.get("published", True): continue
            due = ldate(a.get("due_at"))
            hit = any((parse_link(r.get("link")) or (0, 0, -1))[2] == a["id"] or
                      (not parse_link(r.get("link")) and name_match(r["name"], a["name"])) for r in B)
            if hit: continue
            entry = {"key": f"assignment:{edd}:{a['id']}", "title": a["name"].strip(), "due": due}
            me = maybe_existing(B, None, a["name"], due)
            if me: entry["maybe_existing"] = me
            if due is None or due >= TODAY: out["new_B"].append(entry)
            elif (datetime.fromisoformat(TODAY) - datetime.fromisoformat(due)).days <= 14:
                out["edd_past_due_not_added"].append(entry)

    # ---- Part C + date check: open rows ----
    for r in rows:
        if r.get("done"): continue
        pl = parse_link(r.get("link"))
        try:
            if pl:
                kind, cid, pid = pl
                aid = assignment_id_for(kind, cid, pid)
                if not aid:
                    out["cannot_check"].append({"db": r["db"], "name": r["name"], "reason": f"{kind} has no assignment"}); continue
            else:
                cands = []
                for cid, cn in crs.items():
                    if r.get("course") and code_for(cn) != r["course"]: continue
                    cands += [(cid, a) for a in course_assignments(cid) if name_match(r["name"], a["name"])]
                if len(cands) > 1 and r.get("due"):
                    same = [c for c in cands if ldate(c[1].get("due_at")) == r["due"]]
                    if len(same) == 1: cands = same
                if len(cands) != 1:
                    pool = []
                    for ccid, cn in crs.items():
                        if r.get("course") and code_for(cn) != r["course"]: continue
                        for a in course_assignments(ccid):
                            sc = score(r["name"], a["name"]); d = ldate(a.get("due_at"))
                            if sc >= 0.3 or (r.get("due") and d == r["due"]):
                                v, sub = verdict(a)
                                pool.append({"canvas_url": f"{BASE}/courses/{ccid}/assignments/{a['id']}", "title": a["name"].strip(), "course_name": cn,
                                             "due": d, "similarity": sc, "verdict": v, "submitted_at": sub})
                    pool.sort(key=lambda c: -(c["similarity"] + (0.3 if r.get("due") and c["due"] == r["due"] else 0)))
                    if pool:
                        out["needs_match"].append({"db": r["db"], "url": r.get("url"), "name": r["name"], "course": r.get("course"),
                                                   "notion_due": r.get("due"), "attachments_empty": r.get("attachments_empty", True),
                                                   "candidates": pool[:5]})
                    else:
                        out["cannot_check"].append({"db": r["db"], "name": r["name"], "reason": "no Canvas link and nothing similar on Canvas for that course (may not be a Canvas assignment)"})
                    continue
                cid, aid = cands[0][0], cands[0][1]["id"]
                out["add_link"].append({"db": r["db"], "url": r.get("url"), "name": r["name"],
                                        "canvas_url": f"{BASE}/courses/{cid}/assignments/{aid}",
                                        "attachments_empty": r.get("attachments_empty", True)})
            a = get(f"/api/v1/courses/{cid}/assignments/{aid}?include[]=submission")
            s = a.get("submission") or {}
            cdue = ldate(a.get("due_at"))
            if r.get("due") and cdue and r["due"] != cdue:
                out["date_mismatch"].append({"db": r["db"], "url": r.get("url"), "name": r["name"], "notion": r["due"], "canvas": cdue})
            v, sub = verdict(a)
            if v == "uncheckable_type":
                out["cannot_check"].append({"db": r["db"], "name": r["name"], "reason": "submission type " + ",".join(sorted(a.get("submission_types") or []))}); continue
            if v == "submitted":
                out["mark_done"].append({"db": r["db"], "url": r.get("url"), "name": r["name"], "course": r.get("course"), "submitted_at": sub})
            elif v == "excused_or_graded_unsubmitted":
                out["report_excused_or_graded_unsubmitted"].append({"db": r["db"], "name": r["name"],
                                                                    "excused": bool(s.get("excused")), "score": s.get("score")})
        except Exception as e:
            out["errors"].append(f"{r['name']}: {e}")
    out["rows_checked"] = sum(1 for r in rows if not r.get("done"))
    return {k: v for k, v in out.items() if v not in ([], None)}


# ---------------- detail ----------------
def to_md(h):
    if not h or not h.strip(): return "No description text on Canvas."
    from markdownify import MarkdownConverter

    class C(MarkdownConverter):
        def convert_u(self, el, text, *a, **k): return f"<u>{text}</u>" if text.strip() else text
        def convert_img(self, el, text, *a, **k):
            return f"\n\n![{el.get('alt') or ''}]({absu(el.get('src'))})\n\n"
        def convert_a(self, el, text, *a, **k):
            href = absu(el.get("href"))
            return f"[{text or href}]({href})" if href else text
        def convert_iframe(self, el, text, *a, **k):
            src = absu(el.get("src")); title = el.get("title") or "Embedded media"
            return f"\n\nEmbedded media: [{title}]({src})\n\n" if src else ""
    h = re.sub(r"<link[^>]*canvas_global_app[^>]*>|<script[^>]*canvas_global_app[^>]*>.*?</script>", "", h, flags=re.S | re.I)
    h = re.sub(r"<script.*?</script>|<style.*?</style>", "", h, flags=re.S | re.I)
    md = C(heading_style="ATX", bullets="-").convert(h)
    # wrapper-only list items render as "- - - text"; turn them into real nesting
    md = re.sub(r"(?m)^(\s*)((?:[-*+] ){2,})", lambda m: m.group(1) + "- ", md)
    md = md.replace("****", "** **")
    return re.sub(r"\n{3,}", "\n\n", md).strip() or "No description text on Canvas."


def absu(u):
    if not u: return u
    return BASE + u if u.startswith("/") else u


def fmt(ts):
    d = local(ts)
    return d.strftime("%a %b %-d, %Y %-I:%M %p ET") if d else None


def detail(key):
    kind, cid, pid = key.split(":"); cid, pid = int(cid), int(pid)
    crs = courses(); cname = crs.get(cid, "")
    if kind == "planner_note":
        n = get(f"/api/v1/planner_notes/{pid}")
        return {"title": n.get("title"), "course": "NONE", "type": type_for(n.get("title", "")), "due": ldate(n.get("todo_date")),
                "canvas_url": None, "file_urls": [], "body": "## Assignment instructions\n\n" + (n.get("details") or "No description text on Canvas.")}
    q = None
    if kind == "quiz":
        q = get(f"/api/v1/courses/{cid}/quizzes/{pid}")
        a = get(f"/api/v1/courses/{cid}/assignments/{q['assignment_id']}") if q.get("assignment_id") else {}
        desc, url = q.get("description"), q.get("html_url") or f"{BASE}/courses/{cid}/quizzes/{pid}"
    elif kind == "discussion_topic":
        t = get(f"/api/v1/courses/{cid}/discussion_topics/{pid}")
        a = t.get("assignment") or {}
        desc, url = t.get("message"), t.get("html_url") or f"{BASE}/courses/{cid}/discussion_topics/{pid}"
        a.setdefault("name", t.get("title"))
    else:
        a = get(f"/api/v1/courses/{cid}/assignments/{pid}")
        desc, url = a.get("description"), f"{BASE}/courses/{cid}/assignments/{pid}"
    title = (a.get("name") or (q or {}).get("title") or "").strip()

    # files
    ids = set(re.findall(r"/files/(\d+)", desc or ""))
    for att in a.get("attachments") or []:
        if att.get("id"): ids.add(str(att["id"]))
    files = []
    for fid in sorted(ids):
        f = None
        for p in (f"/api/v1/courses/{cid}/files/{fid}", f"/api/v1/files/{fid}"):
            try: f = get(p); break
            except Exception: pass
        if f: files.append(f)

    lines = ["## Canvas details", "", f"- Course: {cname}"]
    pts = a.get("points_possible", (q or {}).get("points_possible"))
    if pts is not None: lines.append(f"- Points possible: {pts:g}" if isinstance(pts, (int, float)) else f"- Points possible: {pts}")
    if a.get("submission_types"): lines.append("- Submission type(s): " + ", ".join(a["submission_types"]))
    att_n = (q or {}).get("allowed_attempts", a.get("allowed_attempts"))
    if att_n is not None: lines.append(f"- Allowed attempts: {'unlimited' if att_n == -1 else att_n}")
    if q:
        if q.get("time_limit"): lines.append(f"- Time limit: {q['time_limit']} minutes")
        if q.get("question_count"): lines.append(f"- Questions: {q['question_count']}")
    for lbl, k in (("Available from", "unlock_at"), ("Available until", "lock_at")):
        if a.get(k): lines.append(f"- {lbl}: {fmt(a[k])}")
    lines.append(f"- Due: {fmt(a.get('due_at')) or 'no due date'}")
    lines.append(f"- Peer review: {'yes' if a.get('peer_reviews') else 'no'}")
    lines.append(f"- Group assignment: {'yes' if a.get('group_category_id') else 'no'}")
    lines += ["", "## Assignment instructions", "", to_md(desc)]
    if a.get("rubric"):
        lines += ["", "## Rubric", "", "| Criterion | Points | Ratings |", "| --- | --- | --- |"]
        for c in a["rubric"]:
            rat = "; ".join(f"{r.get('description','')} ({r.get('points',0):g}){': ' + r['long_description'] if r.get('long_description') else ''}" for r in c.get("ratings", []))
            crit = c.get("description", "") + (f" — {c['long_description']}" if c.get("long_description") else "")
            cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {cell(crit)} | {c.get('points',0):g} | {cell(rat)} |")
    if files:
        lines += ["", "## Files attached in Canvas", ""]
        for f in files:
            lines.append(f"- [{f.get('display_name')}]({f.get('url')}) ({f.get('content-type')}, {round((f.get('size') or 0)/1024)} KB)")
    return {"title": title, "course": code_for(cname), "type": type_for(title), "due": ldate(a.get("due_at")),
            "canvas_url": url, "file_urls": [f.get("url") for f in files if f.get("url")], "body": "\n".join(lines)}


if __name__ == "__main__":
    if not TOK: sys.exit("CANVAS_TOKEN not set")
    cmd = sys.argv[1]
    if cmd == "scan":
        rows = json.load(open(sys.argv[2]))["rows"]
        print(json.dumps(scan(rows), separators=(",", ":")))
    elif cmd == "detail":
        d = detail(sys.argv[2])
        print(json.dumps({k: v for k, v in d.items() if k != "body"}, separators=(",", ":")))
        print("-----BODY-----")
        print(d["body"])
