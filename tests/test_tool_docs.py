"""What the README and the built-in prompts say about the tools is what the tools take.

Two prompts told the model to make a call that was refused, or one that waits for minutes where
the client gives up after 100 seconds, and the README named parameters that do not exist.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from fastmcp import Client

from kbmcp.server import mcp

REPO = Path(__file__).resolve().parents[1]
GUIDES = ["README.md", "SHARING.md", "PLAN.md", "CLAUDE.md", "docs", "contrib/claude", "src/kbmcp"]
CALL = re.compile(r"\b(kb_[a-z_]+)\(([^()]*)\)")


async def _ask(what):
    async with Client(mcp) as client:
        return await what(client)


@pytest.fixture(scope="module")
def tools() -> dict[str, dict[str, bool]]:
    """Tool -> parameter -> whether it may be left out."""
    listed = asyncio.run(_ask(lambda client: client.list_tools()))
    return {
        tool.name: {
            name: name not in tool.inputSchema.get("required", [])
            for name in tool.inputSchema.get("properties", {})
        }
        for tool in listed
    }


def test_the_readme_lists_every_tool_with_its_parameters(tools):
    text = (REPO / "README.md").read_text()
    listed = {
        name: {p.strip().rstrip("?"): "?" in p for p in re.split("[,/]", given) if p.strip()}
        for name, given in re.findall(r"^\| `(kb_\w+)\(([^`]*)\)` \|", text, re.M)
    }
    assert listed == tools


def _calls(text: str) -> list[tuple[str, str]]:
    """``(tool, parameter)`` of every ``kb_tool(parameter=…)``, also when it spans lines."""
    return [
        (tool, name)
        for tool, given in CALL.findall(text)
        for name in re.findall(r"(?:^|,)\s*([a-z_]+)\s*=(?!=)", given)
    ]


def test_every_call_in_the_guides_names_real_parameters(tools):
    files = [REPO / name for name in GUIDES]
    files += [f for folder in files for f in folder.rglob("*") if f.suffix in (".md", ".py", ".sh")]
    found = [
        (str(file.relative_to(REPO)), tool, name)
        for file in files
        if file.is_file()
        for tool, name in _calls(file.read_text())
        if tool in tools
    ]
    assert len(found) > 30, "setup: this test must see the calls"
    assert [f for f in found if f[2] not in tools[f[1]]] == []


def test_every_call_in_a_prompt_can_be_made(tools):
    async def read(client):
        texts = []
        for prompt in await client.list_prompts():
            values = {a.name: "7" for a in prompt.arguments or []}
            for given in (values, {k: v for k, v in values.items() if k != "item_id"} or values):
                try:
                    got = await client.get_prompt(prompt.name, given)
                except Exception:  # noqa: BLE001 — this one cannot do without its item
                    continue
                texts.append(got.messages[0].content.text)
        return texts

    texts = asyncio.run(_ask(read))
    calls = {call for text in texts for call in _calls(text)}
    assert ("kb_deep_search", "wait") in calls and ("kb_get", "id") in calls
    assert [(tool, name) for tool, name in calls if name not in tools[tool]] == []
