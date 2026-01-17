"""
Main pipeline orchestrator for the Reddit to TikTok video generator.

This module provides the complete end-to-end pipeline that:
1. Fetches stories from Reddit
2. Filters and selects appropriate content
3. Rewrites stories for TikTok
4. Generates TTS audio
5. Creates videos with subtitles
6. Optionally uploads to TikTok
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from reddit_mc_tiktok.config import Config, ensure_directories
from reddit_mc_tiktok.models import Story, GeneratedVideo, ProcessingResult
from reddit_mc_tiktok.reddit_client import RedditClient, create_reddit_client
from reddit_mc_tiktok.story_filter import StoryFilter, FilterStats, clean_text_for_tts
from reddit_mc_tiktok.story_rewriter import get_rewriter
from reddit_mc_tiktok.tts import get_tts_provider
from reddit_mc_tiktok.video import VideoBuilder


logger = logging.getLogger(__name__)


@dataclass
class PipelineResult:
    """Result of a complete pipeline run."""

    stories_fetched: int = 0
    stories_filtered: int = 0
    videos_generated: int = 0
    videos_uploaded: int = 0
    videos_failed: int = 0
    generated_videos: list[GeneratedVideo] = field(default_factory=list)
    uploaded_video_urls: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    started_at: datetime = field(default_factory=datetime.now)
    completed_at: Optional[datetime] = None

    def mark_complete(self) -> None:
        """Mark the pipeline run as complete."""
        self.completed_at = datetime.now()

    def summary(self) -> str:
        """Return a summary of the pipeline run."""
        duration = ""
        if self.completed_at:
            delta = self.completed_at - self.started_at
            duration = f" in {delta.total_seconds():.1f}s"

        return (
            f"Pipeline complete{duration}:\n"
            f"  - Stories fetched: {self.stories_fetched}\n"
            f"  - Stories filtered (valid): {self.stories_filtered}\n"
            f"  - Videos generated: {self.videos_generated}\n"
            f"  - Videos uploaded: {self.videos_uploaded}\n"
            f"  - Failed: {self.videos_failed}\n"
            f"  - Errors: {len(self.errors)}"
        )


class Pipeline:
    """
    End-to-end pipeline for generating TikTok videos from Reddit stories.

    This class orchestrates all the components of the video generation process
    and provides methods for running single or batch operations.
    """

    def __init__(self, config: Config):
        """
        Initialize the pipeline with configuration.

        Args:
            config: Main application configuration.
        """
        self.config = config
        self._reddit_client: Optional[RedditClient] = None
        self._story_filter: Optional[StoryFilter] = None
        self._video_builder: Optional[VideoBuilder] = None
        self._tiktok_uploader = None

        # Ensure output directories exist
        ensure_directories(config)

    @property
    def reddit_client(self) -> RedditClient:
        """Lazily initialize Reddit client."""
        if self._reddit_client is None:
            self._reddit_client = create_reddit_client(self.config)
        return self._reddit_client

    @property
    def story_filter(self) -> StoryFilter:
        """Lazily initialize story filter."""
        if self._story_filter is None:
            self._story_filter = StoryFilter(self.config.filtering)
        return self._story_filter

    @property
    def video_builder(self) -> VideoBuilder:
        """Lazily initialize video builder."""
        if self._video_builder is None:
            self._video_builder = VideoBuilder(
                video_config=self.config.video,
                subtitle_config=self.config.subtitles,
            )
        return self._video_builder

    def get_output_paths(self, story_id: str) -> dict[str, Path]:
        """Generate output file paths for a story."""
        output_dir = self.config.video.output_directory
        return {
            "audio": output_dir / "audio" / f"story_{story_id}.wav",
            "video": output_dir / "video" / f"story_{story_id}.mp4",
            "script": output_dir / "scripts" / f"story_{story_id}.txt",
            "subtitle": output_dir / "subtitles" / f"story_{story_id}.srt",
        }

    def fetch_stories(
        self,
        subreddits: Optional[list[str]] = None,
        limit: int = 10,
        sort_mode: Optional[str] = None,
        time_filter: Optional[str] = None,
    ) -> list[Story]:
        """
        Fetch and filter stories from Reddit.

        Args:
            subreddits: List of subreddits to fetch from. Uses config if not specified.
            limit: Maximum number of valid stories to return.
            sort_mode: Sort mode for fetching.
            time_filter: Time filter for 'top' sort.

        Returns:
            List of filtered Story objects.
        """
        subreddits = subreddits or self.config.subreddits

        valid_stories = []
        filter_stats = FilterStats()

        for subreddit in subreddits:
            if len(valid_stories) >= limit:
                break

            logger.info(f"Fetching from r/{subreddit}...")

            # Special handling for AskReddit
            if subreddit.lower() == "askreddit":
                stories = self.reddit_client.fetch_askreddit_posts(
                    sort_mode=sort_mode,
                    time_filter=time_filter,
                    limit=limit * 2,  # Fetch extra to account for filtering
                )
            else:
                stories = self.reddit_client.fetch_posts(
                    subreddit_name=subreddit,
                    sort_mode=sort_mode,
                    time_filter=time_filter,
                    limit=limit * 2,
                )

            for story, passed, reason in self.story_filter.filter_stories(stories):
                filter_stats.record(passed, reason)
                if passed:
                    # Clean the story text
                    self.story_filter.clean_story_text(story)
                    valid_stories.append(story)
                    if len(valid_stories) >= limit:
                        break

        logger.info(filter_stats.summary())
        return valid_stories

    def process_story(self, story: Story) -> Optional[GeneratedVideo]:
        """
        Process a single story through the full pipeline.

        Steps:
        1. Rewrite the story for TikTok
        2. Generate TTS audio
        3. Build video with subtitles

        Args:
            story: Story object to process.

        Returns:
            GeneratedVideo if successful, None if failed.
        """
        paths = self.get_output_paths(story.id)

        try:
            # Step 1: Rewrite the story
            logger.info(f"Rewriting story {story.id}...")
            rewriter = get_rewriter(self.config.rewriter)
            rewritten_text = rewriter.rewrite(
                story.original_text,
                target_word_count=self.config.rewriter.target_word_count,
            )
            story.rewritten_text = rewritten_text
            story.is_processed = True

            # Save the rewritten script
            paths["script"].parent.mkdir(parents=True, exist_ok=True)
            with open(paths["script"], "w", encoding="utf-8") as f:
                f.write(rewritten_text)
            logger.info(f"Saved script to: {paths['script']}")

            # Step 2: Generate TTS audio
            logger.info(f"Generating audio for story {story.id}...")
            tts = get_tts_provider(self.config.tts)
            audio_path = tts.synthesize(
                text=story.export_text,
                output_path=paths["audio"],
            )

            # Step 3: Build video
            logger.info(f"Building video for story {story.id}...")
            video_path = self.video_builder.build_video(
                audio_path=audio_path,
                output_path=paths["video"],
                subtitle_text=story.export_text,
            )

            # Get video metadata
            duration = self.video_builder.get_media_duration(video_path)
            file_size = video_path.stat().st_size

            logger.info(
                f"Generated video: {video_path.name} "
                f"({duration:.1f}s, {file_size / 1024 / 1024:.1f}MB)"
            )

            return GeneratedVideo(
                story_id=story.id,
                video_id=story.id,
                video_path=video_path,
                audio_path=audio_path,
                subtitle_path=paths["subtitle"] if paths["subtitle"].exists() else None,
                script_path=paths["script"],
                duration_seconds=duration,
                file_size_bytes=file_size,
                success=True,
            )

        except Exception as e:
            logger.error(f"Failed to process story {story.id}: {e}")
            return GeneratedVideo(
                story_id=story.id,
                video_id=story.id,
                video_path=paths["video"],
                audio_path=paths["audio"],
                success=False,
                error_message=str(e),
            )

    async def upload_to_tiktok(
        self,
        video: GeneratedVideo,
        caption: Optional[str] = None,
        hashtags: Optional[list[str]] = None,
    ) -> tuple[bool, Optional[str]]:
        """
        Upload a generated video to TikTok.

        Args:
            video: GeneratedVideo object to upload.
            caption: Custom caption. Uses default if not specified.
            hashtags: Custom hashtags. Uses config defaults if not specified.

        Returns:
            Tuple of (success, video_url or error_message).
        """
        if not self.config.tiktok.enabled:
            logger.warning("TikTok upload is disabled in config")
            return False, "TikTok upload disabled"

        if not video.success or not video.video_path.exists():
            return False, "Video file not available"

        try:
            from reddit_mc_tiktok.tiktok import TikTokUploader

            if self._tiktok_uploader is None:
                self._tiktok_uploader = TikTokUploader(self.config.tiktok)
                await self._tiktok_uploader.initialize()

            # Generate caption from story if not provided
            if caption is None:
                caption = self._generate_caption(video)

            hashtags = hashtags or self.config.tiktok.default_hashtags

            result = await self._tiktok_uploader.upload_video(
                video_path=video.video_path,
                caption=caption,
                hashtags=hashtags,
            )

            if result.success:
                return True, result.video_url
            else:
                return False, result.error_message

        except Exception as e:
            logger.error(f"TikTok upload error: {e}")
            return False, str(e)

    def _generate_caption(self, video: GeneratedVideo) -> str:
        """Generate a caption for a video based on its script."""
        if video.script_path and video.script_path.exists():
            with open(video.script_path, "r", encoding="utf-8") as f:
                script = f.read()
            # Use first sentence as caption
            first_sentence = script.split(".")[0].strip()
            if len(first_sentence) > 100:
                first_sentence = first_sentence[:97] + "..."
            return first_sentence
        return "Story time! What would you have done?"

    def run(
        self,
        subreddits: Optional[list[str]] = None,
        limit: int = 1,
        upload: bool = False,
    ) -> PipelineResult:
        """
        Run the complete pipeline.

        Args:
            subreddits: List of subreddits to fetch from.
            limit: Number of videos to generate.
            upload: Whether to upload to TikTok.

        Returns:
            PipelineResult with run statistics.
        """
        result = PipelineResult()

        try:
            # Fetch stories
            logger.info(f"Fetching up to {limit} stories...")
            stories = self.fetch_stories(subreddits=subreddits, limit=limit)
            result.stories_fetched = len(stories)
            result.stories_filtered = len(stories)

            if not stories:
                logger.warning("No valid stories found")
                result.mark_complete()
                return result

            # Process each story
            for i, story in enumerate(stories):
                logger.info(f"[{i + 1}/{len(stories)}] Processing: {story.title[:50]}...")

                video = self.process_story(story)

                if video and video.success:
                    result.videos_generated += 1
                    result.generated_videos.append(video)

                    # Upload if enabled
                    if upload and self.config.tiktok.enabled:
                        success, url_or_error = asyncio.run(
                            self.upload_to_tiktok(video)
                        )
                        if success:
                            result.videos_uploaded += 1
                            if url_or_error:
                                result.uploaded_video_urls.append(url_or_error)
                        else:
                            result.errors.append(f"Upload failed: {url_or_error}")
                else:
                    result.videos_failed += 1
                    if video and video.error_message:
                        result.errors.append(f"Generation failed: {video.error_message}")

        except Exception as e:
            logger.error(f"Pipeline error: {e}")
            result.errors.append(str(e))

        finally:
            result.mark_complete()

        logger.info(result.summary())
        return result

    async def close(self) -> None:
        """Clean up resources."""
        if self._tiktok_uploader:
            await self._tiktok_uploader.close()
            self._tiktok_uploader = None


def run_pipeline(
    config: Config,
    subreddits: Optional[list[str]] = None,
    limit: int = 1,
    upload: bool = False,
) -> PipelineResult:
    """
    Convenience function to run the pipeline.

    Args:
        config: Application configuration.
        subreddits: Subreddits to fetch from.
        limit: Number of videos to generate.
        upload: Whether to upload to TikTok.

    Returns:
        PipelineResult with run statistics.
    """
    pipeline = Pipeline(config)
    return pipeline.run(subreddits=subreddits, limit=limit, upload=upload)
