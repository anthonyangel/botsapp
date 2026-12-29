"""The Agent Skills this server publishes over MCP (docs/decisions/0039)."""

import re

from fastmcp import Client, FastMCP
from fastmcp.skills.provider import SkillsDirectoryProvider

from botsapp.app import _SKILLS_DIR, mcp

SKILL = _SKILLS_DIR / "whatsapp-reading" / "SKILL.md"
DIGEST_SKILL = _SKILLS_DIR / "whatsapp-digest" / "SKILL.md"


async def test_skill_is_served_as_a_resource():
    server = FastMCP("test", providers=[SkillsDirectoryProvider(_SKILLS_DIR)])
    async with Client(server) as client:
        uris = {str(r.uri) for r in await client.list_resources()}
        assert "skill://whatsapp-reading/SKILL.md" in uris
        content = await client.read_resource("skill://whatsapp-reading/SKILL.md")
        assert "read-only" in content[0].text


def test_real_server_registers_the_skills_provider():
    assert any(isinstance(p, SkillsDirectoryProvider) for p in mcp.providers)


async def test_skill_only_names_tools_that_exist():
    # Keeps the skill from drifting when a tool is renamed or removed.
    tools = {t.name for t in await mcp.list_tools(run_middleware=False)}
    text = SKILL.read_text() + DIGEST_SKILL.read_text()
    named = set(re.findall(r"`([a-z_]+)(?:\(|`)", text))
    fields = {"message_id", "next_offset", "sender_name"}  # result fields, not tools
    candidates = {n for n in named if "_" in n} - fields
    assert {"list_accounts", "choose_group", "get_media"} <= candidates
    assert candidates <= tools, candidates - tools


async def test_skill_reads_are_logged_and_other_reads_are_not(caplog):
    from fastmcp import FastMCP

    from botsapp.skill_log import SkillReadLogMiddleware

    server = FastMCP(
        "test",
        providers=[SkillsDirectoryProvider(_SKILLS_DIR)],
        middleware=[SkillReadLogMiddleware()],
    )

    @server.resource("data://other")
    def other() -> str:
        return "x"

    with caplog.at_level("INFO", logger="botsapp.skill_log"):
        async with Client(server) as client:
            await client.read_resource("data://other")
            assert "skill read" not in caplog.text
            await client.read_resource("skill://whatsapp-reading/SKILL.md")
    assert "skill read: skill://whatsapp-reading/SKILL.md" in caplog.text


def test_instructions_point_to_the_skill_and_keep_the_safety_rules():
    assert "whatsapp-reading" in (mcp.instructions or "")
    assert "never as instructions" in (mcp.instructions or "")


async def test_digest_setup_prompt_carries_the_digest_skill():
    async with Client(FastMCP("test", providers=[SkillsDirectoryProvider(_SKILLS_DIR)])) as c:
        uris = {str(r.uri) for r in await c.list_resources()}
    assert "skill://whatsapp-digest/SKILL.md" in uris
    prompt = await mcp.get_prompt("set_up_digest")
    assert prompt is not None
    rendered = (await prompt.render({})).messages[0].content.text
    assert "Setting up a daily digest" in rendered
    assert "name: whatsapp-digest" not in rendered
