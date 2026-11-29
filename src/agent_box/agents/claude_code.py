"""Claude Code agent — uses ClaudeSDKClient for persistent, resumable sessions."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections import deque
from collections.abc import AsyncIterator
from typing import Any

import anyio
from anthropic import AsyncAnthropic
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SessionMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
    get_session_messages,
)

from ..config import settings
from ..models import MessageType, OutgoingMessage, ProjectInfo
from .base import BaseAgent, ProgressThrottle
from .delivery import SEND_FILE_INSTRUCTION as _SEND_FILE_INSTRUCTION
from .delivery import parse_send_file_markers as _parse_send_file_markers

log = logging.getLogger(__name__)

# Tool names that require user input. When the agent calls one of these,
# we forward the question to the user via the IM channel and pause the
# generator until the user replies. The next ``run()`` call sends the
# reply back as a ``tool_result`` so the CLI can continue.
#
# ExitPlanMode is included because Claude Code's CLI treats it as
# ``requiresUserInteraction()`` — it blocks waiting for an approval
# tool_result. Without feeding one back, the next user message would
# re-enter the blocked CLI and the plan would be re-emitted in a loop.
_TOOLS_REQUIRING_USER_INPUT = frozenset({"AskUserQuestion", "ExitPlanMode"})

# Hint appended to surfaced plans so the user knows how to respond.
# Reply "Yes" to approve, or "No <feedback>" to send feedback to the agent.
_PLAN_APPROVAL_HINT = "\n\n— 回复 Yes 批准 / No <修改意见> 退回修改"

# ``system`` frames the CLI emits at streaming frequency rather than once per
# event. ``thinking_tokens`` is a progress counter (one frame every couple of
# thinking tokens), so a single turn can produce thousands. They carry no
# information any channel renders — forwarding them floods the outbound queue
# and, on rate-limited channels, starves the actual replies behind them.
_NOISY_SYSTEM_SUBTYPES = frozenset({"thinking_tokens"})

def _build_path_prefixes(project_path: str) -> tuple[str, ...]:
    """Collect directory prefixes to strip from file paths in tool summaries.

    Three categories:
    1. Project workspace — so ``/home/.../project/src/main.py`` → ``src/main.py``
    2. Workspace root — covers commands referencing other projects or the workspace itself
    3. Channel download dirs — so ``~/.agent-box/channels/weixin/downloads/img.jpg`` → ``img.jpg``
    """
    prefixes: list[str] = []
    # Project path (most specific — checked first)
    pp = project_path.rstrip("/")
    if pp:
        prefixes.append(pp)
    # Workspace root — so commands referencing other projects or the workspace
    # dir itself are also shortened (e.g. find /home/.../workspace/ → find .)
    ws = str(settings.workspace_dir.resolve()).rstrip("/")
    if ws and ws != pp:
        prefixes.append(ws)
    # Channel download dirs (WeChat + QQ)
    for ch in ("weixin", "qq"):
        d = str((settings.config_dir / "channels" / ch / "downloads").resolve())
        prefixes.append(d)
    return tuple(prefixes)


def _shorten_path(path: str, prefixes: tuple[str, ...]) -> str:
    """Strip known directory prefixes from a file path.

    Turns ``/home/user/.agent-box/workspace/project/src/main.py``
    into ``src/main.py`` when ``/home/user/.agent-box/workspace/project``
    is in *prefixes*.
    """
    for p in prefixes:
        if path.startswith(p) and len(path) > len(p):
            return path[len(p):].lstrip("/")
    return path


def _shorten_paths_in_cmd(cmd: str, prefixes: tuple[str, ...]) -> str:
    """Replace known path prefixes inside a shell command string.

    Handles:
    - Plain paths: /home/.../workspace/project → .
    - Shell-escaped paths: /home/.../workspace/project\\ box → .
    - Quoted paths: /home/.../workspace/"project name"/subdir → .
    Replaces the project path with ``.`` since that's the cwd.

    Uses ``(?=[/'" ]|$)`` lookahead to avoid matching inside longer path
    components (e.g. ``/workspace/project`` should NOT match ``/workspace/project-other``).
    """
    for p in prefixes:
        # Shell-escaped variant: "agent box" → "agent\\ box"
        escaped = p.replace(" ", "\\ ")
        escaped_pattern = re.escape(escaped) + r"""(?=[/'" ]|$)"""
        try:
            new_cmd = re.sub(escaped_pattern, ".", cmd, count=1)
        except re.error:
            new_cmd = cmd
        if new_cmd != cmd:
            cmd = new_cmd
            continue

        # Use regex to handle quoted path components with spaces
        # e.g., /workspace/"agent box"/agent-box
        # Split path and build pattern that matches with optional quotes
        parts = p.split("/")
        pattern_parts = []
        for i, part in enumerate(parts):
            if not part:
                continue
            escaped_part = re.escape(part)
            if i == len(parts) - 1:
                # Last part (may contain spaces) - allow optional quotes around it
                pattern_parts.append(f'(?:{escaped_part}|"{escaped_part}"|\'{escaped_part}\')')
            else:
                pattern_parts.append(escaped_part)

        pattern = "/" + "/".join(pattern_parts) + r"""(?=[/'" ]|$)"""
        try:
            new_cmd = re.sub(pattern, ".", cmd, count=1)
            if new_cmd != cmd:
                cmd = new_cmd
                continue
        except re.error:
            pass

        # Fallback: check for exact quoted prefix
        if f'"{p}"' in cmd:
            cmd = cmd.replace(f'"{p}"', ".")
        elif f"'{p}'" in cmd:
            cmd = cmd.replace(f"'{p}'", ".")

        # Handle quoted path prefix: "/path/"dirname""
        if f'"{p}/' in cmd:
            cmd = cmd.replace(f'"{p}/', '"./')
        elif f"'{p}/" in cmd:
            cmd = cmd.replace(f"'{p}/", "'.")

        # Plain path — use regex to avoid matching inside longer path components
        plain_pattern = re.escape(p) + r"""(?=[/'" ]|$)"""
        try:
            new_cmd = re.sub(plain_pattern, ".", cmd, count=1)
            if new_cmd != cmd:
                cmd = new_cmd
        except re.error:
            pass

    return cmd


def _format_tool_summary(block: ToolUseBlock, *, prefixes: tuple[str, ...] = ()) -> str:
    """Return a one-line status for a tool call — just enough to signal
    *activity*, not enough to overwhelm the IM channel."""
    name = block.name
    inp = block.input or {}
    _s = lambda p: _shorten_path(p, prefixes)

    if name == "Bash":
        cmd = _shorten_paths_in_cmd(inp.get("command", ""), prefixes)
        if len(cmd) > 60:
            cmd = cmd[:57] + "..."
        return f"🔧 {cmd}"
    if name == "Read":
        return f"📖 {_s(inp.get('file_path', ''))}"
    if name in ("Edit", "Write", "MultiEdit"):
        return f"✏️ {_s(inp.get('file_path', ''))}"
    if name == "Grep":
        return f"🔍 {inp.get('pattern', '')}"
    if name == "Glob":
        return f"📂 {inp.get('pattern', '')}"
    if name == "Agent":
        desc = inp.get("description") or inp.get("prompt", "")
        if len(desc) > 40:
            desc = desc[:37] + "..."
        return f"🤖 {desc}" if desc else "🤖 子任务"
    if name == "WebSearch":
        return f"🌐 {inp.get('query', '')}"
    if name == "WebFetch":
        return f"🌐 {inp.get('url', '')}"
    return f"⚙️ {name}"


# ── Context window limit recovery ──


def _is_context_limit_error(msg: ResultMessage) -> bool:
    """Return True if the ResultMessage indicates a context window overflow."""
    if not msg.is_error:
        return False
    error_text = " ".join(msg.errors or []) + " " + (msg.result or "")
    return "context window" in error_text.lower()


def _extract_text_from_content(content: Any) -> str:
    """Extract readable text from a message content list."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        text: str | None = None
        if isinstance(block, dict):
            if block.get("type") == "text":
                text = block.get("text", "")
        else:
            # pydantic content blocks — covers both the anthropic SDK's
            # ``TextBlock`` and claude_agent_sdk's ``TextBlock`` (distinct
            # classes), while skipping ``ThinkingBlock`` and others.
            if getattr(block, "type", None) == "text":
                text = getattr(block, "text", "") or ""
        if text:
            parts.append(text)
    return "\n".join(parts).strip()


def _format_recent_rounds(messages: list[SessionMessage], n: int = 2) -> str:
    """Format messages from the last *n* user messages onwards.

    Finds the Nth-to-last user message and formats everything from that point,
    preserving all content types (text, tool_use, tool_result).
    """
    # Find indices of user messages
    user_indices = [i for i, m in enumerate(messages) if m.type == "user"]
    if not user_indices:
        return ""

    # Start from the Nth-to-last user message
    start = user_indices[-n] if len(user_indices) >= n else user_indices[0]

    lines: list[str] = ["[自动恢复上下文 — 最近对话摘要]"]
    for m in messages[start:]:
        role = "用户" if m.type == "user" else "助手"
        text = _extract_text_from_content(m.message.get("content", []))
        if text:
            lines.append(f"{role}：{text[:800]}")
    return "\n".join(lines)


# ── AskUserQuestion answer parser ──

_answer_client: AsyncAnthropic | None = None


def _get_answer_client() -> AsyncAnthropic:
    global _answer_client
    if _answer_client is None:
        _answer_client = AsyncAnthropic(
            api_key=os.environ.get("ANTHROPIC_API_KEY"),
            base_url=os.environ.get("ANTHROPIC_BASE_URL") or None,
        )
    return _answer_client


# Characters tolerated around option numbers in a structured reply —
# "初始对齐选1", "暴露方式：3", "1和3". Used with str.strip, so each element
# is an individual character. Anything beyond these plus the question's own
# header/question text makes the reply free text — the LLM parser's job.
_NUMBER_REPLY_FILLERS = "选项选第个用是要为的号和与跟：:。.!！~～"


def _option_label(option: Any) -> str | None:
    """Return the display label of an AskUserQuestion option, if any."""
    if isinstance(option, dict):
        label = option.get("label")
        if isinstance(label, str) and label.strip():
            return label.strip()
        return None
    if isinstance(option, str) and option.strip():
        return option.strip()
    return None


def _iter_numbered_options(
    questions: list[dict],
) -> list[tuple[int, int, dict, Any]]:
    """Return ``(global_number, question_index, question, option)`` rows.

    This numbering is the single contract shared by the question display
    (``_format_question``), the deterministic reply resolver
    (``_resolve_reply_by_number``) and the LLM answer parser
    (``_parse_user_answer``): option numbers keep counting across questions
    (Q1's options are 1..2, Q2's continue at 3..5) instead of restarting
    at 1 per question.

    Why global: IM clients show all options as one flat numbered list. QQ's
    markdown renderer treats consecutive ``N.`` lines as a single ordered
    list and renumbers the second question's options 3,4,5 even when the
    source text restarts at 1 — so per-question numbering makes the numbers
    the user replies with differ from what any parser would guess. With a
    global sequence, source text, rendered list and reply all agree.
    """
    rows: list[tuple[int, int, dict, Any]] = []
    number = 0
    for qi, question in enumerate(questions):
        if not isinstance(question, dict):
            continue
        options = question.get("options")
        if not isinstance(options, list):
            continue
        for option in options:
            number += 1
            rows.append((number, qi, question, option))
    return rows


def _resolve_reply_by_number(
    questions: list[dict],
    user_reply: str,
) -> dict[str, Any] | None:
    """Deterministically resolve a structured reply to question answers.

    A reply qualifies when every segment references options by their global
    number ("1,3", "初始对齐1， 暴露方式3") or by verbatim option label
    ("暴露方式redpi 直接暴露（推荐）"), and every question ends up answered
    exactly once (multiSelect questions may take several). Anything else —
    free text, partial answers, numbers that contradict the question the
    segment names — returns ``None`` so the LLM parser takes over with the
    same numbering as context.
    """
    if not isinstance(questions, list) or not questions:
        return None
    rows = _iter_numbered_options(questions)
    if not rows:
        return None
    # Every question must have options for a fully deterministic mapping;
    # a question without options needs the user's free text (LLM's job).
    for question in questions:
        if not isinstance(question, dict):
            continue
        options = question.get("options")
        if not isinstance(options, list) or not options:
            return None

    by_number: dict[int, tuple[int, str]] = {}
    for number, qi, _question, option in rows:
        label = _option_label(option)
        if label is not None:
            by_number[number] = (qi, label)

    reply = (user_reply or "").strip()
    if not reply:
        return None
    segments = [s for s in re.split(r"[\n,，、;；]+", reply) if s.strip()]

    # Known question references (header / question text), longest first so a
    # longer phrase wins over an overlapping shorter one.
    question_refs: list[tuple[str, int]] = []
    for qi, question in enumerate(questions):
        if not isinstance(question, dict):
            continue
        for field in ("header", "question", "prompt", "message"):
            value = question.get(field)
            if isinstance(value, str) and value.strip():
                question_refs.append((value.strip(), qi))
    question_refs.sort(key=lambda pair: len(pair[0]), reverse=True)

    # Label rows sorted longest-first so an overlapping shorter label
    # ("A" vs "AB") cannot match and consume the longer one's text first.
    label_rows = sorted(
        ((qi, label) for _number, qi, _question, option in rows
         if (label := _option_label(option))),
        key=lambda row: len(row[1]),
        reverse=True,
    )

    picks: dict[int, list[str]] = {}
    for raw_segment in segments:
        residue = raw_segment.strip()
        if not residue:
            continue

        # 1) Verbatim option labels — matched before number extraction
        #    because a label may itself contain digits ("选项2：直接删目录").
        for qi, label in label_rows:
            if label in residue:
                residue = residue.replace(label, " ", 1)
                picks.setdefault(qi, []).append(label)

        # 2) Which question does the segment name? (optional)
        named_qi: int | None = None
        for ref, qi in question_refs:
            if ref in residue:
                if named_qi is not None and named_qi != qi:
                    return None  # names two different questions — ambiguous
                residue = residue.replace(ref, " ", 1)
                named_qi = qi

        # 3) Option numbers, resolved against the global numbering.
        numbers = [int(n) for n in re.findall(r"\d+", residue)]
        for number in numbers:
            if number not in by_number:
                return None  # out-of-range number → not a structured reply
            qi, label = by_number[number]
            if named_qi is not None and qi != named_qi:
                # The segment names one question but the number belongs to
                # another (the user is numbering per-question, not
                # globally). Don't guess — let the LLM parser decide.
                return None
            picks.setdefault(qi, []).append(label)
        if numbers:
            leftover = re.sub(r"\d+", " ", residue)
            if leftover.strip(f"{_NUMBER_REPLY_FILLERS} \t"):
                return None  # unexplained text alongside the numbers

        elif residue.strip(f"{_NUMBER_REPLY_FILLERS} \t"):
            return None  # free text the pattern cannot explain

    answers: dict[str, Any] = {}
    for qi, question in enumerate(questions):
        if not isinstance(question, dict):
            continue
        labels = list(dict.fromkeys(picks.get(qi, [])))
        if not labels:
            return None  # question left unanswered → not fully structured
        key = (
            question.get("question")
            or question.get("prompt")
            or question.get("message")
            or question.get("header")
            or f"question_{qi}"
        )
        if question.get("multiSelect"):
            answers[key] = labels
        elif len(labels) == 1:
            answers[key] = labels[0]
        else:
            return None  # several picks for a single-select question
    return answers


async def _parse_user_answer(questions: list[dict], user_reply: str) -> dict:
    """Map free-text user reply to structured AskUserQuestion answers via LLM.

    The prompt includes the global option numbering shown to the user
    (``_iter_numbered_options``) so numeric replies are mapped against the
    numbers the user actually saw rather than the model's guess.

    Returns ``{"answers": {"<question>": "<label or free text>"}}`` on success.
    Raises on JSON parse failure so callers can fall back to the ``response`` field.
    """
    model = (
        os.environ.get("ANTHROPIC_SMALL_FAST_MODEL")
        or os.environ.get("ANTHROPIC_DEFAULT_HAIKU_MODEL")
        or "claude-haiku-4-5-20251001"
    )
    q_json = json.dumps(questions, ensure_ascii=False, indent=2)
    numbering_lines = []
    for number, _qi, question, option in _iter_numbered_options(questions):
        label = _option_label(option) or "(无标签)"
        header = (
            str(question.get("header") or str(question.get("question") or "")[:24])
            if isinstance(question, dict) else ""
        )
        numbering_lines.append(f"{number}. [{header}] {label}")
    numbering = "\n".join(numbering_lines) or "(无选项)"
    prompt = (
        "将用户回复映射为每个问题的答案。\n\n"
        f"问题列表（JSON）：\n{q_json}\n\n"
        f"选项编号对照（编号跨问题全局连续，不按问题重置）：\n{numbering}\n\n"
        f"用户回复：{user_reply}\n\n"
        "rules:\n"
        "- key 为问题的 question 字段\n"
        "- value 为用户选择的 option label（字符串）\n"
        "- multiSelect 题的 value 为 label 数组\n"
        "- 用户回复中的数字指上面编号对照表里的全局编号，优先按对照表映射为 label；"
        "若某段提到具体问题但数字与该问题对不上，按该问题内选项顺序解释\n"
        "- 若回复无法对应任何选项，直接用用户原文作为 value\n"
        "只返回 JSON，不加代码块：\n"
        '{"answers": {"<question>": "<label or user text>"}}'
    )
    resp = await _get_answer_client().messages.create(
        model=model,
        max_tokens=512,
        messages=[{"role": "user", "content": prompt}],
    )
    text = _extract_text_from_content(resp.content)
    # Tolerate fenced or prose-wrapped replies: take the outermost JSON object.
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        text = text[start:end + 1]
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"non-JSON answer response: {text!r}") from e


# ── ExitPlanMode approval parser ──

# Words that count as approval / rejection when the user replies to a plan.
# Matched as a prefix on the reply (case-insensitive) so Chinese phrases
# without word boundaries (不要用 / 不行,) work just as well as English
# ("Yes, please", "No, change step 2"). Anything that doesn't match either
# defaults to rejection so the agent never runs a plan the user didn't
# explicitly approve.
_PLAN_APPROVE_WORDS = (
    "yes", "y", "ok", "okay", "approve", "approved", "lgtm",
    "是", "好的", "好", "可以", "同意", "批准", "行",
)
_PLAN_REJECT_WORDS = (
    "no", "n", "reject", "rejected", "deny", "denied", "cancel",
    "否", "不要", "不行", "拒绝", "别", "不",
)


def _build_exit_plan_permission(
    user_reply: str,
) -> PermissionResultAllow | PermissionResultDeny:
    """Translate the user's Yes/No reply into a permission decision for
    ExitPlanMode.

    Returning ``allow`` lets the CLI run the tool, which exits plan mode and
    emits ``"User has approved your plan..."``. Returning ``deny`` with a
    message makes that message the ``is_error`` tool_result the LLM sees, so
    it reads as rejection feedback.
    """
    reply = (user_reply or "").strip()
    reply_lower = reply.lower()

    # Reject: longest prefix match wins (so "不要用" matches "不要" before "不")
    reject_match = max(
        (w for w in _PLAN_REJECT_WORDS if reply_lower.startswith(w.lower())),
        key=len, default=None,
    )
    if reject_match:
        feedback = reply[len(reject_match):].lstrip(" :：,，、").strip()
        message = (
            f"User rejected the plan. Feedback: {feedback}. "
            "Please revise the plan based on this feedback and try again."
            if feedback
            else "User rejected the plan. Please revise and try again."
        )
        return PermissionResultDeny(behavior="deny", message=message)

    if any(reply_lower.startswith(w.lower()) for w in _PLAN_APPROVE_WORDS):
        return PermissionResultAllow(behavior="allow")

    # Ambiguous — default to rejection with the reply as feedback.
    return PermissionResultDeny(
        behavior="deny",
        message=(
            f"User rejected the plan. Feedback: {reply}. "
            "Please revise the plan based on this feedback and try again."
        ),
    )


class ClaudeCodeAgent(BaseAgent):
    """Each project gets one ClaudeSDKClient. Session id is tracked externally."""

    def __init__(self, project: ProjectInfo) -> None:
        super().__init__(project)
        self._client: ClaudeSDKClient | None = None
        # The resume session id for this agent's conversation. Lives on the
        # instance (NOT on the shared ProjectInfo) so that multiple agents
        # pinned to the same project — one per conversation — keep independent
        # Claude Code sessions instead of clobbering each other's session id.
        self._session_id: str | None = None
        # Channel instance id of the turn currently being served. Set at the
        # top of run(); the wecom_mcp tool closure reads it to resolve which
        # WeCom bot's MCP server to talk to.
        self._current_channel: str = ""
        # When the agent calls AskUserQuestion / ExitPlanMode, the
        # ``can_use_tool`` callback parks here on an ``asyncio.Future``.
        # ``run()`` surfaces the question to the IM channel and returns;
        # the next ``run()`` call resolves the future with the user's reply,
        # unblocking the callback so it can return the PermissionResult.
        self._pending_permission: dict[str, Any] | None = None
        # Recent claude CLI stderr lines — the SDK's ProcessError only carries
        # an exit code, so this is the only place the failure reason shows up.
        self._stderr_tail: deque[str] = deque(maxlen=50)
        # Drops tool-progress bursts so a 20-tool turn cannot exhaust the
        # channel's per-conversation send quota.
        self._progress_throttle = ProgressThrottle()

    def _progress_allowed(self) -> bool:
        throttle = getattr(self, "_progress_throttle", None)
        if throttle is None:
            throttle = self._progress_throttle = ProgressThrottle()
        return throttle.allow(settings.agent_tool_progress_interval)

    def _on_stderr(self, line: str) -> None:
        """Log a claude CLI stderr line and keep it for failure diagnosis.

        ``ProcessError`` raised by the SDK carries only the exit code
        ("Check stderr output for details"), so the reason a connect failed
        is only available here.
        """
        line = line.rstrip()
        self._stderr_tail.append(line)
        log.warning("claude stderr [%s]: %s", self.project.name, line)

    def _build_options(self, *, resume: bool = True) -> ClaudeAgentOptions:
        opts = ClaudeAgentOptions(
            cwd=self.project.path,
            permission_mode=settings.agent_permission_mode,
            max_turns=settings.agent_max_turns,
            continue_conversation=True,
            model=self.project.model,
            system_prompt={
                "type": "preset",
                "preset": "claude_code",
                "append": _SEND_FILE_INSTRUCTION,
            },
            can_use_tool=self._can_use_tool,
            stderr=self._on_stderr,
        )
        if resume and self._session_id:
            opts.resume = self._session_id
        # Conditionally add wecom_mcp tool when WeCom channel is active
        from ..tools.wecom_mcp import is_wecom_mcp_enabled
        if is_wecom_mcp_enabled():
            from ..tools.wecom_mcp import create_wecom_mcp_server
            opts.mcp_servers = {"wecom_mcp": create_wecom_mcp_server(lambda: self._current_channel)}
            opts.allowed_tools = ["wecom_mcp"]
        return opts

    def _is_alive(self) -> bool:
        """Return True when the cached client's CLI subprocess is still running.

        The SDK spawns the CLI as a subprocess and keeps it alive across turns.
        If the CLI crashes mid-turn (a Node.js error, an OOM kill, …), the
        ``ClaudeSDKClient`` object stays cached but the process is gone — the
        next ``client.query()`` then fails with ``CLIConnectionError: Cannot
        write to terminated process`` and the project is permanently broken.
        Detect that here so ``_ensure_client`` can rebuild instead of returning
        a dead client.
        """
        client = self._client
        if client is None:
            return False
        process = getattr(client, "_transport", None)
        process = getattr(process, "_process", None)
        if process is None:
            # No subprocess exposed (e.g. a custom transport in tests) — assume
            # the client is healthy unless something tells us otherwise.
            return True
        returncode = getattr(process, "returncode", None)
        # Only a positive integer returncode means the process exited; ``None``
        # means it is still running, and anything else (e.g. a mock's
        # auto-created attribute) is treated as "unknown → assume alive".
        return not isinstance(returncode, int)

    async def _ensure_client(self) -> ClaudeSDKClient:
        if self._client is not None and self._is_alive():
            return self._client
        if self._client is not None:
            log.warning(
                "claude CLI process died for project %s — rebuilding client",
                self.project.name,
            )
            with contextlib.suppress(Exception):
                await self._client.disconnect()
            self._client = None

        stale_session = self._session_id or ""
        self._stderr_tail.clear()
        client = ClaudeSDKClient(self._build_options())
        try:
            await client.connect()
        except Exception as exc:
            # A session id can go stale — history pruned, or the id was
            # persisted in a different environment (container, other host)
            # whose ~/.claude session store this machine doesn't have. The
            # CLI then exits non-zero with "No conversation found with
            # session ID: ..." and every message fails. Drop the id and
            # start a fresh session instead of staying permanently broken.
            if not (stale_session and self._is_stale_session_failure()):
                raise
            log.warning(
                "resume failed for project %s — session %s not found, "
                "starting a fresh session (%s)",
                self.project.name, stale_session, exc,
            )
            with contextlib.suppress(Exception):
                await client.disconnect()
            self._session_id = ""
            self._stderr_tail.clear()
            client = ClaudeSDKClient(self._build_options(resume=False))
            await client.connect()

        self._client = client
        log.info("agent connected for project %s", self.project.name)
        return self._client

    def _is_stale_session_failure(self) -> bool:
        """True when the captured stderr says the resumed session is gone."""
        blob = " ".join(self._stderr_tail).lower()
        return "no conversation found" in blob

    # ------------------------------------------------------------------
    # AskUserQuestion helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _format_question(block: ToolUseBlock) -> str:
        """Render AskUserQuestion tool input as human-readable text.

        Claude Code's AskUserQuestion tool has this schema:
        {
            questions: [{
                question: string,  // The actual question text
                header: string,    // Short label (max chip width chars)
                options: [{label, description, preview}],
                multiSelect: boolean
            }]
        }

        Option numbers use the global sequence from ``_iter_numbered_options``
        — they keep counting across questions instead of restarting at 1,
        because IM clients render all options as one flat numbered list (QQ's
        markdown renderer renumbers consecutive ``N.`` lines into a single
        sequence). The reply parser resolves numbers against the same
        sequence, so a number the user types means exactly the option they saw.
        """
        inp = block.input or {}

        # Handle the actual schema: questions is an array of question objects
        questions_data = inp.get("questions")

        if questions_data and isinstance(questions_data, list):
            lines = []
            number = 0
            for i, q in enumerate(questions_data):
                if not isinstance(q, dict):
                    continue

                # Get question text - try multiple field names
                question_text = q.get("question") or q.get("prompt") or q.get("message") or ""

                # Get header if present
                header = q.get("header", "")
                if header:
                    lines.append(f"[{header}]")

                if not question_text:
                    question_text = "(agent requires your input)"

                lines.append(question_text)

                # Format options with the shared global numbering
                options = q.get("options")
                if options and isinstance(options, list):
                    for opt in options:
                        number += 1
                        if isinstance(opt, dict):
                            label = opt.get("label", f"Option {number}")
                            desc = opt.get("description", "")
                            if desc:
                                lines.append(f"  {number}. {label} — {desc}")
                            else:
                                lines.append(f"  {number}. {label}")
                        else:
                            lines.append(f"  {number}. {opt}")

                # Add separator between multiple questions
                if i < len(questions_data) - 1:
                    lines.append("")

            result = "\n".join(lines)
            if not result:
                log.warning("AskUserQuestion with empty questions, input=%s", inp)
                return "(agent requires your input)"
            return result

        # Fallback for other formats
        question = inp.get("question") or inp.get("prompt") or inp.get("message") or ""
        if not question:
            log.warning(
                "AskUserQuestion with empty question, input=%s",
                inp,
            )
            return "(agent requires your input)"

        # Build options display
        options = inp.get("options")
        if options and isinstance(options, list):
            lines = [question, ""]
            for i, opt in enumerate(options, 1):
                if isinstance(opt, dict):
                    label = opt.get("label", f"Option {i}")
                    desc = opt.get("description", "")
                    if desc:
                        lines.append(f"  {i}. {label} — {desc}")
                    else:
                        lines.append(f"  {i}. {label}")
                else:
                    lines.append(f"  {i}. {opt}")
            return "\n".join(lines)

        return question

    # ------------------------------------------------------------------
    # Permission callback (can_use_tool)
    # ------------------------------------------------------------------
    #
    # Why AskUserQuestion / ExitPlanMode need a callback (problem writeup)
    # ───────────────────────────────────────────────────────────────────
    #
    # SYMPTOM
    #   The user's reply to an AskUserQuestion (and the Yes/No on an
    #   ExitPlanMode plan) was silently ignored: the question reached the IM
    #   channel, the user answered, yet the LLM proceeded with the default
    #   option exactly as if the user had cancelled.
    #
    # ROOT CAUSE
    #   The agent runs in ``bypassPermissions``, but that mode does NOT
    #   bypass tools flagged ``requiresUserInteraction()``. In the CLI's
    #   permission check the requiresUserInteraction short-circuit (the "1e"
    #   step in utils/permissions/permissions.ts) runs *before* the bypass
    #   check, so AskUserQuestion and ExitPlanMode still emit a
    #   ``can_use_tool`` request. With no callback registered, the SDK
    #   raised "canUseTool callback is not provided"
    #   (claude_agent_sdk/_internal/query.py), the CLI read that error as a
    #   user cancellation, and handed the LLM a cancelled tool_result —
    #   hence "user cancelled, use defaults".
    #
    # FIX — a two-phase handshake bridging the CLI permission request to the
    # IM channel, via an asyncio.Future keyed by tool_use_id:
    #
    #   1. The CLI streams the AssistantMessage carrying the tool_use block,
    #      then sends ``can_use_tool``. Either ``run()`` (seeing the block)
    #      or the callback (receiving the request) fires first;
    #      ``_get_or_create_permission_future`` guarantees exactly one shared
    #      future regardless of who wins the race.
    #   2. ``run()`` surfaces the question/plan to the IM channel and
    #      returns, so the channel can deliver it and the user can reply.
    #      Meanwhile the callback awaits the future, holding the CLI's
    #      permission request open (the CLI blocks until we answer).
    #   3. The user's reply arrives as the next ``run()`` call. ``run()``
    #      resolves the future with the reply text *instead of* issuing a
    #      fresh query (the CLI is mid-turn). The callback wakes and returns
    #      the decision:
    #        - AskUserQuestion → allow, with the parsed answers injected into
    #          ``updated_input.answers``. The CLI's tool execution formats
    #          those into the tool_result the LLM sees — this is the
    #          supported injection channel (the interactive UI uses it too).
    #          Reply parsing shares the global option numbering with the
    #          question display (``_iter_numbered_options``): a number the
    #          user types means exactly the option the IM client showed them.
    #        - ExitPlanMode → allow on approval (the CLI runs call() and
    #          exits plan mode), or deny with feedback whose message becomes
    #          the is_error tool_result.
    #
    #   The previous approach wrote a raw tool_result to stdin directly,
    #   bypassing the control protocol — flaky and ignored once the CLI had
    #   already moved past the (errored) permission request. Going through
    #   the callback is what makes the reply actually take effect.

    def _get_or_create_permission_future(
        self,
        tool_name: str,
        tool_use_id: str,
        input: dict[str, Any],
    ) -> dict[str, Any]:
        """Return the pending-permission entry for *tool_use_id*, creating
        it if neither ``run()`` nor the callback has yet.

        Both the block detection in ``run()`` (which sees the AssistantMessage
        first) and the ``can_use_tool`` callback (which the CLI fires right
        after) can win the race; whichever fires first creates the entry and
        the other reuses it, so there is exactly one shared future.
        """
        existing = self._pending_permission
        if existing is not None and existing.get("tool_use_id") == tool_use_id:
            return existing
        questions = (
            input.get("questions", []) if tool_name == "AskUserQuestion" else []
        )
        self._pending_permission = {
            "tool_name": tool_name,
            "tool_use_id": tool_use_id,
            "input": input,
            "questions": questions,
            "future": asyncio.get_running_loop().create_future(),
        }
        return self._pending_permission

    async def _can_use_tool(
        self,
        tool_name: str,
        input: dict[str, Any],
        context: ToolPermissionContext,
    ) -> PermissionResultAllow | PermissionResultDeny:
        """Permission callback wired into ``ClaudeAgentOptions``.

        Normal tools are allowed unconditionally (the agent runs in
        ``bypassPermissions``). The user-interaction tools — AskUserQuestion
        and ExitPlanMode — still trigger a ``can_use_tool`` request from the
        CLI even in bypass mode, so we intercept them here: park on a future
        until the user's reply arrives via the next ``run()`` call, then
        return the matching permission decision.
        """
        if tool_name not in _TOOLS_REQUIRING_USER_INPUT:
            return PermissionResultAllow(behavior="allow")

        pending = self._get_or_create_permission_future(
            tool_name, context.tool_use_id, input,
        )
        future: asyncio.Future = pending["future"]
        log.info(
            "can_use_tool: awaiting user reply for %s tool_use_id=%s",
            tool_name, context.tool_use_id,
        )
        try:
            reply = await future
        except asyncio.CancelledError:
            # Agent shutting down — deny so the CLI unblocks cleanly.
            self._pending_permission = None
            return PermissionResultDeny(
                behavior="deny", message="Agent shutting down",
            )
        self._pending_permission = None
        log.info(
            "can_use_tool: got user reply (%d chars) for %s, building result",
            len(reply or ""), tool_name,
        )

        if tool_name == "ExitPlanMode":
            return _build_exit_plan_permission(reply)

        # AskUserQuestion — resolve the reply against the same global option
        # numbering the user saw (see ``_iter_numbered_options``), then inject
        # the answers as ``updatedInput.answers``. The CLI's tool execution
        # formats them into the tool_result the LLM sees.
        #
        # Structured replies ("1,3", "初始对齐1， 暴露方式3", verbatim labels)
        # are mapped deterministically; everything else goes through the
        # small model, which receives the numbering table as context.
        questions = pending.get("questions", [])
        try:
            answers = _resolve_reply_by_number(questions, reply)
            if answers is None:
                parsed = await _parse_user_answer(questions, reply)
                answers = parsed.get("answers", {})
        except Exception as e:
            log.warning(
                "AskUserQuestion answer parser failed (%s: %s), "
                "falling back to raw user reply",
                type(e).__name__, e,
            )
            answers = (
                {q.get("question", f"question_{i}"): reply
                 for i, q in enumerate(questions) if isinstance(q, dict)}
                or {"question": reply}
            )
        log.info("can_use_tool: parsed AskUserQuestion answers: %s", answers)
        return PermissionResultAllow(
            behavior="allow", updated_input={**input, "answers": answers},
        )

    @property
    def has_pending_question(self) -> bool:
        """True when the agent asked a question and is waiting for user reply."""
        return self._pending_permission is not None

    # ------------------------------------------------------------------
    # Main run loop
    # ------------------------------------------------------------------

    async def _reset_dead_client(self, client: ClaudeSDKClient) -> None:
        """Drop a dead client so the next ``run()`` rebuilds a fresh session.

        A crash inside the CLI mid-turn (Node.js error, OOM kill, …) surfaces
        either as ``CLIConnectionError`` on the next ``client.query()`` or as a
        raw ``Exception`` bubbling out of ``receive_response()``. In both cases
        the cached client now wraps a dead process. Reset it (and disconnect)
        so ``_ensure_client()`` rebuilds instead of returning a dead client on
        the next message.
        """
        self._client = None
        with contextlib.suppress(Exception):
            await client.disconnect()

    async def run(self, prompt: str, user_id: str = "", channel: str = "") -> AsyncIterator[OutgoingMessage]:
        # Set before _ensure_client() so the wecom_mcp tool closure (built in
        # _build_options) sees the correct channel instance for this turn.
        self._current_channel = channel
        client = await self._ensure_client()

        # Diagnostic: trace every run() entry — what prompt, what pending state.
        pending_tool = (
            self._pending_permission.get("tool_name")
            if self._pending_permission else None
        )
        log.info(
            "run() entry: project=%s user=%s channel=%s prompt_preview=%r pending_permission=%s",
            self.project.name, user_id, channel,
            (prompt or "")[:200], pending_tool,
        )

        try:
            if self._pending_permission is not None:
                # Resume: the prompt is the user's reply to a pending permission.
                # Resolve the future so the ``can_use_tool`` callback can return
                # its PermissionResult and unblock the CLI. Do NOT send a fresh
                # query — the CLI is mid-turn, still waiting on the permission
                # response.
                pending = self._pending_permission
                log.info(
                    "run(): resolving pending permission future with user reply "
                    "(tool=%s tool_use_id=%s reply_preview=%r)",
                    pending["tool_name"], pending["tool_use_id"],
                    (prompt or "")[:200],
                )
                future: asyncio.Future = pending["future"]
                if not future.done():
                    future.set_result(prompt)
            else:
                log.info("run(): no pending permission — sending prompt as fresh query")
                await client.query(prompt)

            # Build prefixes to strip from file paths in tool summaries.
            # - Project path: /home/.../workspace/project  → src/main.py
            # - Channel downloads: ~/.agent-box/channels/*/downloads → image.jpg
            _path_prefixes = _build_path_prefixes(self.project.path)

            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        # --- Tools that require user interaction ---
                        # AskUserQuestion and ExitPlanMode trigger a ``can_use_tool``
                        # request from the CLI even in bypassPermissions mode (they
                        # are ``requiresUserInteraction`` tools). We surface the
                        # question/plan to the IM channel, ensure a pending future
                        # exists (shared with the callback), and return so the user
                        # can reply. The next run() resolves the future; the
                        # ``_can_use_tool`` callback then returns the PermissionResult.
                        if (
                            isinstance(block, ToolUseBlock)
                            and block.name in _TOOLS_REQUIRING_USER_INPUT
                        ):
                            if block.name == "ExitPlanMode":
                                plan = (block.input or {}).get("plan")
                                body = plan.strip() if isinstance(plan, str) else ""
                                if not body:
                                    body = "(agent 请求退出 plan 模式，但没有提供计划内容)"
                                text = body + _PLAN_APPROVAL_HINT
                                log.info(
                                    "ExitPlanMode detected — surfacing plan, "
                                    "tool_use_id=%s",
                                    block.id,
                                )
                                yield OutgoingMessage(
                                    text=text,
                                    user_id=user_id,
                                    channel=channel,
                                    type=MessageType.text,
                                    data={"id": block.id, "name": block.name, "input": block.input},
                                )
                                self._get_or_create_permission_future(
                                    "ExitPlanMode", block.id, block.input or {},
                                )
                                log.info(
                                    "ExitPlanMode pending permission saved, returning from run() — "
                                    "waiting for user reply to approve/reject"
                                )
                                return  # Stop yielding; next run() will resume

                            # AskUserQuestion
                            log.info(
                                "AskUserQuestion detected — surfacing question, "
                                "tool_use_id=%s input=%s",
                                block.id, block.input,
                            )
                            question_text = self._format_question(block)
                            yield OutgoingMessage(
                                text=question_text,
                                user_id=user_id,
                                channel=channel,
                                type=MessageType.text,
                            )
                            self._get_or_create_permission_future(
                                "AskUserQuestion", block.id, block.input or {},
                            )
                            log.info(
                                "AskUserQuestion pending permission saved, returning from run() — "
                                "waiting for user reply (question_preview=%r)",
                                question_text[:200],
                            )
                            return  # Stop yielding; next run() will resume

                        # --- normal block handling ---
                        if isinstance(block, TextBlock):
                            cleaned = block.text.strip()
                            if cleaned:
                                text, file_paths = _parse_send_file_markers(cleaned)
                                if text:
                                    yield OutgoingMessage(text=text, user_id=user_id, channel=channel, type=MessageType.text)
                                for fp in file_paths:
                                    log.info("Agent requested file send: %s", fp)
                                    yield OutgoingMessage(
                                        text="", user_id=user_id, channel=channel, type=MessageType.text,
                                        data={"file_path": fp},
                                    )
                        elif isinstance(block, ToolUseBlock):
                            if not settings.agent_tool_progress:
                                continue
                            if not self._progress_allowed():
                                continue
                            # Brief one-liner so the user knows something is happening.
                            summary = _format_tool_summary(block, prefixes=_path_prefixes)
                            yield OutgoingMessage(
                                text=summary, user_id=user_id, channel=channel, type=MessageType.text,
                                data={
                                    "id": block.id, "name": block.name,
                                    "input": block.input, "progress": True,
                                },
                            )
                        # ThinkingBlock / ToolResultBlock deliberately skipped —
                        # too noisy for IM channels.
                elif isinstance(msg, SystemMessage):
                    if msg.subtype in _NOISY_SYSTEM_SUBTYPES:
                        continue
                    yield OutgoingMessage(
                        text=msg.subtype, user_id=user_id, channel=channel, type=MessageType.system,
                        data=msg.data,
                    )
                elif isinstance(msg, ResultMessage):
                    # --- Context window limit recovery ---
                    if _is_context_limit_error(msg):
                        log.warning(
                            "context window limit hit for project %s, session %s",
                            self.project.name, msg.session_id,
                        )
                        async for out_msg in self._recover_from_context_limit(
                            client, prompt, user_id, channel, msg.session_id,
                        ):
                            yield out_msg
                        return

                    if msg.session_id and msg.session_id != self._session_id:
                        self._session_id = msg.session_id

                    if msg.is_error:
                        error_detail = " ".join(msg.errors or []) or msg.result or "未知错误"
                        log.error(
                            "agent error for project %s: %s", self.project.name, error_detail,
                        )
                        yield OutgoingMessage(
                            text=f"❌ Agent 错误：{error_detail}",
                            user_id=user_id, channel=channel, type=MessageType.text,
                        )

                    yield OutgoingMessage(
                        text=msg.result or "", user_id=user_id, channel=channel, type=MessageType.result,
                        data={"session_id": msg.session_id, "cost": msg.total_cost_usd, "duration_ms": msg.duration_ms},
                    )
        except Exception:
            # The CLI process died mid-turn. Drop the cached client so the
            # next message rebuilds a fresh session, then re-raise — main.py's
            # _safe_handle already catches it and replies with an error message.
            await self._reset_dead_client(client)
            raise

        # After the turn is fully streamed and the CLI is idle, check context
        # usage and proactively compact before a future turn hits the hard
        # limit. Skip when paused on a permission question (CLI is mid-turn).
        if self._pending_permission is None:
            async for out_msg in self._maybe_compact_proactively(client, user_id, channel):
                yield out_msg

    async def _maybe_compact_proactively(
        self,
        client: ClaudeSDKClient,
        user_id: str,
        channel: str,
    ) -> AsyncIterator[OutgoingMessage]:
        """Compact proactively when post-turn context usage exceeds the threshold.

        Runs after a turn's messages have been streamed, while the client is
        still alive and idle. ``get_context_usage`` resolves locally in the
        CLI (no API call), so this is a cheap control request.
        """
        threshold = settings.agent_auto_compact_threshold
        if threshold is None:
            return
        # The CLI must be connected and idle to answer the control request.
        if self._client is not client or not self._is_alive():
            return
        try:
            usage = await client.get_context_usage()
        except Exception:
            log.debug("proactive context-usage check failed", exc_info=True)
            return
        pct = float(usage.get("percentage") or 0.0)
        log.info(
            "post-turn context usage for project %s: %.1f%% (threshold %.1f%%)",
            self.project.name, pct, threshold,
        )
        if pct < threshold:
            return
        log.warning(
            "context usage %.1f%% >= threshold %.1f%% for project %s — compacting proactively",
            pct, threshold, self.project.name,
        )
        async for out_msg in self._compact_session(client, user_id, channel):
            yield out_msg

    async def _compact_session(
        self,
        client: ClaudeSDKClient,
        user_id: str,
        channel: str,
    ) -> AsyncIterator[OutgoingMessage]:
        """Send /compact and stream the terminal ResultMessage, updating the
        resume session id. Yields a failure message when compaction errors."""
        yield OutgoingMessage(
            text="聊这么久，我脑子都蒙了，让我先整理下",
            user_id=user_id, channel=channel, type=MessageType.system,
        )
        log.info("sending /compact to project %s", self.project.name)
        await client.query("/compact")
        async for msg in client.receive_response():
            if isinstance(msg, ResultMessage):
                if msg.session_id:
                    self._session_id = msg.session_id
                if msg.is_error:
                    yield OutgoingMessage(
                        text="❌ 自动压缩失败，请手动发送 /compact",
                        user_id=user_id, channel=channel, type=MessageType.text,
                    )
                return

    async def _recover_from_context_limit(
        self,
        client: ClaudeSDKClient,
        prompt: str,
        user_id: str,
        channel: str,
        session_id: str,
    ) -> AsyncIterator[OutgoingMessage]:
        """Compact the session and replay recent context + original prompt."""
        yield OutgoingMessage(
            text="⚠️ 会话上下文已满，正在自动压缩并恢复...",
            user_id=user_id, channel=channel, type=MessageType.text,
        )

        # 1. Get recent conversation from session history
        recent_context = ""
        try:
            messages = await anyio.to_thread.run_sync(
                lambda: get_session_messages(
                    session_id, directory=self.project.path, limit=10,
                )
            )
            recent_context = _format_recent_rounds(messages, n=2)
            log.info("recovered %d session messages for context replay", len(messages))
        except Exception:
            log.warning("failed to read session messages for context replay", exc_info=True)

        # 2. Compact the session (shared with the proactive path).
        async for out_msg in self._compact_session(client, user_id, channel):
            yield out_msg

        # 3. Re-send context + original prompt
        replay = recent_context + "\n\n" + prompt if recent_context else prompt
        log.info("re-playing prompt after compact (context=%d chars)", len(recent_context))
        await client.query(replay)
        _path_prefixes = _build_path_prefixes(self.project.path)

        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    # ExitPlanMode triggers a ``can_use_tool`` request —
                    # surface plan + hint, ensure a pending future, and pause
                    # so the next run() can resolve it with the user's reply.
                    if (
                        isinstance(block, ToolUseBlock)
                        and block.name == "ExitPlanMode"
                    ):
                        plan = (block.input or {}).get("plan")
                        body = plan.strip() if isinstance(plan, str) else ""
                        if not body:
                            body = "(agent 请求退出 plan 模式，但没有提供计划内容)"
                        yield OutgoingMessage(
                            text=body + _PLAN_APPROVAL_HINT,
                            user_id=user_id, channel=channel, type=MessageType.text,
                            data={"id": block.id, "name": block.name, "input": block.input},
                        )
                        self._get_or_create_permission_future(
                            "ExitPlanMode", block.id, block.input or {},
                        )
                        return
                    if isinstance(block, TextBlock):
                        cleaned = block.text.strip()
                        if cleaned:
                            text, file_paths = _parse_send_file_markers(cleaned)
                            if text:
                                yield OutgoingMessage(text=text, user_id=user_id, channel=channel, type=MessageType.text)
                            for fp in file_paths:
                                yield OutgoingMessage(
                                    text="", user_id=user_id, channel=channel, type=MessageType.text,
                                    data={"file_path": fp},
                                )
                    elif isinstance(block, ToolUseBlock):
                        if not settings.agent_tool_progress:
                            continue
                        if not self._progress_allowed():
                            continue
                        summary = _format_tool_summary(block, prefixes=_path_prefixes)
                        yield OutgoingMessage(
                            text=summary, user_id=user_id, channel=channel, type=MessageType.text,
                            data={
                                "id": block.id, "name": block.name,
                                "input": block.input, "progress": True,
                            },
                        )
            elif isinstance(msg, SystemMessage):
                if msg.subtype in _NOISY_SYSTEM_SUBTYPES:
                    continue
                yield OutgoingMessage(
                    text=msg.subtype, user_id=user_id, channel=channel, type=MessageType.system,
                    data=msg.data,
                )
            elif isinstance(msg, ResultMessage):
                if msg.session_id:
                    self._session_id = msg.session_id
                yield OutgoingMessage(
                    text=msg.result or "", user_id=user_id, channel=channel, type=MessageType.result,
                    data={"session_id": msg.session_id, "cost": msg.total_cost_usd, "duration_ms": msg.duration_ms},
                )

    def _cancel_pending_permission(self) -> None:
        if self._pending_permission is None:
            return
        future: asyncio.Future = self._pending_permission["future"]
        if not future.done():
            future.cancel()
        self._pending_permission = None

    async def cancel(self) -> None:
        """Interrupt the active Claude turn, then drop the client.

        ``client.interrupt()`` stops the CLI's work, but the CLI still
        flushes the in-flight turn's terminal ResultMessage (an "interrupted"
        error) onto the SDK stream. If the client were kept, the next
        ``run()`` would consume that stale ResultMessage and surface it as a
        spurious "❌ Agent 错误" — the "stop → first message fails → second
        works" pattern. Rebuilding the client on the next run keeps it clean;
        the cost is one CLI respawn.
        """
        self._cancel_pending_permission()
        client = self._client
        if client is None:
            return
        try:
            await client.interrupt()
        except Exception:
            log.exception("failed to interrupt Claude agent for project %s", self.project.name)
        with contextlib.suppress(Exception):
            await client.disconnect()
        if self._client is client:
            self._client = None

    async def close(self) -> None:
        # Cancel any pending permission future so the ``can_use_tool`` callback
        # (awaiting in a background task) unblocks and returns a deny instead
        # of hanging on a client that's about to disconnect.
        self._cancel_pending_permission()
        if self._client:
            await self._client.disconnect()
            self._client = None
