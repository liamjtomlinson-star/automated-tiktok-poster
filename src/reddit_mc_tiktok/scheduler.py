"""
Scheduler module for automated pipeline runs.

Provides functionality for:
- Tracking posted content to avoid duplicates
- Respecting rate limits between posts
- Running the pipeline on a schedule (cron-compatible)
"""

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from reddit_mc_tiktok.config import Config, SchedulerConfig
from reddit_mc_tiktok.pipeline import Pipeline, PipelineResult


logger = logging.getLogger(__name__)


class PostedContentTracker:
    """
    Tracks which Reddit posts have been converted to TikTok videos.

    Maintains a persistent record of posted content IDs to avoid
    creating duplicate videos from the same source content.
    """

    def __init__(self, data_file: Path):
        """
        Initialize the tracker.

        Args:
            data_file: Path to the JSON file storing posted IDs.
        """
        self.data_file = data_file
        self._data = self._load_data()

    def _load_data(self) -> dict:
        """Load data from file or create empty structure."""
        if self.data_file.exists():
            try:
                with open(self.data_file, "r") as f:
                    return json.load(f)
            except json.JSONDecodeError:
                logger.warning(f"Corrupted data file, starting fresh: {self.data_file}")
        return {
            "posted_ids": [],
            "post_history": [],
            "daily_counts": {},
        }

    def _save_data(self) -> None:
        """Save data to file."""
        self.data_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.data_file, "w") as f:
            json.dump(self._data, f, indent=2, default=str)

    def is_posted(self, reddit_id: str) -> bool:
        """Check if a Reddit post has already been processed."""
        return reddit_id in self._data["posted_ids"]

    def mark_posted(self, reddit_id: str, video_path: Optional[Path] = None) -> None:
        """
        Mark a Reddit post as processed.

        Args:
            reddit_id: The Reddit post ID.
            video_path: Optional path to the generated video.
        """
        if reddit_id not in self._data["posted_ids"]:
            self._data["posted_ids"].append(reddit_id)

        # Add to history
        self._data["post_history"].append({
            "reddit_id": reddit_id,
            "video_path": str(video_path) if video_path else None,
            "posted_at": datetime.now().isoformat(),
        })

        # Update daily count
        today = datetime.now().strftime("%Y-%m-%d")
        self._data["daily_counts"][today] = self._data["daily_counts"].get(today, 0) + 1

        self._save_data()

    def get_posts_today(self) -> int:
        """Get the number of posts made today."""
        today = datetime.now().strftime("%Y-%m-%d")
        return self._data["daily_counts"].get(today, 0)

    def get_last_post_time(self) -> Optional[datetime]:
        """Get the timestamp of the last post."""
        if not self._data["post_history"]:
            return None
        try:
            last = self._data["post_history"][-1]
            return datetime.fromisoformat(last["posted_at"])
        except (KeyError, ValueError):
            return None

    def filter_unposted(self, story_ids: list[str]) -> list[str]:
        """Filter a list of story IDs to only include unposted ones."""
        return [sid for sid in story_ids if not self.is_posted(sid)]


class Scheduler:
    """
    Manages scheduled pipeline runs with rate limiting.

    Designed to be called by cron or a similar scheduler.
    Each run respects configured limits on posts per day and
    minimum time between posts.
    """

    def __init__(self, config: Config):
        """
        Initialize the scheduler.

        Args:
            config: Application configuration.
        """
        self.config = config
        self.scheduler_config = config.scheduler
        self.tracker = PostedContentTracker(self.scheduler_config.posted_ids_file)
        self.pipeline = Pipeline(config)

    def can_post(self) -> tuple[bool, str]:
        """
        Check if we're allowed to post based on rate limits.

        Returns:
            Tuple of (can_post, reason).
        """
        # Check daily limit
        posts_today = self.tracker.get_posts_today()
        if posts_today >= self.scheduler_config.max_posts_per_day:
            return False, f"Daily limit reached ({posts_today}/{self.scheduler_config.max_posts_per_day})"

        # Check time since last post
        last_post_time = self.tracker.get_last_post_time()
        if last_post_time:
            min_interval = timedelta(hours=self.scheduler_config.min_hours_between_posts)
            time_since_last = datetime.now() - last_post_time
            if time_since_last < min_interval:
                remaining = min_interval - time_since_last
                return False, f"Too soon since last post (wait {remaining})"

        return True, "OK"

    def run(
        self,
        force: bool = False,
        upload: bool = True,
    ) -> Optional[PipelineResult]:
        """
        Run the scheduled pipeline.

        Args:
            force: If True, ignore rate limits.
            upload: Whether to upload to TikTok.

        Returns:
            PipelineResult if run executed, None if skipped.
        """
        logger.info("Starting scheduled pipeline run...")

        # Check if we can post
        if not force:
            can_post, reason = self.can_post()
            if not can_post:
                logger.info(f"Skipping run: {reason}")
                return None

        # Fetch stories
        stories = self.pipeline.fetch_stories(
            limit=self.scheduler_config.posts_per_run * 3  # Fetch extra for filtering
        )

        if not stories:
            logger.warning("No stories fetched")
            return PipelineResult()

        # Filter out already-posted stories
        unposted_stories = [
            s for s in stories
            if not self.tracker.is_posted(s.id)
        ]

        if not unposted_stories:
            logger.info("All fetched stories have already been posted")
            return PipelineResult()

        # Process stories up to the configured limit
        result = PipelineResult()
        result.stories_fetched = len(stories)
        result.stories_filtered = len(unposted_stories)

        videos_to_process = min(
            len(unposted_stories),
            self.scheduler_config.posts_per_run,
        )

        for story in unposted_stories[:videos_to_process]:
            logger.info(f"Processing story: {story.id} - {story.title[:50]}...")

            video = self.pipeline.process_story(story)

            if video and video.success:
                result.videos_generated += 1
                result.generated_videos.append(video)

                # Upload if enabled
                if upload and self.config.tiktok.enabled:
                    import asyncio
                    success, url_or_error = asyncio.run(
                        self.pipeline.upload_to_tiktok(video)
                    )
                    if success:
                        result.videos_uploaded += 1
                        if url_or_error:
                            result.uploaded_video_urls.append(url_or_error)
                        # Mark as posted
                        self.tracker.mark_posted(story.id, video.video_path)
                    else:
                        result.errors.append(f"Upload failed: {url_or_error}")
                        # Still mark as processed to avoid retrying
                        self.tracker.mark_posted(story.id, video.video_path)
                else:
                    # Mark as posted even without upload
                    self.tracker.mark_posted(story.id, video.video_path)
            else:
                result.videos_failed += 1
                if video and video.error_message:
                    result.errors.append(f"Generation failed: {video.error_message}")

        result.mark_complete()
        logger.info(result.summary())

        return result


def run_scheduled(
    config: Config,
    force: bool = False,
    upload: bool = True,
) -> Optional[PipelineResult]:
    """
    Run the pipeline with scheduling constraints.

    Args:
        config: Application configuration.
        force: Ignore rate limits.
        upload: Upload to TikTok.

    Returns:
        PipelineResult if executed, None if skipped.
    """
    scheduler = Scheduler(config)
    return scheduler.run(force=force, upload=upload)
