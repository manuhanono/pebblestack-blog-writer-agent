"""Multi-agent hierarchy: Coordinator + Sequential pipeline + Draft/Review Loop."""

from __future__ import annotations

from typing import Any

from google.adk.agents import LlmAgent, LoopAgent, SequentialAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.tools.agent_tool import AgentTool

from app.config import AppSettings
from app.prompts import (
    COORDINATOR_INSTRUCTION,
    PUBLISHER_INSTRUCTION,
    RESEARCHER_INSTRUCTION,
    REVIEWER_INSTRUCTION,
    WRITER_INSTRUCTION,
)
from app.schemas import BlogDraft
from app.tools import (
    ToolDependencies,
    build_editorial_tools,
    build_publishing_tools,
    build_research_tools,
)


def build_agent_hierarchy(
    *,
    settings: AppSettings,
    deps: ToolDependencies,
    fast_llm: str | BaseLlm | None = None,
    pro_llm: str | BaseLlm | None = None,
) -> tuple[LlmAgent, list[Any]]:
    """Construct the multi-agent hierarchy and return ``(root_agent, all_tools)``.

    Architecture:
        editorial_coordinator (Flash)
          ├── read-only tools: search KB, fetch style guide, recall memory, list drafts
          ├── blog_production_pipeline (AgentTool -> SequentialAgent)
          │     ├── 1. topic_researcher_agent (Flash)
          │     └── 2. draft_and_review_loop (LoopAgent, max_iterations=2)
          │              ├── technical_writer_agent (Pro, output_schema=BlogDraft)
          │              └── editorial_reviewer_agent (Pro, quality checks + verdict)
          └── publication_agent (LlmAgent, Flash, direct sub-agent for resumable HITL)
                └── save_blog_draft_snapshot + publish_blog_post_to_cms
    """
    fast_model: str | BaseLlm = fast_llm if fast_llm is not None else settings.fast_model
    pro_model: str | BaseLlm = pro_llm if pro_llm is not None else settings.pro_model

    research_tools = build_research_tools(deps)
    editorial_tools = build_editorial_tools(deps)
    publishing_tools = build_publishing_tools(deps)
    list_drafts_tool = next(fn for fn in publishing_tools if fn.__name__ == "list_blog_drafts")

    topic_researcher_agent = LlmAgent(
        name="topic_researcher_agent",
        model=fast_model,
        description=(
            "Searches the editorial knowledge base, style guides, and author memory "
            "to assemble grounded research notes."
        ),
        instruction=RESEARCHER_INSTRUCTION,
        tools=research_tools,
        output_key="research_notes",
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
    )

    technical_writer_agent = LlmAgent(
        name="technical_writer_agent",
        model=pro_model,
        description=(
            "Synthesizes or revises a structured technical blog post matching the "
            "BlogDraft Pydantic schema."
        ),
        instruction=WRITER_INSTRUCTION,
        output_schema=BlogDraft,
        output_key="current_draft",
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
    )

    editorial_reviewer_agent = LlmAgent(
        name="editorial_reviewer_agent",
        model=pro_model,
        description=(
            "Runs deterministic quality/PII checks and records a structured editorial "
            "review verdict, exiting the loop upon approval."
        ),
        instruction=REVIEWER_INSTRUCTION,
        tools=editorial_tools,
        disallow_transfer_to_parent=True,
        disallow_transfer_to_peers=True,
    )

    draft_and_review_loop = LoopAgent(
        name="draft_and_review_loop",
        description="Iteratively drafts and reviews an article until approved or max iterations.",
        sub_agents=[technical_writer_agent, editorial_reviewer_agent],
        max_iterations=2,
    )

    publication_agent = LlmAgent(
        name="publication_agent",
        model=fast_model,
        description=(
            "Persists the reviewed draft snapshot and triggers HITL-gated CMS publishing."
        ),
        instruction=PUBLISHER_INSTRUCTION,
        tools=publishing_tools,
        disallow_transfer_to_peers=True,
    )

    blog_production_pipeline = SequentialAgent(
        name="blog_production_pipeline",
        description=(
            "Sequential workflow to research, draft, and iteratively review a technical "
            "blog post before handing off to publication_agent."
        ),
        sub_agents=[
            topic_researcher_agent,
            draft_and_review_loop,
        ],
    )

    pipeline_tool = AgentTool(agent=blog_production_pipeline, include_plugins=True)

    editorial_coordinator = LlmAgent(
        name="editorial_coordinator",
        model=fast_model,
        description=(
            "Routes lightweight editorial queries to read-only tools, invokes "
            "blog_production_pipeline as an AgentTool for drafting/review, and transfers "
            "to publication_agent for persistence and HITL-gated publishing."
        ),
        instruction=COORDINATOR_INSTRUCTION,
        tools=[*research_tools, list_drafts_tool, pipeline_tool],
        sub_agents=[publication_agent],
    )

    all_tools = [*research_tools, *editorial_tools, *publishing_tools]
    return editorial_coordinator, all_tools
