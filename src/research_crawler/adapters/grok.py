"""Grok integration: X Search discovery with public post text as evidence."""
from __future__ import annotations

from ..core.sessions import controlled
from ..search.x_search import x_search

CAPABILITIES = {
    "status": "implemented_simulated_checks",
    "source": "xAI Responses API x_search tool; post text from X public oEmbed",
    "implemented": ["x_search", "post_text_retrieval", "resume_without_repeat_billing", "handle_and_date_filters"],
    "paid_api": True, "requires": "a saved model API profile with provider xai",
    "jobs": {"x.search": {"query": "1..300 characters", "xai_profile": "saved xai profile name",
                          "limit": "1..20, default 8", "allowed_handles|excluded_handles": "up to 20, not both",
                          "from_date|to_date": "YYYY-MM-DD; to_date exclusive", "fetch_posts": "default true"}},
    "limits": ["Grok selects which posts to cite", "replies, media and quoted posts are not collected",
               "deleted or protected posts cannot be read", "the Grok overview is not used as evidence"],
}


def register(runner):
    async def handler(context):
        return await controlled(context, x_search(context))
    runner.register("x.search", handler)
