"""Prepare direct handler contexts in the same order as JobRunner.run."""

from research_crawler.core.jobs import JobContext


def running_context(job_id, params, store, paths, resources):
    store.transition(job_id, "running", expected="pending")
    paths.run(job_id).mkdir(parents=True, exist_ok=True)
    return JobContext(job_id, params, store, paths, resources)
