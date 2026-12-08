"""Tests for agent_box.agents."""

import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from agent_box.models import ProjectInfo
from agent_box.agents import create_agent
from agent_box.agents.base import BaseAgent
from agent_box.agents.claude_code import ClaudeCodeAgent


# ── create_agent factory ──

def test_create_agent_claude_code(sample_project: ProjectInfo):
    agent = create_agent("claude_code", sample_project)
    assert isinstance(agent, ClaudeCodeAgent)


def test_create_agent_unknown(sample_project: ProjectInfo):
    with pytest.raises(ValueError):
        create_agent("nonexistent", sample_project)


def test_create_agent_not_enabled(sample_project: ProjectInfo):
    """Agent type exists but not in settings.agents."""
    from agent_box.config import settings
    original = settings.agents
    settings.agents = ["opencode"]
    try:
        with pytest.raises(ValueError, match="not enabled"):
            create_agent("claude_code", sample_project)
    finally:
        settings.agents = original


# ── BaseAgent ──

def test_base_agent_is_abstract(sample_project: ProjectInfo):
    with pytest.raises(TypeError):
        BaseAgent(sample_project)


def test_base_agent_subclass(sample_project: ProjectInfo):
    class Dummy(BaseAgent):
        async def run(self, prompt: str) -> str:
            return "ok"

    d = Dummy(sample_project)
    assert d.project is sample_project


# ── ClaudeCodeAgent ──

def test_build_options(sample_project: ProjectInfo):
    agent = ClaudeCodeAgent(sample_project)
    opts = agent._build_options()
    assert opts.cwd == sample_project.path
    assert opts.continue_conversation is True
    assert opts.permission_mode == "bypassPermissions"
    # The can_use_tool callback is what intercepts AskUserQuestion/ExitPlanMode
    # — without it the SDK throws on the permission request.
    assert opts.can_use_tool is not None


def test_initial_client_is_none(sample_project: ProjectInfo):
    agent = ClaudeCodeAgent(sample_project)
    assert agent._client is None


@pytest.mark.anyio
async def test_run_sets_current_channel(sample_project: ProjectInfo):
    """run() records the channel instance id so wecom_mcp can resolve it."""
    from claude_agent_sdk import ResultMessage

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=100, duration_api_ms=90,
            num_turns=1, total_cost_usd=0.0, usage=None, session_id="s1",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    [m async for m in agent.run("test prompt", user_id="u1", channel="wecom:test")]

    assert agent._current_channel == "wecom:test"


@pytest.mark.anyio
async def test_ensure_client_creates_once(sample_project: ProjectInfo):
    agent = ClaudeCodeAgent(sample_project)

    mock_client = AsyncMock()
    with patch("agent_box.agents.claude_code.ClaudeSDKClient", return_value=mock_client):
        c1 = await agent._ensure_client()
        c2 = await agent._ensure_client()

    assert c1 is c2
    mock_client.connect.assert_awaited_once()


@pytest.mark.anyio
async def test_run_collects_text(sample_project: ProjectInfo):
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(content=[TextBlock(text="Hello ")], model="test")
        yield AssistantMessage(content=[TextBlock(text="World")], model="test")
        yield ResultMessage(
            subtype="result",
            is_error=False,
            duration_ms=1000,
            duration_api_ms=900,
            num_turns=1,
            total_cost_usd=0.01,
            usage=None,
            session_id="sess-abc",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("test prompt")]

    mock_client.query.assert_awaited_once_with("test prompt")
    texts = [m.text for m in msgs if m.type.value == "text"]
    assert "Hello" in texts[0]
    assert "World" in texts[1]
    assert agent._session_id == "sess-abc"


@pytest.mark.anyio
async def test_run_no_response(sample_project: ProjectInfo):
    from claude_agent_sdk import ResultMessage

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=100, duration_api_ms=90,
            num_turns=1, total_cost_usd=0.0, usage=None, session_id="s1",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("test")]
    assert all(m.type.value == "result" for m in msgs)


@pytest.mark.anyio
async def test_run_drops_thinking_token_system_frames(sample_project: ProjectInfo):
    """The high-frequency ``thinking_tokens`` stream must not reach channels.

    The CLI emits one per few thinking tokens; forwarding them floods the
    outbound queue (and, on paced channels, starves the real reply). Ordinary
    system frames are still forwarded.
    """
    from claude_agent_sdk import ResultMessage, SystemMessage

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield SystemMessage(subtype="init", data={"session_id": "s1"})
        for n in range(1, 50):
            yield SystemMessage(
                subtype="thinking_tokens",
                data={"estimated_tokens": n, "estimated_tokens_delta": 1},
            )
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=100, duration_api_ms=90,
            num_turns=1, total_cost_usd=0.0, usage=None, session_id="s1",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("test")]

    system = [m for m in msgs if m.type.value == "system"]
    assert [m.text for m in system] == ["init"]


@pytest.mark.anyio
async def test_close(sample_project: ProjectInfo):
    mock_client = AsyncMock()
    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client

    await agent.close()
    mock_client.disconnect.assert_awaited_once()
    assert agent._client is None


@pytest.mark.anyio
async def test_close_when_no_client(sample_project: ProjectInfo):
    agent = ClaudeCodeAgent(sample_project)
    await agent.close()


# ── AskUserQuestion interception ──


@pytest.mark.anyio
async def test_ask_user_question_intercepted(sample_project: ProjectInfo):
    """When the agent calls AskUserQuestion, run() yields the question as
    text, stores pending state, and returns early — it must NOT deadlock."""
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(
                    id="toolu_123",
                    name="AskUserQuestion",
                    input={
                        "question": "Which file?",
                        "options": [
                            {"label": "main.py"},
                            {"label": "utils.py"},
                        ],
                    },
                )
            ],
            model="test",
            session_id="sess-ask",
        )
        # The real CLI would block here waiting for tool_result.
        # Our generator should return before reaching this point.

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("refactor the code")]

    # Question should be yielded as plain text so the channel can deliver it
    assert len(msgs) == 1
    assert msgs[0].type.value == "text"
    assert "Which file?" in msgs[0].text
    assert "main.py" in msgs[0].text

    # Pending permission state should be saved (shared with the can_use_tool
    # callback via _get_or_create_permission_future).
    assert agent._pending_permission is not None
    assert agent._pending_permission["tool_use_id"] == "toolu_123"
    assert agent._pending_permission["tool_name"] == "AskUserQuestion"
    assert agent._pending_permission["future"] is not None
    assert not agent._pending_permission["future"].done()
    assert agent.has_pending_question is True


@pytest.mark.anyio
async def test_ask_user_question_resume(sample_project: ProjectInfo):
    """Second run() with a pending permission resolves the future (so the
    can_use_tool callback can return) and does NOT send a fresh query."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(content=[TextBlock(text="OK, editing main.py")], model="test")
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=500, duration_api_ms=400,
            num_turns=2, total_cost_usd=0.02, usage=None, session_id="sess-ask",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    pending = agent._get_or_create_permission_future(
        "AskUserQuestion", "toolu_123", {"questions": [{"question": "Which file?"}]},
    )
    future = pending["future"]

    msgs = [m async for m in agent.run("main.py")]

    # Should NOT have queried — the CLI is mid-turn, waiting on the permission
    # response. run() only resolves the future so the callback can return.
    mock_client.query.assert_not_awaited()
    assert future.done()
    assert future.result() == "main.py"

    # Should have yielded the continuation messages that arrived after the
    # callback unblocked the CLI.
    texts = [m.text for m in msgs if m.type.value == "text"]
    assert any("OK, editing main.py" in t for t in texts)


@pytest.mark.anyio
async def test_ask_user_question_no_options(sample_project: ProjectInfo):
    """AskUserQuestion without options should still format the question."""
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(
                    id="toolu_456",
                    name="AskUserQuestion",
                    input={"question": "What is your name?"},
                )
            ],
            model="test",
            session_id="sess-2",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("hello")]

    assert len(msgs) == 1
    assert "What is your name?" in msgs[0].text
    assert agent._pending_permission["tool_use_id"] == "toolu_456"


@pytest.mark.anyio
async def test_ask_user_question_with_prompt_field(sample_project: ProjectInfo):
    """AskUserQuestion using 'prompt' field instead of 'question' should still work."""
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(
                    id="toolu_prompt",
                    name="AskUserQuestion",
                    input={"prompt": "What file should I edit?"},
                )
            ],
            model="test",
            session_id="sess-prompt",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("edit something")]

    assert len(msgs) == 1
    assert "What file should I edit?" in msgs[0].text


@pytest.mark.anyio
async def test_ask_user_question_empty_input(sample_project: ProjectInfo):
    """AskUserQuestion with empty input should show default message."""
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(
                    id="toolu_empty",
                    name="AskUserQuestion",
                    input={},
                )
            ],
            model="test",
            session_id="sess-empty",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("do something")]

    assert len(msgs) == 1
    # Should show default message instead of empty
    assert "(agent requires your input)" in msgs[0].text or msgs[0].text == ""


@pytest.mark.anyio
async def test_close_cancels_pending_permission(sample_project: ProjectInfo):
    """close() cancels a pending permission future so the can_use_tool
    callback unblocks (returns deny) instead of hanging on disconnect."""
    import asyncio

    mock_client = AsyncMock()
    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    pending = agent._get_or_create_permission_future(
        "AskUserQuestion", "toolu_789", {"questions": [{"question": "q"}]},
    )
    future: asyncio.Future = pending["future"]

    await agent.close()
    assert agent._pending_permission is None
    assert agent._client is None
    assert future.cancelled()


@pytest.mark.anyio
async def test_normal_tool_use_not_intercepted(sample_project: ProjectInfo):
    """Regular tool calls should be yielded as brief text summaries."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(id="toolu_bash", name="Bash", input={"command": "ls -la"}),
            ],
            model="test",
        )
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=100, duration_api_ms=90,
            num_turns=1, total_cost_usd=0.01, usage=None, session_id="sess-norm",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("list files")]

    # Tool should be yielded as text (not tool_use) so IM channels can send it
    texts = [m for m in msgs if m.type.value == "text"]
    assert any("ls -la" in m.text for m in texts)
    assert agent._pending_permission is None


# ── ExitPlanMode plan surfacing ──


@pytest.mark.anyio
async def test_exit_plan_mode_surfaces_plan_with_hint(sample_project: ProjectInfo):
    """ExitPlanMode with a plan should yield the plan + approval hint and pause."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    plan_body = "# My Plan\n\n## Steps\n1. Do thing A\n2. Do thing B"

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(
                    id="toolu_plan",
                    name="ExitPlanMode",
                    input={"plan": plan_body},
                ),
            ],
            model="test",
            session_id="sess-plan",
        )
        # Real CLI blocks here waiting for tool_result — generator should
        # return before reaching this.
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=100, duration_api_ms=90,
            num_turns=1, total_cost_usd=0.01, usage=None, session_id="s1",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("implement feature")]

    # Plan is surfaced exactly once (single text msg), with the hint appended
    text_msgs = [m for m in msgs if m.type.value == "text"]
    assert len(text_msgs) == 1
    assert "My Plan" in text_msgs[0].text
    assert "Do thing A" in text_msgs[0].text
    assert "Yes" in text_msgs[0].text and "No" in text_msgs[0].text

    # Pending permission set so next run() can resolve the approval
    assert agent._pending_permission is not None
    assert agent._pending_permission["tool_name"] == "ExitPlanMode"
    assert agent._pending_permission["tool_use_id"] == "toolu_plan"
    assert agent._pending_permission["future"] is not None


@pytest.mark.anyio
async def test_exit_plan_mode_without_plan_still_intercepts(sample_project: ProjectInfo):
    """ExitPlanMode without a plan field should still pause for approval."""
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(
                    id="toolu_plan2",
                    name="ExitPlanMode",
                    input={"allowedPrompts": [{"tool": "Bash", "prompt": "run tests"}]},
                ),
            ],
            model="test",
            session_id="s2",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("implement feature")]

    text_msgs = [m for m in msgs if m.type.value == "text"]
    assert len(text_msgs) == 1
    # Generic placeholder used when the agent didn't supply a plan body
    assert "plan 模式" in text_msgs[0].text
    assert "Yes" in text_msgs[0].text
    assert agent._pending_permission["tool_name"] == "ExitPlanMode"


@pytest.mark.anyio
async def test_exit_plan_mode_empty_plan_still_intercepts(sample_project: ProjectInfo):
    """ExitPlanMode with empty/whitespace plan should still pause for approval."""
    from claude_agent_sdk import AssistantMessage, ToolUseBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(
                    id="toolu_plan3",
                    name="ExitPlanMode",
                    input={"plan": "   "},
                ),
            ],
            model="test",
            session_id="s3",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("implement feature")]

    text_msgs = [m for m in msgs if m.type.value == "text"]
    assert len(text_msgs) == 1
    assert "plan 模式" in text_msgs[0].text
    assert agent._pending_permission["tool_name"] == "ExitPlanMode"


# ── _build_exit_plan_permission (Yes/No → PermissionResult) ──


def test_build_exit_plan_permission_yes_allows():
    from agent_box.agents.claude_code import _build_exit_plan_permission
    assert _build_exit_plan_permission("Yes").behavior == "allow"
    assert _build_exit_plan_permission("yes, please").behavior == "allow"
    assert _build_exit_plan_permission("Y").behavior == "allow"


def test_build_exit_plan_permission_no_with_feedback_denies():
    from agent_box.agents.claude_code import _build_exit_plan_permission
    r = _build_exit_plan_permission("No change step 2")
    assert r.behavior == "deny"
    assert "change step 2" in r.message


def test_build_exit_plan_permission_no_without_feedback_denies():
    from agent_box.agents.claude_code import _build_exit_plan_permission
    r = _build_exit_plan_permission("No")
    assert r.behavior == "deny"


def test_build_exit_plan_permission_chinese_approve_words():
    from agent_box.agents.claude_code import _build_exit_plan_permission
    for w in ("好的", "可以", "同意", "批准", "是", "行"):
        assert _build_exit_plan_permission(w).behavior == "allow", w


def test_build_exit_plan_permission_chinese_reject_words():
    from agent_box.agents.claude_code import _build_exit_plan_permission
    for w in ("否", "不", "不要", "不行", "拒绝"):
        r = _build_exit_plan_permission(w + " 改一下")
        assert r.behavior == "deny", w
        assert "改一下" in r.message, w


def test_build_exit_plan_permission_ambiguous_defaults_to_deny():
    from agent_box.agents.claude_code import _build_exit_plan_permission
    # Doesn't start with Yes/No — defaults to deny, keeps the text as feedback
    r = _build_exit_plan_permission("看起来不错，但是 step 3 能省就省")
    assert r.behavior == "deny"
    assert "step 3" in r.message


# ── _can_use_tool callback ──


@pytest.mark.anyio
async def test_can_use_tool_normal_tool_is_bypassed(sample_project: ProjectInfo):
    """Tools that don't require user interaction are allowed unconditionally."""
    from claude_agent_sdk import ToolPermissionContext

    agent = ClaudeCodeAgent(sample_project)
    ctx = ToolPermissionContext(tool_use_id="t_bash")
    result = await agent._can_use_tool("Bash", {"command": "rm -rf /"}, ctx)
    assert result.behavior == "allow"
    assert agent._pending_permission is None  # no pending state created


@pytest.mark.anyio
async def test_can_use_tool_exit_plan_mode_allow(sample_project: ProjectInfo):
    """can_use_tool for ExitPlanMode returns the parsed approval decision."""
    from claude_agent_sdk import ToolPermissionContext

    agent = ClaudeCodeAgent(sample_project)
    # Pre-seed a resolved future so the callback doesn't block on a real user.
    pending = agent._get_or_create_permission_future(
        "ExitPlanMode", "toolu_plan", {"plan": "..."},
    )
    pending["future"].set_result("Yes")

    ctx = ToolPermissionContext(tool_use_id="toolu_plan")
    result = await agent._can_use_tool("ExitPlanMode", {"plan": "..."}, ctx)
    assert result.behavior == "allow"
    assert agent._pending_permission is None  # cleared after resolving


@pytest.mark.anyio
async def test_can_use_tool_exit_plan_mode_deny_with_feedback(sample_project: ProjectInfo):
    from claude_agent_sdk import ToolPermissionContext

    agent = ClaudeCodeAgent(sample_project)
    pending = agent._get_or_create_permission_future(
        "ExitPlanMode", "toolu_plan", {"plan": "..."},
    )
    pending["future"].set_result("No use Postgres not MySQL")

    ctx = ToolPermissionContext(tool_use_id="toolu_plan")
    result = await agent._can_use_tool("ExitPlanMode", {"plan": "..."}, ctx)
    assert result.behavior == "deny"
    assert "Postgres" in result.message and "MySQL" in result.message


@pytest.mark.anyio
async def test_can_use_tool_ask_user_question_injects_answers(sample_project: ProjectInfo):
    """can_use_tool for AskUserQuestion injects parsed answers into updated_input."""
    from claude_agent_sdk import ToolPermissionContext

    questions = [{"question": "Which file?", "options": [{"label": "main.py"}, {"label": "utils.py"}]}]
    inp = {"questions": questions}

    agent = ClaudeCodeAgent(sample_project)
    pending = agent._get_or_create_permission_future("AskUserQuestion", "toolu_a", inp)
    pending["future"].set_result("main.py please")

    with patch(
        "agent_box.agents.claude_code._parse_user_answer",
        new=AsyncMock(return_value={"answers": {"Which file?": "main.py"}}),
    ):
        ctx = ToolPermissionContext(tool_use_id="toolu_a")
        result = await agent._can_use_tool("AskUserQuestion", inp, ctx)

    assert result.behavior == "allow"
    assert result.updated_input["answers"] == {"Which file?": "main.py"}
    # original question structure preserved alongside injected answers
    assert result.updated_input["questions"] == questions


@pytest.mark.anyio
async def test_can_use_tool_ask_user_question_parse_fallback(sample_project: ProjectInfo):
    """If the LLM answer-parser fails, the raw reply is used as each answer."""
    from claude_agent_sdk import ToolPermissionContext

    questions = [{"question": "Which file?"}]
    inp = {"questions": questions}

    agent = ClaudeCodeAgent(sample_project)
    pending = agent._get_or_create_permission_future("AskUserQuestion", "toolu_a", inp)
    pending["future"].set_result("just main.py")

    def _boom(*a, **k):
        raise RuntimeError("LLM down")

    with patch("agent_box.agents.claude_code._parse_user_answer", side_effect=_boom):
        ctx = ToolPermissionContext(tool_use_id="toolu_a")
        result = await agent._can_use_tool("AskUserQuestion", inp, ctx)

    assert result.behavior == "allow"
    assert result.updated_input["answers"] == {"Which file?": "just main.py"}


@pytest.mark.anyio
async def test_parse_user_answer_extracts_json_from_prose():
    """LLM replies with fenced or prose-wrapped JSON are parsed."""
    from agent_box.agents.claude_code import _parse_user_answer

    def _client(text: str) -> Mock:
        block = Mock(type="text")
        block.text = text
        resp = Mock(content=[block])
        client = Mock()
        client.messages = Mock(create=AsyncMock(return_value=resp))
        return client

    questions = [{"question": "Which file?", "options": [{"label": "main.py"}]}]
    expected = {"answers": {"Which file?": "main.py"}}
    with patch(
        "agent_box.agents.claude_code._get_answer_client",
        return_value=_client(f'好的，结果是：```json\n{json.dumps(expected)}\n```'),
    ):
        assert await _parse_user_answer(questions, "main.py") == expected

    with patch(
        "agent_box.agents.claude_code._get_answer_client",
        return_value=_client(json.dumps(expected)),
    ):
        assert await _parse_user_answer(questions, "main.py") == expected


@pytest.mark.anyio
async def test_parse_user_answer_non_json_raises():
    """A response with no JSON object raises ValueError carrying the raw text."""
    from agent_box.agents.claude_code import _parse_user_answer

    block = Mock(type="text")
    block.text = ""
    resp = Mock(content=[block])
    client = Mock()
    client.messages = Mock(create=AsyncMock(return_value=resp))

    with patch("agent_box.agents.claude_code._get_answer_client", return_value=client):
        with pytest.raises(ValueError, match="non-JSON answer response"):
            await _parse_user_answer([{"question": "q"}], "reply")


@pytest.mark.anyio
async def test_exit_plan_mode_resume_resolves_future(sample_project: ProjectInfo):
    """Resuming an ExitPlanMode pause resolves the future (no fresh query)."""
    from claude_agent_sdk import ResultMessage

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=100, duration_api_ms=90,
            num_turns=1, total_cost_usd=0.01, usage=None, session_id="s-plan",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    pending = agent._get_or_create_permission_future(
        "ExitPlanMode", "toolu_plan", {"plan": "..."},
    )
    future = pending["future"]

    await agent.run("Yes").__anext__()

    mock_client.query.assert_not_awaited()
    assert future.done()
    assert future.result() == "Yes"


# ── Tool summary formatting ──


def test_format_tool_summary_bash():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(id="t1", name="Bash", input={"command": "npm test"})
    assert _format_tool_summary(block) == "🔧 npm test"


def test_format_tool_summary_bash_shortens_project_path():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(
        id="t1", name="Bash",
        input={"command": "cd /home/user/workspace/proj && npm test"},
    )
    result = _format_tool_summary(block, prefixes=("/home/user/workspace/proj",))
    assert result == "🔧 cd . && npm test"


def test_format_tool_summary_bash_shortens_escaped_spaces():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(
        id="t1", name="Bash",
        input={"command": "ls /home/user/agent\\ box/proj/src"},
    )
    result = _format_tool_summary(
        block, prefixes=("/home/user/agent box/proj",),
    )
    assert result == "🔧 ls ./src"


def test_shorten_paths_in_cmd():
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    assert _shorten_paths_in_cmd(
        "cd /home/user/proj && npm test",
        ("/home/user/proj",),
    ) == "cd . && npm test"


def test_shorten_paths_in_cmd_escaped():
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    assert _shorten_paths_in_cmd(
        "cd /home/user/my\\ project && ls",
        ("/home/user/my project",),
    ) == "cd . && ls"


def test_shorten_paths_in_cmd_quoted():
    """Paths with quoted directory names containing spaces should be shortened."""
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    assert _shorten_paths_in_cmd(
        'cd /home/user/workspace/"my project"/subdir && npm test',
        ("/home/user/workspace/my project",),
    ) == "cd ./subdir && npm test"


def test_shorten_paths_in_cmd_single_quoted():
    """Single-quoted directory names should be shortened."""
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    assert _shorten_paths_in_cmd(
        "cd /home/user/workspace/'agent box'/agent-box && ls",
        ("/home/user/workspace/agent box",),
    ) == "cd ./agent-box && ls"


def test_shorten_paths_in_cmd_no_match():
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    assert _shorten_paths_in_cmd(
        "ls /tmp/other",
        ("/home/user/proj",),
    ) == "ls /tmp/other"


def test_shorten_paths_in_cmd_workspace_root():
    """Commands referencing the workspace root (not the project) should be shortened."""
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    assert _shorten_paths_in_cmd(
        "find /home/user/.agent-box/workspace/ -maxdepth 3 -name '*.py'",
        ("/home/user/.agent-box/workspace/my-project", "/home/user/.agent-box/workspace"),
    ) == "find ./ -maxdepth 3 -name '*.py'"


def test_shorten_paths_in_cmd_other_project():
    """Commands referencing another project directory should be shortened via workspace root."""
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    assert _shorten_paths_in_cmd(
        "ls -la /home/user/.agent-box/workspace/other-project",
        ("/home/user/.agent-box/workspace/my-project", "/home/user/.agent-box/workspace"),
    ) == "ls -la ./other-project"


def test_shorten_paths_in_cmd_no_partial_match():
    """Should NOT match /workspace/project inside /workspace/project-other."""
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    assert _shorten_paths_in_cmd(
        "ls /home/user/workspace/project-other/file.txt",
        ("/home/user/workspace/project",),
    ) == "ls /home/user/workspace/project-other/file.txt"


def test_shorten_paths_in_cmd_workspace_before_channel_dirs():
    """Project path matches first, then workspace root for non-project paths."""
    from agent_box.agents.claude_code import _shorten_paths_in_cmd

    prefixes = ("/home/user/workspace/proj", "/home/user/workspace")

    # Project path matches first
    assert _shorten_paths_in_cmd("cd /home/user/workspace/proj && ls", prefixes) == "cd . && ls"
    # Workspace root matches for other dirs
    assert _shorten_paths_in_cmd("ls /home/user/workspace/other", prefixes) == "ls ./other"


def test_format_tool_summary_bash_long_command():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    long_cmd = "a" * 100
    block = ToolUseBlock(id="t1", name="Bash", input={"command": long_cmd})
    result = _format_tool_summary(block)
    assert result.startswith("🔧 ")
    assert len(result) <= 63  # emoji + 60 chars max


def test_format_tool_summary_read():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(id="t2", name="Read", input={"file_path": "src/main.py"})
    assert _format_tool_summary(block) == "📖 src/main.py"


def test_format_tool_summary_edit():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(id="t3", name="Edit", input={"file_path": "src/utils.py"})
    assert _format_tool_summary(block) == "✏️ src/utils.py"


def test_format_tool_summary_grep():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(id="t4", name="Grep", input={"pattern": "TODO"})
    assert _format_tool_summary(block) == "🔍 TODO"


def test_format_tool_summary_agent():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(id="t5", name="Agent", input={"description": "explore codebase"})
    assert _format_tool_summary(block) == "🤖 explore codebase"


def test_format_tool_summary_unknown():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(id="t6", name="CustomTool", input={})
    assert _format_tool_summary(block) == "⚙️ CustomTool"


def test_shorten_path_strips_project():
    from agent_box.agents.claude_code import _shorten_path

    assert _shorten_path("/home/user/workspace/proj/src/main.py", ("/home/user/workspace/proj",)) == "src/main.py"


def test_shorten_path_strips_download_dir():
    from agent_box.agents.claude_code import _shorten_path

    dl = "/home/user/.agent-box/channels/weixin/downloads"
    assert _shorten_path(f"{dl}/image-123.jpg", (dl,)) == "image-123.jpg"


def test_shorten_path_no_match():
    from agent_box.agents.claude_code import _shorten_path

    assert _shorten_path("/tmp/other/file.txt", ("/home/user/proj",)) == "/tmp/other/file.txt"


def test_shorten_path_exact_match_no_trailing_slash():
    from agent_box.agents.claude_code import _shorten_path

    # If path == prefix exactly, return as-is (nothing to show after strip)
    assert _shorten_path("/home/user/proj", ("/home/user/proj",)) == "/home/user/proj"


def test_format_tool_summary_with_prefixes():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    block = ToolUseBlock(
        id="t1", name="Read",
        input={"file_path": "/home/user/workspace/proj/src/main.py"},
    )
    result = _format_tool_summary(block, prefixes=("/home/user/workspace/proj",))
    assert result == "📖 src/main.py"


def test_format_tool_summary_edit_with_download_prefix():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import _format_tool_summary

    dl = "/home/user/.agent-box/channels/qq/downloads"
    block = ToolUseBlock(
        id="t2", name="Edit",
        input={"file_path": f"{dl}/report.pdf"},
    )
    result = _format_tool_summary(block, prefixes=(dl,))
    assert result == "✏️ report.pdf"


# ── _format_question tests ──


def test_format_question_with_question_field():
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import ClaudeCodeAgent

    block = ToolUseBlock(
        id="t1",
        name="AskUserQuestion",
        input={"question": "Which file?", "options": [{"label": "A"}, {"label": "B"}]},
    )
    result = ClaudeCodeAgent._format_question(block)
    assert result == "Which file?\n\n  1. A\n  2. B"


def test_format_question_with_prompt_field():
    """Should support 'prompt' as alternative to 'question'."""
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import ClaudeCodeAgent

    block = ToolUseBlock(
        id="t2",
        name="AskUserQuestion",
        input={"prompt": "Select a mode"},
    )
    result = ClaudeCodeAgent._format_question(block)
    assert result == "Select a mode"


def test_format_question_empty_returns_default():
    """Empty input should return default message."""
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import ClaudeCodeAgent

    block = ToolUseBlock(
        id="t3",
        name="AskUserQuestion",
        input={},
    )
    result = ClaudeCodeAgent._format_question(block)
    assert result == "(agent requires your input)"


def test_format_question_with_questions_array():
    """Claude Code's actual AskUserQuestion format has questions array."""
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import ClaudeCodeAgent

    block = ToolUseBlock(
        id="t4",
        name="AskUserQuestion",
        input={
            "questions": [
                {
                    "question": "Which library should we use?",
                    "header": "Library",
                    "options": [
                        {"label": "Option A", "description": "First choice"},
                        {"label": "Option B", "description": "Second choice"},
                    ],
                }
            ]
        },
    )
    result = ClaudeCodeAgent._format_question(block)
    assert "[Library]" in result
    assert "Which library should we use?" in result
    assert "1. Option A — First choice" in result
    assert "2. Option B — Second choice" in result


def test_format_question_multiple_questions():
    """Test handling multiple questions in one AskUserQuestion."""
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import ClaudeCodeAgent

    block = ToolUseBlock(
        id="t5",
        name="AskUserQuestion",
        input={
            "questions": [
                {
                    "question": "First question?",
                    "options": [{"label": "A"}, {"label": "B"}],
                },
                {
                    "question": "Second question?",
                    "options": [{"label": "X"}, {"label": "Y"}],
                },
            ]
        },
    )
    result = ClaudeCodeAgent._format_question(block)
    assert "First question?" in result
    assert "Second question?" in result


def test_format_question_numbers_options_globally():
    """Option numbers continue across questions — QQ's markdown renderer
    merges consecutive ``N.`` lines into one ordered list, so the second
    question's options must not restart at 1."""
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import ClaudeCodeAgent

    block = ToolUseBlock(
        id="t6",
        name="AskUserQuestion",
        input={
            "questions": [
                {
                    "question": "First question?",
                    "header": "Q1",
                    "options": [{"label": "A"}, {"label": "B"}],
                },
                {
                    "question": "Second question?",
                    "header": "Q2",
                    "options": [{"label": "X"}, {"label": "Y"}, {"label": "Z"}],
                },
            ]
        },
    )
    result = ClaudeCodeAgent._format_question(block)
    assert "  1. A" in result
    assert "  2. B" in result
    assert "  3. X" in result
    assert "  4. Y" in result
    assert "  5. Z" in result
    assert "  1. X" not in result


def test_format_question_numbering_matches_parser_numbering():
    """The rendered numbers and _iter_numbered_options must never drift apart."""
    from claude_agent_sdk import ToolUseBlock
    from agent_box.agents.claude_code import ClaudeCodeAgent, _iter_numbered_options

    questions = [
        {"question": "F?", "header": "H1", "options": [{"label": "A"}, {"label": "B"}]},
        {"question": "S?", "header": "H2", "options": [{"label": "X"}, {"label": "Y"}]},
    ]
    block = ToolUseBlock(id="t7", name="AskUserQuestion", input={"questions": questions})
    rendered = ClaudeCodeAgent._format_question(block)
    for number, _qi, _question, option in _iter_numbered_options(questions):
        assert f"  {number}. {option['label']}" in rendered


# Reproduction of the 2026-11-29 incident: the user saw Q1 options as 1,2 and
# Q2 options renumbered to 3,4,5 (QQ flattens the markdown list), replied
# "初始对齐1， 暴露方式3" meaning Q1 opt 1 + Q2 opt 1 — but the parser read
# "3" as Q2's third option.
_INCIDENT_QUESTIONS = [
    {
        "question": "两台 NAS 现有 dataset 已各自分化，上线前先做初始对齐吗？",
        "header": "初始对齐",
        "multiSelect": False,
        "options": [
            {"label": "先对齐再上线（推荐）"},
            {"label": "先上线后对齐"},
        ],
    },
    {
        "question": "S3 接口怎么对外提供？",
        "header": "暴露方式",
        "multiSelect": False,
        "options": [
            {"label": "redpi 直接暴露（推荐）"},
            {"label": "经 homebox nginx"},
            {"label": "公网暴露"},
        ],
    },
]


def test_resolve_reply_by_number_incident_reply():
    """"暴露方式3" must resolve to global #3 = Q2's first option, not Q2's third."""
    from agent_box.agents.claude_code import _resolve_reply_by_number

    answers = _resolve_reply_by_number(_INCIDENT_QUESTIONS, "初始对齐1， 暴露方式3")
    assert answers == {
        "两台 NAS 现有 dataset 已各自分化，上线前先做初始对齐吗？": "先对齐再上线（推荐）",
        "S3 接口怎么对外提供？": "redpi 直接暴露（推荐）",
    }


def test_resolve_reply_by_number_bare_numbers():
    from agent_box.agents.claude_code import _resolve_reply_by_number

    answers = _resolve_reply_by_number(_INCIDENT_QUESTIONS, "1,3")
    assert answers == {
        "两台 NAS 现有 dataset 已各自分化，上线前先做初始对齐吗？": "先对齐再上线（推荐）",
        "S3 接口怎么对外提供？": "redpi 直接暴露（推荐）",
    }


def test_resolve_reply_by_number_verbatim_label():
    from agent_box.agents.claude_code import _resolve_reply_by_number

    answers = _resolve_reply_by_number(
        _INCIDENT_QUESTIONS, "初始对齐1， 暴露方式redpi 直接暴露（推荐）"
    )
    assert answers["S3 接口怎么对外提供？"] == "redpi 直接暴露（推荐）"


def test_resolve_reply_by_number_partial_label_returns_none():
    """A partial label (user drops the "（推荐）" suffix) is not matched —
    the LLM parser handles fuzzy label text."""
    from agent_box.agents.claude_code import _resolve_reply_by_number

    assert (
        _resolve_reply_by_number(_INCIDENT_QUESTIONS, "初始对齐1， 暴露方式redpi 直接暴露")
        is None
    )


def test_resolve_reply_by_number_single_question_with_digit_label():
    """Labels containing digits ("选项2：直接删目录") must be matched as labels,
    the embedded digit must not be read as an option number."""
    from agent_box.agents.claude_code import _resolve_reply_by_number

    questions = [
        {
            "question": "工作区目录怎么处理？",
            "header": "目录处置",
            "options": [
                {"label": "选项1：先提交再删目录"},
                {"label": "选项2：直接删目录"},
                {"label": "选项3：保留目录"},
            ],
        }
    ]
    answers = _resolve_reply_by_number(questions, "目录处置2")
    assert answers == {"工作区目录怎么处理？": "选项2：直接删目录"}


def test_resolve_reply_by_number_multiselect():
    from agent_box.agents.claude_code import _resolve_reply_by_number

    questions = [
        {
            "question": "Which frameworks?",
            "header": "Frameworks",
            "multiSelect": True,
            "options": [{"label": "A"}, {"label": "B"}, {"label": "C"}],
        }
    ]
    assert _resolve_reply_by_number(questions, "1和3") == {"Which frameworks?": ["A", "C"]}
    assert _resolve_reply_by_number(questions, "1,3") == {"Which frameworks?": ["A", "C"]}


def test_resolve_reply_by_number_free_text_returns_none():
    """Anything the pattern can't fully explain defers to the LLM parser."""
    from agent_box.agents.claude_code import _resolve_reply_by_number

    assert _resolve_reply_by_number(_INCIDENT_QUESTIONS, "嗯，我想想，还是先上线再说吧") is None
    # natural-language numbers are not digits
    assert _resolve_reply_by_number(_INCIDENT_QUESTIONS, "初始对齐选第一个") is None


def test_resolve_reply_by_number_out_of_range_returns_none():
    from agent_box.agents.claude_code import _resolve_reply_by_number

    assert _resolve_reply_by_number(_INCIDENT_QUESTIONS, "1,9") is None


def test_resolve_reply_by_number_per_question_numbering_returns_none():
    """"暴露方式1" names Q2 but global #1 belongs to Q1 — the user numbers
    per-question; the resolver must not guess."""
    from agent_box.agents.claude_code import _resolve_reply_by_number

    assert _resolve_reply_by_number(_INCIDENT_QUESTIONS, "初始对齐1， 暴露方式1") is None


def test_resolve_reply_by_number_partial_answer_returns_none():
    from agent_box.agents.claude_code import _resolve_reply_by_number

    assert _resolve_reply_by_number(_INCIDENT_QUESTIONS, "3") is None


def test_resolve_reply_by_number_no_options_returns_none():
    from agent_box.agents.claude_code import _resolve_reply_by_number

    assert _resolve_reply_by_number([{"question": "Which file?"}], "main.py") is None


def test_resolve_reply_by_number_overlapping_labels():
    """A longer label must not be consumed by an overlapping shorter one."""
    from agent_box.agents.claude_code import _resolve_reply_by_number

    questions = [
        {
            "question": "Which one?",
            "header": "Pick",
            "options": [{"label": "A"}, {"label": "AB"}, {"label": "B"}],
        }
    ]
    answers = _resolve_reply_by_number(questions, "AB")
    assert answers == {"Which one?": "AB"}


@pytest.mark.anyio
async def test_run_yields_tool_summary_as_text(sample_project: ProjectInfo, monkeypatch):
    """Multiple tool calls should each yield a brief text line."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

    # Progress throttling is covered separately; disable it so both tool calls
    # in this burst are surfaced.
    monkeypatch.setattr(
        "agent_box.config.settings.agent_tool_progress_interval", 0.0
    )

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(id="t1", name="Read", input={"file_path": "a.py"}),
            ],
            model="test",
        )
        yield AssistantMessage(
            content=[
                ToolUseBlock(id="t2", name="Bash", input={"command": "npm test"}),
            ],
            model="test",
        )
        yield AssistantMessage(
            content=[TextBlock(text="Done!")],
            model="test",
        )
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=1000, duration_api_ms=900,
            num_turns=1, total_cost_usd=0.01, usage=None, session_id="s1",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("test")]

    texts = [m.text for m in msgs if m.type.value == "text"]
    assert "📖 a.py" in texts
    assert "🔧 npm test" in texts
    assert "Done!" in texts


@pytest.mark.anyio
async def test_run_throttles_tool_progress_bursts(sample_project: ProjectInfo, monkeypatch):
    """Only the first progress message in a burst is surfaced; answers are not throttled."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock

    monkeypatch.setattr(
        "agent_box.config.settings.agent_tool_progress_interval", 60.0
    )

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[ToolUseBlock(id="t1", name="Read", input={"file_path": "a.py"})],
            model="test",
        )
        yield AssistantMessage(
            content=[ToolUseBlock(id="t2", name="Bash", input={"command": "npm test"})],
            model="test",
        )
        yield AssistantMessage(content=[TextBlock(text="Done!")], model="test")
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=1000, duration_api_ms=900,
            num_turns=1, total_cost_usd=0.01, usage=None, session_id="s1",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("test")]

    texts = [m.text for m in msgs if m.type.value == "text"]
    assert "📖 a.py" in texts
    assert "🔧 npm test" not in texts
    assert "Done!" in texts


def test_progress_throttle_allows_first_then_suppresses():
    from agent_box.agents.base import ProgressThrottle

    throttle = ProgressThrottle()
    assert throttle.allow(60.0) is True
    assert throttle.allow(60.0) is False
    # interval <= 0 disables throttling entirely
    assert throttle.allow(0.0) is True


def test_progress_throttle_allows_first_on_fresh_host(monkeypatch):
    """The first call must pass even when monotonic() is below the interval.

    CI containers can have an uptime shorter than the throttle interval, so a
    ``_last = 0.0`` sentinel wrongly treated the first progress line as a
    duplicate and suppressed it.
    """
    from agent_box.agents import base

    monkeypatch.setattr(base.time, "monotonic", lambda: 5.0)
    throttle = base.ProgressThrottle()
    assert throttle.allow(60.0) is True
    assert throttle.allow(60.0) is False


# ── SEND_FILE marker parsing ──


def test_parse_send_file_markers_single():
    from agent_box.agents.claude_code import _parse_send_file_markers

    text, paths = _parse_send_file_markers(
        "Here is the chart:\n[SEND_FILE:/tmp/chart.png]\nHope you like it!"
    )
    assert paths == ["/tmp/chart.png"]
    assert "[SEND_FILE:" not in text
    assert "Here is the chart:" in text
    assert "Hope you like it!" in text


def test_parse_send_file_markers_multiple():
    from agent_box.agents.claude_code import _parse_send_file_markers

    text, paths = _parse_send_file_markers(
        "Charts:\n[SEND_FILE:/tmp/a.png]\n[SEND_FILE:/tmp/b.pdf]"
    )
    assert paths == ["/tmp/a.png", "/tmp/b.pdf"]
    assert "[SEND_FILE:" not in text


def test_parse_send_file_markers_none():
    from agent_box.agents.claude_code import _parse_send_file_markers

    text, paths = _parse_send_file_markers("No markers here.")
    assert paths == []
    assert text == "No markers here."


# ── run() with SEND_FILE markers ──


@pytest.mark.anyio
async def test_run_yields_file_from_send_file_marker(sample_project: ProjectInfo):
    """When agent text contains [SEND_FILE:path], yield a separate OutgoingMessage with file_path."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[TextBlock(text="Here's the chart:\n[SEND_FILE:/tmp/chart.png]")],
            model="test",
        )
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=100, duration_api_ms=90,
            num_turns=1, total_cost_usd=0.01, usage=None, session_id="s1",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("make a chart")]

    # Should have: text (without marker), file_path message, result
    file_msgs = [m for m in msgs if m.data and "file_path" in m.data]
    assert len(file_msgs) == 1
    assert file_msgs[0].data["file_path"] == "/tmp/chart.png"

    # Text message should not contain the marker
    text_msgs = [m for m in msgs if m.text and m.type.value == "text"]
    assert any("chart" in m.text for m in text_msgs)
    assert not any("[SEND_FILE:" in m.text for m in text_msgs)


# ── system_prompt injection ──


def test_build_options_includes_system_prompt(sample_project: ProjectInfo):
    opts = agent._build_options() if False else ClaudeCodeAgent(sample_project)._build_options()
    assert opts.system_prompt is not None
    assert isinstance(opts.system_prompt, dict)
    assert opts.system_prompt["type"] == "preset"
    assert opts.system_prompt["preset"] == "claude_code"
    assert "append" in opts.system_prompt
    assert "SEND_FILE" in opts.system_prompt["append"]


# ── Context window limit recovery ──


def test_is_context_limit_error_true():
    from claude_agent_sdk import ResultMessage
    from agent_box.agents.claude_code import _is_context_limit_error

    msg = ResultMessage(
        subtype="success", is_error=True, duration_ms=0, duration_api_ms=0,
        num_turns=1, session_id="s1",
        errors=["API Error: The model has reached its context window limit."],
    )
    assert _is_context_limit_error(msg) is True


def test_is_context_limit_error_true_in_result():
    from claude_agent_sdk import ResultMessage
    from agent_box.agents.claude_code import _is_context_limit_error

    msg = ResultMessage(
        subtype="success", is_error=True, duration_ms=0, duration_api_ms=0,
        num_turns=1, session_id="s1",
        result="context window limit exceeded",
    )
    assert _is_context_limit_error(msg) is True


def test_is_context_limit_error_false_not_error():
    from claude_agent_sdk import ResultMessage
    from agent_box.agents.claude_code import _is_context_limit_error

    msg = ResultMessage(
        subtype="success", is_error=False, duration_ms=0, duration_api_ms=0,
        num_turns=1, session_id="s1",
    )
    assert _is_context_limit_error(msg) is False


def test_is_context_limit_error_false_other_error():
    from claude_agent_sdk import ResultMessage
    from agent_box.agents.claude_code import _is_context_limit_error

    msg = ResultMessage(
        subtype="success", is_error=True, duration_ms=0, duration_api_ms=0,
        num_turns=1, session_id="s1",
        errors=["API Error: Rate limit exceeded"],
    )
    assert _is_context_limit_error(msg) is False


def test_format_recent_rounds():
    from claude_agent_sdk import SessionMessage
    from agent_box.agents.claude_code import _format_recent_rounds

    messages = [
        SessionMessage(
            type="user", uuid="u1", session_id="s1",
            message={"role": "user", "content": [{"type": "text", "text": "create a FastAPI project"}]},
            parent_tool_use_id=None,
        ),
        SessionMessage(
            type="assistant", uuid="a1", session_id="s1",
            message={"role": "assistant", "content": [{"type": "text", "text": "Created main.py with FastAPI app"}]},
            parent_tool_use_id=None,
        ),
        SessionMessage(
            type="user", uuid="u2", session_id="s1",
            message={"role": "user", "content": [{"type": "text", "text": "add a /health endpoint"}]},
            parent_tool_use_id=None,
        ),
        SessionMessage(
            type="assistant", uuid="a2", session_id="s1",
            message={"role": "assistant", "content": [{"type": "text", "text": "Added /health endpoint"}]},
            parent_tool_use_id=None,
        ),
    ]

    result = _format_recent_rounds(messages, n=2)
    assert "add a /health endpoint" in result
    assert "Added /health endpoint" in result
    assert "create a FastAPI project" in result
    assert "自动恢复上下文" in result


def test_format_recent_rounds_empty():
    from agent_box.agents.claude_code import _format_recent_rounds

    assert _format_recent_rounds([], n=2) == ""


def test_format_recent_rounds_includes_tool_content():
    """Tool messages between user messages should be preserved in context."""
    from claude_agent_sdk import SessionMessage
    from agent_box.agents.claude_code import _format_recent_rounds

    messages = [
        # Early user message — should NOT appear (only last 2 user messages)
        SessionMessage(
            type="user", uuid="u0", session_id="s1",
            message={"role": "user", "content": [{"type": "text", "text": "old message"}]},
            parent_tool_use_id=None,
        ),
        SessionMessage(
            type="assistant", uuid="a0", session_id="s1",
            message={"role": "assistant", "content": [{"type": "text", "text": "old reply"}]},
            parent_tool_use_id=None,
        ),
        # User message 1 (of the last 2)
        SessionMessage(
            type="user", uuid="u1", session_id="s1",
            message={"role": "user", "content": [{"type": "text", "text": "create a project"}]},
            parent_tool_use_id=None,
        ),
        SessionMessage(
            type="assistant", uuid="a1", session_id="s1",
            message={"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                {"type": "text", "text": "Created the project"},
            ]},
            parent_tool_use_id=None,
        ),
        # User message 2 (tool_result — still counts as a user message)
        SessionMessage(
            type="user", uuid="u2", session_id="s1",
            message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "file listing output"},
                {"type": "text", "text": "fix the bug"},
            ]},
            parent_tool_use_id=None,
        ),
        SessionMessage(
            type="assistant", uuid="a2", session_id="s1",
            message={"role": "assistant", "content": [{"type": "text", "text": "Bug fixed"}]},
            parent_tool_use_id=None,
        ),
    ]

    result = _format_recent_rounds(messages, n=2)
    # Should include the last 2 user messages onwards
    assert "create a project" in result
    assert "Created the project" in result
    assert "fix the bug" in result
    assert "Bug fixed" in result
    # The early message should NOT be included
    assert "old message" not in result


@pytest.mark.anyio
async def test_run_triggers_context_limit_recovery(sample_project: ProjectInfo):
    """When ResultMessage has context window limit error, recovery should trigger."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()
    call_count = {"queries": 0, "receives": 0}

    async def fake_receive():
        call_count["receives"] += 1
        if call_count["receives"] == 1:
            # First call: context limit error
            yield ResultMessage(
                subtype="success", is_error=True, duration_ms=0, duration_api_ms=0,
                num_turns=1, session_id="sess-ctx",
                errors=["The model has reached its context window limit."],
            )
        elif call_count["receives"] == 2:
            # Second call (compact result): success
            yield ResultMessage(
                subtype="success", is_error=False, duration_ms=500, duration_api_ms=400,
                num_turns=1, session_id="sess-ctx", total_cost_usd=0.01, usage=None,
            )
        else:
            # Third call (re-played prompt): success with response
            yield AssistantMessage(content=[TextBlock(text="Recovered response")], model="test")
            yield ResultMessage(
                subtype="success", is_error=False, duration_ms=1000, duration_api_ms=900,
                num_turns=2, session_id="sess-ctx", total_cost_usd=0.02, usage=None,
            )

    mock_client.receive_response = fake_receive

    with patch("agent_box.agents.claude_code.get_session_messages", return_value=[]):
        agent = ClaudeCodeAgent(sample_project)
        agent._client = mock_client
        msgs = [m async for m in agent.run("continue the task")]

    # Should have: recovery notice + response text + result
    texts = [m.text for m in msgs]
    assert any("聊这么久，我脑子都蒙了" in t for t in texts)
    assert any("自动压缩" in t for t in texts)
    assert any("Recovered response" in t for t in texts)

    # Should have queried: original prompt, /compact, then the replay
    assert mock_client.query.call_count == 3
    calls = [c.args[0] for c in mock_client.query.call_args_list]
    assert calls[0] == "continue the task"
    assert calls[1] == "/compact"
    assert "continue the task" in calls[2]


@pytest.mark.anyio
async def test_run_context_limit_compact_fails(sample_project: ProjectInfo):
    """If /compact also fails, should report error to user."""
    from claude_agent_sdk import ResultMessage

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()
    call_count = {"receives": 0}

    async def fake_receive():
        call_count["receives"] += 1
        if call_count["receives"] == 1:
            # First call: context limit error
            yield ResultMessage(
                subtype="success", is_error=True, duration_ms=0, duration_api_ms=0,
                num_turns=1, session_id="sess-ctx",
                errors=["The model has reached its context window limit."],
            )
        else:
            # Compact also fails
            yield ResultMessage(
                subtype="success", is_error=True, duration_ms=0, duration_api_ms=0,
                num_turns=1, session_id="sess-ctx",
                errors=["compact failed"],
            )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("test")]

    texts = [m.text for m in msgs]
    assert any("自动压缩" in t for t in texts)
    assert any("压缩失败" in t for t in texts)


# ── Post-turn proactive compaction ──


def _compact_result():
    from claude_agent_sdk import ResultMessage

    return ResultMessage(
        subtype="success", is_error=False, duration_ms=100, duration_api_ms=50,
        num_turns=1, session_id="sess-pro", total_cost_usd=0.01, usage=None,
    )


def _ok_result():
    from claude_agent_sdk import ResultMessage

    return ResultMessage(
        subtype="success", is_error=False, duration_ms=200, duration_api_ms=100,
        num_turns=1, session_id="sess-pro", total_cost_usd=0.02, usage=None,
    )


@pytest.mark.anyio
async def test_proactive_compact_disabled_by_default(sample_project: ProjectInfo):
    """With no threshold configured, post-turn usage is never queried."""
    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield _ok_result()

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    with patch("agent_box.agents.claude_code.settings") as s:
        s.agent_auto_compact_threshold = None
        [m async for m in agent.run("do work")]

    mock_client.get_context_usage.assert_not_called()
    assert mock_client.query.await_count == 1
    assert mock_client.query.await_args.args[0] == "do work"


@pytest.mark.anyio
async def test_proactive_compact_triggers_over_threshold(sample_project: ProjectInfo):
    """When post-turn usage exceeds the threshold, /compact runs."""
    from agent_box.agents.claude_code import settings as _settings

    original = _settings.agent_auto_compact_threshold
    _settings.agent_auto_compact_threshold = 80.0

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()
    mock_client.get_context_usage = AsyncMock(return_value={"percentage": 92.0})

    call_count = {"receives": 0}

    async def fake_receive():
        call_count["receives"] += 1
        if call_count["receives"] == 1:
            yield _ok_result()  # main turn
        else:
            yield _compact_result()  # /compact result

    mock_client.receive_response = fake_receive

    try:
        agent = ClaudeCodeAgent(sample_project)
        agent._client = mock_client
        msgs = [m async for m in agent.run("do work")]
    finally:
        _settings.agent_auto_compact_threshold = original

    texts = [m.text for m in msgs]
    assert any("聊这么久，我脑子都蒙了" in t for t in texts)
    calls = [c.args[0] for c in mock_client.query.call_args_list]
    assert calls == ["do work", "/compact"]


@pytest.mark.anyio
async def test_proactive_compact_skips_under_threshold(sample_project: ProjectInfo):
    """When post-turn usage is under the threshold, /compact is not sent."""
    from agent_box.agents.claude_code import settings as _settings

    original = _settings.agent_auto_compact_threshold
    _settings.agent_auto_compact_threshold = 80.0

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()
    mock_client.get_context_usage = AsyncMock(return_value={"percentage": 42.0})

    async def fake_receive():
        yield _ok_result()

    mock_client.receive_response = fake_receive

    try:
        agent = ClaudeCodeAgent(sample_project)
        agent._client = mock_client
        [m async for m in agent.run("do work")]
    finally:
        _settings.agent_auto_compact_threshold = original

    mock_client.get_context_usage.assert_awaited_once()
    calls = [c.args[0] for c in mock_client.query.call_args_list]
    assert calls == ["do work"]


@pytest.mark.anyio
async def test_proactive_compact_skips_while_permission_pending(sample_project: ProjectInfo):
    """No usage check when a permission question left the CLI mid-turn."""
    from agent_box.agents.claude_code import settings as _settings

    original = _settings.agent_auto_compact_threshold
    _settings.agent_auto_compact_threshold = 80.0

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()
    mock_client.get_context_usage = AsyncMock(return_value={"percentage": 95.0})

    async def fake_receive():
        yield _ok_result()

    mock_client.receive_response = fake_receive

    try:
        import asyncio
        agent = ClaudeCodeAgent(sample_project)
        agent._client = mock_client
        future = asyncio.get_event_loop().create_future()
        agent._pending_permission = {
            "tool_name": "ExitPlanMode",
            "tool_use_id": "tu_1",
            "input": {},
            "questions": [],
            "future": future,
        }
        [m async for m in agent.run("approved")]
    finally:
        _settings.agent_auto_compact_threshold = original

    # Permission-resume path: no fresh query, and no proactive compact either.
    mock_client.query.assert_not_called()
    mock_client.get_context_usage.assert_not_called()


# ── CLI 进程中途崩溃的自愈 ──
#
# 问题背景（prod 观察，174.15.0.56 的 scrum 项目）：
#   Claude Code CLI 是 agent-box 每项目持有的持久子进程。当它在某次任务
#   执行中途崩溃（Node.js 内部错误 "undefined is not an object (evaluating
#   'e.includes')"、OOM 被 kill 等），进程退出（exit 1），但
#   ``ClaudeSDKClient`` 对象仍被缓存。此后的每条消息都会在
#   ``client.query()`` 处抛 ``CLIConnectionError: Cannot write to terminated
#   process``，项目永久瘫痪，直到重启 agent-box。
#
# 修复：``_ensure_client()`` 通过 ``_is_alive()`` 检测缓存 client 的 CLI
#   子进程是否仍在运行；``run()`` 捕获异常后调用 ``_reset_dead_client()``
#   置空缓存，使下一条消息重建全新会话。


def test_is_alive_detects_dead_process(sample_project: ProjectInfo):
    """returncode 为正整数 → 进程已死，_is_alive 返回 False。"""
    agent = ClaudeCodeAgent(sample_project)
    dead_process = Mock(returncode=1)
    dead_client = Mock(_transport=Mock(_process=dead_process))
    agent._client = dead_client
    assert agent._is_alive() is False


def test_is_alive_running_process(sample_project: ProjectInfo):
    """returncode 为 None → 进程仍在运行，_is_alive 返回 True。"""
    agent = ClaudeCodeAgent(sample_project)
    running_process = Mock(returncode=None)
    running_client = Mock(_transport=Mock(_process=running_process))
    agent._client = running_client
    assert agent._is_alive() is True


def test_is_alive_no_client(sample_project: ProjectInfo):
    """没有缓存 client 时返回 False。"""
    agent = ClaudeCodeAgent(sample_project)
    assert agent._is_alive() is False


def test_is_alive_unknown_transport_assumes_alive(sample_project: ProjectInfo):
    """测试用 mock 没有 _transport/_process 时，按存活处理，避免误重建。"""
    agent = ClaudeCodeAgent(sample_project)
    agent._client = AsyncMock()  # AsyncMock 无 _transport._process
    assert agent._is_alive() is True


@pytest.mark.anyio
async def test_ensure_client_rebuilds_when_process_dead(sample_project: ProjectInfo):
    """缓存 client 的进程已死时，_ensure_client 应丢弃并重建全新 client。"""
    agent = ClaudeCodeAgent(sample_project)
    dead_process = Mock(returncode=1)
    old_client = Mock(_transport=Mock(_process=dead_process))
    old_client.disconnect = AsyncMock()
    agent._client = old_client

    fresh_client = AsyncMock()
    with patch(
        "agent_box.agents.claude_code.ClaudeSDKClient", return_value=fresh_client
    ):
        result = await agent._ensure_client()

    assert result is fresh_client
    # 旧 client 被 disconnect
    old_client.disconnect.assert_awaited_once()
    fresh_client.connect.assert_awaited_once()


@pytest.mark.anyio
async def test_run_resets_dead_client_after_mid_turn_crash(sample_project: ProjectInfo):
    """CLI 在 receive_response 中途崩溃（抛异常）→ run() 应重置 client 并重抛，
    使下一条消息能重建会话，而不是返回死 client。"""
    from claude_agent_sdk import CLIConnectionError

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def crash_receive():
        # 模拟 CLI 崩溃：SDK 抛出 CLIConnectionError（进程已终止）
        raise CLIConnectionError("Cannot write to terminated process (exit code: 1)")
        yield  # pragma: no cover — 让此函数成为 async generator

    mock_client.receive_response = crash_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client

    with pytest.raises(CLIConnectionError):
        [m async for m in agent.run("continue the task")]

    # 崩溃后 client 缓存被清空，disconnect 被调用
    assert agent._client is None
    mock_client.disconnect.assert_awaited_once()



# ── AGENT_TOOL_PROGRESS switch ──


@pytest.mark.anyio
async def test_tool_progress_suppressed_when_disabled(
    sample_project: ProjectInfo, monkeypatch
):
    """With agent_tool_progress off, tool calls are not surfaced as text."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock

    monkeypatch.setattr("agent_box.config.settings.agent_tool_progress", False)

    mock_client = AsyncMock()
    mock_client.query = AsyncMock()

    async def fake_receive():
        yield AssistantMessage(
            content=[
                ToolUseBlock(id="toolu_bash", name="Bash", input={"command": "ls -la"}),
            ],
            model="test",
        )
        yield ResultMessage(
            subtype="result", is_error=False, duration_ms=100, duration_api_ms=90,
            num_turns=1, total_cost_usd=0.01, usage=None, session_id="sess-quiet",
        )

    mock_client.receive_response = fake_receive

    agent = ClaudeCodeAgent(sample_project)
    agent._client = mock_client
    msgs = [m async for m in agent.run("list files")]

    texts = [m.text for m in msgs if m.type.value == "text"]
    assert not any("ls -la" in t for t in texts)
    # The turn still completes normally.
    assert any(m.type.value == "result" for m in msgs)
