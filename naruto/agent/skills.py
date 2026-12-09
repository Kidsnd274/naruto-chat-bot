"""Skills: focused instructions + a tool subset + reasoning on or off.

The instructions and the reasoning switch are settings
(``skills.<name>.instructions`` / ``skills.<name>.reasoning``); the tool
subset is fixed here so each request offers only what the skill needs (a
tool may still be left out for a chat: research_web when research is off).
Commands pick a skill directly; for a free-form mention the default skill
(banter) can hand over to a focused one with the use_skill tool.
"""

from dataclasses import dataclass

from naruto.agent.references import REFERENCE_TOOL

@dataclass(frozen=True)
class Skill:
    name: str
    label: str
    tools: tuple[str, ...]
    description: str = ""  # for use_skill


READ = ("search_chat", "get_messages_around")

SKILLS: dict[str, Skill] = {skill.name: skill for skill in (
    Skill("banter", "Banter", READ + (
        REFERENCE_TOOL, "search_history_summaries", "search_memory", "remember", "forget", "describe_image",
        "set_reminder", "cancel_reminder", "create_poll", "pin_message", "unpin_message",
        "update_board", "delete_messages", "research_web", "use_skill")),
    Skill("summarize", "Summarize", READ + (
        "get_earlier_messages", "search_history_summaries", "search_memory", "describe_image"),
        "summarize a discussion or what was talked about (optionally since a time)"),
    Skill("catchup", "Catch-up", READ + ("get_earlier_messages", "search_memory")),
    Skill("plan", "Plan", READ + (
        "get_earlier_messages", "update_board", "create_poll", "delete_messages",
        "research_web"),
        "work out the plan being discussed and keep it on the board"),
    Skill("questions", "Open questions", READ + ("get_earlier_messages", "update_board",
                                                 "delete_messages"),
          "list the group's open questions and keep them on the board"),
    Skill("decide", "Decide", READ + ("create_poll", "update_board", "pin_message",
                                      "delete_messages"),
          "record a decision on the board or take a vote"),
    Skill("remind", "Reminders", ("set_reminder", "cancel_reminder")),
    Skill("remember", "Memory", ("remember", "forget", "search_memory")),
)}
DEFAULT_SKILL = "banter"
# Skills banter can hand over to.
ROUTABLE = ("summarize", "plan", "questions", "decide")


def get_skill(name: str) -> Skill:
    return SKILLS.get(name) or SKILLS[DEFAULT_SKILL]
