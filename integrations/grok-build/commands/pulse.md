---
description: Compare what people say about a topic on X and on Chinese platforms, with cited posts
argument-hint: <topic> [xai profile] [platform account]
---

Use the cross-platform-research skill for this topic: $ARGUMENTS

1. Call `status`, then `search_saved` for the topic.
2. Run `x_search` for the topic in English over the last 7 days, limit 8. Use the xAI profile named in the arguments; if none is given, ask for the profile name before calling it.
3. If an account alias is given, run `platform_search` on Xiaohongshu (`xhs`) with a Chinese query for the same topic, max_posts 8. If no account is given, skip this step and say so.
4. Answer in the user's language: three to five findings, each with the cited post URLs, then one short section on how the X discussion differs from the Chinese-platform discussion, then the gaps (failed posts, skipped platforms, date range).
