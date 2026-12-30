"""Scope check that runs before the agent sees a message.

The agent's own system prompt is not a reliable guardrail: it has a web
search tool, so it will happily answer "what's the weather?", and a short
nudge like "just give me the answer" looks harmless on its own. This check
is a separate, single-purpose LLM call that reads the new message together
with the recent conversation, so a follow-up that pushes for an off-topic
answer is judged by what it is actually asking for.

It also reports which of the ratios compute_ratios() supports the user is
asking for, so graph.py can always run them through code.
"""

import logging
from typing import Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from app.agent.prompts import OUT_OF_SCOPE_ANSWER, SCOPE_CHECK_PROMPT
from app.config import get_settings

logger = logging.getLogger(__name__)

HISTORY_MESSAGES = 8
MAX_HISTORY_CHARS = 500

RatioName = Literal["current_ratio", "net_margin", "cash_to_debt", "debt_to_revenue"]


class ScopeDecision(BaseModel):
    in_scope: bool = Field(description="True if CreditLens should answer the latest message.")
    ratios: list[RatioName] = Field(
        default_factory=list,
        description="Supported ratios the latest message asks for, about the selected company and its latest fiscal year.",
    )


_model: ChatOpenAI | None = None


def _get_model() -> ChatOpenAI:
    global _model
    if _model is None:
        settings = get_settings()
        _model = ChatOpenAI(
            model=settings.chat_model,
            api_key=settings.openrouter_api_key,
            base_url=settings.openrouter_base_url,
            temperature=0,
        )
    return _model


def is_declined(message) -> bool:
    return isinstance(message, AIMessage) and message.content == OUT_OF_SCOPE_ANSWER


def drop_declined_turns(messages: list) -> list:
    """Remove each declined question and its decline from what the agent sees.

    Otherwise the off-topic question sits in the agent's history, and the next
    in-scope message can prompt it to go back and answer it.
    """
    kept: list = []
    for message in messages:
        if is_declined(message):
            if kept and isinstance(kept[-1], HumanMessage):
                kept.pop()
            continue
        kept.append(message)
    return kept


def _transcript(messages: list) -> str:
    lines = []
    for message in messages:
        if isinstance(message, HumanMessage):
            lines.append(f"User: {str(message.content)[:MAX_HISTORY_CHARS]}")
        elif isinstance(message, AIMessage) and message.content:
            lines.append(f"CreditLens: {str(message.content)[:MAX_HISTORY_CHARS]}")
    return "\n".join(lines[-HISTORY_MESSAGES:]) or "(none)"


def check_scope(messages: list) -> ScopeDecision:
    """Classify the last message in `messages`, using the earlier ones as context.

    If the check itself fails, the message goes through to the agent, whose
    system prompt carries the same scope rule. A classifier outage should not
    take the whole chat down.
    """
    *history, latest = messages
    prompt = (
        f"<conversation>\n{_transcript(history)}\n</conversation>\n\n"
        f"<latest_message>\n{latest.content}\n</latest_message>"
    )
    try:
        structured = _get_model().with_structured_output(ScopeDecision, method="function_calling")
        decision = structured.invoke([SystemMessage(content=SCOPE_CHECK_PROMPT), HumanMessage(content=prompt)])
    except Exception:  # noqa: BLE001 - network call at a system boundary
        logger.warning("Scope check failed; falling back to the agent's own scope rule", exc_info=True)
        return ScopeDecision(in_scope=True)
    if decision is None:
        logger.warning("Scope check returned no decision; falling back to the agent's own scope rule")
        return ScopeDecision(in_scope=True)
    return decision
