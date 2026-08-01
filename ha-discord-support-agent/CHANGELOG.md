# Changelog

## 0.3.1

- Remove Discord approval buttons from the original message immediately after
  an authorized approve or deny decision.

## 0.3.0

- Make generic unavailable entities silent by default.
- Limit incident diagnostics to explicitly configured actionable dependencies.
- Persist rolling offline-transition history in SQLite.
- Ask once in Discord whether a routinely offline, non-actionable entity should
  be added to the persistent runtime ignore list.
- Add `Add to ignore list`, `Keep monitored`, and tailored detail controls.

## 0.2.1

- Treat a timed-out, already-submitted Core update request as an ambiguous
  acceptance and continue with bounded state-based verification.
- Never retry the install service call after its HTTP connection times out.
- Add regression coverage proving exactly one install submission.

## 0.2.0

- Detect pending updates for explicitly allowlisted Home Assistant update entities.
- Post assessment details and expiring Approve/Deny controls to Discord.
- Add one typed write operation for Home Assistant updates only.
- Revalidate the exact entity and versions immediately before execution.
- Require a pre-install backup and verify the installed target version.
- Suppress duplicate requests per entity and release.

## 0.1.1

- Add exact and glob-style entity ignore patterns.
- Run automatic read-only diagnostics for unavailable entities.
- Keep `/test-incident` as a zero-risk approval-workflow test.
