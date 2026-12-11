"""Telegram layer: extraction, recording, chat approval, commands, replies."""

import asyncio
import base64
from io import BytesIO
import time
from types import SimpleNamespace
import warnings

import pytest
from PIL import Image
from telegram import (
    Chat,
    ChatMemberMember,
    ChatMemberOwner,
    ChatPermissions,
    Dice,
    Document,
    MessageEntity,
    MessageOriginUser,
    PhotoSize,
    Sticker,
)
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TimedOut

import fakes
from fakes import (ALICE, BOB, BOT_ID, GROUP_ID, OWNER, OWNER_ID, FakeBot, ScriptedLLM,
                   context, message, tool_call, update)
from naruto import markers
from naruto.db import open_database
from naruto.db.messages import IMPORT, NewMessage
from naruto.llm import ChatResult, LLMError
from naruto.services import Services
from naruto.tg import own_messages
from naruto.tg.access import ChatAccess, arrived_late, note_pin, rights_of
from naruto.tg.board import BoardPublisher
from naruto.tg.bot import sanitize_updates
from naruto.tg.commands import GroupCommands, parse_alias_args
from naruto.tg.content import ephemeral_message_id, forwarded_from, media_of, reply_snippet, to_new_message
from naruto.tg.progress import Progress
from naruto.tg.recorder import Recorder
from naruto.tg.references import TARGET_FAILURE_TEXT
from naruto.tg.responder import FAILURE_TEXT, Responder, is_trigger
from naruto.tg.sending import send_ephemeral, send_text, split_message

SUPER_ID = -1004001


@pytest.fixture
def bot():
    return FakeBot()


@pytest.fixture
def wired(services, bot):
    """Recorder, access and responder sharing the services, like TelegramBot."""
    recorder = Recorder(services)
    access = ChatAccess(services, bot)
    services.access = access
    responder = Responder(services, recorder)
    return SimpleNamespace(recorder=recorder, access=access, responder=responder)


def enable(services, chat_id=GROUP_ID, title="BBQ crew"):
    services.chats.upsert_seen(chat_id, title=title)
    services.chats.set_status(chat_id, "enabled")


# ----------------------------------------------------------------- content

def test_to_new_message_maps_fields():
    target = message(10, "when?", sender=BOB)
    msg = message(11, "saturday", reply_to=target, message_thread_id=None)
    record = to_new_message(msg, chat_id=GROUP_ID, bot_id=BOT_ID)
    assert (record.message_id, record.sender_id, record.sender_name, record.sender_username) == \
        (11, 7, "Alice", "alice")
    assert record.date == fakes.T0 and record.reply_to_message_id == 10
    assert record.reply_to_snippet == "Bob: when?"
    assert record.from_bot is False and record.origin_chat_id == GROUP_ID


def test_bot_message_is_marked_from_bot():
    record = to_new_message(message(1, "yo", sender=fakes.BOT_USER), chat_id=GROUP_ID, bot_id=BOT_ID)
    assert record.from_bot


def test_media_refs_keep_file_ids_not_bytes():
    photo = media_of(fakes.photo_message(1))
    assert (photo.kind, photo.file_id, photo.meta["width"]) == ("photo", "big-id", 1280)
    sticker = media_of(message(2, None, sticker=Sticker("s-id", "s-u", 512, 512, False, False,
                                                        "regular", emoji="😂")))
    assert markers.media_marker(sticker.kind, sticker.meta) == "[sticker 😂]"
    doc = media_of(message(3, None, document=Document("d-id", "d-u", file_name="plan.pdf")))
    assert markers.media_marker(doc.kind, doc.meta) == "[file: plan.pdf]"
    dice = media_of(message(4, None, dice=Dice(5, "🎲")))
    assert markers.media_marker(dice.kind, dice.meta) == "[dice 🎲 5]"
    assert media_of(message(5, "plain")) is None


def test_forwarded_from_and_snippets():
    msg = message(1, "fwd", forward_origin=MessageOriginUser(fakes.at(), BOB))
    assert forwarded_from(msg) == "Bob"
    assert reply_snippet(message(2, "hey", sender=fakes.BOT_USER), BOT_ID) == "you: hey"
    long = reply_snippet(message(3, "x" * 500), BOT_ID)
    assert len(long) <= len("Alice: ") + 200 and long.endswith("…")


def test_ephemeral_message_id_reads_api_kwargs():
    msg = message(1, "/enable", api_kwargs={"ephemeral_message_id": 77})
    assert ephemeral_message_id(msg) == 77
    assert ephemeral_message_id(message(2, "/enable")) is None


@pytest.mark.parametrize("kind,meta,expected", [
    ("photo", {}, "[photo]"),
    ("sticker", {}, "[sticker]"),
    ("animation", {}, "[GIF]"),
    ("video_note", {}, "[video message]"),
    ("voice", {}, "[voice message]"),
    ("audio", {"title": "Song"}, "[audio: Song]"),
    ("document", {}, "[file]"),
    ("poll", {"question": "When?"}, "[poll: When?]"),
    ("venue", {"title": "ECP"}, "[venue: ECP]"),
    ("contact", {"name": "Jo"}, "[contact: Jo]"),
    ("mystery", {}, "[media]"),
    (None, {}, ""),
])
def test_media_markers(kind, meta, expected):
    assert markers.media_marker(kind, meta) == expected


def test_message_body_joins_marker_and_caption():
    assert markers.message_body("look", "photo") == "[photo] look"
    assert markers.message_body("", "photo") == "[photo]"
    assert markers.message_body("hi", None) == "hi"


# ---------------------------------------------------------------- recorder

async def test_enabled_group_messages_are_recorded(services, wired, bot):
    enable(services)
    await wired.recorder.on_message(update(message(10, "hello")), context(bot))
    stored = services.messages.get_live(GROUP_ID, 10)
    assert stored.text == "hello" and stored.sender_name == "Alice"
    assert services.members.get(GROUP_ID, 7).username == "alice"
    assert services.chats.get(GROUP_ID).last_activity_at == fakes.T0


async def test_pending_group_records_nothing_and_notifies_owner_once(services, wired, bot):
    await wired.recorder.on_message(update(message(10, "hello")), context(bot))
    await wired.recorder.on_message(update(message(11, "again")), context(bot))
    assert services.chats.get(GROUP_ID).status == "pending"
    assert services.messages.count(GROUP_ID) == 0
    dms = [s for s in bot.sent if s["chat_id"] == OWNER_ID]
    assert len(dms) == 1 and "BBQ crew" in dms[0]["text"]
    buttons = dms[0]["reply_markup"].inline_keyboard[0]
    assert [b.callback_data for b in buttons] == [f"access:approve:{GROUP_ID}",
                                                  f"access:leave:{GROUP_ID}"]


async def test_join_message_for_the_bot_does_not_double_notify(services, wired, bot):
    join = message(1, None, new_chat_members=[fakes.BOT_USER])
    await wired.recorder.on_message(update(join), context(bot))
    assert bot.sent == []  # my_chat_member handles the notification


async def test_commands_and_service_messages_are_not_recorded(services, wired, bot):
    enable(services)
    await wired.recorder.on_message(update(message(1, "/group_info", command=True)), context(bot))
    await wired.recorder.on_message(update(message(2, None, new_chat_title="New")), context(bot))
    renamed = fakes.group(title="New")  # later messages carry the new title
    await wired.recorder.on_message(update(message(3, None, chat=renamed, new_chat_members=[BOB])),
                                    context(bot))
    assert services.messages.count(GROUP_ID) == 0
    assert services.chats.get(GROUP_ID).title == "New"
    assert services.members.get(GROUP_ID, 8).display_name == "Bob"


async def test_media_without_caption_is_recorded_as_marker(services, wired, bot):
    enable(services)
    await wired.recorder.on_message(update(fakes.photo_message(5)), context(bot))
    stored = services.messages.get_live(GROUP_ID, 5)
    assert (stored.media_kind, stored.media_file_id, stored.text) == ("photo", "big-id", "")


async def test_edits_update_stored_text(services, wired, bot):
    enable(services)
    await wired.recorder.on_message(update(message(10, "at 6")), context(bot))
    edited = message(10, "at 7", edit_date=fakes.at(30))
    await wired.recorder.on_edit(update(edited=edited), context(bot))
    stored = services.messages.get_live(GROUP_ID, 10)
    assert stored.text == "at 7" and stored.edit_date == fakes.T0 + 30


async def test_photo_edit_updates_media_and_invalidates_replaced_description(services, wired, bot):
    enable(services)
    repo = services.messages
    original = fakes.photo_message(10, "first caption")
    await wired.recorder.on_message(update(original), context(bot))
    observed = repo.get_live(GROUP_ID, 10)
    assert repo.save_description(observed, "The first picture", "vision-a")

    caption_edit = message(10, None, caption="second caption", edit_date=fakes.at(20),
                           photo=[PhotoSize("rotated-id", "big-u", 1280, 853)])
    await wired.recorder.on_edit(update(edited=caption_edit), context(bot))
    edited = repo.get(observed.id)
    assert (edited.text, edited.media_file_id) == ("second caption", "rotated-id")
    assert repo.descriptions([observed.id]) == {observed.id: "The first picture"}
    assert repo.save_description(observed, "The first picture, with detail", "vision-b")

    replacement = message(10, None, caption="third caption", edit_date=fakes.at(30),
                          photo=[PhotoSize("new-id", "new-u", 1024, 768)])
    await wired.recorder.on_edit(update(edited=replacement), context(bot))
    await wired.recorder.on_message(update(original), context(bot))  # duplicate delivery
    await wired.recorder.on_edit(update(edited=caption_edit), context(bot))  # late delivery
    edited = repo.get(observed.id)
    assert (edited.text, edited.media_file_id, edited.media_file_unique_id) == (
        "third caption", "new-id", "new-u")
    assert edited.media_meta == {"width": 1024, "height": 768}
    assert not repo.save_description(observed, "The old picture", "vision-a")
    assert repo.descriptions([observed.id]) == {}
    assert repo.save_description(edited, "The new picture", "vision-b")
    assert repo.descriptions([observed.id]) == {observed.id: "The new picture"}


async def test_group_upgrade_moves_everything(services, wired, bot):
    enable(services)
    await wired.recorder.on_message(update(message(10, "before")), context(bot))
    await wired.recorder.on_message(update(message(11, None, migrate_to_chat_id=SUPER_ID)),
                                    context(bot))
    supergroup = fakes.group(SUPER_ID, chat_type="supergroup")
    await wired.recorder.on_message(update(message(1, None, chat=supergroup,
                                                   migrate_from_chat_id=GROUP_ID)), context(bot))
    await wired.recorder.on_message(update(message(2, "after", chat=supergroup)), context(bot))
    chat = services.chats.get(SUPER_ID)
    assert chat.enabled and chat.type == "supergroup"
    assert services.messages.count(SUPER_ID) == 2
    assert services.chats.get(GROUP_ID).chat_id == SUPER_ID


async def test_record_sent_ignores_disabled_chats(services, wired, bot):
    services.chats.upsert_seen(GROUP_ID)
    sent = await bot.send_message(GROUP_ID, "hi")
    wired.recorder.record_sent(GROUP_ID, sent)
    assert services.messages.count(GROUP_ID) == 0


# ------------------------------------------------------------------ access

async def test_bot_added_to_group_becomes_pending_and_owner_gets_buttons(services, wired, bot):
    await wired.access.on_my_chat_member(fakes.member_update("member", "left"), context(bot))
    chat = services.chats.get(GROUP_ID)
    assert chat.status == "pending" and chat.membership == "member"
    assert chat.added_by_name == "Alice"
    assert "Added to <b>BBQ crew</b> by <b>Alice</b>" in bot.sent[-1]["text"]


async def test_promotion_updates_rights_without_notifying(services, wired, bot):
    await wired.access.on_my_chat_member(fakes.member_update("member", "left"), context(bot))
    bot.sent.clear()
    await wired.access.on_my_chat_member(
        fakes.member_update("administrator", "member", can_pin=True), context(bot))
    chat = services.chats.get(GROUP_ID)
    assert chat.can_pin is True and chat.can_delete is True and chat.membership == "administrator"
    assert bot.sent == []


def test_rights_of_each_kind_of_member():
    admin = fakes.member_update("administrator", can_pin=True).my_chat_member.new_chat_member
    no_pin = fakes.member_update("administrator", can_pin=False).my_chat_member.new_chat_member
    member = ChatMemberMember(fakes.BOT_USER)
    assert rights_of(admin) == (True, True)
    assert rights_of(no_pin) == (False, True)
    assert rights_of(ChatMemberOwner(fakes.BOT_USER, is_anonymous=False)) == (True, True)
    assert rights_of(member) == (False, False)  # the group's permissions unknown
    assert rights_of(member, ChatPermissions(can_pin_messages=True)) == (True, False)
    assert rights_of(member, ChatPermissions(can_pin_messages=False)) == (False, False)


async def test_a_member_can_pin_where_everyone_may(services, wired, bot):
    """Basic groups let every member pin unless the owner turned it off."""
    enable(services)
    bot.members_can_pin = True
    chat = await wired.access.check_rights(GROUP_ID)
    assert chat.can_pin is True and chat.can_delete is False and chat.membership == "member"
    assert chat.missing_rights() == []


async def test_rights_are_refreshed_where_never_checked(services, wired, bot):
    """Seen live: a group enabled before rights were tracked stayed "not
    checked yet" although the bot had been made an admin there."""
    enable(services)  # never checked
    enable(services, -4002, "Checked")
    services.chats.set_rights(-4002, can_pin=False, can_delete=False)
    enable(services, -4003, "Gone")
    services.chats.set_membership(-4003, "left")
    bot.member = fakes.member_update("administrator", can_pin=True).my_chat_member.new_chat_member

    assert await wired.access.refresh_rights(older_than=3600) == 1
    assert services.chats.get(GROUP_ID).can_pin is True
    assert services.chats.get(-4002).can_pin is False  # checked recently: left alone
    assert services.chats.get(-4003).rights_checked_at is None
    assert await wired.access.refresh_rights() == 2  # everything but the group it left


async def test_pins_teach_the_pin_right(services, wired, bot):
    enable(services)
    services.chats.set_rights(GROUP_ID, can_pin=False, can_delete=False)
    services.boards.set_section(GROUP_ID, "plans", ["BBQ"], actor="t")
    await BoardPublisher(services).publish(bot, services.chats.get(GROUP_ID))
    assert services.chats.get(GROUP_ID).can_pin is True  # the pin worked

    note_pin(services, GROUP_ID, BadRequest("Message to pin not found"))
    assert services.chats.get(GROUP_ID).can_pin is True  # says nothing about rights
    bot.fail_pin = True
    await BoardPublisher(services).publish(bot, services.chats.get(GROUP_ID), fresh=True)
    assert services.chats.get(GROUP_ID).can_pin is False


async def test_readded_enabled_group_stays_enabled(services, wired, bot):
    enable(services)
    await wired.access.on_my_chat_member(fakes.member_update("left", "member"), context(bot))
    assert services.chats.get(GROUP_ID).membership == "left"
    await wired.access.on_my_chat_member(fakes.member_update("member", "left"), context(bot))
    assert services.chats.get(GROUP_ID).enabled
    assert "still enabled" in bot.sent[-1]["text"]


async def test_enable_command_is_owner_only_and_answers_ephemerally(services, wired, bot):
    cmd = message(20, "/enable", sender=ALICE, command=True)
    await wired.access.on_enable_command(update(cmd), context(bot))
    assert services.chats.get(GROUP_ID) is None and bot.sent == []

    cmd = message(21, "/enable", sender=OWNER, command=True,
                  api_kwargs={"ephemeral_message_id": 5})
    await wired.access.on_enable_command(update(cmd), context(bot))
    assert services.chats.get(GROUP_ID).enabled
    reply = bot.sent[-1]
    assert reply["chat_id"] == GROUP_ID
    assert reply["api_kwargs"] == {
        "ephemeral_message_parameters": {"receiver_user_id": OWNER_ID},
        "reply_parameters": {"ephemeral_message_id": 5},
    }
    assert "Missing admin rights: pin messages" in reply["text"]


async def test_disable_command_falls_back_to_dm_when_ephemeral_fails(services, wired, bot):
    enable(services)
    bot.fail_ephemeral = True
    await wired.access.on_disable_command(
        update(message(22, "/disable", sender=OWNER, command=True)), context(bot))
    assert services.chats.get(GROUP_ID).status == "disabled"
    assert bot.sent[-1]["chat_id"] == OWNER_ID
    assert "Disabled" in bot.sent[-1]["text"]


def sent_ago(seconds: int) -> int:
    """The ``offset`` for a message sent ``seconds`` ago."""
    return int(time.time()) - fakes.T0 - seconds


def test_arrived_late_only_within_telegrams_backlog():
    now = fakes.T0 + 10 * 86400
    assert not arrived_late(SimpleNamespace(date=None), now)
    assert not arrived_late(message(1, offset=10 * 86400 - 30), now)
    assert arrived_late(message(1, offset=10 * 86400 - 3600), now)
    assert not arrived_late(message(1, offset=0), now)  # 10 days: not a backlog


async def test_already_enabled_after_an_outage_sends_nothing(services, wired, bot):
    """Commands sent while the bot was offline all arrive when it starts,
    too late for an ephemeral answer; a no-op isn't worth a DM."""
    enable(services)
    bot.fail_ephemeral = True
    for message_id in (30, 31):
        await wired.access.on_enable_command(update(message(
            message_id, "/enable", sender=OWNER, command=True, offset=sent_ago(3 * 3600))),
            context(bot))
    assert services.chats.get(GROUP_ID).enabled
    assert bot.sent == []


async def test_already_enabled_is_never_sent_as_a_dm(services, wired, bot):
    enable(services)
    bot.fail_ephemeral = True
    await wired.access.on_enable_command(update(message(
        32, "/enable", sender=OWNER, command=True, offset=sent_ago(2))), context(bot))
    assert bot.sent == []


async def test_late_command_that_changes_something_still_reports(services, wired, bot):
    enable(services)
    bot.fail_ephemeral = True
    await wired.access.on_disable_command(update(message(
        33, "/disable", sender=OWNER, command=True, offset=sent_ago(3600))), context(bot))
    assert services.chats.get(GROUP_ID).status == "disabled"
    assert bot.sent[-1]["chat_id"] == OWNER_ID
    assert "Disabled" in bot.sent[-1]["text"] and "while I was offline" in bot.sent[-1]["text"]


class FakeQuery:
    def __init__(self, data, user):
        self.data = data
        self.from_user = user
        self.answers = []
        self.edited = None

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, parse_mode=None):
        self.edited = text


async def test_approve_button(services, wired, bot):
    services.chats.upsert_seen(GROUP_ID, title="BBQ crew")
    bot.member = fakes.member_update("administrator", can_pin=True).my_chat_member.new_chat_member
    query = FakeQuery(f"access:approve:{GROUP_ID}", OWNER)
    await wired.access.on_callback(SimpleNamespace(callback_query=query), context(bot))
    chat = services.chats.get(GROUP_ID)
    assert chat.enabled and chat.can_pin
    assert query.edited == "✅ Enabled <b>BBQ crew</b>."


async def test_leave_button_and_non_owner(services, wired, bot):
    services.chats.upsert_seen(GROUP_ID)
    stranger = FakeQuery(f"access:leave:{GROUP_ID}", ALICE)
    await wired.access.on_callback(SimpleNamespace(callback_query=stranger), context(bot))
    assert bot.left == [] and stranger.answers == ["Only the bot's owner can do that."]

    query = FakeQuery(f"access:leave:{GROUP_ID}", OWNER)
    await wired.access.on_callback(SimpleNamespace(callback_query=query), context(bot))
    assert bot.left == [GROUP_ID]
    chat = services.chats.get(GROUP_ID)
    assert chat.status == "disabled" and chat.membership == "left"


async def test_private_messages_only_answer_the_owner(services, wired, bot):
    services.chats.upsert_seen(GROUP_ID, title="BBQ crew")
    dm = Chat(7, "private")
    await wired.access.on_private_message(update(message(1, "hi", chat=dm, bot=bot)), context(bot))
    assert bot.sent == []
    owner_dm = Chat(OWNER_ID, "private")
    await wired.access.on_private_message(
        update(message(2, "/start", sender=OWNER, chat=owner_dm, bot=bot)), context(bot))
    assert "Pending: 1" in bot.sent[-1]["text"]
    assert bot.sent[-1]["reply_markup"] is not None


# ---------------------------------------------------------------- commands

def test_parse_alias_args():
    assert parse_alias_args(["@bob", "Big", "B"]) == ("@bob", "Big B")
    assert parse_alias_args(["bob", "x"]) is None
    assert parse_alias_args(["@bob"]) is None
    assert parse_alias_args(None) is None


async def test_alias_commands_only_in_enabled_groups(services, bot):
    commands = GroupCommands(services)
    services.members.upsert_live(GROUP_ID, 8, "Bob", "bobby")
    alias_update = update(message(1, "/alias @bobby Big B", command=True))
    await commands.alias(alias_update, context(bot, ["@bobby", "Big", "B"]))
    assert bot.sent == []  # unknown chat: silent

    enable(services)
    await commands.alias(alias_update, context(bot, ["@bobby", "Big", "B"]))
    assert services.members.aliases(GROUP_ID, 8) == ["Big B"]
    await commands.alias(alias_update, context(bot, ["@nobody", "x"]))
    assert "I don't know @nobody yet" in bot.sent[-1]["text"]
    await commands.removealias(alias_update, context(bot, ["@bobby", "Big", "B"]))
    assert services.members.aliases(GROUP_ID, 8) == []
    await commands.group_info(alias_update, context(bot))
    assert "Stored messages: 0 live, 0 imported" in bot.sent[-1]["text"]
    assert "- Bob (@bobby)" in bot.sent[-1]["text"]


# --------------------------------------------------------------- responder

class FakeLLM:
    def __init__(self, text="[REPLY] Saturday, believe it!", error=None):
        self.text = text
        self.error = error
        self.calls = []
        self.in_flight = self.waiting = 0

    async def chat(self, messages, *, reasoning=None, max_tokens=None, **kwargs):
        self.calls.append({"messages": messages, "reasoning": reasoning, **kwargs})
        if self.error:
            raise self.error
        return ChatResult(text=self.text, reasoning=None, model="m", latency_ms=5,
                          usage=None, finish_reason="stop")


def test_is_trigger(services):
    identity = services.status.bot
    assert is_trigger(message(1, "hey @Naruto_Bot"), identity)
    assert is_trigger(message(2, "sure", reply_to=message(1, "x", sender=fakes.BOT_USER)), identity)
    assert not is_trigger(message(3, "hey everyone"), identity)
    assert not is_trigger(message(4, "re", reply_to=message(1, "x", sender=BOB)), identity)
    # Seen live: pinning the board produced a service message pointing at
    # the bot's message, which looked like a reply to the bot.
    board = message(90, "📌 Board", sender=fakes.BOT_USER)
    pinned = message(91, None, sender=fakes.BOT_USER, reply_to=board, pinned_message=board)
    assert not is_trigger(pinned, identity)
    sticker = message(5, None, reply_to=board,
                      sticker=Sticker("s", "su", 512, 512, False, False, "regular", emoji="😂"))
    assert is_trigger(sticker, identity)  # a reply with media still counts


async def run_message(wired, bot, msg):
    await wired.recorder.on_message(update(msg), context(bot))
    await wired.responder.on_message(update(msg), context(bot))


async def test_mention_gets_threaded_reply_and_is_recorded(services, wired, bot):
    enable(services)
    llm = FakeLLM()
    services.llm = llm
    await run_message(wired, bot, message(10, "when's the bbq?", sender=BOB))
    await run_message(wired, bot, message(11, "@naruto_bot when is it?"))

    assert len(llm.calls) == 1
    assert llm.calls[0]["reasoning"] is True  # banter thinks briefly (Settings → reasoning)
    request = llm.calls[0]["messages"]
    assert request[-1]["content"].endswith("when is it?")
    assert "@naruto_bot" not in request[-1]["content"]
    reply = bot.sent[-1]
    assert reply["text"] == "Saturday, believe it!"
    assert reply["reply_parameters"].message_id == 11
    assert bot.actions and bot.actions[0][1] == "typing"
    stored = services.messages.get_live(GROUP_ID, 901)  # FakeBot numbers from 901
    assert stored.from_bot and stored.text == "Saturday, believe it!"


async def test_plain_group_chatter_and_disabled_chats_get_no_reply(services, wired, bot):
    llm = FakeLLM()
    services.llm = llm
    await run_message(wired, bot, message(10, "@naruto_bot hello?"))  # pending chat
    enable(services)
    await run_message(wired, bot, message(11, "just chatting"))
    await run_message(wired, bot, fakes.photo_message(12))
    assert llm.calls == []


async def test_model_failure_sends_apology(services, wired, bot):
    enable(services)
    services.llm = FakeLLM(error=LLMError("APIConnectionError"))
    await run_message(wired, bot, message(10, "@naruto_bot hi"))
    assert bot.sent[-1]["text"] == FAILURE_TEXT
    assert bot.sent[-1]["reply_parameters"] is None


async def test_empty_model_answer_sends_nothing(services, wired, bot):
    enable(services)
    services.llm = FakeLLM(text="   ")
    await run_message(wired, bot, message(10, "@naruto_bot hi"))
    assert bot.sent == []


async def select_reference(services, wired, bot, source, trigger, *, answer="Found it.", **args):
    await wired.recorder.on_message(update(trigger), context(bot))
    chat = services.chats.get(trigger.chat_id)
    stored_trigger = services.messages.get_live(trigger.chat_id, trigger.message_id)
    services.llm = ScriptedLLM(
        [tool_call("reference_message", {"message_id": source.id, **args})], answer)
    outcome = await wired.responder.run(bot, chat, trigger, stored_trigger, services.status.bot,
                                        show_typing=False)
    assert outcome.reference.source.id == source.id
    return chat, outcome


@pytest.mark.parametrize("source_topic, expected", [(77, "reply"), (78, "attribution"),
                                                     (None, "attribution")])
async def test_selected_reply_obeys_forum_topic(services, wired, bot, source_topic, expected):
    enable(services, SUPER_ID)
    group = Chat(SUPER_ID, "supergroup", is_forum=True)
    original = fakes.photo_message(190, chat=group, message_thread_id=source_topic,
                                   is_topic_message=True, offset=-1)
    await wired.recorder.on_message(update(original), context(bot))
    source = services.messages.get_live(SUPER_ID, 190)
    if source_topic is None:
        services.db.execute("UPDATE messages SET is_topic_message = NULL WHERE id = ?", (source.id,))
    trigger = message(191, "@naruto_bot find the photo", chat=group, message_thread_id=77,
                      is_topic_message=True)
    chat, outcome = await select_reference(services, wired, bot, source, trigger)
    await wired.responder.deliver(bot, chat, trigger, outcome)
    sent, = bot.sent
    assert (sent["chat_id"], sent["message_thread_id"]) == (SUPER_ID, 77)
    if expected == "reply":
        assert sent["reply_parameters"].message_id == 190
        assert sent["reply_parameters"].quote is None
    else:
        assert sent["reply_parameters"] is None and "Original message by Alice" in sent["text"]
    assert services.runs.get(outcome.run_id).steps[-1]["actual_mode"] == expected


@pytest.mark.parametrize("username, preview, rendered_link", [
    (None, "off", "https://t.me/c/4001/190?thread=77"),
    ("bbq_crew_news", "off", r"https://t.me/bbq\_crew\_news/190?thread=77"),
    ("bbq_crew_news", "source_links", "[Source](https://t.me/bbq_crew_news/190?thread=77)"),
])
async def test_selected_link_uses_live_metadata_and_requested_preview(
        services, wired, bot, username, preview, rendered_link):
    enable(services, SUPER_ID)
    services.settings.set("behaviour.link_preview", preview, actor="test")
    group = Chat(SUPER_ID, "supergroup", username=username, is_forum=True)
    source_msg = message(190, "The plan", chat=group, message_thread_id=77, is_topic_message=True)
    await wired.recorder.on_message(update(source_msg), context(bot))
    source = services.messages.get_live(SUPER_ID, 190)
    trigger = message(191, "@naruto_bot link the original", chat=group, offset=1,
                      message_thread_id=78, is_topic_message=True)
    chat, outcome = await select_reference(services, wired, bot, source, trigger, mode="link")
    await wired.responder.deliver(bot, chat, trigger, outcome)
    sent, = bot.sent
    assert (sent["chat_id"], sent["message_thread_id"], sent["reply_parameters"]) == (SUPER_ID, 78, None)
    assert sent["text"] == f"Found it.\n\n{rendered_link}"
    assert sent["link_preview_options"].is_disabled
    assert services.runs.get(outcome.run_id).steps[-1]["actual_mode"] == "link"


async def test_link_in_basic_group_falls_back_to_reply_in_ordinary_chain(services, wired, bot):
    enable(services)
    await wired.recorder.on_message(update(message(190, "The plan", message_thread_id=99)), context(bot))
    source = services.messages.get_live(GROUP_ID, 190)
    trigger = message(191, "@naruto_bot link the original", offset=1, message_thread_id=55)
    chat, outcome = await select_reference(services, wired, bot, source, trigger, mode="link")
    await wired.responder.deliver(bot, chat, trigger, outcome)
    sent, = bot.sent
    assert sent["message_thread_id"] is None
    assert sent["reply_parameters"].message_id == 190
    assert services.runs.get(outcome.run_id).steps[-1]["reason"] == "link_unavailable"


async def test_imported_source_with_matching_live_id_is_attribution_only(services, wired, bot):
    enable(services)
    services.messages.insert_imported([NewMessage(GROUP_ID, GROUP_ID, IMPORT, 190, "Bob",
                                                   fakes.T0 - 1, text="Archived plan", import_id=1)])
    source, = services.messages.search(GROUP_ID, "Archived")
    await wired.recorder.on_message(update(message(190, "A different live message")), context(bot))
    trigger = message(191, "@naruto_bot link the original from Bob", offset=1)
    chat, outcome = await select_reference(services, wired, bot, source, trigger, mode="link")
    await wired.responder.deliver(bot, chat, trigger, outcome)
    sent, = bot.sent
    assert sent["reply_parameters"] is None and "Imported message by Bob" in sent["text"]
    assert "https://t.me" not in sent["text"]
    assert services.runs.get(outcome.run_id).steps[-1]["reason"] == "imported_source"


async def test_reference_revalidates_after_edit_and_keeps_the_original_target(services, wired, bot):
    enable(services)
    source_msg = fakes.photo_message(190, "🍥 Original", caption_entities=[MessageEntity("bold", 3, 8)])
    await wired.recorder.on_message(update(source_msg), context(bot))
    source = services.messages.get_live(GROUP_ID, 190)
    trigger = message(191, "@naruto_bot quote it", offset=1)
    chat, outcome = await select_reference(services, wired, bot, source, trigger, quote="Original")
    edited = fakes.photo_message(190, "New caption", caption_entities=[MessageEntity("italic", 0, 3)])
    await wired.recorder.on_edit(update(edited=edited), context(bot))
    current = services.messages.get(source.id)
    assert current.text == "New caption" and current.text_entities == [{"type": "italic", "offset": 0, "length": 3}]
    await wired.responder.deliver(bot, chat, trigger, outcome)
    reply = bot.sent[0]["reply_parameters"]
    assert reply.message_id == 190 and reply.quote is None
    assert services.runs.get(outcome.run_id).steps[-1]["reason"] == "quote_changed"


async def test_legacy_quote_uses_original_text_and_a_strict_target(services, wired, bot):
    enable(services)
    source = services.messages.insert_live(NewMessage(GROUP_ID, GROUP_ID, "live", 190, "Bob",
                                                     fakes.T0, text="🍥 Bring the grill"))
    trigger = message(191, "@naruto_bot quote it", offset=1)
    chat, outcome = await select_reference(services, wired, bot, source, trigger, quote="Bring the grill")
    await wired.responder.deliver(bot, chat, trigger, outcome)
    assert bot.sent[0]["reply_parameters"].to_dict() == {
        "allow_sending_without_reply": False, "message_id": 190, "quote": "Bring the grill",
        "quote_position": 3,
    }


async def test_a_pre_upgrade_source_cannot_target_the_same_id_in_the_new_chat(services, wired, bot):
    enable(services)
    await wired.recorder.on_message(update(message(190, "Before the upgrade")), context(bot))
    source = services.messages.get_live(GROUP_ID, 190)
    services.chats.migrate(GROUP_ID, SUPER_ID)
    group = Chat(SUPER_ID, "supergroup")
    await wired.recorder.on_message(update(message(190, "Different message", chat=group, offset=1)),
                                    context(bot))
    trigger = message(191, "@naruto_bot find the original", chat=group, offset=2)
    chat, outcome = await select_reference(services, wired, bot, source, trigger)
    await wired.responder.deliver(bot, chat, trigger, outcome)
    sent, = bot.sent
    assert sent["chat_id"] == SUPER_ID and sent["reply_parameters"] is None
    assert services.runs.get(outcome.run_id).steps[-1]["reason"] == "unverified_coordinates"


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("failure", ["deleted", "telegram", "migrated"])
async def test_unavailable_source_falls_back_without_broadcasting_required_text(
        services, wired, bot, required, failure):
    enable(services)
    await wired.recorder.on_message(update(message(190, "Original")), context(bot))
    source = services.messages.get_live(GROUP_ID, 190)
    trigger = message(191, "@naruto_bot post the reply", offset=1)
    chat, outcome = await select_reference(services, wired, bot, source, trigger,
                                           answer="Requested text.", require_target=required)
    if failure == "deleted":
        services.messages.mark_deleted(source.id)
    elif failure == "telegram":
        bot.send_errors = [BadRequest("Message to be replied not found")]
    else:
        bot.send_errors = [ChatMigrated(SUPER_ID)]
    await wired.responder.deliver(bot, chat, trigger, outcome)
    sent, = bot.sent
    assert sent["chat_id"] == (SUPER_ID if failure == "migrated" else GROUP_ID)
    assert sent["reply_parameters"] is None
    assert len(bot.send_attempts) == (1 if failure == "deleted" else 2)
    if required:
        assert sent["text"] == TARGET_FAILURE_TEXT
    else:
        assert sent["text"].startswith("Requested text.\n\nOriginal message by Alice")
    step = services.runs.get(outcome.run_id).steps[-1]
    assert step["actual_mode"] == ("failure_notice" if required else "attribution")
    assert step["reason"] == {"deleted": "source_unavailable", "telegram": "target_rejected",
                              "migrated": "chat_migrated"}[failure]


@pytest.mark.parametrize("errors", [
    ("Can't parse entities", "Quote text not found"),
    ("Quote text not found", "Can't parse entities"),
])
async def test_quote_rejection_and_markdown_recovery_are_independent(services, wired, bot, errors):
    enable(services)
    await wired.recorder.on_message(update(message(190, "Original passage")), context(bot))
    source = services.messages.get_live(GROUP_ID, 190)
    trigger = message(191, "@naruto_bot quote it", offset=1)
    chat, outcome = await select_reference(services, wired, bot, source, trigger, quote="passage")
    bot.send_errors = [BadRequest(error) for error in errors]
    await wired.responder.deliver(bot, chat, trigger, outcome)
    assert len(bot.send_attempts) == 3
    assert all(a["reply_parameters"].message_id == 190 for a in bot.send_attempts)
    sent, = bot.sent
    assert sent["parse_mode"] is None and sent["reply_parameters"].quote is None
    assert services.runs.get(outcome.run_id).steps[-1]["reason"] == "quote_rejected"


@pytest.mark.parametrize("failure", [None, TimedOut("timeout"), BadRequest("Unknown error")])
async def test_split_reference_records_accepted_chunks_and_cleans_placeholder(
        services, wired, bot, failure):
    enable(services, SUPER_ID)
    group = Chat(SUPER_ID, "supergroup", is_forum=True)
    topic = {"chat": group, "is_topic_message": True, "message_thread_id": 77}
    await wired.recorder.on_message(update(message(190, "Original", **topic)), context(bot))
    source = services.messages.get_live(SUPER_ID, 190)
    trigger = message(191, "@naruto_bot reply to the original", offset=1, **topic)
    chat, outcome = await select_reference(services, wired, bot, source, trigger,
                                           answer="a" * 4000 + "\n\nlast chunk")
    progress = Progress(services, bot, SUPER_ID, 191, skill="banter", after_seconds=0, thread_id=77)
    progress.message = await bot.send_message(SUPER_ID, "Reading…", message_thread_id=77)
    bot.send_errors = [None, failure]
    await wired.responder.deliver(bot, chat, trigger, outcome, progress=progress)
    placeholder, first, last = bot.send_attempts
    assert [s["message_thread_id"] for s in (placeholder, first, last)] == [77, 77, 77]
    assert first["reply_parameters"].message_id == 190 and last["reply_parameters"] is None
    assert len(bot.sent) == (2 if failure else 3) and bot.deleted == [(SUPER_ID, 901)]
    run = services.runs.get(outcome.run_id)
    assert run.reply_message_ids == ([902] if failure else [902, 903])
    assert services.messages.get_live(SUPER_ID, 902).text == "a" * 4000
    step = run.steps[-1]
    assert (step["actual_mode"], step["status"], step["uncertain"]) == (
        "reply", "partial" if failure else "ok", isinstance(failure, TimedOut))


async def test_markdown_failure_falls_back_to_plain_text(services, wired, bot):
    enable(services)
    services.llm = FakeLLM(text="*unbalanced")
    bot.fail_markdown = True
    await run_message(wired, bot, message(10, "@naruto_bot hi"))
    assert bot.sent[-1]["parse_mode"] is None and bot.sent[-1]["text"] == "*unbalanced"


async def test_images_are_downloaded_on_demand(services, wired, bot, monkeypatch):
    enable(services)
    llm = FakeLLM(text="A cat.")
    services.llm = llm
    calls = []

    async def fake_extract(telegram, kind, file_id, meta, max_bytes):
        calls.append(max_bytes)
        return {"kind": "photo", "mime_type": "image/jpeg", "base64": "IMG", "width": 1,
                 "height": 1}, None

    monkeypatch.setattr("naruto.media.extract_stored", fake_extract)
    photo = fakes.photo_message(10, sender=BOB)
    await run_message(wired, bot, photo)
    await run_message(wired, bot, message(11, "@naruto_bot what is this?", reply_to=photo))

    assert calls == [20 * 1024 * 1024]
    parts = llm.calls[0]["messages"][-1]["content"]
    assert parts[-1]["image_url"]["url"] == "data:image/jpeg;base64,IMG"
    assert "A cat." in llm.calls[1]["messages"][-1]["content"]
    assert "IMG" not in str(llm.calls[1])
    assert bot.sent[0]["text"] == "🔎 Checking the photo…"
    await run_message(wired, bot, message(13, "@naruto_bot look again?", reply_to=photo))
    assert len(calls) == 1 and len(llm.calls) == 3
    assert sum(m["text"].startswith("🔎") for m in bot.sent) == 1

    services.settings.set("media.enabled", False, actor="test")
    await run_message(wired, bot, message(12, "@naruto_bot and this?", reply_to=photo))
    assert isinstance(llm.calls[-1]["messages"][-1]["content"], str)


@pytest.mark.parametrize("cached", [False, True])
async def test_quoted_photo_uses_exact_attachment_even_when_refreshing_cache(
        services, wired, bot, monkeypatch, cached):
    enable(services)
    files = {}
    downloads = []
    for color in ("blue", "red"):
        buffer = BytesIO()
        Image.new("RGB", (64, 64), color).save(buffer, format="PNG")
        files[color] = buffer.getvalue()

    async def get_file(file_id):
        downloads.append(file_id)

        async def download_to_memory(out):
            out.write(files[file_id])

        return SimpleNamespace(download_to_memory=download_to_memory)

    monkeypatch.setattr(bot, "get_file", get_file, raising=False)
    original = message(10, None, photo=[PhotoSize("blue", "blue-u", 64, 64)])
    await run_message(wired, bot, original)
    await run_message(wired, bot, message(
        11, None, offset=1, photo=[PhotoSize("red", "red-u", 64, 64)]))
    source = services.messages.get_live(GROUP_ID, 10)
    decoy = services.messages.get_live(GROUP_ID, 11)

    script = ["A blue square.", "Blue."]
    if cached:
        assert services.messages.save_description(source, "A square.", "old-vision")
        script.insert(0, [tool_call("describe_image", {"message_id": source.id, "refresh": True})])
    llm = services.llm = ScriptedLLM(*script)
    question = "@naruto_bot what color is this square?"
    await run_message(wired, bot, message(12, question, offset=2, reply_to=original))

    assert downloads == ["blue"]
    vision = llm.calls[int(cached)]["messages"][-1]["content"]
    assert question in vision[0]["text"]
    assert base64.b64decode(vision[1]["image_url"]["url"].split(",", 1)[1]) == files["blue"]
    reply = llm.calls[-1]["messages"]
    if cached:
        assert f"[Image from the replied-to message {source.id}] A square." in reply[2]["content"]
        assert reply[-1]["content"] == f"Fresh inspection of image in message {source.id}: A blue square."
    else:
        assert f"[Image from the replied-to message {source.id}] A blue square." in reply[-1]["content"]
    assert services.messages.descriptions([source.id, decoy.id]) == {source.id: "A blue square."}
    assert bot.sent[-1]["text"] == "Blue."


@pytest.mark.parametrize("stored_target", [False, True])
async def test_reply_image_with_only_one_source_of_reply_metadata(
        services, wired, bot, monkeypatch, stored_target):
    enable(services)
    photo = fakes.photo_message(10, caption="Road marker", offset=1)
    question = message(11, "@naruto_bot what is the code?", reply_to=photo, offset=2)
    llm = services.llm = ScriptedLLM("The code reads R7XK.", "R7XK.")

    async def extract(*args):
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    if stored_target:
        await wired.recorder.on_message(update(question), context(bot))
        await wired.recorder.on_message(update(photo), context(bot))
        question = message(11, question.text, offset=2)
    await run_message(wired, bot, question)

    question_row = services.messages.get_live(GROUP_ID, 11)
    stored = services.messages.get_live(GROUP_ID, 10)
    expected = {stored.id: "The code reads R7XK."} if stored_target else {}
    assert services.messages.descriptions([0, question_row.id] + list(expected)) == expected
    assert [call["info"].task for call in llm.calls] == ["image", "reply"]
    assert "Caption: Road marker" in llm.calls[0]["messages"][-1]["content"][0]["text"]
    assert "Image from the replied-to message" in llm.calls[1]["messages"][-1]["content"]


async def test_duplicate_photo_and_disabled_media_do_not_download_again(
        services, wired, bot, monkeypatch):
    enable(services)
    downloaded = []

    async def extract(*args):
        downloaded.append(args[2])
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    llm = services.llm = ScriptedLLM("A blue kite.", "A kite.", "A kite.", "I can't see this one.")
    photo = fakes.photo_message(10, caption="@naruto_bot what is this?")
    await run_message(wired, bot, photo)
    await run_message(wired, bot, photo)
    services.settings.set("media.enabled", False, actor="test")
    await run_message(wired, bot, fakes.photo_message(11, caption="@naruto_bot how about this?"))

    assert downloaded == ["big-id"]
    assert [call["info"].task for call in llm.calls] == ["image", "reply", "reply", "reply"]
    assert "Looking at images is turned off" in llm.calls[-1]["messages"][-1]["content"]
    assert sum(item["text"].startswith("🔎") for item in bot.sent) == 1


@pytest.mark.parametrize("reply_cached", [False, True])
async def test_current_and_quoted_photo_each_have_their_description(
        services, wired, bot, monkeypatch, reply_cached):
    enable(services)
    services.settings.set("agent.max_model_requests", 2 if reply_cached else 3, actor="test")
    vision_answers = ["A red kite."] if reply_cached else ["A red kite.", "A blue kite."]
    llm = services.llm = ScriptedLLM(*vision_answers, "I like the red one.")

    async def extract(*args):
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    original = fakes.photo_message(10)
    await run_message(wired, bot, original)
    if reply_cached:
        stored = services.messages.get_live(GROUP_ID, 10)
        assert services.messages.save_description(stored, "A blue kite.", "old-vision")
    await run_message(wired, bot, fakes.photo_message(
        11, caption="@naruto_bot pick one", reply_to=original))
    ids = [services.messages.get_live(GROUP_ID, n).id for n in (11, 10)]
    assert services.messages.descriptions(ids) == dict(zip(ids, ("A red kite.", "A blue kite.")))
    assert len(llm.calls) == len(vision_answers) + 1 and "PIXELS" not in str(llm.calls[-1])
    assert sum(m["text"].startswith("🔎") for m in bot.sent) == 1
    request_text = llm.calls[-1]["messages"][-1]["content"]
    assert f"[Image from the current message {ids[0]}] A red kite." in request_text
    assert f"[Image from the replied-to message {ids[1]}] A blue kite." in request_text


async def test_budget_reserves_answer_after_reading_current_photo(services, wired, bot, monkeypatch):
    enable(services)
    services.settings.set("agent.max_model_requests", 2, actor="test")
    llm = services.llm = ScriptedLLM("A red kite.", "I could see the red one.")
    downloaded = []

    async def extract(telegram, kind, file_id, meta, max_bytes):
        downloaded.append(file_id)
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    original = fakes.photo_message(10)
    await run_message(wired, bot, original)
    await run_message(wired, bot, message(
        11, None, caption="@naruto_bot pick one", reply_to=original,
        photo=[PhotoSize("current-id", "current-u", 1280, 960)]))

    trigger_id = services.messages.get_live(GROUP_ID, 11).id
    reply_id = services.messages.get_live(GROUP_ID, 10).id
    assert downloaded == ["current-id"]
    assert services.messages.descriptions([trigger_id, reply_id]) == {trigger_id: "A red kite."}
    prompt = llm.calls[-1]["messages"][-1]["content"]
    assert "A red kite." in prompt and "No time left" in prompt
    assert bot.sent[-1]["text"] == "I could see the red one."


async def test_replacing_photo_during_inference_discards_description(services, wired, bot, monkeypatch):
    enable(services)

    class ReplacingLLM(ScriptedLLM):
        async def chat(self, messages, **kwargs):
            if kwargs.get("image"):
                replacement = message(10, None, edit_date=fakes.at(10),
                                      photo=[PhotoSize("new-id", "new-u", 640, 480)])
                await wired.recorder.on_edit(update(edited=replacement), context(bot))
            return await super().chat(messages, **kwargs)

    async def extract(*args):
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    llm = services.llm = ReplacingLLM("A stale photo.", "Please resend it.")
    await run_message(wired, bot, fakes.photo_message(10, caption="@naruto_bot what is this?"))

    source = services.messages.get_live(GROUP_ID, 10)
    assert source.media_file_unique_id == "new-u"
    assert services.messages.descriptions([source.id]) == {}
    prompt = llm.calls[-1]["messages"][-1]["content"]
    assert "A stale photo." not in prompt and "photo changed or was removed" in prompt
    assert services.runs.recent()[0][0].steps[0]["vision_status"] == "unavailable"


async def test_cancelled_photo_analysis_cleans_up_progress(services, wired, bot, monkeypatch):
    enable(services)
    services.settings.set("behaviour.progress_after_seconds", 0, actor="test")
    started = asyncio.Event()

    class PausedLLM(ScriptedLLM):
        async def chat(self, messages, **kwargs):
            assert kwargs.get("image")
            started.set()
            await asyncio.Future()

    async def extract(*args):
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    services.llm = PausedLLM()
    task = asyncio.create_task(run_message(
        wired, bot, fakes.photo_message(10, caption="@naruto_bot what is this?")))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    source = services.messages.get_live(GROUP_ID, 10)
    assert services.messages.descriptions([source.id]) == {}
    assert [item["text"] for item in bot.sent] == ["🔎 Checking the photo…"]
    assert bot.deleted == [(GROUP_ID, 901)]
    assert services.runs.recent()[0][0].error == "Request cancelled."


async def test_cancelling_while_status_is_sent_prevents_answer_and_cleans_up(
        services, wired, bot, monkeypatch):
    enable(services)
    draining, release = asyncio.Event(), asyncio.Event()
    send, stop = bot.send_message, Progress.stop

    async def extract(*args):
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    async def slow_send(**kwargs):
        if kwargs["text"].startswith("🔎"):
            await release.wait()
        return await send(**kwargs)

    async def notice_stop(progress):
        draining.set()
        await stop(progress)

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    monkeypatch.setattr(bot, "send_message", slow_send)
    monkeypatch.setattr(Progress, "stop", notice_stop)
    services.llm = ScriptedLLM("A sign.", "That's a sign.")
    task = asyncio.create_task(run_message(
        wired, bot, fakes.photo_message(10, caption="@naruto_bot what is this?")))
    await asyncio.wait_for(draining.wait(), timeout=1)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)

    assert [item["text"] for item in bot.sent] == ["🔎 Checking the photo…"]
    assert bot.deleted == [(GROUP_ID, 901)]


async def test_uncited_photo_inspected_after_conversation(services, wired, bot, monkeypatch):
    enable(services)
    await run_message(wired, bot, fakes.photo_message(10))
    await run_message(wired, bot, message(11, "I baked that for Dad."))
    source = services.messages.get_live(GROUP_ID, 10)

    async def extract(*args):
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    services.llm = ScriptedLLM([tool_call("describe_image", {
        "message_id": source.id, "status_phrase": "Inspecting the frosting…"})],
        "Orange frosting.", "Love the orange frosting!")
    await run_message(wired, bot, message(12, "@naruto_bot what do you think?"))
    assert bot.sent[0]["text"] == "🔎 Inspecting the frosting…"
    assert bot.sent[-1]["text"] == "Love the orange frosting!"
    assert services.messages.descriptions([source.id]) == {source.id: "Orange frosting."}

    async def offline(*args):
        pytest.fail("The cached description should avoid a download")

    monkeypatch.setattr("naruto.media.extract_stored", offline)
    llm = services.llm = ScriptedLLM("The frosting was orange.")
    await run_message(wired, bot, message(13, "@naruto_bot what colour was the frosting?"))
    assert "Orange frosting." in llm.calls[0]["messages"][1]["content"]
    assert [call["info"].task for call in llm.calls] == ["reply"]
    assert sum(item["text"].startswith("🔎") for item in bot.sent) == 1


async def test_unquoted_ambiguity_and_unrelated_question_stay_quiet(services, wired, bot, monkeypatch):
    enable(services)

    async def unexpected_download(*args):
        pytest.fail("Answering from the discussion should not open either photo")

    monkeypatch.setattr("naruto.media.extract_stored", unexpected_download)
    await run_message(wired, bot, fakes.photo_message(10, caption="My cake", offset=1))
    await run_message(wired, bot, fakes.photo_message(11, caption="My cake too", sender=BOB, offset=2))
    await run_message(wired, bot, message(12, "Party starts at four.", offset=3))
    clarification = "Alice's cake or Bob's?"
    llm = services.llm = ScriptedLLM(clarification, "Four.")
    await run_message(wired, bot, message(13, "@naruto_bot what do you think?", offset=4))
    await run_message(wired, bot, message(14, "@naruto_bot when is the party?", offset=5))

    transcript = llm.calls[0]["messages"][1]["content"]
    assert "[photo] My cake" in transcript and "[photo] My cake too" in transcript
    assert [call["info"].task for call in llm.calls] == ["reply", "reply"]
    assert [item["text"] for item in bot.sent] == [clarification, "Four."]


async def test_uncited_photo_is_discovered_from_a_nearby_remark(services, wired, bot, monkeypatch):
    enable(services)
    for key in ("context.recent_window", "context.window_step"):
        services.settings.set(key, 1, actor="test")
    await run_message(wired, bot, fakes.photo_message(10, offset=1))
    await run_message(wired, bot, message(11, "I baked that for Dad.", offset=2))
    await run_message(wired, bot, message(12, "The icing looks great.", offset=3))
    photo = services.messages.get_live(GROUP_ID, 10)
    remark = services.messages.get_live(GROUP_ID, 11)

    async def extract(*args):
        return {"mime_type": "image/png", "base64": "PIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    llm = services.llm = ScriptedLLM(
        [tool_call("search_chat", {"query": "baked Dad"})],
        [tool_call("get_messages_around", {"message_id": remark.id})],
        [tool_call("describe_image", {"message_id": photo.id})],
        "Tiny icing flowers on a white cake.", "Love the icing flowers!")
    await run_message(wired, bot, message(13, "@naruto_bot what do you think?", offset=4))

    header = f"[{photo.id}] Alice"
    assert header not in llm.calls[0]["messages"][1]["content"]
    assert any(header in item["content"] for item in llm.calls[2]["messages"]
               if item["role"] == "tool")
    assert services.messages.descriptions([photo.id]) == {photo.id: "Tiny icing flowers on a white cake."}
    assert bot.sent[-1]["text"] == "Love the icing flowers!"


async def test_photo_description_is_available_after_reopening_database(services, wired, bot,
                                                               monkeypatch, tmp_path):
    enable(services)
    original = fakes.photo_message(10, offset=1)
    await run_message(wired, bot, original)
    stored = services.messages.get_live(GROUP_ID, 10)
    description = "One view of the theater. " * 15 + "The marquee reads R7XK."
    assert services.messages.save_description(stored, description, "old-vision")
    database_path = tmp_path / "restarted.db"
    services.db.backup_to(database_path)

    async def unavailable_vision(*args):
        pytest.fail("A stored description should avoid Telegram and the image endpoint")

    monkeypatch.setattr("naruto.media.extract_stored", unavailable_vision)
    db = open_database(str(database_path))
    try:
        restarted = Services.create(services.bootstrap, db)
        restarted.status.bot = services.status.bot
        restarted.settings.set("media.endpoint_url", "http://offline.test/v1", actor="test")
        llm = restarted.llm = ScriptedLLM("R7XK")
        recorder = Recorder(restarted)
        handlers = SimpleNamespace(recorder=recorder, responder=Responder(restarted, recorder))
        await run_message(handlers, bot, message(
            11, "@naruto_bot what is on the marquee?", reply_to=original, offset=2))
    finally:
        db.close()

    assert len(llm.calls) == 1 and llm.calls[0]["info"].task == "reply"
    prompt = llm.calls[0]["messages"]
    assert prompt[-1]["content"].count(description) == 1
    assert "One view of the theater." not in prompt[1]["content"]
    assert [item["text"] for item in bot.sent] == ["R7XK"]


@pytest.mark.parametrize("failure", [LLMError("echo data:image/png;base64,SECRETPIXELS"),
                                     "", "echo SECRET\nPIXELS",
                                     ChatResult("A sign.", None, "vision", 1, None, "content_filter")])
async def test_image_failure_keeps_payload_out_of_trace_and_can_retry(
        services, wired, bot, monkeypatch, failure):
    enable(services)

    async def extract(*args):
        return {"mime_type": "image/png", "base64": "SECRETPIXELS"}, None

    monkeypatch.setattr("naruto.media.extract_stored", extract)
    services.llm = ScriptedLLM(failure, "I couldn't see it.")
    photo = fakes.photo_message(10, caption="@naruto_bot what's this?")
    await run_message(wired, bot, photo)
    source = services.messages.get_live(GROUP_ID, 10)
    assert services.messages.descriptions([source.id]) == {}
    run = services.runs.recent()[0][0]
    assert run.status == "ok" and run.steps[0]["vision_status"] == "unavailable"
    assert "SECRETPIXELS" not in str(run.steps) + str(run.prompt)
    services.llm = ScriptedLLM("Blue kite.", "It's a kite.")
    await run_message(wired, bot, message(12, "@naruto_bot try again", reply_to=photo))
    assert services.messages.descriptions([source.id]) == {source.id: "Blue kite."}


# ----------------------------------------------------------------- sending

def test_split_message_prefers_paragraphs():
    text = ("a" * 30 + "\n\n") * 5
    chunks = split_message(text, limit=70)
    assert all(len(c) <= 70 for c in chunks)
    assert "".join(chunks).replace("\n", "") == "a" * 150
    assert split_message("short") == ["short"]
    assert split_message("x" * 10, limit=4) == ["xxxx", "xxxx", "xx"]


async def test_send_text_threads_only_first_chunk():
    bot = FakeBot()
    sent = await send_text(bot, GROUP_ID, "one two three", reply_to=5)
    assert len(sent) == 1 and bot.sent[0]["reply_parameters"].message_id == 5
    assert bot.sent[0]["reply_parameters"].allow_sending_without_reply


async def test_send_text_follows_group_upgrade():
    bot = FakeBot()
    original = bot.send_message
    migrated = []

    async def send(chat_id, text, **kwargs):
        if chat_id == GROUP_ID:
            raise ChatMigrated(SUPER_ID)
        return await original(chat_id, text, **kwargs)

    bot.send_message = send
    await send_text(bot, GROUP_ID, "hi", reply_to=3,
                    on_migrated=lambda old, new: migrated.append((old, new)))
    assert migrated == [(GROUP_ID, SUPER_ID)]
    assert bot.sent[0]["chat_id"] == SUPER_ID and bot.sent[0]["reply_parameters"] is None


async def test_send_ephemeral_payload():
    bot = FakeBot()
    await send_ephemeral(bot, GROUP_ID, OWNER_ID, "psst", callback_query_id="q1")
    assert bot.sent[0]["api_kwargs"] == {
        "ephemeral_message_parameters": {"receiver_user_id": OWNER_ID, "callback_query_id": "q1"},
    }


# -------------------------------------------------------- update sanitizing

def test_sanitize_updates_patches_missing_message_id_and_skips_garbage():
    raw = [
        {"update_id": 1, "message": {"date": fakes.T0, "chat": {"id": GROUP_ID, "type": "group"},
                                     "text": "/enable", "ephemeral_message_id": 9}},
        {"update_id": 2, "message": {"message_id": 3, "date": "not a date", "chat": None}},
        {"no_update_id": True},
    ]
    cleaned = sanitize_updates(raw)
    assert [u["update_id"] for u in cleaned] == [1, 2]
    assert cleaned[0]["message"]["message_id"] == 0
    assert cleaned[1] == {"update_id": 2}
    assert sanitize_updates(True) is True


# -------------------------------------------------------------- agent runs

async def test_answer_is_traced(services, wired, bot):
    enable(services)
    services.llm = FakeLLM()
    await run_message(wired, bot, message(10, "@naruto_bot hi"))
    runs, total = services.runs.recent()
    run = runs[0]
    assert total == 1 and run.status == "ok" and run.skill == "banter"
    assert run.response == "Saturday, believe it!" and run.reply_message_ids == [901]
    assert run.trigger_message_id == 10 and run.user_id == 7
    assert run.prompt[-1]["content"].endswith("hi") and run.prompt_tokens > 0
    assert run.finished_at is not None


async def test_failed_and_empty_answers_are_traced(services, wired, bot):
    enable(services)
    services.llm = FakeLLM(error=LLMError("APITimeoutError"))
    await run_message(wired, bot, message(10, "@naruto_bot hi"))
    services.llm = FakeLLM(text="")
    await run_message(wired, bot, message(11, "@naruto_bot hello"))
    runs, _ = services.runs.recent()
    assert [r.status for r in runs] == ["empty", "error"]
    assert runs[1].error == "APITimeoutError"


async def test_traced_prompt_never_contains_image_data(services, wired, bot, monkeypatch):
    enable(services)
    services.llm = FakeLLM(text="A cat.")

    async def fake_extract(telegram, kind, file_id, meta, max_bytes):
        return {"kind": "photo", "mime_type": "image/jpeg", "base64": "SECRETPIXELS", "width": 1,
                 "height": 1}, None

    monkeypatch.setattr("naruto.media.extract_stored", fake_extract)
    await run_message(wired, bot, fakes.photo_message(10, caption="@naruto_bot what's this?"))
    run = services.runs.recent()[0][0]
    assert run.image_count == 1 and "SECRETPIXELS" not in str(run.prompt)


async def test_clearaliases_is_owner_only(services, bot):
    commands = GroupCommands(services)
    enable(services)
    services.members.upsert_live(GROUP_ID, 8, "Bob", "bobby")
    services.members.add_alias(GROUP_ID, 8, "Big B")
    await commands.clearaliases(update(message(1, "/clearaliases", command=True)), context(bot))
    assert "Only the bot's owner" in bot.sent[-1]["text"]
    assert services.members.aliases(GROUP_ID, 8) == ["Big B"]
    await commands.clearaliases(update(message(2, "/clearaliases", sender=OWNER, command=True)),
                                context(bot))
    assert "Cleared 1 aliases" in bot.sent[-1]["text"]
    assert services.members.aliases(GROUP_ID, 8) == []


# ------------------------------------------------- deleting own messages

@pytest.fixture
def an_hour_later(services):
    """The clock an hour after the stored messages were sent."""
    services.db._clock = lambda: fakes.T0 + 3600


def stored(services, message_id, *, sender=(BOT_ID, "Naruto"), hours_ago=0.5,
           chat_id=GROUP_ID, origin=None, source="live"):
    """A transcript row; by default one the bot sent half an hour ago."""
    sender_id, name = sender
    record = NewMessage(chat_id=chat_id, origin_chat_id=origin or chat_id, source=source,
                        message_id=message_id, sender_id=sender_id, sender_name=name,
                        date=int(fakes.T0 + 3600 - hours_ago * 3600), text=f"m{message_id}",
                        from_bot=sender_id == BOT_ID, import_id=1 if source == IMPORT else None)
    if source == IMPORT:
        services.messages.insert_imported([record])
        return services.messages.get(services.db.scalar(
            "SELECT id FROM messages WHERE source = 'import' AND message_id = ?", (message_id,)))
    return services.messages.insert_live(record)


async def test_the_bot_deletes_its_own_messages_without_admin_rights(services, bot,
                                                                     an_hour_later):
    enable(services)
    rows = [stored(services, 501), stored(services, 502)]
    chat = services.chats.get(GROUP_ID)
    results = await own_messages.delete_rows(services, bot, chat, [r.id for r in rows])
    assert [r.status for r in results] == [own_messages.DELETED] * 2
    assert bot.deleted == [(GROUP_ID, 501), (GROUP_ID, 502)]
    assert all(services.messages.get(r.id).deleted_at for r in rows)

    again = await own_messages.delete_rows(services, bot, chat, [rows[0].id])
    assert [r.status for r in again] == [own_messages.GONE]
    assert len(bot.deleted) == 2 and bot.sent == []  # no call, nothing posted


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("make,status", [
    (lambda s: stored(s, 601, sender=(7, "Alice")), own_messages.NOT_OURS),
    (lambda s: stored(s, 602, sender=(99, "Other bot")), own_messages.NOT_OURS),
    (lambda s: stored(s, 603, source=IMPORT), own_messages.OUT_OF_REACH),
    (lambda s: stored(s, 604, chat_id=-4002), own_messages.NOT_FOUND),
    (lambda s: SimpleNamespace(id=999_999), own_messages.NOT_FOUND),
    (lambda s: stored(s, 605, hours_ago=49), own_messages.TOO_OLD),
    (lambda s: stored(s, 606, origin=-4000), own_messages.OUT_OF_REACH),  # before an upgrade
    (lambda s: stored(s, 510), own_messages.PROTECTED),  # the board
])
async def test_nothing_but_the_bots_own_recent_messages_is_deleted(services, bot, an_hour_later,
                                                                    make, status, admin):
    enable(services)
    services.boards.set_section(GROUP_ID, "plans", [{"text": "BBQ"}], actor="test")
    services.boards.set_message(GROUP_ID, message_id=510, message_chat_id=GROUP_ID,
                                format="rich", pinned=True)
    if admin:  # Telegram would let an admin delete anything: still refused
        services.chats.set_rights(GROUP_ID, can_pin=True, can_delete=True)
    row = make(services)
    results = await own_messages.delete_rows(services, bot, services.chats.get(GROUP_ID),
                                             [row.id])
    assert [r.status for r in results] == [status] and results[0].detail
    assert bot.deleted == []


async def test_one_refused_message_stops_the_whole_batch(services, bot, an_hour_later):
    enable(services)
    mine, theirs = stored(services, 701), stored(services, 702, sender=(7, "Alice"))
    results = await own_messages.delete_rows(services, bot, services.chats.get(GROUP_ID),
                                             [mine.id, theirs.id])
    assert [r.status for r in results] == [own_messages.HELD, own_messages.NOT_OURS]
    assert "Alice sent it" in results[1].detail
    assert bot.deleted == [] and services.messages.get(mine.id).deleted_at is None


def flood(seconds: int) -> RetryAfter:
    with warnings.catch_warnings():  # PTB 22 warns while retry_after is still an int
        warnings.simplefilter("ignore")
        return RetryAfter(seconds)


async def test_telegram_answers_are_reported_as_they_are(services, bot, an_hour_later,
                                                         monkeypatch):
    enable(services)
    chat = services.chats.get(GROUP_ID)
    gone, slow, refused = stored(services, 801), stored(services, 802), stored(services, 803)
    waits = []

    async def no_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr("naruto.tg.own_messages.asyncio.sleep", no_sleep)
    bot.delete_errors = [BadRequest("Message to delete not found"), flood(3), None,
                         Forbidden("Forbidden: bot was kicked from the group chat")]
    results = await own_messages.delete_rows(services, bot, chat, [gone.id, slow.id, refused.id])
    assert [r.status for r in results] == [own_messages.GONE, own_messages.DELETED,
                                           own_messages.FAILED]
    assert waits == [3] and bot.deleted == [(GROUP_ID, 802)]  # waited once, then deleted
    assert services.messages.get(gone.id).deleted_at is not None
    assert services.messages.get(refused.id).deleted_at is None  # never reported as deleted

    bot.delete_errors = [flood(3), flood(3)]
    results = await own_messages.delete_rows(services, bot, chat, [refused.id])
    assert results[0].status == own_messages.FAILED and "wait 3 seconds" in results[0].detail
    assert waits == [3, 3]  # one wait per message, no more


async def test_the_placeholder_path_checks_the_sent_message(services, bot):
    enable(services)
    mine = message(901, "📖 …", sender=fakes.BOT_USER)
    assert await own_messages.delete_sent(services, bot, mine, GROUP_ID)
    assert not await own_messages.delete_sent(services, bot, message(902, "hi"), GROUP_ID)
    assert not await own_messages.delete_sent(services, bot, mine, -4002)  # another chat
    services.boards.set_section(GROUP_ID, "plans", [{"text": "BBQ"}], actor="test")
    services.boards.set_message(GROUP_ID, message_id=903, message_chat_id=GROUP_ID,
                                format="rich", pinned=True)
    board = message(903, "📌 BBQ", sender=fakes.BOT_USER)
    assert not await own_messages.delete_sent(services, bot, board, GROUP_ID)
    assert bot.deleted == [(GROUP_ID, 901)]
