# Home Assistant Discord Support Agent

This local Home Assistant app provides private Discord incident alerts and
one-time, expiring approval requests.

## Availability policy

Unavailable entities are observations, not incidents, by default. Only exact
entities or glob patterns in `actionable_entity_patterns` can generate an
availability alert:

```yaml
actionable_entity_patterns:
  - "binary_sensor.critical_*"
  - "sensor.freezer_temperature"
```

This list is the explicit contract for entities whose loss breaks an automation
or household service and may require human intervention. The default is empty,
so ordinary power-state behavior such as a television going offline when turned
off remains silent.

The app records available-to-unavailable transitions. After three transitions
within seven days (configurable), it asks once in Discord whether a
non-actionable entity should be added to its persistent runtime ignore list.
**Add to ignore list** affects only this app's monitoring; it does not alter the
Home Assistant entity. **Keep monitored** records the decision and prevents
repeat prompts. Existing `ignored_entity_patterns` remain supported for
configuration-managed exclusions.

## Update approval workflow

The app manages only the update entities explicitly listed in
`managed_update_entity_ids`. The default and currently approved entry is:

```yaml
managed_update_entity_ids:
  - "update.home_assistant_core_update"
```

When an allowlisted entity reports an update, the app posts a Discord request
containing the installed version, target version, release-notes URL, risks, and
safeguards. It never installs merely because an update was detected.

An installation occurs only after an authorized Discord user selects
**Approve once** before the request expires. Immediately before calling
`update.install`, the app:

1. Re-reads the exact entity.
2. Verifies it is still allowlisted and still reports an update.
3. Verifies the installed and target versions exactly match the approved request.
4. Verifies the entity supports a pre-install backup.

The service call requests both the approved target version and a backup. The
request is recorded as successful only after Home Assistant reports the update
entity off and the installed version equal to the target. A denial, expiration,
version mismatch, unsupported backup, action error, or verification timeout
fails closed and is written to the audit log.

The app does not accept arbitrary service names, shell commands, or
model-generated executable payloads.

## Discord permissions

Use only the `bot` and `applications.commands` OAuth scopes and grant:

- View Channels
- Send Messages
- Embed Links
- Read Message History
- Use Application Commands

Do not grant Administrator or server-management permissions.

## Data and security

- Home Assistant is reached only through the internal Supervisor proxy.
- The Discord token remains in protected Home Assistant app options.
- Approval state is stored in `/data/approvals.sqlite3`.
- Operational events are appended to `/data/audit.jsonl`.
- Only Discord user IDs in `allowed_user_ids` can approve or deny.
- Duplicate requests for the same entity and target release are suppressed.

Use `/ha-health` for a read-only health check and `/test-incident` to validate
identity checks and one-time approval behavior without changing Home Assistant.
