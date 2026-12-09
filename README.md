# bellhaven-sync

Keeps the CRM's picture of Bellhaven Senior Living accurate. Every day it scrapes
Bellhaven's public website, matches each community to a CRM account, and queues
proposed fixes. A reviewer approves or rejects each fix in a small local web app.
**Nothing is written to the CRM without an approval.**

The matching approach, judgment calls and next steps are written up in
[WRITEUP.md](WRITEUP.md).

## Results

Starting CRM: 121 accounts. First run against the website's 35 communities:

| Outcome | Count | Examples |
|---|---|---|
| Already correct | 12 | Goshen, Defiance, Altoona |
| Account fixed in place | 13 | outdated names (Riverbend Manor → Chagrin Falls), PO Box street, wrong zip, re-parented from Harborview / Cedar Trail / no parent |
| Duplicate retired | 7 | Monroe ×2, Kettering ×2, Owosso, Port Clinton, Erie |
| Change of ownership (billing SOP) | 3 | Marietta, Tiffin (new accounts + `chow_current_account`), Sandusky (linked to Millstone's existing account) |
| Missing account created | 4 | Batavia, Carlisle, Amberly Manor (Hudson), Union Square |
| Not on website → Needs Review | 2 | Alliance, Coldwater |

All 29 proposals were reviewed and approved. A fresh run afterwards matches all
35 communities and proposes nothing.

## Setup

Requires [uv](https://docs.astral.sh/uv/) (Python 3.12+).

```sh
uv sync
cp .env.example .env   # then put your CRM API token in it
```

Optional environment variables: `BELLHAVEN_BASE_URL` (default: the sandbox host)
and `BELLHAVEN_DB_PATH` (default: `data/bellhaven_sync.db`).

## Usage

```sh
uv run bellhaven-sync run     # scrape + match + queue proposals
uv run bellhaven-sync serve   # review app at http://127.0.0.1:8000
uv run pytest                 # tests
```

The review app has four pages:

| Page | What it's for |
|---|---|
| **Checklist** (home) | Every requirement from the brief, checked live, plus a billing-rule audit of every ownership change, re-verified against the actual writes |
| **To review** | The queue, grouped by type, with Approve/Reject on each row |
| **Approved / Rejected / Failed / Out of date** | Past decisions, with undo |
| **All locations** | How every website community lined up with the CRM in the latest run |

Every proposal has a plain-English summary, a "what to check" hint, a
side-by-side website-vs-CRM table, and an exact list of what gets written. Links
open the matching account in the read-only CRM browser.

### Confidence comes from a checklist
Each proposal carries checks in two groups: *is this the right facility and
account?* and *does the change follow the rules?* Each check passes, warns,
fails, or is context only. Confidence is derived from them, never set by hand:

| Confidence | Meaning |
|---|---|
| High | every check passed |
| Medium | at least one warning (e.g. administrator differs, tied duplicate copies, owner unknown) |
| Low | a check failed |

Each proposal shows a recommendation next to its buttons: **Approve** (high),
**Review, then approve** (medium) or **Reject** (low). The warnings or failures
behind it are listed there too. High-confidence proposals can be approved in
bulk.

### Undoing a decision
- **Rejected by mistake:** "Undo rejection" sends it back to the queue. Nothing
  was written, so nothing needs restoring.
- **Approved by mistake:** "Undo approval" writes every changed field back to
  its previous value. It refuses if someone has edited those fields in the CRM
  since. The API can't delete, so an account the proposal created is set to
  Inactive and hidden from matching. Approving again reactivates that same
  account instead of creating a second one.
- Any decision that goes against the recommendation is flagged on the proposal,
  in the lists, and on the checklist.

## How it works

```
src/bellhaven_sync/
  scraper.py    crawl the website → Location records
  crm.py        paginated API client (list / get / create / patch)
  normalize.py  address, name and care-type normalization
  matching.py   pure: locations + CRM snapshot → proposals (with checklists) + report
  store.py      SQLite review queue, keyed by proposal fingerprint
  apply.py      applies an approved proposal (resumable, stale-checked) or undoes one
  pipeline.py   one end-to-end run
  web.py        FastAPI + Jinja review app (templates/)
  cli.py        `bellhaven-sync run` / `bellhaven-sync serve`
tests/          matching rules, billing SOP, re-run safety, apply/undo, scraper, pages
deploy/         daily schedule
```

### Scraping
The crawler follows every internal link instead of trusting the paginated
directory. The directory lists 34 communities. The 35th, a new acquisition,
is linked only from the homepage.

### Matching
1. **Address first.** Names are unreliable (renames, rebrands, legacy owner names),
   so the primary key is the normalized address: same street number,
   near-identical street name after normalizing suffixes and directions
   (`Boulevard`→`blvd`, `Northwest`→`nw`), same state, and same city or zip.
2. **Name fallback** applies only when no address matches: a near-identical name
   (whole name, so "Springfield Gardens" never matches "Bellhaven Gardens of
   Springfield") in the same city, and the CRM's administrator contact must not
   contradict the website. This catches bad addresses (e.g. a PO Box) without matching a
   different facility that happens to share a name.
3. **Several accounts at one address** are one facility entered more than once.
   One survivor is kept and the rest are proposed as duplicates. The survivor
   is ranked by yes/no facts: already under Bellhaven › has revenue history ›
   administrator matches › phone matches › name matches. A full tie is broken
   by account id and flagged as a warning.

Outcomes per location: confident match (no change), needs fix (rename, address,
zip, care type, parent), or new (create under Bellhaven). Bellhaven-parented
accounts that don't appear on the site are handled separately (see below).

### Parent changes and the billing SOP
When a matched account sits under the wrong parent, or has no parent at all:
- **`lifetime_revenue > 0` and `outstanding_ar > 0`:** the old account is left
  untouched. A new account is created under Bellhaven, and the old account's
  `chow_current_account` points to it. Both writes are one proposal.
- **Otherwise:** the existing account is re-parented directly.

### Accounts under Bellhaven that the website no longer lists
- If another parent has an account at the same address, the facility was sold.
  With revenue and open AR, the SOP applies: the account is preserved and its
  `chow_current_account` is linked to the buyer's existing account. Otherwise it
  is re-parented and the newer copy is marked as its duplicate.
- With no evidence of a new owner, the account is set to `Needs Review` with a
  note. We can't tell from the site whether it closed or was sold, so it isn't
  deactivated or re-parented on a guess.

Every write appends a `[bellhaven-sync]` line to the account's `note` explaining
why. The one exception is the old account in a CHOW, which the SOP says to leave
exactly as it is apart from the link.

### Safe re-runs
- A proposal's **fingerprint** is a hash of its subject and the exact writes it
  would make. Approved or rejected fingerprints are never re-queued.
- Approved changes show up in the CRM, so the matcher no longer finds a gap.
  Accounts already resolved as duplicates or CHOW predecessors are excluded from
  matching.
- Pending proposals that a later run no longer produces are marked
  `superseded`.
- Before writing, the app re-reads each target account and refuses if it
  changed since the proposal was made.
- Multi-step proposals (CHOW) save progress after each write, so a retry never
  creates a second account.

### Schedule
[`deploy/bellhaven-sync.cron`](deploy/bellhaven-sync.cron) runs the pipeline daily
on the host that serves the review app, so both share the SQLite queue. A
stateless CI runner such as GitHub Actions would need that queue moved to a
shared database first.

## Deliberate non-goals
- Phone numbers are shown as evidence but not synced. They aren't among the
  fields the brief asks us to reconcile.
- No LLM in the pipeline. The rules are deterministic and explainable, and
  ambiguous cases get flagged for a human instead.
