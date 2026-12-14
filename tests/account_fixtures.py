"""Explicit collection grants for generated test sessions, never real accounts."""
from research_crawler.core.accounts import AccountStore


def save_collection_account(paths, platform, account, state, *, domains=None):
    """Use the same revision-bound save as an opted-in managed login."""
    return AccountStore(paths).save(platform, account, state, domains=domains, collection_only=True)


def managed_login_params(platform, account="collector"):
    return {"platform": platform, "account": account, "collection_only": True}
