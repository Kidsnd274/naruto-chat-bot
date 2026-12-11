"""Shared objects used by the Telegram handlers, the web admin and the
background jobs. Everything runs in one process on one asyncio loop."""

import asyncio
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
import time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from naruto.bootstrap import Bootstrap
from naruto.db.board import BoardRepository
from naruto.db.chats import ChatRepository
from naruto.db.database import Database
from naruto.db.digests import DigestRepository
from naruto.db.history import HistoryRepository
from naruto.db.logs import LogRepository
from naruto.db.members import MemberRepository
from naruto.db.memory import NoteRepository
from naruto.db.messages import MessageRepository
from naruto.db.model_requests import ModelRequestRepository
from naruto.db.people import PeopleRepository
from naruto.db.plans import PlanRepository
from naruto.db.reminders import ReminderRepository
from naruto.db.runs import AgentRunRepository
from naruto.llm import LLMClient
from naruto.settings.seed import SeedData
from naruto.settings.service import SettingsService

if TYPE_CHECKING:
    from naruto.importer.service import ImportService
    from naruto.lab.service import LabService
    from naruto.memory.history import LiveArchiver
    from naruto.memory.keeper import MemoryKeeper
    from naruto.research import ResearchClient
    from naruto.tg.access import ChatAccess


@dataclass
class BotIdentity:
    id: int
    username: str
    name: str


@dataclass
class RuntimeStatus:
    """What the dashboard shows. Updated by the bot and the health check."""
    started_at: float = field(default_factory=time.time)
    bot: BotIdentity | None = None
    can_read_all_group_messages: bool | None = None
    telegram_connected: bool = False
    telegram_error: str | None = None
    last_update_at: float | None = None
    llm_reachable: bool | None = None
    llm_models: list[str] = field(default_factory=list)
    llm_error: str | None = None
    llm_checked_at: float | None = None


@dataclass
class Services:
    bootstrap: Bootstrap
    db: Database
    settings: SettingsService
    chats: ChatRepository
    people: PeopleRepository
    members: MemberRepository
    messages: MessageRepository
    logs: LogRepository
    runs: AgentRunRepository
    boards: BoardRepository
    plans: PlanRepository
    notes: NoteRepository
    digests: DigestRepository
    reminders: ReminderRepository
    history: HistoryRepository
    requests: ModelRequestRepository
    llm: LLMClient
    seed: SeedData = field(default_factory=SeedData)
    status: RuntimeStatus = field(default_factory=RuntimeStatus)
    access: "ChatAccess | None" = None  # set once the Telegram bot exists
    telegram: Any = None  # the telegram.Bot, set once it exists
    imports: "ImportService | None" = None  # set by main (needs an upload directory)
    keeper: "MemoryKeeper | None" = None  # digest and notes upkeep, set by main
    archiver: "LiveArchiver | None" = None  # monthly history of live chat, set by main
    lab: "LabService | None" = None  # the prompt lab, set by main
    # Web research over A2A, set by main (the lab sets a scripted one); None: no research.
    research: "ResearchClient | None" = None
    # One history job (an import's stages, a live month) per chat at a time.
    history_locks: defaultdict = field(default_factory=lambda: defaultdict(asyncio.Lock))
    reply_locks: defaultdict[int, asyncio.Lock] = field(
        default_factory=lambda: defaultdict(asyncio.Lock))
    _chat_work: Counter[int] = field(default_factory=Counter)

    @classmethod
    def create(cls, bootstrap: Bootstrap, db: Database, seed: SeedData | None = None) -> "Services":
        settings = SettingsService(db)
        people = PeopleRepository(db)
        requests = ModelRequestRepository(db)
        return cls(
            bootstrap=bootstrap,
            db=db,
            settings=settings,
            chats=ChatRepository(db),
            people=people,
            members=MemberRepository(db, people),
            messages=MessageRepository(db),
            logs=LogRepository(db),
            runs=AgentRunRepository(db),
            boards=BoardRepository(db),
            plans=PlanRepository(db),
            notes=NoteRepository(db),
            digests=DigestRepository(db),
            reminders=ReminderRepository(db),
            history=HistoryRepository(db),
            requests=requests,
            llm=LLMClient(settings, bootstrap.openai_api_key, requests,
                          image_api_key=bootstrap.image_api_key),
            seed=seed or SeedData(),
        )

    def timezone(self) -> tzinfo:
        name = self.settings["general.timezone"]
        if name:
            return ZoneInfo(name)
        return datetime.now().astimezone().tzinfo

    @contextmanager
    def chat_work(self, chat_id: int):
        """Track work that can write chat data after an await, for group reset."""
        self._chat_work[chat_id] += 1
        try:
            yield
        finally:
            self._chat_work[chat_id] -= 1
            if not self._chat_work[chat_id]:
                del self._chat_work[chat_id]

    def chat_busy(self, chat_id: int) -> bool:
        lock = self.reply_locks.get(chat_id)
        return self._chat_work[chat_id] > 0 or (lock is not None and lock.locked())

    def time(self) -> float:
        """The current Unix time. The wall clock, except in a prompt-lab
        sandbox, which runs on its scenario's time (Database.clock)."""
        return self.db.clock()

    def now(self) -> datetime:
        """The current time in the configured time zone (see time())."""
        return datetime.fromtimestamp(self.time(), self.timezone())

    def is_owner(self, user_id: int | None) -> bool:
        owner = self.bootstrap.owner_user_id
        return owner is not None and user_id == owner
