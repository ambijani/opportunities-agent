"""
Pipeline orchestrator.
  1. Runs all scrapers (in a thread pool — they use sync Playwright)
  2. Deduplicates against Turso DB
  3. Classifies each new job (keywords first, Claude for ambiguous ones)
  4. Validates links
  5. Posts to Discord via the provided poster (WebhookPoster or DryRunPoster)
"""
import asyncio
import logging
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import config
from database.db import Database
from database.models import Job
from scrapers.github_scraper import GitHubScraper
from scrapers.intern_list_scraper import InternListScraper
from scrapers.newgrad_jobs_scraper import NewGradJobsScraper
from scrapers.simplify_github_scraper import SimplifyGitHubScraper
from classifier import keyword_filter
from classifier.claude_classifier import ClaudeClassifier
from pipeline.link_validator import validate_jobs

logger = logging.getLogger(__name__)

_MARK_POSTED_RETRIES = 3
_MARK_POSTED_BACKOFF_SECONDS = 2


def _mark_posted_with_retry(db: Database, job: Job, channel_id: int) -> bool:
    """Retry a transient Turso write failure before giving up on this job."""
    for attempt in range(1, _MARK_POSTED_RETRIES + 1):
        try:
            db.mark_posted(job, channel_id)
            return True
        except Exception:
            if attempt == _MARK_POSTED_RETRIES:
                logger.exception(
                    "Failed to mark job as posted after %d attempts (already sent to Discord): %s — channel %s",
                    _MARK_POSTED_RETRIES, job.url, channel_id,
                )
                return False
            logger.warning(
                "mark_posted attempt %d/%d failed for %s — retrying in %ds",
                attempt, _MARK_POSTED_RETRIES, job.url, _MARK_POSTED_BACKOFF_SECONDS,
            )
            time.sleep(_MARK_POSTED_BACKOFF_SECONDS)
    return False


async def run_pipeline(poster, db: Database) -> None:
    logger.info("═══ Pipeline started ═══")

    # ── 1. Scrape all sources in parallel (sync scrapers → thread pool) ───────
    loop = asyncio.get_running_loop()
    scrapers = [
        GitHubScraper(),
        InternListScraper(),
        NewGradJobsScraper(),
        SimplifyGitHubScraper(),
    ]

    with ThreadPoolExecutor(max_workers=len(scrapers)) as executor:
        futures = [loop.run_in_executor(executor, s.scrape) for s in scrapers]
        results = await asyncio.gather(*futures, return_exceptions=True)

    all_jobs: list[Job] = []
    for scraper, result in zip(scrapers, results):
        if isinstance(result, Exception):
            logger.error("Scraper %s failed: %s", type(scraper).__name__, result)
        else:
            all_jobs.extend(result)

    logger.info("Scraped %d total jobs", len(all_jobs))

    # ── 2. Deduplicate ────────────────────────────────────────────────────────
    new_jobs = db.filter_new_jobs(all_jobs)
    logger.info("%d new (unposted) jobs", len(new_jobs))

    if not new_jobs:
        logger.info("Nothing new to post today.")
        return

    # ── 3. Classify ───────────────────────────────────────────────────────────
    for job in new_jobs:
        keyword_filter.classify(job)

    kw_done = [j for j in new_jobs if j.job_type is not None and j.category is not None]
    needs_claude = [j for j in new_jobs if j.job_type is None or j.category is None]
    logger.info("Keywords classified %d; sending %d to Claude", len(kw_done), len(needs_claude))

    if needs_claude:
        claude = ClaudeClassifier()
        needs_claude = await claude.classify_batch(needs_claude)

    # Jobs still missing a type or category (Claude failed or returned junk) are
    # held: not posted, not marked as posted, so the next run retries them.
    classified = [j for j in new_jobs if j.job_type and j.category]
    held = len(new_jobs) - len(classified)
    if held:
        logger.warning("Held %d job(s) with unresolved classification for next run", held)
    if not classified:
        logger.info("No classified jobs to post this run.")
        return

    # ── 4. Validate links ─────────────────────────────────────────────────────
    classified = await validate_jobs(classified)
    if not classified:
        logger.info("No valid links to post after validation.")
        return

    # ── 5. Post to Discord ────────────────────────────────────────────────────
    by_channel: dict[int, list[Job]] = defaultdict(list)
    for job in classified:
        key = (job.job_type or "internship", job.category or "programs")
        channel_id = config.CHANNEL_MAP.get(key)
        if channel_id:
            by_channel[channel_id].append(job)
        else:
            logger.warning("No channel configured for %s — skipping: %s", key, job.title)

    posted = 0
    for channel_id, channel_jobs in by_channel.items():
        try:
            successfully_posted = poster.post_jobs(channel_id, channel_jobs)
        except Exception:
            logger.exception("Failed to post jobs to channel %s — skipping", channel_id)
            continue
        for job in successfully_posted:
            if _mark_posted_with_retry(db, job, channel_id):
                posted += 1

    logger.info("═══ Pipeline done: %d/%d jobs posted ═══", posted, len(classified))
    db_stats = db.stats()
    logger.info("DB totals: %s", db_stats)
