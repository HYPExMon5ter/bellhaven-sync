# Writeup

## Matching approach

The scraper crawls every internal link on the Bellhaven site instead of trusting the paginated directory. That is
how it found Bellhaven Meadows of Findlay, which is linked only from the homepage. That makes 35 locations.

Each location is matched to CRM accounts by normalized address: street number, street name with St/Street and
NW/Northwest style differences removed, plus city or zip. Address comes first because names are the least
reliable field after acquisitions and rebrands. A name match is only a fallback for when the CRM address is
unusable (Ashtabula had a PO Box), and only if the administrator contact doesn't contradict the website. That
rule is what stopped the Colorado "Amberly Manor" and Juniper's "Union Square Senior Living" from being matched
to Bellhaven communities.

Several accounts at one address are one facility. I keep one copy (preferring the one already under Bellhaven,
then billing history, administrator, phone, name) and mark the others with `duplicate_of_account` and Inactive,
since the API has no merge or delete.

Every parent change goes through the billing SOP. Marietta and Tiffin had revenue and open AR, so their old
accounts were left untouched, new accounts were created under Bellhaven, and `chow_current_account` links old to
new. Lima, Zanesville, Kettering and Findlay had no open AR, so they were re-parented directly.

Two judgment calls:
- **Sandusky** sits under Bellhaven but is gone from the site, and Millstone already has an account at the same
  address. It has revenue and AR, so I kept it and linked it to Millstone's existing account rather than create
  a third record for the same facility.
- **Alliance and Coldwater** are also gone from the site, with no evidence of a new owner. I set them to Needs
  Review with a note rather than guess Inactive or a new parent.

Each proposal carries a pass/warning/fail checklist, and its confidence is derived from that checklist. Nothing
is written without approval. Decisions are fingerprinted, so daily re-runs never re-propose them, and every
approval re-checks the account before writing. Final state: a fresh run matches all 35 locations and produces
zero proposals.

## How I used AI tools

Claude Code was the engineer; I acted as product owner and reviewer. I had it explore the website and API
before writing any code. I chose a deterministic Python/FastAPI/SQLite stack with no LLM in the pipeline, so
results are reproducible and explainable. Then I made it re-verify its output against the brief. That review
caught real bugs:
- The SOP wasn't applied to accounts with no parent.
- A name-similarity score would have matched "Springfield Gardens" to "Bellhaven Gardens of Springfield".
- A tie between three identical Kettering accounts was reported as high confidence.

32 tests cover the matching rules, the SOP, re-run safety and undo.

## What I'd build next

- **Ownership research for Needs Review accounts:** pull CMS Care Compare and state licensing ownership data to
  find where facilities like Alliance and Coldwater went, instead of leaving them for a human.
- **Every operator, not just Bellhaven:** per-parent scraper configuration, so the same pipeline keeps all
  ownership links current.
- **Shared database with reviewer logins and an audit trail** of who approved what, so it can run in CI or as a
  hosted service rather than on one machine.
- **Faster review at volume:** sortable and filterable queue columns (status, confidence, type), pagination with
  jump-to-page, and the ability to edit a proposed value before approving instead of only approve or reject.
- **Contact and phone sync:** two matched facilities list a different administrator than the website, and phone
  numbers are compared but never updated today.
- **Standard address validation** (USPS) in place of hand-maintained abbreviation rules.
