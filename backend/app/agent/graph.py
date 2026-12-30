"""LangGraph agent: chooses between filing retrieval, ratios, and Tavily search.

Every message passes a scope check first. Off-topic messages get a fixed
reply without reaching the agent or its tools. Questions about a supported
ratio always go through calculate_ratios, rather than leaving it to the
model to choose the tool: left to itself, it once divided the totals in a
note about variable interest entities and called it the company's current
ratio.

Uses a MemorySaver checkpointer keyed by the frontend-generated thread_id,
so follow-up questions in the same thread carry conversation history. The
frontend's filing_id is independent of thread_id (a user can switch filings
mid-thread), so it travels inline with each new message rather than being
baked into a one-time system prompt.
"""

import json
import re
import uuid
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition

from app.agent.prompts import AGENT_SYSTEM_PROMPT, OUT_OF_SCOPE_ANSWER
from app.agent.scope import check_scope, drop_declined_turns
from app.agent.tools import calculate_ratios, retrieve_filing, tavily_search
from app.config import get_settings

TOOLS = [retrieve_filing, calculate_ratios, tavily_search]
CITABLE_TOOLS = {retrieve_filing.name, calculate_ratios.name}


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]
    filing_id: str
    in_scope: bool
    ratios: list[str]


class Citation(TypedDict):
    page: int
    section: str
    snippet: str


class Answer(TypedDict):
    answer: str
    citations: list[Citation]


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
        ).bind_tools(TOOLS)
    return _model


def _scope_node(state: AgentState) -> dict:
    decision = check_scope(state["messages"])
    return {"in_scope": decision.in_scope, "ratios": list(decision.ratios)}


def _route_after_scope(state: AgentState) -> str:
    if not state["in_scope"]:
        return "decline"
    return "start_ratios" if state["ratios"] else "agent"


def _decline_node(state: AgentState) -> dict:
    return {"messages": [AIMessage(content=OUT_OF_SCOPE_ANSWER)]}


def _start_ratios_node(state: AgentState) -> dict:
    """Call calculate_ratios on the agent's behalf, so the answer starts from its result."""
    call = {
        "name": calculate_ratios.name,
        "args": {"filing_id": state["filing_id"]},
        "id": f"call_{uuid.uuid4().hex[:24]}",
    }
    return {"messages": [AIMessage(content="", tool_calls=[call])]}


def _agent_node(state: AgentState) -> dict:
    messages = drop_declined_turns(state["messages"])
    if not any(isinstance(m, SystemMessage) for m in messages):
        messages = [SystemMessage(content=AGENT_SYSTEM_PROMPT), *messages]
    response = _get_model().invoke(messages)
    return {"messages": [response]}


_graph = None


def _build_graph():
    graph = StateGraph(AgentState)
    graph.add_node("scope", _scope_node)
    graph.add_node("decline", _decline_node)
    graph.add_node("start_ratios", _start_ratios_node)
    graph.add_node("agent", _agent_node)
    graph.add_node("tools", ToolNode(TOOLS))
    graph.set_entry_point("scope")
    graph.add_conditional_edges("scope", _route_after_scope, ["decline", "start_ratios", "agent"])
    graph.add_edge("decline", END)
    graph.add_edge("start_ratios", "tools")
    graph.add_conditional_edges("agent", tools_condition, {"tools": "tools", END: END})
    graph.add_edge("tools", "agent")
    return graph.compile(checkpointer=MemorySaver())


def get_graph():
    global _graph
    if _graph is None:
        _graph = _build_graph()
    return _graph


_PAGE_MENTION_RE = re.compile(r"pages?\s+(\d[\d,\-\s]*\d|\d+)", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\d+")


def _mentioned_pages(text: str) -> set[int]:
    """Page numbers actually mentioned in the answer text.

    Handles "page 36", "pages 26, 60, 136", and ranges like "pages 59, 126-127".
    """
    pages: set[int] = set()
    for match in _PAGE_MENTION_RE.finditer(text):
        pages.update(int(n) for n in _NUMBER_RE.findall(match.group(1)))
    return pages


def _citations_by_filing_and_page(messages: list) -> dict[tuple[str, int], Citation]:
    """Every filing chunk a tool returned anywhere in the conversation so far.

    Keyed by (filing_id, page) rather than just page, since a thread can
    query more than one filing if the user switches the filing selector.
    """
    seen: dict[tuple[str, int], Citation] = {}
    for message in messages:
        if not isinstance(message, ToolMessage) or message.name not in CITABLE_TOOLS:
            continue
        try:
            payload = json.loads(message.content)
        except (TypeError, json.JSONDecodeError):
            continue
        for chunk in payload.get("chunks", []):
            key = (chunk["filing_id"], chunk["page"])
            if key not in seen:
                seen[key] = {
                    "page": chunk["page"],
                    "section": chunk["section"],
                    "snippet": chunk["text"][:300],
                }
    return seen


def run_agent(message: str, filing_id: str, thread_id: str) -> Answer:
    graph = get_graph()
    config = {"configurable": {"thread_id": thread_id}}

    prior_state = graph.get_state(config)
    prior_count = len(prior_state.values.get("messages", [])) if prior_state.values else 0

    augmented_message = f"[Selected filing_id: {filing_id}]\n\n{message}"
    result = graph.invoke(
        {"messages": [HumanMessage(content=augmented_message)], "filing_id": filing_id}, config=config
    )

    new_messages = result["messages"][prior_count:]
    final_answers = [m for m in new_messages if isinstance(m, AIMessage) and m.content]
    answer_text = final_answers[-1].content if final_answers else ""

    # Citations are matched by page number actually mentioned in the final
    # answer, searched across the whole conversation's filing chunks - not
    # just this turn's - since a memory-grounded follow-up may not call the
    # tool again but still cites a page from earlier.
    available = _citations_by_filing_and_page(result["messages"])
    mentioned_pages = _mentioned_pages(answer_text)
    citations = [
        citation for (fid, page), citation in available.items() if fid == filing_id and page in mentioned_pages
    ]

    return {"answer": answer_text, "citations": citations}
