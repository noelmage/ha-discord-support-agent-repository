"""Discord bot entry point for the Home Assistant support agent."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import discord
from discord import app_commands
from discord.ext import tasks

from core import (
    Approval,
    ApprovalStore,
    AuditLog,
    HomeAssistantClient,
    entity_is_ignored,
    format_automatic_diagnostic,
    load_options,
    supervisor_token,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
LOGGER = logging.getLogger("ha-discord-support-agent")

OPTIONS = load_options()
TOKEN = str(OPTIONS["discord_token"])
GUILD_ID = int(OPTIONS["discord_guild_id"])
ALERT_CHANNEL_ID = int(OPTIONS["alert_channel_id"])
AUDIT_CHANNEL_ID = int(OPTIONS["audit_channel_id"])
ALLOWED_USERS = {int(value) for value in OPTIONS["allowed_user_ids"]}
IGNORED_ENTITY_PATTERNS = tuple(
    str(value) for value in OPTIONS.get("ignored_entity_patterns", [])
)
ACTIONABLE_ENTITY_PATTERNS = tuple(
    str(value) for value in OPTIONS.get("actionable_entity_patterns", [])
)
IGNORE_SUGGESTION_OCCURRENCES = int(
    OPTIONS.get("ignore_suggestion_occurrences", 3)
)
IGNORE_SUGGESTION_WINDOW_DAYS = int(
    OPTIONS.get("ignore_suggestion_window_days", 7)
)
MANAGED_UPDATE_ENTITY_IDS = {
    str(value)
    for value in (
        OPTIONS.get("managed_update_entity_ids")
        or ["update.home_assistant_core_update"]
    )
}
APPROVAL_TTL = int(OPTIONS.get("approval_ttl_seconds", 900))
MONITOR_INTERVAL = int(OPTIONS.get("monitor_interval_seconds", 60))
UNAVAILABLE_GRACE = int(OPTIONS.get("unavailable_grace_seconds", 600))
UPDATE_NOTIFICATION_REVISION = 2

STORE = ApprovalStore("/data/approvals.sqlite3")
AUDIT = AuditLog("/data/audit.jsonl")
HA = HomeAssistantClient(supervisor_token())


def authorized(user_id: int) -> bool:
    return user_id in ALLOWED_USERS


def approval_embed(record: Approval) -> discord.Embed:
    embed = discord.Embed(
        title=record.title,
        description=record.summary,
        color=discord.Color.orange(),
        timestamp=datetime.fromisoformat(record.created_at),
    )
    embed.add_field(
        name="Proposed action",
        value=record.action_type.replace("_", " "),
        inline=False,
    )
    embed.add_field(name="Risk", value=record.risk, inline=False)
    embed.add_field(
        name="Expires",
        value=f"<t:{int(datetime.fromisoformat(record.expires_at).timestamp())}:R>",
    )
    embed.set_footer(text=f"Approval ID: {record.id}")
    return embed


class ApprovalView(discord.ui.View):
    def __init__(self, approval_id: str):
        super().__init__(timeout=None)
        self.approval_id = approval_id
        record = STORE.get(approval_id)
        ignore_suggestion = bool(
            record and record.action_type == "ignore_unavailable_entity"
        )

        approve = discord.ui.Button(
            label="Add to ignore list" if ignore_suggestion else "Approve once",
            style=discord.ButtonStyle.success,
            custom_id=f"approval:{approval_id}:approve",
        )
        deny = discord.ui.Button(
            label="Keep monitored" if ignore_suggestion else "Deny",
            style=discord.ButtonStyle.danger,
            custom_id=f"approval:{approval_id}:deny",
        )
        details = discord.ui.Button(
            label="Details",
            style=discord.ButtonStyle.secondary,
            custom_id=f"approval:{approval_id}:details",
        )
        approve.callback = self.approve
        deny.callback = self.deny
        details.callback = self.details
        self.add_item(approve)
        self.add_item(deny)
        self.add_item(details)

    async def _reject_unauthorized(self, interaction: discord.Interaction) -> bool:
        if authorized(interaction.user.id):
            return False
        AUDIT.write(
            "unauthorized_interaction",
            user_id=str(interaction.user.id),
            approval_id=self.approval_id,
        )
        await interaction.response.send_message(
            "You are not authorized to decide this request.", ephemeral=True
        )
        return True

    async def approve(self, interaction: discord.Interaction) -> None:
        if await self._reject_unauthorized(interaction):
            return
        try:
            record = STORE.decide(self.approval_id, "approved", interaction.user.id)
        except (KeyError, RuntimeError, TimeoutError) as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return

        await interaction.response.edit_message(view=None)
        AUDIT.write(
            "approval_decided",
            approval_id=record.id,
            decision="approved",
            user_id=str(interaction.user.id),
        )
        await interaction.followup.send(
            f"Approved by {interaction.user.mention}. Starting the bounded action and verification.",
            ephemeral=False,
        )
        try:
            result = await execute_approved_action(record, user_id=interaction.user.id)
            STORE.set_result(record.id, result)
            await interaction.followup.send(f"**Result**\n{result[:1800]}", ephemeral=False)
            await send_audit_message(
                f"✅ `{record.id}` approved by {interaction.user.mention}; action verified."
            )
        except Exception as error:  # noqa: BLE001
            LOGGER.exception("Approved action failed")
            result = f"Action failed safely: {type(error).__name__}: {error}"
            STORE.set_result(record.id, result)
            await interaction.followup.send(result[:1900], ephemeral=False)
            await send_audit_message(
                f"⚠️ `{record.id}` failed after approval: {type(error).__name__}."
            )

    async def deny(self, interaction: discord.Interaction) -> None:
        if await self._reject_unauthorized(interaction):
            return
        try:
            record = STORE.decide(self.approval_id, "denied", interaction.user.id)
        except (KeyError, RuntimeError, TimeoutError) as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await interaction.response.edit_message(view=None)
        AUDIT.write(
            "approval_decided",
            approval_id=record.id,
            decision="denied",
            user_id=str(interaction.user.id),
        )
        await send_audit_message(f"🛑 `{record.id}` denied by {interaction.user.mention}.")

    async def details(self, interaction: discord.Interaction) -> None:
        if await self._reject_unauthorized(interaction):
            return
        record = STORE.get(self.approval_id)
        if not record:
            await interaction.response.send_message("Approval not found.", ephemeral=True)
            return
        payload = record.action_payload
        if record.action_type == "install_home_assistant_update":
            detail_lines = [
                f"**Entity:** `{payload.get('entity_id', 'unknown')}`",
                f"**Version:** `{payload.get('installed_version', 'unknown')}` → "
                f"`{payload.get('latest_version', 'unknown')}`",
                f"**Release notes:** {payload.get('release_url') or 'Not provided'}",
                "**Safeguards:** exact version re-check, pre-install backup, one-time approval, "
                "post-install version verification.",
            ]
        elif record.action_type == "ignore_unavailable_entity":
            detail_lines = [
                f"**Entity:** `{payload.get('entity_id', 'unknown')}`",
                f"**Observed:** {payload.get('occurrence_count', 'unknown')} offline "
                f"transitions in {payload.get('window_days', 'unknown')} days",
                "**Scope:** Suppresses this support agent's availability monitoring only. "
                "It does not disable or alter the Home Assistant entity.",
                "**Dependency status:** Not classified as an actionable household dependency.",
            ]
        else:
            entity_ids = payload.get("entity_ids", [])
            detail_lines = [
                f"**Entities:** {', '.join(entity_ids[:20]) if entity_ids else 'None'}",
                "This diagnostic reads Home Assistant state only.",
            ]
        details = [
            f"**ID:** `{record.id}`",
            f"**Status:** {record.status}",
            f"**Action:** `{record.action_type}`",
            *detail_lines,
        ]
        await interaction.response.send_message("\n".join(details), ephemeral=True)


class SupportBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.first_state_scan = True
        self.unavailable_since: dict[str, float] = {}
        self.alerted_entities: set[str] = set()
        self.last_unavailable: set[str] = set()
        self.ignore_candidate_since: dict[str, float] = {}
        self.ignore_candidate_counts: dict[str, int] = {}

    async def setup_hook(self) -> None:
        for record in STORE.pending():
            if record.message_id and not record.expired:
                self.add_view(ApprovalView(record.id), message_id=int(record.message_id))
        guild = discord.Object(id=GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        monitor.change_interval(seconds=MONITOR_INTERVAL)
        monitor.start()

    async def on_ready(self) -> None:
        LOGGER.info("Connected as %s (%s)", self.user, self.user.id if self.user else "unknown")
        LOGGER.info(
            "Managed update entities: %s",
            ", ".join(sorted(MANAGED_UPDATE_ENTITY_IDS)),
        )
        AUDIT.write("bot_ready", bot_user_id=str(self.user.id if self.user else "unknown"))


BOT = SupportBot()


async def fetch_message_channel(channel_id: int) -> Any:
    channel = BOT.get_channel(channel_id) or await BOT.fetch_channel(channel_id)
    if not hasattr(channel, "send"):
        raise RuntimeError(f"Configured channel {channel_id} cannot receive messages")
    return channel


async def send_audit_message(message: str) -> None:
    try:
        channel = await fetch_message_channel(AUDIT_CHANNEL_ID)
        await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
    except Exception:  # noqa: BLE001
        LOGGER.exception("Could not post to the audit channel")


async def create_incident(
    *, title: str, summary: str, risk: str, action_type: str, action_payload: dict[str, Any]
) -> Approval:
    record = STORE.create(
        title=title,
        summary=summary,
        risk=risk,
        action_type=action_type,
        action_payload=action_payload,
        ttl_seconds=APPROVAL_TTL,
    )
    channel = await fetch_message_channel(ALERT_CHANNEL_ID)
    view = ApprovalView(record.id)
    message = await channel.send(
        content=" ".join(f"<@{user_id}>" for user_id in sorted(ALLOWED_USERS)),
        embed=approval_embed(record),
        view=view,
        allowed_mentions=discord.AllowedMentions(users=True),
    )
    STORE.attach_message(record.id, message.id, message.channel.id)
    AUDIT.write("incident_created", approval_id=record.id, action_type=action_type)
    await send_audit_message(f"📝 Created approval `{record.id}` for `{action_type}`.")
    return record


async def create_automatic_diagnostic_alert(*, title: str, entity_ids: list[str]) -> None:
    try:
        result = await HA.entity_diagnostics(entity_ids)
        audit_event = "automatic_diagnostic_completed"
    except Exception as error:  # noqa: BLE001
        LOGGER.exception("Automatic entity diagnostic failed")
        result = f"Diagnostic failed: {type(error).__name__}"
        audit_event = "automatic_diagnostic_failed"

    embed = discord.Embed(
        title=title,
        description=format_automatic_diagnostic(", ".join(entity_ids), result),
        color=discord.Color.orange(),
        timestamp=datetime.now(UTC),
    )
    embed.add_field(
        name="Permission",
        value="No approval required — this diagnostic only reads Home Assistant state.",
        inline=False,
    )
    embed.set_footer(text="Automatic diagnostic; no Home Assistant service was called")
    channel = await fetch_message_channel(ALERT_CHANNEL_ID)
    message = await channel.send(
        embed=embed, allowed_mentions=discord.AllowedMentions.none()
    )
    AUDIT.write(
        audit_event,
        entity_count=len(entity_ids),
        message_id=str(message.id),
        channel_id=str(message.channel.id),
    )


async def execute_approved_action(record: Approval, *, user_id: int | None = None) -> str:
    if record.action_type == "read_only_health_check":
        return await HA.health_summary()
    if record.action_type == "read_only_entity_diagnostics":
        return await HA.entity_diagnostics(record.action_payload.get("entity_ids", []))
    if record.action_type == "install_home_assistant_update":
        payload = record.action_payload
        return await HA.install_update(
            allowed_entity_ids=MANAGED_UPDATE_ENTITY_IDS,
            entity_id=str(payload["entity_id"]),
            installed_version=str(payload["installed_version"]),
            latest_version=str(payload["latest_version"]),
        )
    if record.action_type == "ignore_unavailable_entity":
        if user_id is None:
            raise RuntimeError("The deciding user is required for an ignore-list change")
        entity_id = str(record.action_payload["entity_id"])
        STORE.add_runtime_ignore(entity_id, user_id)
        BOT.unavailable_since.pop(entity_id, None)
        BOT.alerted_entities.discard(entity_id)
        BOT.ignore_candidate_since.pop(entity_id, None)
        BOT.ignore_candidate_counts.pop(entity_id, None)
        return (
            f"Added `{entity_id}` to the persistent runtime ignore list. "
            "No restart is required."
        )
    raise RuntimeError("Action is not on the executable allowlist")


async def require_authorized(interaction: discord.Interaction) -> bool:
    if authorized(interaction.user.id):
        return True
    AUDIT.write("unauthorized_command", user_id=str(interaction.user.id))
    await interaction.response.send_message(
        "You are not authorized to use this command.", ephemeral=True
    )
    return False


@BOT.tree.command(name="whoami", description="Show the Discord IDs needed for secure configuration")
async def whoami(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(
        f"User ID: `{interaction.user.id}`\n"
        f"Server ID: `{interaction.guild_id}`\n"
        f"Channel ID: `{interaction.channel_id}`",
        ephemeral=True,
    )


@BOT.tree.command(name="ha-health", description="Run an immediate read-only Home Assistant health check")
async def ha_health(interaction: discord.Interaction) -> None:
    if not await require_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        summary = await HA.health_summary()
    except Exception as error:  # noqa: BLE001
        LOGGER.exception("Health check failed")
        await interaction.followup.send(
            f"Health check failed: {type(error).__name__}", ephemeral=True
        )
        return
    AUDIT.write("health_check", user_id=str(interaction.user.id))
    await interaction.followup.send(summary[:1900], ephemeral=True)


@BOT.tree.command(name="test-incident", description="Post a safe test approval to the alert channel")
async def test_incident(interaction: discord.Interaction) -> None:
    if not await require_authorized(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    record = await create_incident(
        title="Test incident: Home Assistant diagnostic request",
        summary="This validates Discord notification, identity, expiration, and one-time approval handling.",
        risk="None. Approval only reads Home Assistant version and entity counts.",
        action_type="read_only_health_check",
        action_payload={},
    )
    await interaction.followup.send(f"Created test approval `{record.id}`.", ephemeral=True)


async def detect_update_requests(states: list[dict[str, Any]]) -> None:
    for state in states:
        entity_id = str(state.get("entity_id", ""))
        if entity_id not in MANAGED_UPDATE_ENTITY_IDS or state.get("state") != "on":
            continue
        attributes = state.get("attributes") or {}
        installed = str(attributes.get("installed_version") or "unknown")
        latest = str(attributes.get("latest_version") or "unknown")
        if STORE.has_action(
            "install_home_assistant_update",
            entity_id=entity_id,
            latest_version=latest,
            notification_revision=UPDATE_NOTIFICATION_REVISION,
        ):
            LOGGER.info(
                "Existing approval record suppresses duplicate update request for %s %s",
                entity_id,
                latest,
            )
            continue
        title = str(attributes.get("title") or entity_id)
        release_url = str(attributes.get("release_url") or "")
        superseded = STORE.supersede_pending(
            "install_home_assistant_update",
            entity_id=entity_id,
            latest_version=latest,
        )
        if superseded:
            LOGGER.info(
                "Superseded %s older update approval request(s) for %s %s",
                superseded,
                entity_id,
                latest,
            )
        LOGGER.info(
            "Pending managed update detected: %s %s -> %s",
            entity_id,
            installed,
            latest,
        )
        record = await create_incident(
            title=f"Update approval requested: {title} {latest}",
            summary=(
                f"**Assessment**\n`{entity_id}` reports an update from `{installed}` to "
                f"`{latest}`. The exact versions will be re-checked before execution. "
                "Installation will request a Home Assistant backup and will not be considered "
                f"successful until the target version is observed.\n\n"
                f"**Release notes**\n{release_url or 'Not provided by the update entity.'}"
            ),
            risk=(
                "Home Assistant Core will restart briefly. Automations and integrations can be "
                "temporarily unavailable. A backup is mandatory; failure closes without retry."
            ),
            action_type="install_home_assistant_update",
            action_payload={
                "entity_id": entity_id,
                "installed_version": installed,
                "latest_version": latest,
                "release_url": release_url,
                "backup": True,
                "notification_revision": UPDATE_NOTIFICATION_REVISION,
            },
        )
        LOGGER.info(
            "Discord update approval created: %s for %s %s",
            record.id,
            entity_id,
            latest,
        )


async def create_ignore_suggestion(entity_id: str, occurrence_count: int) -> None:
    await create_incident(
        title=f"Routine offline pattern: ignore {entity_id}?",
        summary=(
            f"`{entity_id}` became unavailable {occurrence_count} times within "
            f"{IGNORE_SUGGESTION_WINDOW_DAYS} days. It is not classified as an "
            "actionable household dependency, so no incident was raised. Should the "
            "support agent permanently ignore its availability state?"
        ),
        risk=(
            "Low. This suppresses support-agent availability monitoring for this exact "
            "entity only. It does not disable the entity or change Home Assistant."
        ),
        action_type="ignore_unavailable_entity",
        action_payload={
            "entity_id": entity_id,
            "occurrence_count": occurrence_count,
            "window_days": IGNORE_SUGGESTION_WINDOW_DAYS,
        },
    )


@tasks.loop(seconds=60)
async def monitor() -> None:
    try:
        states = await HA.states()
    except Exception:  # noqa: BLE001
        LOGGER.exception("Home Assistant state poll failed")
        return

    try:
        await detect_update_requests(states)
    except Exception:  # noqa: BLE001
        LOGGER.exception("Update approval detection failed")

    now = asyncio.get_running_loop().time()
    runtime_ignored = STORE.runtime_ignored()
    current = {
        state["entity_id"]
        for state in states
        if state.get("state") == "unavailable"
        and not entity_is_ignored(state["entity_id"], IGNORED_ENTITY_PATTERNS)
        and state["entity_id"] not in runtime_ignored
    }
    actionable_current = {
        entity_id
        for entity_id in current
        if entity_is_ignored(entity_id, ACTIONABLE_ENTITY_PATTERNS)
    }
    if BOT.first_state_scan:
        BOT.last_unavailable = set(current)
        BOT.unavailable_since = {
            entity_id: now for entity_id in actionable_current
        }
        # Existing outages are a baseline, not new incidents.
        BOT.alerted_entities = set(actionable_current)
        BOT.first_state_scan = False
        return

    newly_unavailable = current - BOT.last_unavailable
    BOT.last_unavailable = set(current)
    for entity_id in newly_unavailable:
        occurrence_count = STORE.record_unavailability(
            entity_id,
            window_days=IGNORE_SUGGESTION_WINDOW_DAYS,
        )
        if (
            entity_id not in actionable_current
            and occurrence_count >= IGNORE_SUGGESTION_OCCURRENCES
        ):
            BOT.ignore_candidate_since[entity_id] = now
            BOT.ignore_candidate_counts[entity_id] = occurrence_count

    for entity_id in actionable_current:
        BOT.unavailable_since.setdefault(entity_id, now)
    recovered = set(BOT.unavailable_since) - actionable_current
    for entity_id in recovered:
        BOT.unavailable_since.pop(entity_id, None)
        BOT.alerted_entities.discard(entity_id)
    recovered_candidates = set(BOT.ignore_candidate_since) - current
    for entity_id in recovered_candidates:
        BOT.ignore_candidate_since.pop(entity_id, None)
        BOT.ignore_candidate_counts.pop(entity_id, None)
    candidates = sorted(
        entity_id
        for entity_id, first_seen in BOT.unavailable_since.items()
        if now - first_seen >= UNAVAILABLE_GRACE
        and entity_id not in BOT.alerted_entities
    )
    if candidates:
        batch = candidates[:20]
        BOT.alerted_entities.update(batch)
        await create_automatic_diagnostic_alert(
            title=(
                f"{len(batch)} Home Assistant "
                f"{'entity is' if len(batch) == 1 else 'entities are'} unavailable"
            ),
            entity_ids=batch,
        )

    ignore_candidates = sorted(
        entity_id
        for entity_id, first_seen in BOT.ignore_candidate_since.items()
        if now - first_seen >= UNAVAILABLE_GRACE
        and not STORE.has_ignore_suggestion(entity_id)
    )
    for entity_id in ignore_candidates[:5]:
        await create_ignore_suggestion(
            entity_id,
            BOT.ignore_candidate_counts[entity_id],
        )
        BOT.ignore_candidate_since.pop(entity_id, None)
        BOT.ignore_candidate_counts.pop(entity_id, None)


@monitor.before_loop
async def before_monitor() -> None:
    await BOT.wait_until_ready()


BOT.run(TOKEN, log_handler=None)
