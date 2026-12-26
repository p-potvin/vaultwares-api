# vaultwares-api — state

Read this first every session; update it before you stop. Keep it under about 200 lines: history goes to
`docs/state/SESSIONS.md` (newest first) or a dated file under `docs/state/`.

Owner: michael
Last updated: Sat, 26 Dec 2026 17:26 (Claude, lighter monitor answers)

## Mandate

Not recorded in michael's words yet. The README describes it as: the core VaultWares API: auth, DB-backed
telemetry, normalized monitor APIs, logging integration and local-first multimodal AI/media pipelines (formerly
`vaultwares-pipelines`).

## Live now

Not checked: this file was created from a cloud session that can't reach the PC. Version in the repo:
`pyproject.toml` 0.1.50, `package.json` 0.1.7.

## In flight

- Sat, 26 Dec 2026: `GET /monitor/work-impact/summary` sends the commit figures instead of every commit (135 KB instead of 5.1 MB), and `/monitor/timeline` stores the Evolution Timeline that Clopeux-Desktop sends every day (files in `/var/lib/vaultwares-api/timeline`) (v0.1.66); waits for michael, before vault-monitor 2.6.0.
- Dependabot PR #104 (filelock bump), open.
- Thu, 24 Dec 2026: PR #117, term counts leave out videos the sites hide; waits for michael.
- Fri, 25 Dec 2026: term searches and term pages count videos without rebuilding the hidden set for every term (v0.1.61); waits for michael.
- Fri, 25 Dec 2026: the API can start fetch runs on another machine (`PROMKING_FETCH_HOST`), and `requirements-server.txt` is the short package list for a server without models (v0.1.62). Live on greencloud since Fri, 25 Dec 2026 23:53. v0.1.63 corrected how those runs start (merged Sat, 26 Dec 2026).
- Sat, 26 Dec 2026: keyword search goes from the matching names to their videos instead of looking up the names of each video (v0.1.65); live since 16:27. Same results and order; see `build_keyword_sql` in `search_rank.py`.
- Sat, 26 Dec 2026: the public pools replace a database connection after 2,000 queries (v0.1.64); live since 15:35. After 25 minutes no connection was above 55 MB. Connections had grown to 230 MB each and greencloud ran out of memory (about 14:50 to 15:25). JIT is off in that Postgres since 15:31; whether JIT was the cause is not proven.
- Fri, 25 Dec 2026: imports no longer create categories from a source's tags (v0.1.60); waits for michael.

## Next actions

This is one of michael's projects (vaultwares-docs `instructions/HOW_WE_WORK.md` section 1): any PR here waits
for his merge.

1. Next session on the PC: fill in Live now (host, port, runnable, verified version) and the Mandate in
   michael's words.

## Operator asks

(none)

## Decisions on record

- Sat, 12 Dec 2026, michael: this project is his (`Owner: michael`).
