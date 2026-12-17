import asyncio
from datetime import datetime

from agent import Agent


async def make_agent(root, thread=""):
    cfg = {"history": {"__class__": "src.memory.providers.history.HistoryProvider"}}
    agent = Agent.from_config(dict(id="test", model_name="echo", backend="echo", memory_providers=cfg),
                              agent_dir=str(root), thread_id=thread)
    await agent.start(run_loop=False)
    return agent, agent.memory.providers[0]


async def test_history_stores_only_dialogue(tmp_path):
    agent, history = await make_agent(tmp_path)
    assert [t["function"]["name"] for t in history.get_tools()] == ["history_search"]
    await agent.memory.add_turn(
        {"role": "user", "content": [{"type": "text", "text": "  ёж\n"},
                                    {"type": "image_url", "image_url": "private"},
                                    {"type": "text", "text": "\u2028да "}]},
        {"role": "assistant", "tool_calls": [{"function": {"arguments": "private"}}]},
        {"role": "tool", "content": "private"},
        {"role": "user", "content": [{"type": "text", "text": "private", "_tool_call_id": "x"}]},
        {"role": "assistant", "content": "ответ", "_codex_items": ["private"]},
    )
    agent.memory.anonymous = True
    await agent.memory.add_turn({"role": "user", "content": "private"}, {"role": "assistant", "content": "private"})
    assert b"private" not in history.path.read_bytes()
    agent.memory.clear()
    _, reopened = await make_agent(tmp_path)
    result = await reopened.dispatch_tool_call({"function": {"name": "history_search", "arguments": "{}"}})
    assert [x["content"] for x in result["hits"]] == ["ответ", "  ёж\n\u2028да "]
    assert await reopened.get_context_prompt() == ""


async def test_history_thread_role_regex_and_dates(tmp_path):
    a, history = await make_agent(tmp_path)
    b, _ = await make_agent(tmp_path, "comic")
    ts = "2026-12-16T21:00:00+00:00"
    await asyncio.gather(a.memory.add_turn({"role": "user", "content": "Кетчуп", "_timestamp": ts}),
                         b.memory.add_turn({"role": "user", "content": "КЕТЧУПОМ", "_timestamp": ts}))
    await b.memory.add_turn({"role": "assistant", "content": "кетчуп", "_timestamp": ts})
    result = await history.search(r"кетчуп(ом)?", role="user", thread_id="comic",
                                  start="2026-12-17T00:00:00+03:00", end="2026-12-18T00:00:00+03:00")
    assert [x["content"] for x in result["hits"]] == ["КЕТЧУПОМ"]
    assert len((await history.search(thread_id=""))["hits"]) == 1
    assert not (await history.search(end=ts))["hits"]
    local = datetime.fromisoformat(ts).astimezone().replace(tzinfo=None).isoformat()
    assert len((await history.search(start=local))["hits"]) == 3
    assert not (await history.search(thread_id="' OR 1=1 --"))["hits"]
    assert "error" in await history.search("[")


async def test_history_pages_and_long_reply(tmp_path):
    a, h = await make_agent(tmp_path)
    text = "🍐" * 15500 + " иголка"
    await a.memory.add_turn({"role": "assistant", "content": text})
    for i in range(10):
        await a.memory.add_turn({"role": "user", "content": str(i)})
    page = await h.search()
    assert [x["content"] for x in page["hits"]] == list("9876543210")
    hit, = (await h.search("иголка", before_id=page["before_id"]))["hits"]
    assert hit["content"] == text


async def test_history_clone(tmp_path):
    a, _ = await make_agent(tmp_path / "a")
    await a.memory.add_turn({"role": "user", "content": "original"})
    b, history = await make_agent(tmp_path / "b")
    b.memory.copy_from(a.memory)
    assert [row["content"] for row in (await history.search())["hits"]] == ["original"]
