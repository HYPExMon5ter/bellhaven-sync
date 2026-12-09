"""Local review app: a reviewer approves or rejects each proposal. Only approval writes."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterator

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .apply import apply_proposal, revert_proposal
from .config import PROJECT_ROOT, Settings, load_settings
from .crm import CrmClient
from .matching import STATUS_ACTIVE, STATUS_INACTIVE, STATUS_NEEDS_REVIEW
from .models import VERDICT_FOR, Confidence, ProposalKind, Verdict
from .pipeline import run_pipeline
from .store import Status, Store, StoredProposal

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")

# Plain-English names and explanations, in the order the queue shows them.
KINDS: dict[str, dict[str, str]] = {
    ProposalKind.CHOW: {
        "label": "Change of ownership",
        "explain": "The facility changed owners, but its old account has billing history AND an unpaid balance. "
        "The billing rule says keep the old account untouched, give the facility a new account under the "
        "right owner, and link the two.",
    },
    ProposalKind.UPDATE: {
        "label": "Fix an existing account",
        "explain": "The right account exists but some details are wrong: an old name, a wrong address or zip, "
        "or it sits under the wrong parent company (moved directly because the billing rule allows it).",
    },
    ProposalKind.DUPLICATE: {
        "label": "Duplicate account",
        "explain": "The same facility is in the CRM more than once. One copy is kept; the extra copy is marked "
        "as a duplicate of it and set to Inactive. Nothing is deleted.",
    },
    ProposalKind.CREATE: {
        "label": "Missing account",
        "explain": "Bellhaven's website lists this community but the CRM has no account for it. A new account "
        "is created under Bellhaven.",
    },
    ProposalKind.NOT_ON_WEBSITE: {
        "label": "No longer on Bellhaven's website",
        "explain": "The CRM says Bellhaven owns it, but Bellhaven's website doesn't list it anymore.",
    },
}

CONFIDENCE_TEXT = {
    Confidence.HIGH: "Every check passed",
    Confidence.MEDIUM: "Has a warning: read it before approving",
    Confidence.LOW: "A check failed: probably reject",
}

ALLOWED_STATUSES = {STATUS_ACTIVE, STATUS_INACTIVE, STATUS_NEEDS_REVIEW}

VERDICT_TEXT = {
    Verdict.APPROVE: {
        "label": "Recommended: Approve",
        "short": "Approve",
        "explain": "Every check passed and the change follows the assessment's rules.",
    },
    Verdict.REVIEW: {
        "label": "Recommended: Read the warning, then approve",
        "short": "Review, then approve",
        "explain": "The change follows the rules, but something below needs a human look. Approve if it looks "
        "fine; reject only if you know it's wrong.",
    },
    Verdict.REJECT: {
        "label": "Recommended: Reject",
        "short": "Reject",
        "explain": "A check failed, so this change is probably wrong.",
    },
}


def recommendation(p: StoredProposal) -> dict[str, Any]:
    verdict = VERDICT_FOR[Confidence(p.confidence)]
    concerns = [c for c in p.payload["checks"] if c["status"] in ("warn", "fail")]
    return {"verdict": verdict.value, "concerns": concerns, **VERDICT_TEXT[verdict]}


def decision_conflict(p: StoredProposal) -> str | None:
    """Explain when a decision goes against the recommendation, so mistakes stand out."""
    verdict = VERDICT_FOR[Confidence(p.confidence)]
    if p.status is Status.REJECTED and verdict is not Verdict.REJECT:
        return "You rejected this, but it's recommended to approve it."
    if p.status is Status.APPLIED and verdict is Verdict.REJECT:
        return "You approved this, but it's recommended to reject it."
    return None


def _follows_billing_rule(p: StoredProposal) -> bool:
    """Re-verify from the actual writes: a preserved account must never get a new parent_id."""
    rule = p.payload.get("billing_rule")
    if not rule:
        return True
    preserve = rule["lifetime_revenue"] > 0 and rule["outstanding_ar"] > 0
    writes = [op for op in p.payload["operations"] if op.get("account_id") == rule["account_id"]]
    moves_parent = any("parent_id" in op["fields"] for op in writes)
    links = any("chow_current_account" in op["fields"] for op in writes)
    return (not moves_parent and links) if preserve else moves_parent


def _assessment_checklist(store: Store, run: dict[str, Any] | None, crm_url: str) -> dict[str, Any]:
    proposals = store.list()
    counts = store.counts()
    live = [p for p in proposals if p.status is not Status.SUPERSEDED]
    report = run["report"] if run else {"locations": [], "unlisted_accounts": []}
    by_status = {s: sum(1 for r in report["locations"] if r["status"] == s) for s in ("confident_match", "needs_fix", "new")}

    statuses_used = {
        op["fields"]["status"] for p in live for op in p.payload["operations"] if "status" in op["fields"]
    }
    duplicates = [p for p in live if p.kind == ProposalKind.DUPLICATE]
    dup_ok = all(
        set(op["fields"]) >= {"duplicate_of_account", "status"} and op["fields"]["status"] == STATUS_INACTIVE
        for p in duplicates
        for op in p.payload["operations"]
    )
    billing = [p for p in live if p.payload.get("billing_rule")]
    billing_ok = all(_follows_billing_rule(p) for p in billing)
    last_decision = store.last_decision_at()
    verified = (
        run is not None
        and counts["pending"] == 0
        and run["summary"]["queue"]["new"] == 0
        and (last_decision is None or run["finished_at"] >= last_decision)
    )

    def item(ok: bool | None, title: str, detail: str) -> dict[str, Any]:
        return {"ok": ok, "title": title, "detail": detail}

    build = [
        item(
            bool(run and run["summary"]["locations_scraped"]),
            "1. Scraper pulls every Bellhaven location (name, address, city, state, zip, care offerings)",
            f"{run['summary']['locations_scraped']} communities found on the website. The crawler follows every "
            "link, so communities that appear only on the homepage are found too."
            if run else "Run the pipeline first.",
        ),
        item(
            bool(run),
            "2. Matching links each location to the right CRM account and classifies it",
            f"Correct already: {by_status['confident_match']} · need a fix: {by_status['needs_fix']} · "
            f"missing from CRM: {by_status['new']} · under Bellhaven but not on the website: "
            f"{len(report['unlisted_accounts'])}. See “All locations” for every one."
            if run else "Run the pipeline first.",
        ),
        item(
            True,
            "3. Review app shows each change with evidence; nothing is written without approval",
            "Every proposal has a plain-English summary, a checklist and a before/after table. Only the "
            "Approve button writes to the CRM, and it re-checks the account first.",
        ),
        item(
            (PROJECT_ROOT / "deploy" / "bellhaven-sync.cron").exists(),
            "4. Built to run daily, and re-runs don't re-propose decided items",
            "Schedule: deploy/bellhaven-sync.cron (daily at 06:00). "
            + (f"Last run skipped {run['summary']['queue']['skipped_decided']} already-decided item(s)." if run else ""),
        ),
    ]
    rules = [
        item(
            dup_ok,
            "Duplicates: losing copy gets duplicate_of_account = kept account's id, and status Inactive",
            f"{len(duplicates)} duplicate proposal(s), all written that way." if dup_ok
            else "A duplicate proposal doesn't follow the convention. Investigate before approving.",
        ),
        item(
            statuses_used <= ALLOWED_STATUSES,
            "Only the allowed status values are used (Active, Inactive, Needs Review)",
            "Used: " + (", ".join(sorted(statuses_used)) or "none yet"),
        ),
        item(
            billing_ok,
            "Billing rule: an account with billing history AND an unpaid balance is never moved",
            f"{len(billing)} proposal(s) change ownership. Each one is re-verified against the actual writes in "
            "the table below." if billing_ok else "A proposal breaks the billing rule. Do not approve it.",
        ),
    ]
    conflicts = [p for p in live if decision_conflict(p)]
    submit = [
        item(
            not conflicts,
            "Your decisions match the recommendations",
            "No conflicts." if not conflicts else
            f"{len(conflicts)} decision(s) go against the recommendation. Open each one and use the undo "
            "button if it was a mistake: " + "; ".join(f"#{p.id} {p.title}" for p in conflicts),
        ),
        item(
            counts["pending"] == 0 or None,  # None = still to do (amber), not broken
            "Review queue is empty (the finished submission is a corrected CRM)",
            f"{counts['pending']} proposal(s) still waiting. Unapproved proposals score the same as doing nothing."
            if counts["pending"] else f"All done: {counts['applied']} applied, {counts['rejected']} rejected.",
        ),
        item(
            counts["failed"] == 0,
            "No failed writes",
            f"{counts['failed']} approved proposal(s) failed to write. Open them to see the error and retry."
            if counts["failed"] else "Every approved change reached the CRM.",
        ),
        item(
            verified or None,
            "CRM verified: a fresh run finds nothing left to fix",
            "After approving, click “Run pipeline now”. This passes when that run produces no new proposals."
            if not verified else "The latest run, made after your last decision, found nothing new.",
        ),
    ]
    manual = [
        ("demo-show", "Demo video: show a few proposals with their evidence"),
        ("demo-approve", "Demo video: approve one proposal"),
        ("demo-reject", "Demo video: reject one proposal"),
        ("demo-crm", f"Demo video: show the approved change in the CRM browser ({crm_url})"),
        ("demo-share", "Demo video link is set to “anyone with the link can view”"),
        ("writeup", "Writeup: matching approach, how AI tools were used, what you'd build next, and your choices "
                    "(duplicates, Needs Review, change-of-ownership)"),
        ("time", "Actual time spent filled in honestly"),
        ("repo", "Repo is public (or shared zip/Drive link) and pasted into the form"),
    ]  # fmt: skip
    return {
        "sections": [("What to build", build), ("CRM rules from the brief", rules), ("Submission", submit)],
        "manual": manual,
        "billing": billing,
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(title="Bellhaven sync review")
    app.add_api_route("/favicon.ico", lambda: HTMLResponse(status_code=204), include_in_schema=False)

    def get_store() -> Iterator[Store]:
        store = Store(settings.db_path)
        try:
            yield store
        finally:
            store.close()

    def render(request: Request, name: str, store: Store, **context: object) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            name,
            {
                "counts": store.counts(),
                "kinds": KINDS,
                "confidence_text": CONFIDENCE_TEXT,
                "crm_url": settings.crm_browser_url,
                "follows_billing_rule": _follows_billing_rule,
                "recommendation": recommendation,
                "decision_conflict": decision_conflict,
                **context,
            },
        )

    @app.get("/")
    def index() -> RedirectResponse:
        return RedirectResponse("/checklist", status_code=303)

    @app.get("/checklist", response_class=HTMLResponse)
    def checklist(request: Request, store: Store = Depends(get_store)):
        run = store.latest_run()
        return render(request, "checklist.html", store, run=run, **_assessment_checklist(store, run, settings.crm_browser_url))

    @app.get("/proposals", response_class=HTMLResponse)
    def list_proposals(request: Request, status: Status = Status.PENDING, store: Store = Depends(get_store)):
        proposals = store.list(status)
        groups = [(kind, [p for p in proposals if p.kind == kind]) for kind in KINDS]
        high = [p for p in proposals if p.confidence == Confidence.HIGH]
        return render(
            request, "list.html", store, status=status, groups=[g for g in groups if g[1]], high_count=len(high)
        )

    @app.get("/proposals/{proposal_id}", response_class=HTMLResponse)
    def show_proposal(request: Request, proposal_id: int, store: Store = Depends(get_store)):
        proposal = store.get(proposal_id)
        if proposal is None:
            raise HTTPException(404)
        return render(request, "detail.html", store, p=proposal)

    def _next(store: Store, after_id: int) -> RedirectResponse:
        pending = store.list(Status.PENDING)
        if not pending:
            return RedirectResponse("/checklist", status_code=303)
        later = [p for p in pending if p.id > after_id]
        return RedirectResponse(f"/proposals/{(later or pending)[0].id}", status_code=303)

    def _approve(store: Store, proposal: StoredProposal) -> Status:
        if proposal.status not in (Status.PENDING, Status.FAILED):
            raise HTTPException(409, f"Proposal is already {proposal.status}")
        with CrmClient(settings.api_url, settings.api_token) as crm:
            return apply_proposal(store, crm, proposal)

    @app.post("/proposals/approve-high-confidence")
    def approve_high_confidence(store: Store = Depends(get_store)) -> RedirectResponse:
        for proposal in store.list(Status.PENDING):
            if proposal.confidence == Confidence.HIGH:
                _approve(store, proposal)
        return RedirectResponse("/proposals", status_code=303)

    @app.post("/proposals/{proposal_id}/approve")
    def approve(proposal_id: int, request: Request, store: Store = Depends(get_store)) -> RedirectResponse:
        proposal = store.get(proposal_id)
        if proposal is None:
            raise HTTPException(404)
        outcome = _approve(store, proposal)
        if outcome is Status.FAILED:
            return RedirectResponse(f"/proposals/{proposal_id}", status_code=303)
        if request.query_params.get("from") == "list":
            return RedirectResponse("/proposals", status_code=303)
        return _next(store, proposal_id)

    @app.post("/proposals/{proposal_id}/reject")
    def reject(proposal_id: int, request: Request, store: Store = Depends(get_store)) -> RedirectResponse:
        proposal = store.get(proposal_id)
        if proposal is None:
            raise HTTPException(404)
        if proposal.status not in (Status.PENDING, Status.FAILED):
            raise HTTPException(409, f"Proposal is already {proposal.status}")
        store.set_status(proposal_id, Status.REJECTED)
        if request.query_params.get("from") == "list":
            return RedirectResponse("/proposals", status_code=303)
        return _next(store, proposal_id)

    @app.post("/proposals/{proposal_id}/reopen")
    def reopen(proposal_id: int, store: Store = Depends(get_store)) -> RedirectResponse:
        proposal = store.get(proposal_id)
        if proposal is None:
            raise HTTPException(404)
        if proposal.status is not Status.REJECTED:
            raise HTTPException(409, "Only a rejected proposal can be reopened")
        store.reopen(proposal_id)
        return RedirectResponse(f"/proposals/{proposal_id}", status_code=303)

    @app.post("/proposals/{proposal_id}/revert")
    def revert(proposal_id: int, store: Store = Depends(get_store)) -> RedirectResponse:
        proposal = store.get(proposal_id)
        if proposal is None:
            raise HTTPException(404)
        if not proposal.results:
            raise HTTPException(409, "Nothing was written for this proposal, so there is nothing to undo")
        with CrmClient(settings.api_url, settings.api_token) as crm:
            revert_proposal(store, crm, proposal)
        return RedirectResponse(f"/proposals/{proposal_id}", status_code=303)

    @app.post("/run")
    def trigger_run(store: Store = Depends(get_store)) -> RedirectResponse:
        run_pipeline(settings, store)
        return RedirectResponse("/checklist", status_code=303)

    @app.get("/report", response_class=HTMLResponse)
    def report(request: Request, store: Store = Depends(get_store)):
        return render(request, "report.html", store, run=store.latest_run())

    return app
