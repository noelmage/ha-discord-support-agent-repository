"""Policy, persistence, and Home Assistant access for the support agent."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Iterator


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def format_automatic_diagnostic(summary: str, result: str, limit: int = 4000) -> str:
    text = f"**Detected**\n{summary}\n\n**Automatic read-only diagnostic**\n{result}"
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def entity_is_ignored(entity_id: str, patterns: list[str] | tuple[str, ...]) -> bool:
    normalized_id = entity_id.casefold()
    return any(
        fnmatchcase(normalized_id, pattern.strip().casefold())
        for pattern in patterns
        if pattern.strip()
    )


@dataclass(frozen=True)
class Approval:
    id: str
    created_at: str
    expires_at: str
    status: str
    title: str
    summary: str
    risk: str
    action_type: str
    action_payload: dict[str, Any]
    message_id: str | None = None
    channel_id: str | None = None
    decided_by: str | None = None
    decided_at: str | None = None
    result: str | None = None

    @property
    def expired(self) -> bool:
        return datetime.fromisoformat(self.expires_at) <= utcnow()


class ApprovalStore:
    """SQLite-backed, atomic, one-time approvals."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as connection:
            with connection:
                yield connection

    def _init_db(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    risk TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    action_payload TEXT NOT NULL,
                    message_id TEXT,
                    channel_id TEXT,
                    decided_by TEXT,
                    decided_at TEXT,
                    result TEXT
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS availability_events (
                    entity_id TEXT NOT NULL,
                    unavailable_at TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS availability_events_entity_time
                ON availability_events (entity_id, unavailable_at)
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_ignored_entities (
                    entity_id TEXT PRIMARY KEY,
                    ignored_at TEXT NOT NULL,
                    ignored_by TEXT NOT NULL
                )
                """
            )

    @staticmethod
    def _from_row(row: sqlite3.Row) -> Approval:
        data = dict(row)
        data["action_payload"] = json.loads(data["action_payload"])
        return Approval(**data)

    def create(
        self,
        *,
        title: str,
        summary: str,
        risk: str,
        action_type: str,
        action_payload: dict[str, Any],
        ttl_seconds: int,
    ) -> Approval:
        created = utcnow()
        record = Approval(
            id=uuid.uuid4().hex[:12],
            created_at=iso(created),
            expires_at=iso(created + timedelta(seconds=ttl_seconds)),
            status="pending",
            title=title,
            summary=summary,
            risk=risk,
            action_type=action_type,
            action_payload=action_payload,
        )
        with self._db() as db:
            db.execute(
                """
                INSERT INTO approvals (
                    id, created_at, expires_at, status, title, summary, risk,
                    action_type, action_payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.created_at,
                    record.expires_at,
                    record.status,
                    record.title,
                    record.summary,
                    record.risk,
                    record.action_type,
                    json.dumps(record.action_payload, separators=(",", ":")),
                ),
            )
        return record

    def attach_message(self, approval_id: str, message_id: int, channel_id: int) -> None:
        with self._db() as db:
            db.execute(
                "UPDATE approvals SET message_id = ?, channel_id = ? WHERE id = ?",
                (str(message_id), str(channel_id), approval_id),
            )

    def get(self, approval_id: str) -> Approval | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        return self._from_row(row) if row else None

    def pending(self) -> list[Approval]:
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM approvals WHERE status = 'pending'"
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def has_action(
        self,
        action_type: str,
        *,
        entity_id: str,
        latest_version: str,
        notification_revision: int,
    ) -> bool:
        """Suppress only delivered, active requests or completed decisions."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM approvals WHERE action_type = ?", (action_type,)
            ).fetchall()
        for row in rows:
            record = self._from_row(row)
            payload = record.action_payload
            if (
                payload.get("entity_id") != entity_id
                or payload.get("latest_version") != latest_version
                or int(payload.get("notification_revision", 1))
                != notification_revision
            ):
                continue
            if record.status in {"approved", "denied"}:
                return True
            if record.status == "pending" and record.message_id and not record.expired:
                return True
        return False

    def record_unavailability(
        self,
        entity_id: str,
        *,
        window_days: int,
        observed_at: datetime | None = None,
    ) -> int:
        """Record an offline transition and return occurrences in the rolling window."""
        observed = observed_at or utcnow()
        cutoff = iso(observed - timedelta(days=window_days))
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM availability_events WHERE unavailable_at < ?",
                (cutoff,),
            )
            db.execute(
                "INSERT INTO availability_events (entity_id, unavailable_at) VALUES (?, ?)",
                (entity_id, iso(observed)),
            )
            row = db.execute(
                """
                SELECT COUNT(*) AS occurrence_count
                FROM availability_events
                WHERE entity_id = ? AND unavailable_at >= ?
                """,
                (entity_id, cutoff),
            ).fetchone()
        return int(row["occurrence_count"])

    def runtime_ignored(self) -> set[str]:
        with self._db() as db:
            rows = db.execute(
                "SELECT entity_id FROM runtime_ignored_entities"
            ).fetchall()
        return {str(row["entity_id"]) for row in rows}

    def add_runtime_ignore(self, entity_id: str, user_id: int) -> None:
        with self._db() as db:
            db.execute(
                """
                INSERT INTO runtime_ignored_entities (entity_id, ignored_at, ignored_by)
                VALUES (?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    ignored_at = excluded.ignored_at,
                    ignored_by = excluded.ignored_by
                """,
                (entity_id, iso(utcnow()), str(user_id)),
            )

    def has_ignore_suggestion(self, entity_id: str) -> bool:
        """Do not repeatedly ask after a delivered suggestion or a decision."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM approvals WHERE action_type = 'ignore_unavailable_entity'"
            ).fetchall()
        for row in rows:
            record = self._from_row(row)
            if record.action_payload.get("entity_id") != entity_id:
                continue
            if record.status in {"approved", "denied"}:
                return True
            if record.status == "pending" and record.message_id:
                return True
        return False

    def supersede_pending(
        self, action_type: str, *, entity_id: str, latest_version: str
    ) -> int:
        """Atomically invalidate older buttons for the same entity and release."""
        superseded: list[str] = []
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """
                SELECT * FROM approvals
                WHERE action_type = ? AND status = 'pending'
                """,
                (action_type,),
            ).fetchall()
            for row in rows:
                record = self._from_row(row)
                payload = record.action_payload
                if (
                    payload.get("entity_id") == entity_id
                    and payload.get("latest_version") == latest_version
                ):
                    superseded.append(record.id)
            for approval_id in superseded:
                db.execute(
                    "UPDATE approvals SET status = 'superseded' WHERE id = ?",
                    (approval_id,),
                )
        return len(superseded)

    def decide(self, approval_id: str, decision: str, user_id: int) -> Approval:
        if decision not in {"approved", "denied"}:
            raise ValueError("Invalid decision")
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            if not row:
                raise KeyError("Approval not found")
            record = self._from_row(row)
            if record.status != "pending":
                raise RuntimeError(f"Approval is already {record.status}")
            if record.expired:
                db.execute(
                    "UPDATE approvals SET status = 'expired' WHERE id = ?",
                    (approval_id,),
                )
                raise TimeoutError("Approval expired")
            decided_at = iso(utcnow())
            db.execute(
                """
                UPDATE approvals
                SET status = ?, decided_by = ?, decided_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (decision, str(user_id), decided_at, approval_id),
            )
            updated = db.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        return self._from_row(updated)

    def set_result(self, approval_id: str, result: str) -> None:
        with self._db() as db:
            db.execute(
                "UPDATE approvals SET result = ? WHERE id = ?",
                (result[:4000], approval_id),
            )


class AuditLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, event: str, **fields: Any) -> None:
        entry = {"at": iso(utcnow()), "event": event, **fields}
        with self._lock, self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")


def validate_update_state(
    state: dict[str, Any],
    *,
    allowed_entity_ids: set[str],
    expected_entity_id: str,
    expected_installed_version: str,
    expected_latest_version: str,
) -> dict[str, Any]:
    """Fail closed if the approved update no longer exactly matches reality."""
    entity_id = str(state.get("entity_id", ""))
    attributes = state.get("attributes") or {}
    installed = str(attributes.get("installed_version", ""))
    latest = str(attributes.get("latest_version", ""))
    if expected_entity_id not in allowed_entity_ids:
        raise PermissionError("Update entity is not on the managed allowlist")
    if entity_id != expected_entity_id:
        raise RuntimeError("Home Assistant returned an unexpected entity")
    if state.get("state") != "on":
        raise RuntimeError("The approved update is no longer available")
    if installed != expected_installed_version or latest != expected_latest_version:
        raise RuntimeError(
            "Installed or available version changed after approval was requested"
        )
    return attributes


class HomeAssistantClient:
    """Narrow Home Assistant client through the internal Supervisor proxy."""

    def __init__(self, token: str, base_url: str = "http://supervisor/core/api"):
        if not token:
            raise ValueError("SUPERVISOR_TOKEN is unavailable")
        self.base_url = base_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> Any:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(
            timeout=timeout, headers=self.headers
        ) as session:
            async with session.request(
                method,
                f"{self.base_url}/{path.lstrip('/')}",
                json=payload,
            ) as response:
                response.raise_for_status()
                if response.content_length == 0:
                    return None
                text = await response.text()
                return json.loads(text) if text else None

    async def _get(self, path: str) -> Any:
        return await self._request("GET", path)

    async def _post(self, path: str, payload: dict[str, Any]) -> Any:
        return await self._request("POST", path, payload)

    async def config(self) -> dict[str, Any]:
        return await self._get("config")

    async def states(self) -> list[dict[str, Any]]:
        return await self._get("states")

    async def state(self, entity_id: str) -> dict[str, Any]:
        return await self._get(f"states/{entity_id}")

    async def health_summary(self) -> str:
        config = await self.config()
        states = await self.states()
        unavailable = [s["entity_id"] for s in states if s.get("state") == "unavailable"]
        unknown = [s["entity_id"] for s in states if s.get("state") == "unknown"]
        lines = [
            f"Home Assistant {config.get('version', 'unknown')} is reachable.",
            f"Entities: {len(states)} total, {len(unavailable)} unavailable, {len(unknown)} unknown.",
        ]
        if unavailable:
            preview = ", ".join(unavailable[:10])
            suffix = "" if len(unavailable) <= 10 else f" (+{len(unavailable) - 10} more)"
            lines.append(f"Unavailable: {preview}{suffix}")
        return "\n".join(lines)

    async def entity_diagnostics(self, entity_ids: list[str]) -> str:
        all_states = {state["entity_id"]: state for state in await self.states()}
        lines: list[str] = []
        for entity_id in entity_ids[:20]:
            state = all_states.get(entity_id)
            if not state:
                lines.append(f"{entity_id}: no longer present")
                continue
            changed = state.get("last_changed", "unknown")
            lines.append(f"{entity_id}: {state.get('state')} (changed {changed})")
        return "\n".join(lines) or "No entities were supplied."

    async def install_update(
        self,
        *,
        allowed_entity_ids: set[str],
        entity_id: str,
        installed_version: str,
        latest_version: str,
    ) -> str:
        current = await self.state(entity_id)
        attributes = validate_update_state(
            current,
            allowed_entity_ids=allowed_entity_ids,
            expected_entity_id=entity_id,
            expected_installed_version=installed_version,
            expected_latest_version=latest_version,
        )
        supported_features = int(attributes.get("supported_features", 0))
        if not supported_features & 1:
            raise RuntimeError("This update entity does not support installation")
        if not supported_features & 4:
            raise RuntimeError("This update does not support a pre-install backup")

        service_data: dict[str, Any] = {
            "entity_id": entity_id,
            "backup": True,
        }
        if supported_features & 2:
            service_data["version"] = latest_version
        try:
            await self._post(
                "services/update/install",
                service_data,
            )
        except asyncio.TimeoutError:
            # Core updates can keep the REST action open longer than the normal
            # API timeout or terminate the connection while Core restarts. The
            # action has already been submitted; never retry it. Continue into
            # state-based verification, which will distinguish success from a
            # genuine failure.
            pass
        return await self.wait_for_update(entity_id, latest_version)

    async def wait_for_update(
        self, entity_id: str, target_version: str, timeout_seconds: int = 720
    ) -> str:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        last_observation = "Home Assistant has not yet reported a result"
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(15)
            try:
                current = await self.state(entity_id)
            except Exception as error:  # Core can be briefly unavailable while restarting.
                last_observation = f"Home Assistant temporarily unavailable ({type(error).__name__})"
                continue
            attributes = current.get("attributes") or {}
            installed = str(attributes.get("installed_version", ""))
            last_observation = (
                f"state={current.get('state')}, installed={installed or 'unknown'}"
            )
            if current.get("state") == "off" and installed == target_version:
                return (
                    f"Verified `{entity_id}` at `{target_version}` after a successful "
                    "backup-backed installation."
                )
        raise TimeoutError(
            f"Update verification timed out after {timeout_seconds} seconds; "
            f"last observation: {last_observation}"
        )


def load_options(path: str | Path = "/data/options.json") -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        options = json.load(handle)
    required = (
        "discord_token",
        "discord_guild_id",
        "alert_channel_id",
        "audit_channel_id",
    )
    missing = [name for name in required if not options.get(name)]
    if missing:
        raise ValueError(f"Missing required options: {', '.join(missing)}")
    if not options.get("allowed_user_ids"):
        raise ValueError("allowed_user_ids must contain at least one Discord user ID")
    return options


def supervisor_token() -> str:
    return os.environ.get("SUPERVISOR_TOKEN", "")
