"""Telegram acknowledgement lifecycle for an image inspection."""

import asyncio

import pytest

from fakes import FakeBot, GROUP_ID
from naruto.tg.progress import IMAGE_TEXT, LOOKUP_TEXT, Progress, image_text


@pytest.mark.parametrize("phrase", [
    "", "Ramen break!", "🔎 Checking the photo…", "Looking at the cake\nTwo lines",
    "Inspecting " + "a" * 120, "Checking https://example.com", "Checking *the frosting*…",
    "Checking the photo. Looks delicious!", "Checking the photo!Another sentence",
    "Checking the photo then the cake then the plates then the knives then the forks then the kitchen",
    "Checking the photo…\n",
])
def test_unsuitable_image_copy_uses_the_default(phrase):
    assert image_text(phrase) == IMAGE_TEXT


def test_image_copy_can_use_its_own_wording():
    assert image_text("Giving the frosting a once-over") == "🔎 Giving the frosting a once-over"


async def test_a_quick_inspection_acknowledges_even_with_delay_disabled(services):
    bot = FakeBot()
    progress = Progress(services, bot, GROUP_ID, 12, skill="banter", after_seconds=0, thread_id=77)
    progress.image_started("Inspecting the frosting…")
    await progress.image_finished()
    await progress.stop()

    ack, = bot.sent
    assert ack["text"] == "🔎 Inspecting the frosting…"
    assert ack["disable_notification"] is True and ack["parse_mode"] is None
    assert ack["message_thread_id"] == 77 and ack["reply_parameters"].message_id == 12
    assert not bot.edits
    await progress.discard()
    assert bot.deleted == [(GROUP_ID, 901)]


async def test_images_and_research_reuse_an_existing_placeholder(services):
    bot = FakeBot()
    progress = Progress(services, bot, GROUP_ID, 12, skill="plan", after_seconds=0)
    progress.message = await bot.send_message(GROUP_ID, "Pulling the plan together…")
    progress.stage("writing")
    progress.image_started("")
    await asyncio.sleep(0)
    await progress.image_finished()

    progress.image_started("Zooming in on the icing…")
    await progress.image_finished()
    await asyncio.sleep(0)
    progress.lookup_started({})
    await asyncio.sleep(0)
    await progress.lookup_finished()
    await progress.stop()

    assert len(bot.sent) == 1
    assert [edit["text"] for edit in bot.edits] == [
        IMAGE_TEXT, "🔎 Zooming in on the icing…", LOOKUP_TEXT,
    ]
    assert {edit["message_id"] for edit in bot.edits} == {901}


async def test_a_pending_image_edit_finishes_before_delivery(services, monkeypatch):
    bot = FakeBot()
    progress = Progress(services, bot, GROUP_ID, 12, skill="plan", after_seconds=0)
    progress.message = await bot.send_message(GROUP_ID, "Pulling the plan together…")
    editing, release = asyncio.Event(), asyncio.Event()
    edit = bot.edit_message_text

    async def slow_edit(**kwargs):
        editing.set()
        await release.wait()
        return await edit(**kwargs)

    monkeypatch.setattr(bot, "edit_message_text", slow_edit)
    progress.image_started("")
    await asyncio.wait_for(progress.image_finished(), timeout=1)
    stopping = asyncio.create_task(progress.stop())
    await asyncio.wait_for(editing.wait(), timeout=1)
    assert not stopping.done()
    release.set()
    await stopping
    await progress.discard()
    assert [edit["text"] for edit in bot.edits] == [IMAGE_TEXT]
    assert bot.deleted == [(GROUP_ID, 901)]


async def test_a_slow_refused_image_send_does_not_delay_finishing_analysis(services, monkeypatch):
    bot = FakeBot()
    bot.fail_send_texts = {IMAGE_TEXT}
    sending, release = asyncio.Event(), asyncio.Event()
    send = bot.send_message

    async def slow_send(**kwargs):
        sending.set()
        await release.wait()
        return await send(**kwargs)

    monkeypatch.setattr(bot, "send_message", slow_send)
    progress = Progress(services, bot, GROUP_ID, 12, skill="banter", after_seconds=0)
    progress.image_started("")
    await asyncio.wait_for(sending.wait(), timeout=1)
    await asyncio.wait_for(progress.image_finished(), timeout=1)
    stopping = asyncio.create_task(progress.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    await stopping
    assert [attempt["text"] for attempt in bot.send_attempts] == [IMAGE_TEXT]
    assert progress.message is None


async def test_image_ack_is_sent_when_an_overlapping_placeholder_fails(services, monkeypatch):
    bot = FakeBot()
    bot.fail_send_texts = {LOOKUP_TEXT}
    sending, release = asyncio.Event(), asyncio.Event()
    send = bot.send_message

    async def slow_send(**kwargs):
        if kwargs["text"] == LOOKUP_TEXT:
            sending.set()
            await release.wait()
        return await send(**kwargs)

    monkeypatch.setattr(bot, "send_message", slow_send)
    progress = Progress(services, bot, GROUP_ID, 12, skill="banter", after_seconds=0)
    progress.lookup_started({})
    await asyncio.wait_for(sending.wait(), timeout=1)
    await progress.lookup_finished()
    progress.image_started("")
    await progress.image_finished()
    release.set()
    await progress.stop()

    assert [attempt["text"] for attempt in bot.send_attempts] == [LOOKUP_TEXT, IMAGE_TEXT]
    assert [item["text"] for item in bot.sent] == [IMAGE_TEXT]
