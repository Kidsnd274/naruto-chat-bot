"""Settings backed by the database, cached in memory.

Reads come from the cache, so they are cheap enough to do on every message.
Every save refreshes the cache and notifies listeners, so changes apply
without a restart.
"""

from dataclasses import dataclass
import json
import logging
from typing import Any, Callable

from naruto.db.database import Database
from naruto.settings.registry import REGISTRY, Setting, SettingError

logger = logging.getLogger(__name__)

Listener = Callable[[str, Any], None]


@dataclass
class HistoryEntry:
    id: int
    key: str
    old_value: Any  # None when the old value was the default
    new_value: Any  # None when reset to default
    old_is_default: bool
    new_is_default: bool
    changed_at: int
    changed_by: str


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@dataclass
class ChatOverride:
    key: str
    value: Any
    updated_at: int
    updated_by: str


class ChatSettings:
    """Settings as one chat sees them: its overrides of per-chat settings,
    otherwise the global values. Read once when made, so take a fresh one
    for each request."""

    def __init__(self, service: "SettingsService", chat_id: int,
                 overrides: dict[str, ChatOverride]):
        self.service = service
        self.chat_id = chat_id
        self.overrides = overrides

    def get(self, key: str) -> Any:
        override = self.overrides.get(key)
        return override.value if override is not None else self.service.get(key)

    __getitem__ = get

    def is_overridden(self, key: str) -> bool:
        return key in self.overrides


class SettingsService:
    def __init__(self, db: Database, registry: dict[str, Setting] | None = None):
        self.db = db
        self.registry = registry or REGISTRY
        self._values: dict[str, Any] = {}
        self._overridden: set[str] = set()
        self._listeners: list[Listener] = []
        self.reload()

    # ----------------------------------------------------------------- read

    def reload(self) -> None:
        values = {key: setting.default for key, setting in self.registry.items()}
        overridden = set()
        for row in self.db.query("SELECT key, value FROM settings"):
            setting = self.registry.get(row["key"])
            if setting is None:
                continue  # a setting removed from the code; kept for history
            try:
                values[row["key"]] = setting.validate(json.loads(row["value"]))
                overridden.add(row["key"])
            except (SettingError, json.JSONDecodeError) as exc:
                logger.warning(
                    "Stored value for %s is invalid (%s); using the default.",
                    row["key"], exc,
                )
        self._values = values
        self._overridden = overridden

    def get(self, key: str) -> Any:
        try:
            return self._values[key]
        except KeyError:
            raise KeyError(f"unknown setting {key!r}") from None

    __getitem__ = get

    def is_default(self, key: str) -> bool:
        return key not in self._overridden

    def definition(self, key: str) -> Setting:
        try:
            return self.registry[key]
        except KeyError:
            raise SettingError(f"Unknown setting {key}.") from None

    # ---------------------------------------------------------------- write

    def set(self, key: str, value: Any, *, actor: str) -> Any:
        """Validate and store a value. Storing the default removes the
        override, so later default changes apply."""
        setting = self.definition(key)
        value = setting.validate(value)
        if value == setting.default:
            self._write(key, actor, reset=True)
        else:
            self._write(key, actor, value=value)
        return value

    def set_from_form(self, key: str, raw: str | None, *, actor: str) -> Any:
        return self.set(key, self.definition(key).parse_form(raw), actor=actor)

    def reset(self, key: str, *, actor: str) -> None:
        self.definition(key)
        self._write(key, actor, reset=True)

    def revert(self, key: str, *, actor: str) -> bool:
        """Go back to the value before the latest change. Returns False when
        there is no history to revert."""
        history = self.history(key, limit=1)
        if not history:
            return False
        last = history[0]
        if last.old_is_default:
            self.reset(key, actor=actor)
        else:
            self.set(key, last.old_value, actor=actor)
        return True

    def set_many(self, values: dict[str, Any], *, actor: str) -> list[str]:
        """Validate every value first, then store them all in one
        transaction (a lab activation: all of a candidate's changes or none).
        Returns the keys that changed."""
        checked = {key: self.definition(key).validate(value) for key, value in values.items()}
        with self.db.transaction():
            changed = [key for key, value in checked.items()
                       if self._write_row(key, actor, value=value,
                                          reset=value == self.registry[key].default)]
        if changed:
            self.reload()
            for key in changed:
                logger.info("Setting %s changed by %s", key, actor)
                self._notify(key)
        return changed

    def _write(self, key: str, actor: str, *, value: Any = None, reset: bool = False) -> None:
        """Store ``value`` (which may be None for nullable settings), or
        delete the override when ``reset``."""
        with self.db.transaction():
            changed = self._write_row(key, actor, value=value, reset=reset)
        if not changed:
            return
        self.reload()
        logger.info("Setting %s changed by %s", key, actor)
        self._notify(key)

    def _write_row(self, key: str, actor: str, *, value: Any, reset: bool) -> bool:
        """The row and its history entry, inside the caller's transaction.
        False when nothing changes."""
        old_row = self.db.query_one("SELECT value FROM settings WHERE key = ?", (key,))
        old_json = old_row["value"] if old_row else None
        new_json = None if reset else _dump(value)
        if old_json == new_json:
            return False
        ts = self.db.now()
        if new_json is None:
            self.db.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            self.db.execute(
                "INSERT INTO settings (key, value, updated_at, updated_by) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(key) DO UPDATE SET "
                "value = excluded.value, updated_at = excluded.updated_at, "
                "updated_by = excluded.updated_by",
                (key, new_json, ts, actor),
            )
        self.db.execute(
            "INSERT INTO settings_history (key, old_value, new_value, changed_at, changed_by) "
            "VALUES (?, ?, ?, ?, ?)",
            (key, old_json, new_json, ts, actor),
        )
        return True

    def _notify(self, key: str) -> None:
        new_value = self.get(key)
        for listener in list(self._listeners):
            try:
                listener(key, new_value)
            except Exception:
                logger.exception("Settings listener failed for %s", key)

    # ------------------------------------------------------------ per chat

    def for_chat(self, chat_id: int) -> ChatSettings:
        return ChatSettings(self, chat_id, self.chat_overrides(chat_id))

    def chat_overrides(self, chat_id: int) -> dict[str, ChatOverride]:
        overrides = {}
        for row in self.db.query("SELECT * FROM chat_settings WHERE chat_id = ?", (chat_id,)):
            setting = self.registry.get(row["key"])
            if setting is None or not setting.per_chat:
                continue  # no longer overridable; kept until reset
            try:
                value = setting.validate(json.loads(row["value"]))
            except (SettingError, json.JSONDecodeError) as exc:
                logger.warning("Chat %s's value for %s is invalid (%s); using the global one.",
                               chat_id, row["key"], exc)
                continue
            overrides[row["key"]] = ChatOverride(row["key"], value, row["updated_at"],
                                                 row["updated_by"])
        return overrides

    def set_for_chat(self, chat_id: int, key: str, value: Any, *, actor: str) -> Any:
        """Override a per-chat setting for one chat. Unlike global settings,
        an override equal to the global value is kept: it stays put if the
        global value changes later."""
        setting = self.definition(key)
        if not setting.per_chat:
            raise SettingError(f"{setting.label} can't be set per chat.")
        value = setting.validate(value)
        self.db.execute(
            "INSERT INTO chat_settings (chat_id, key, value, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(chat_id, key) DO UPDATE SET "
            "value = excluded.value, updated_at = excluded.updated_at, "
            "updated_by = excluded.updated_by",
            (chat_id, key, _dump(value), self.db.now(), actor))
        logger.info("Setting %s for chat %s changed by %s", key, chat_id, actor,
                    extra={"chat_id": chat_id})
        return value

    def set_for_chat_from_form(self, chat_id: int, key: str, raw: str | None, *,
                               actor: str) -> Any:
        return self.set_for_chat(chat_id, key, self.definition(key).parse_form(raw), actor=actor)

    def reset_for_chat(self, chat_id: int, key: str, *, actor: str) -> bool:
        """Back to the global value. Returns False if there was no override."""
        removed = self.db.execute("DELETE FROM chat_settings WHERE chat_id = ? AND key = ?",
                                  (chat_id, key)).rowcount > 0
        if removed:
            logger.info("Setting %s for chat %s reset to the global value by %s", key,
                        chat_id, actor, extra={"chat_id": chat_id})
        return removed

    def overrides_of(self, key: str) -> dict[int, Any]:
        """chat_id -> value, for every chat overriding ``key``."""
        setting = self.definition(key)
        values = {}
        for row in self.db.query("SELECT chat_id, value FROM chat_settings WHERE key = ?",
                                 (key,)):
            try:
                values[row["chat_id"]] = setting.validate(json.loads(row["value"]))
            except (SettingError, json.JSONDecodeError):
                continue
        return values

    def chats_overriding(self) -> dict[int, int]:
        """chat_id -> number of overrides, for the Chats page."""
        return {row[0]: row[1] for row in self.db.query(
            "SELECT chat_id, COUNT(*) FROM chat_settings GROUP BY chat_id")}

    # -------------------------------------------------------------- history

    def history(self, key: str | None = None, *, limit: int = 20) -> list[HistoryEntry]:
        sql = "SELECT * FROM settings_history"
        params: tuple = ()
        if key is not None:
            sql += " WHERE key = ?"
            params = (key,)
        sql += " ORDER BY id DESC LIMIT ?"
        entries = []
        for row in self.db.query(sql, (*params, limit)):
            setting = self.registry.get(row["key"])
            default = setting.default if setting else None
            entries.append(HistoryEntry(
                id=row["id"],
                key=row["key"],
                old_value=default if row["old_value"] is None else json.loads(row["old_value"]),
                new_value=default if row["new_value"] is None else json.loads(row["new_value"]),
                old_is_default=row["old_value"] is None,
                new_is_default=row["new_value"] is None,
                changed_at=row["changed_at"],
                changed_by=row["changed_by"],
            ))
        return entries

    def last_changed(self, key: str) -> HistoryEntry | None:
        entries = self.history(key, limit=1)
        return entries[0] if entries else None

    # ------------------------------------------------------------ listeners

    def on_change(self, listener: Listener) -> None:
        self._listeners.append(listener)
