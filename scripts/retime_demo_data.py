"""
Move the dates of the demo data close to the defence (09-10/01/2027) (requested 31/12/2026).

The demo data was made in September and October 2026: on the defence days 147 jobs would have been
expired for weeks and the dashboards, which show the last 7 to 30 days, would be empty.

History part, written once (marker in data_migrations):
- orders, plans, credits of a company, support tickets, handbook posts: + 63 days, so
  the paid orders are from the end of November to 24/12 and the monthly plans end on 12-17/01/2027.
  A company with later billing records or an ended plan (the demo companies) moves by 28 days
  instead, and the two owners who used the app in December keep what is after October, so no balance
  changes order;
- accounts, companies, applicant plans, cover letters: + 28 days; closed jobs: + 42 days;
- jobs that expired on 20/12 open again, posted 20/10 - 26/11, deadline spread over 12/01 - 20/02/2027; so do the older
  expired jobs of companies with a yearly plan (the others would exceed the Free limit when their
  monthly plan ends). The rest stays expired, with a deadline in December;
- the 5 demo jobs: posted 28/11 - 01/12, deadline 31/01/2027 (kept).

Demo part, computed from the ANCHOR (the day the demo is prepared for, default today): the applications
of the 5 demo jobs with their CVs, offers, notifications and company reviews. Counted in days from the
Monday of that week, so no interview falls on a Sunday. Run it again with a later anchor and only this
part moves. Then run seed_interviews.py with the same anchor: the rounds follow the application dates.

Not moved: catalogues, settings, dates written in CV texts, records of November and later in general.
No e-mail: the plan reminder of the scheduler writes to owners when a plan ends within 7 days. The
moved plans that end in January are marked as already reminded; applicant plans end on 03/12.
Scores do not use any of these dates.

Usage (from Verisem-Backend/), after scripts/backup_collections.py:
  venv\\Scripts\\python.exe -B scripts\\retime_demo_data.py                              # dry run
  venv\\Scripts\\python.exe -B scripts\\retime_demo_data.py --apply [--anchor 2027-01-08]
"""
import argparse
import asyncio
import copy
import hashlib
import os
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone

from bson import ObjectId

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VN_TZ = timezone(timedelta(hours=7))
MARKER = "retime_demo_data"

DAY = timedelta(days=1)
LONG, SHORT = 63 * DAY, 28 * DAY
CLOSED = 42 * DAY  # closed jobs: still posted before the demo jobs
NOVEMBER = datetime(2026, 11, 1, tzinfo=VN_TZ)   # what is older belongs to the first data
DECEMBER = datetime(2026, 12, 1, tzinfo=VN_TZ)   # real use of the app
LAST_WAVE = datetime(2026, 12, 15, tzinfo=VN_TZ)  # expired jobs with a later deadline were open until 20/12
FIRST_DEADLINE, LAST_DEADLINE = date(2027, 1, 12), date(2027, 2, 20)
FIRST_POSTED, LAST_POSTED = date(2026, 10, 20), date(2026, 11, 26)  # before the demo jobs, which stay first on /jobs
DEFENCE_END = datetime(2027, 1, 11, tzinfo=VN_TZ)
DUE = {"deadline", "expires_at", "period_end", "current_period_end"}
BILLING = ("orders", "subscriptions", "credit_grants", "quota_transactions")
SIMPLE = {"support_tickets": LONG, "blog_posts": LONG, "audit_logs": LONG, "users": SHORT, "applicant_profiles": SHORT, "cover_letters": SHORT}

# Demo company -> day its job was posted, then days from the Monday for: hired, offered, the candidate
# whose interviews go on (wrote a review), the other one. The rounds are 2 to 7 days after these.
DEMO = {
    "6ad7c1d7d2623ce816f48935": (date(2026, 12, 1), -20, -18, -13, -9),   # FPT Software
    "6ad7c1d7d2623ce816f4893a": (date(2026, 11, 30), -19, -16, -13, -10),  # VNG
    "6ad7c1d7d2623ce816f4893f": (date(2026, 11, 28), -21, -20, -14, -9),  # Viettel Solutions
    "6ad7c1d7d2623ce816f48949": (date(2026, 11, 30), -17, -20, -13, -10),  # VNPAY
    "6ad7c1d7d2623ce816f489d0": (date(2026, 12, 1), -20, -14, -14, -8),   # Techcombank
}
REJECTED, REVIEWING, NEW, FRAUD = (-17, -15), (-7, -5), (-2, -1), 0
LAST_REVIEW = date(2026, 12, 4)  # the latest company review lands on the Monday


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _local(value: datetime) -> datetime:
    return _aware(value).astimezone(VN_TZ)


def _on(day: date, clock: datetime) -> datetime:
    """`day` at the local time of day of `clock`."""
    return datetime.combine(day, _local(clock).time(), VN_TZ).astimezone(timezone.utc)


def monday_of(anchor: date) -> date:
    """The Monday before the anchor (never the anchor itself, so its records are in the past)."""
    day = anchor - DAY
    return day - timedelta(days=day.weekday())


def moved(doc: dict, shift: timedelta) -> dict:
    return {k: _aware(v) + shift for k, v in doc.items() if isinstance(v, datetime)}


class Plan:
    """The documents as they will be, and the fields to write."""

    def __init__(self):
        self.docs, self.sets = {}, defaultdict(dict)

    async def load(self, db, names):
        async def one(name):
            self.docs[name] = {d["_id"]: d for d in await db[name].find({}).to_list(None)}
        await asyncio.gather(*(one(n) for n in names))
        self.before = copy.deepcopy(self.docs)

    def set(self, name: str, _id, values: dict) -> None:
        doc = self.docs[name][_id]
        for path, value in values.items():
            *parents, last = path.split(".")
            target = doc
            for p in parents:
                target = target[p]
            old = target.get(last)
            if (_aware(old) if isinstance(old, datetime) else old) != value:
                target[last] = value
                self.sets[(name, _id)][path] = value


def owner_shifts(plan: Plan) -> dict:
    """owner id -> function(created) -> shift for its billing documents."""
    latest, company = {}, {}
    ended = {str(s["owner_id"]) for s in plan.docs["subscriptions"].values() if s["status"] == "expired"}
    for name in BILLING:
        for d in plan.docs[name].values():
            owner = str(d["owner_id"])
            latest[owner] = max(latest.get(owner, NOVEMBER - DAY), _aware(d["created_at"]))
            company[owner] = d["owner_type"] == "company"

    def rule(owner):
        if latest[owner] >= DECEMBER:
            return lambda created: SHORT if created < NOVEMBER else timedelta(0)
        if latest[owner] >= NOVEMBER or not company[owner] or owner in ended:
            return lambda created: SHORT
        return lambda created: LONG
    return {owner: rule(owner) for owner in latest}


def history(plan: Plan, now: datetime) -> None:
    shifts = owner_shifts(plan)
    for name in BILLING:
        for _id, d in plan.docs[name].items():
            created = _aware(d["created_at"])
            shift = shifts[str(d["owner_id"])](created)
            values = {k: v if k in DUE or v <= now else _aware(d[k]) for k, v in moved(d, shift).items()} if shift else {}
            if shift and d.get("credit_schedule"):
                values["credit_schedule"] = [{**e, "at": _aware(e["at"]) + shift, "until": _aware(e["until"]) + shift} for e in d["credit_schedule"]]
            end = values.get("period_end")
            if name == "subscriptions" and end and now - 4 * DAY <= end <= now + 30 * DAY:
                values["expiry_reminder"] = {"stage": 0, "period_end": end, "at": now}
            plan.set(name, _id, values)

    for _id, d in plan.docs["companies"].items():
        rule = shifts.get(str(_id))
        period = rule(NOVEMBER - DAY) if rule else SHORT
        plan.set("companies", _id, {k: _aware(d[k]) + (period if k.startswith("current_period") else SHORT) for k in moved(d, DAY)})

    for name, shift in SIMPLE.items():
        for _id, d in plan.docs[name].items():
            if _aware(d["created_at"]) < NOVEMBER:
                plan.set(name, _id, {k: v for k, v in moved(d, shift).items() if v <= now or k in DUE})

    jobs(plan)


def jobs(plan: Plan) -> None:
    demo = {a["job_id"] for a in plan.docs["applications"].values()}
    yearly = {str(s["owner_id"]) for s in plan.docs["subscriptions"].values()
              if s["status"] == "active" and s.get("plan_code") == "hr_enterprise_yearly"}
    reopen = []
    for _id, j in plan.docs["jobs"].items():
        deadline, created = _aware(j["deadline"]), _aware(j["created_at"])
        if str(_id) in demo:
            posted = _on(DEMO[j["company_id"]][0], created)
            plan.set("jobs", _id, {"created_at": posted})
        elif j["status"] == "expired" and not j.get("deleted_at") and (deadline >= LAST_WAVE or j["company_id"] in yearly):
            reopen.append(_id)
        elif j["status"] == "expired":
            plan.set("jobs", _id, {"created_at": created + SHORT, "deadline": deadline + SHORT, "updated_at": deadline + SHORT})
        else:
            plan.set("jobs", _id, {"created_at": created + CLOSED, "deadline": deadline + CLOSED, "updated_at": deadline + CLOSED})
    for _id, (posted, deadline) in reopened_dates(reopen).items():
        plan.set("jobs", _id, {"status": "open", "created_at": posted, "updated_at": posted, "deadline": deadline})


def reopened_dates(ids) -> dict:
    """job id -> (posted, deadline). Two different orders by hash: jobs of the same title are not side by side."""
    def key(i, what):
        return int(hashlib.md5(f"{what}{i}".encode()).hexdigest(), 16)

    def spread(first, last, what):
        ranked = sorted(ids, key=lambda i: key(i, what))
        return {i: first + timedelta(days=round(n * (last - first).days / max(len(ids) - 1, 1))) for n, i in enumerate(ranked)}
    posted, deadline = spread(FIRST_POSTED, LAST_POSTED, "posted"), spread(FIRST_DEADLINE, LAST_DEADLINE, "deadline")
    return {i: (datetime.combine(posted[i], time(8 + key(i, "h") % 9, key(i, "m") % 60), VN_TZ).astimezone(timezone.utc),
                datetime.combine(deadline[i], time(23, 59), VN_TZ).astimezone(timezone.utc)) for i in ids}


def demo(plan: Plan, anchor: date) -> None:
    monday = monday_of(anchor)
    reviewed = {(r["company_id"], r["applicant_user_id"]) for r in plan.docs["company_reviews"].values()}
    groups = defaultdict(list)
    for a in sorted(plan.docs["applications"].values(), key=lambda a: str(a["_id"])):
        if a.get("company_id") not in DEMO or a.get("deleted_at"):
            continue
        fraud = "cheat" in str((a.get("cv_snapshot") or {}).get("display_name")).lower()
        going_on = a["status"] == "interview" and (a["company_id"], a.get("applicant_user_id")) in reviewed
        groups[(a["company_id"], "fraud" if fraud else "going_on" if going_on else a["status"])].append(a)

    # An application made again keeps its old notifications: they follow the one the applicant has now.
    of_applicant = {a["applicant_user_id"]: str(a["_id"]) for apps in groups.values() for a in apps if a.get("applicant_user_id")}
    current = {str(a["_id"]) for apps in groups.values() for a in apps}
    old_ids = {}
    for n in plan.docs["notifications"].values():
        ref = n.get("entity_ref") or {}
        if ref.get("type") == "application" and ref.get("id") not in current and n.get("recipient_user_id") in of_applicant:
            old_ids[ref["id"]] = of_applicant[n["recipient_user_id"]]
    linked = defaultdict(list)
    for name, target in (("notifications", lambda x: (x.get("entity_ref") or {}).get("id")), ("audit_logs", lambda x: x.get("target_id"))):
        for x in plan.docs[name].values():
            linked[old_ids.get(target(x), target(x))].append((name, x))

    for (company, kind), apps in groups.items():
        _, hired, offered, going_on, waiting = DEMO[company]
        late = list(DEMO).index(company) % 3 - 1  # so that the companies do not all have the same days
        # (days from the Monday, days until the last change of status)
        days = {"hired": [(hired, 10)], "offered": [(offered, 8)], "going_on": [(going_on, 1)], "interview": [(waiting, 1)],
                "rejected": [(d + late, 2) for d in REJECTED], "reviewing": [(d + late, 1) for d in REVIEWING],
                "new": [(d + late, 0) for d in NEW], "fraud": [(FRAUD, 0)] * 3}.get(kind, [])
        for a, (day, until) in zip(apps, days):
            applied = _on(monday + timedelta(days=day), a["applied_at"])
            changed = applied + timedelta(days=until, hours=1 if until else 0)
            values = {"applied_at": applied}
            if a.get("updated_at"):
                values["updated_at"] = changed
            if a.get("viewed_at"):
                values["viewed_at"] = applied + timedelta(hours=1)
            if (a.get("offer_detail") or {}).get("start_date"):
                values["offer_detail.start_date"] = _on(monday + timedelta(days=14 if kind == "hired" else 21), a["offer_detail"]["start_date"])
            plan.set("applications", a["_id"], values)

            cv_id = a.get("cv_id") or (a.get("cv_snapshot") or {}).get("cv_document_id")
            cv_id = ObjectId(cv_id) if cv_id and ObjectId.is_valid(cv_id) else None
            if cv_id in plan.docs["cvs"]:
                uploaded = _on(_local(applied).date(), plan.docs["cvs"][cv_id]["created_at"])
                plan.set("cvs", cv_id, {"created_at": min(uploaded, applied - timedelta(minutes=5))})
            for name, x in linked[str(a["_id"])]:
                plan.set(name, x["_id"], {"created_at": applied if x.get("action_type") == "new_cv_received" else changed})

    # The distance between the reviews never changes, so the latest one tells how far they moved.
    latest = max((_local(r["created_at"]).date() for r in plan.docs["company_reviews"].values()), default=LAST_REVIEW)
    for _id, r in plan.docs["company_reviews"].items():
        plan.set("company_reviews", _id, {k: v for k, v in moved(r, monday - latest).items()})


def problems(plan: Plan, now: datetime, anchor: date) -> list:
    """What would look wrong on screen, or send an e-mail."""
    out, end_of_anchor = [], datetime.combine(anchor + DAY, time(0), VN_TZ)
    limit = max(now, end_of_anchor) if anchor > now.astimezone(VN_TZ).date() else now
    d = plan.docs
    for (name, _id), values in plan.sets.items():
        for path, v in values.items():
            if isinstance(v, datetime) and path not in DUE | {"offer_detail.start_date"} and v > limit:
                out.append(f"{name} {_id}: {path} has not come yet ({v:%d/%m/%Y %H:%M})")
        doc = d[name][_id]
        if doc.get("updated_at") and doc.get("created_at") and _aware(doc["updated_at"]) < _aware(doc["created_at"]) - timedelta(minutes=1):
            before = plan.before[name][_id]
            if _aware(before["updated_at"]) >= _aware(before["created_at"]) - timedelta(minutes=1):
                out.append(f"{name} {_id}: changed before it was created")
    companies = {str(k): v for k, v in d["companies"].items()}
    for _id, j in d["jobs"].items():
        deadline, created = _aware(j["deadline"]), _aware(j["created_at"])
        if created >= deadline:
            out.append(f"job {_id}: closes before it opens")
        if j["status"] == "open" and deadline < DEFENCE_END:
            out.append(f"job {_id}: open, but the deadline is before the defence")
        if j["status"] == "expired" and deadline > now:
            out.append(f"job {_id}: expired with a deadline ahead")
        if j["company_id"] in companies and created < _aware(companies[j["company_id"]]["created_at"]):
            out.append(f"job {_id}: older than its company")
    demo_ids = {a["job_id"] for a in d["applications"].values()}
    first_demo = min((_aware(j["created_at"]) for k, j in d["jobs"].items() if str(k) in demo_ids), default=None)
    out += [f"job {k}: posted after a demo job, so it comes first on /jobs" for k, j in d["jobs"].items()
            if first_demo and str(k) not in demo_ids and first_demo < _aware(j["created_at"]) < datetime(2026, 12, 31, tzinfo=VN_TZ)]
    open_jobs = Counter(j["company_id"] for j in d["jobs"].values() if j["status"] == "open")
    yearly = {str(s["owner_id"]) for s in d["subscriptions"].values() if s["status"] == "active" and s.get("plan_code") == "hr_enterprise_yearly"}
    out += [f"company {c}: {n} open jobs, above the Free limit" for c, n in open_jobs.items() if n > 1 and c not in yearly]
    jobs_by_id = {str(k): v for k, v in d["jobs"].items()}
    applied = {}
    for _id, a in d["applications"].items():
        if a.get("deleted_at"):
            continue
        applied[(a["company_id"], a.get("applicant_user_id"))] = _aware(a["applied_at"])
        if _aware(a["applied_at"]) < _aware(jobs_by_id[a["job_id"]]["created_at"]):
            out.append(f"application {_id}: sent before the job was posted")
        if a.get("updated_at") and _aware(a["updated_at"]) < _aware(a["applied_at"]):
            out.append(f"application {_id}: changed before it was sent")
    for _id, r in d["company_reviews"].items():
        if _aware(r["created_at"]) < applied.get((r["company_id"], r["applicant_user_id"]), _aware(r["created_at"])):
            out.append(f"review {_id}: before the application")
    for _id, s in d["subscriptions"].items():
        end, sent = _aware(s["period_end"]), s.get("expiry_reminder") or {}
        if s["status"] == "expired" and end > now:
            out.append(f"plan {_id}: expired with an end ahead")
        if ("subscriptions", _id) in plan.sets and now - 3 * DAY <= end <= DEFENCE_END + 7 * DAY and sent.get("period_end") != end:
            out.append(f"plan {_id}: a reminder e-mail could be sent")
    # The credit history of an owner keeps its order, so every balance still follows from the last one.
    for name in ("orders", "quota_transactions"):
        def order(docs):
            per_owner = defaultdict(list)
            for x in sorted(docs[name].values(), key=lambda x: (_aware(x["created_at"]), str(x["_id"]))):
                per_owner[str(x["owner_id"])].append(x["_id"])
            return per_owner
        old, new = order(plan.before), order(d)
        out += [f"{name} of {o}: the order changed" for o in old if old[o] != new[o]]
    return out


async def retime(db, anchor: date, apply: bool = False, now: datetime = None) -> dict:
    now = now or datetime.now(timezone.utc)
    marker = await db.data_migrations.find_one({"_id": MARKER}) or {}
    plan = Plan()
    await plan.load(db, (*BILLING, *SIMPLE, "companies", "jobs", "applications", "cvs", "notifications", "company_reviews"))
    if not marker.get("history_done"):
        history(plan, now)
    demo(plan, anchor)
    report = {"plan": plan, "history": not marker.get("history_done"), "problems": problems(plan, now, anchor),
              "changed": Counter(name for name, _ in plan.sets)}
    if apply:
        if report["problems"]:
            raise SystemExit("Not written, the dates break the rules:\n  " + "\n  ".join(report["problems"][:40]))
        at_once = asyncio.Semaphore(20)

        async def write(name, _id, values):
            async with at_once:
                await db[name].update_one({"_id": _id}, {"$set": values})
        await asyncio.gather(*(write(name, _id, values) for (name, _id), values in plan.sets.items()))
        await db.data_migrations.update_one({"_id": MARKER}, {
            "$set": {"history_done": True, "anchor": anchor.isoformat(), "last_run_at": now},
            "$push": {"runs": {"at": now, "anchor": anchor.isoformat(), "documents": len(plan.sets)}}}, upsert=True)
    return report


def show(plan: Plan) -> None:
    f = lambda v: f"{_local(v):%d/%m/%Y}"  # noqa: E731
    for name in sorted(plan.docs):
        fields = defaultdict(list)
        for d in plan.docs[name].values():
            for k, v in d.items():
                if isinstance(v, datetime):
                    fields[k].append(_aware(v))
        n = sum(1 for key in plan.sets if key[0] == name)
        print(f"  {name:19s} {n:4d}/{len(plan.docs[name])} changed  " + "; ".join(f"{k} {f(min(v))}-{f(max(v))}" for k, v in fields.items()))
    states = defaultdict(list)
    for j in plan.docs["jobs"].values():
        states[j["status"]].append(_aware(j["deadline"]))
    print("Jobs: " + "; ".join(f"{k} {len(v)} (deadline {f(min(v))}-{f(max(v))})" for k, v in states.items()))
    ends = Counter((s["owner_type"], s.get("plan_code"), s["status"], f(s["period_end"])) for s in plan.docs["subscriptions"].values())
    print("Plans: " + "; ".join(f"{n} {o} {c} {s}, end {e}" for (o, c, s, e), n in sorted(ends.items(), key=str)))
    for company in DEMO:
        apps = sorted((a for a in plan.docs["applications"].values() if a["company_id"] == company), key=lambda a: _aware(a["applied_at"]))
        if apps:
            print(f"  {plan.docs['companies'][ObjectId(company)]['name'][:28]:28s} " + ", ".join(f"{_local(a['applied_at']):%d/%m} {a['status']}" for a in apps))


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--anchor", type=date.fromisoformat, default=datetime.now(VN_TZ).date(), help="YYYY-MM-DD, default: today")
    args = parser.parse_args()

    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        report = await retime(db, args.anchor, apply=args.apply)
    finally:
        mongo.close()
    print(f"Database: {db.name}  ({'APPLY' if args.apply else 'dry run, nothing written'}), anchor {args.anchor:%d/%m/%Y}, "
          f"history part: {'included' if report['history'] else 'already done'}")
    show(report["plan"])
    print(f"Documents changed: {sum(report['changed'].values())}")
    print(f"Rule problems ({len(report['problems'])}): " + ("\n  ".join(["", *report["problems"][:30]]) or "none"))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
