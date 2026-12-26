# vaultwares-api — state

Read this first every session; update it before you stop. Keep it under about 200 lines: history goes to
`docs/state/SESSIONS.md` (newest first) or a dated file under `docs/state/`.

Owner: michael
Last updated: Sat, 12 Dec 2026 17:40 (Claude, cloud session, ownership sweep)

## Mandate

Not recorded in michael's words yet. The README describes it as: the core VaultWares API: auth, DB-backed
telemetry, normalized monitor APIs, logging integration and local-first multimodal AI/media pipelines (formerly
`vaultwares-pipelines`).

## Live now

Not checked: this file was created from a cloud session that can't reach the PC. Version in the repo:
`pyproject.toml` 0.1.50, `package.json` 0.1.7.

## In flight

- Dependabot PR #104 (filelock bump), open.
- Thu, 24 Dec 2026: PR #117, term counts leave out videos the sites hide; waits for michael.
- Fri, 25 Dec 2026: term searches and term pages count videos without rebuilding the hidden set for every term (v0.1.61); waits for michael.
- Fri, 25 Dec 2026: the API can start fetch runs on another machine (`PROMKING_FETCH_HOST`), and `requirements-server.txt` is the short package list for a server without models (v0.1.62). Live on greencloud since Fri, 25 Dec 2026 23:53. v0.1.63 corrects how those runs start: until it is merged every fetch fails.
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
