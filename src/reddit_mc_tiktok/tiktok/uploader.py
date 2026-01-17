"""
TikTok uploader using Playwright browser automation.

Handles video uploads to TikTok via headless browser automation.
This module uses Playwright to automate the TikTok web upload interface.

IMPORTANT: TikTok does not provide a public upload API, so we use browser automation.
Ensure you comply with TikTok's Terms of Service when using this module.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from reddit_mc_tiktok.config import TikTokConfig


logger = logging.getLogger(__name__)


@dataclass
class UploadResult:
    """Result of a TikTok upload attempt."""

    success: bool
    video_path: Path
    caption: str
    hashtags: list[str]
    upload_time: datetime = field(default_factory=datetime.now)
    video_url: Optional[str] = None
    error_message: Optional[str] = None

    def __str__(self) -> str:
        status = "success" if self.success else "failed"
        return f"UploadResult({status}, {self.video_path.name})"


class TikTokUploader:
    """
    Uploads videos to TikTok using Playwright browser automation.

    This class handles:
    - Browser session management with persistent login state
    - Video file upload via drag-drop or file input
    - Caption and hashtag entry
    - Post publishing

    Usage:
        uploader = TikTokUploader(config)
        await uploader.initialize()
        result = await uploader.upload_video(video_path, caption, hashtags)
        await uploader.close()
    """

    TIKTOK_UPLOAD_URL = "https://www.tiktok.com/creator-center/upload"
    TIKTOK_LOGIN_URL = "https://www.tiktok.com/login"

    def __init__(self, config: TikTokConfig):
        """
        Initialize the TikTok uploader.

        Args:
            config: TikTokConfig with upload settings.
        """
        self.config = config
        self._browser = None
        self._context = None
        self._page = None
        self._playwright = None
        self._is_initialized = False

    async def initialize(self) -> None:
        """
        Initialize the Playwright browser instance.

        Creates a persistent browser context that maintains login state
        between sessions.
        """
        if self._is_initialized:
            return

        try:
            from playwright.async_api import async_playwright

            logger.info("Initializing Playwright browser...")

            self._playwright = await async_playwright().start()

            # Ensure browser data directory exists
            browser_data_dir = self.config.browser_data_dir
            browser_data_dir.mkdir(parents=True, exist_ok=True)

            # Launch browser with persistent context (saves login state)
            self._context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(browser_data_dir),
                headless=self.config.headless,
                viewport={"width": 1280, "height": 720},
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                # Slow down for anti-detection
                slow_mo=50,
            )

            self._page = await self._context.new_page()

            # Load cookies if available
            if self.config.cookies_file and self.config.cookies_file.exists():
                await self._load_cookies()

            self._is_initialized = True
            logger.info("Playwright browser initialized successfully")

        except Exception as e:
            logger.error(f"Failed to initialize Playwright: {e}")
            raise RuntimeError(f"Failed to initialize browser: {e}")

    async def close(self) -> None:
        """Close the browser and clean up resources."""
        if self._context:
            # Save cookies before closing
            if self.config.cookies_file:
                await self._save_cookies()

            await self._context.close()
            self._context = None
            self._page = None

        if self._playwright:
            await self._playwright.stop()
            self._playwright = None

        self._is_initialized = False
        logger.info("Browser closed")

    async def is_logged_in(self) -> bool:
        """
        Check if the user is currently logged into TikTok.

        Returns:
            True if logged in, False otherwise.
        """
        if not self._page:
            return False

        try:
            await self._page.goto(self.TIKTOK_UPLOAD_URL, wait_until="networkidle")
            await asyncio.sleep(2)

            # Check if we're redirected to login page
            current_url = self._page.url
            if "login" in current_url.lower():
                return False

            # Check for upload interface elements
            upload_selector = 'input[type="file"]'
            try:
                await self._page.wait_for_selector(upload_selector, timeout=5000)
                return True
            except Exception:
                return False

        except Exception as e:
            logger.error(f"Error checking login status: {e}")
            return False

    async def wait_for_manual_login(self, timeout: int = 300) -> bool:
        """
        Navigate to login page and wait for manual user login.

        This is used when automatic login is not available.
        The browser will be shown (non-headless) for the user to log in.

        Args:
            timeout: Maximum time to wait for login in seconds.

        Returns:
            True if login successful, False if timed out.
        """
        logger.info("Waiting for manual login...")
        logger.info(f"Please log in within {timeout} seconds")

        if self.config.headless:
            logger.warning(
                "Cannot perform manual login in headless mode. "
                "Please run with headless=False for initial login."
            )
            return False

        try:
            await self._page.goto(self.TIKTOK_LOGIN_URL, wait_until="networkidle")

            # Wait for successful login (redirect away from login page)
            start_time = time.time()
            while time.time() - start_time < timeout:
                await asyncio.sleep(3)
                current_url = self._page.url

                # Check if we've been redirected away from login
                if "login" not in current_url.lower():
                    # Verify we can access upload page
                    if await self.is_logged_in():
                        logger.info("Login successful!")
                        # Save cookies for future sessions
                        if self.config.cookies_file:
                            await self._save_cookies()
                        return True

            logger.warning("Login timeout - user did not log in within time limit")
            return False

        except Exception as e:
            logger.error(f"Error during manual login: {e}")
            return False

    async def upload_video(
        self,
        video_path: Path,
        caption: str,
        hashtags: Optional[list[str]] = None,
    ) -> UploadResult:
        """
        Upload a video to TikTok.

        Args:
            video_path: Path to the video file to upload.
            caption: Caption text for the video.
            hashtags: List of hashtags to add. Uses default if not specified.

        Returns:
            UploadResult with upload status and details.
        """
        if not self._is_initialized:
            await self.initialize()

        if not video_path.exists():
            return UploadResult(
                success=False,
                video_path=video_path,
                caption=caption,
                hashtags=hashtags or [],
                error_message=f"Video file not found: {video_path}",
            )

        # Use default hashtags if not specified
        if hashtags is None:
            hashtags = self.config.default_hashtags

        try:
            logger.info(f"Starting upload for: {video_path.name}")

            # Navigate to upload page
            await self._page.goto(self.TIKTOK_UPLOAD_URL, wait_until="networkidle")
            await asyncio.sleep(self.config.action_delay * 2)

            # Check if logged in
            if not await self.is_logged_in():
                return UploadResult(
                    success=False,
                    video_path=video_path,
                    caption=caption,
                    hashtags=hashtags,
                    error_message="Not logged in. Please login first.",
                )

            # Upload the video file
            await self._upload_video_file(video_path)

            # Wait for upload to process
            await self._wait_for_upload_processing()

            # Enter caption and hashtags
            await self._enter_caption(caption, hashtags)

            # Click post button
            await self._click_post_button()

            # Wait for posting to complete
            video_url = await self._wait_for_post_completion()

            logger.info(f"Video uploaded successfully: {video_path.name}")

            return UploadResult(
                success=True,
                video_path=video_path,
                caption=caption,
                hashtags=hashtags,
                video_url=video_url,
            )

        except Exception as e:
            logger.error(f"Upload failed: {e}")
            return UploadResult(
                success=False,
                video_path=video_path,
                caption=caption,
                hashtags=hashtags,
                error_message=str(e),
            )

    async def _upload_video_file(self, video_path: Path) -> None:
        """Upload the video file using the file input."""
        logger.info("Uploading video file...")

        # Find the file input element
        file_input_selectors = [
            'input[type="file"]',
            'input[accept*="video"]',
            '[data-testid="upload-video-input"]',
        ]

        file_input = None
        for selector in file_input_selectors:
            try:
                file_input = await self._page.wait_for_selector(
                    selector, timeout=10000
                )
                if file_input:
                    break
            except Exception:
                continue

        if not file_input:
            raise RuntimeError("Could not find video upload input")

        # Upload the file
        await file_input.set_input_files(str(video_path))
        logger.info("Video file selected for upload")

    async def _wait_for_upload_processing(self) -> None:
        """Wait for the video to finish uploading and processing."""
        logger.info("Waiting for video to upload and process...")

        # Wait for progress indicators to disappear / completion indicators to appear
        max_wait = 300  # 5 minutes max
        start_time = time.time()

        while time.time() - start_time < max_wait:
            await asyncio.sleep(2)

            # Check for completion indicators
            try:
                # Look for success indicators (these may vary based on TikTok's UI)
                success_indicators = [
                    '[data-testid="upload-success"]',
                    '.upload-success',
                    'text="Uploaded"',
                    'text="Processing complete"',
                ]

                for selector in success_indicators:
                    try:
                        element = await self._page.query_selector(selector)
                        if element:
                            logger.info("Upload processing complete")
                            return
                    except Exception:
                        continue

                # Check for error indicators
                error_indicators = [
                    '[data-testid="upload-error"]',
                    '.upload-error',
                    'text="Upload failed"',
                ]

                for selector in error_indicators:
                    try:
                        element = await self._page.query_selector(selector)
                        if element:
                            raise RuntimeError("Video upload failed")
                    except Exception:
                        continue

                # Check if we can proceed (caption input is available)
                caption_input = await self._page.query_selector(
                    '[data-testid="caption-input"], .caption-input, [contenteditable="true"]'
                )
                if caption_input:
                    is_enabled = await caption_input.is_enabled()
                    if is_enabled:
                        logger.info("Caption input available - proceeding")
                        return

            except Exception as e:
                logger.debug(f"Still waiting for upload: {e}")

        raise RuntimeError("Upload processing timeout")

    async def _enter_caption(self, caption: str, hashtags: list[str]) -> None:
        """Enter the caption and hashtags."""
        logger.info("Entering caption and hashtags...")

        # Build full caption with hashtags
        hashtag_text = " ".join(f"#{tag.lstrip('#')}" for tag in hashtags)
        full_caption = f"{caption} {hashtag_text}".strip()

        # Truncate if too long (TikTok has a ~2200 character limit)
        if len(full_caption) > 2200:
            # Prioritize caption, trim hashtags if needed
            available_space = 2200 - len(caption) - 10
            if available_space > 0:
                truncated_hashtags = hashtag_text[:available_space].rsplit(" ", 1)[0]
                full_caption = f"{caption} {truncated_hashtags}"
            else:
                full_caption = caption[:2200]

        # Find caption input
        caption_selectors = [
            '[data-testid="caption-input"]',
            '.public-DraftEditor-content',
            '[contenteditable="true"]',
            'textarea[placeholder*="caption"]',
            '.caption-input',
        ]

        caption_input = None
        for selector in caption_selectors:
            try:
                caption_input = await self._page.wait_for_selector(
                    selector, timeout=5000
                )
                if caption_input:
                    break
            except Exception:
                continue

        if not caption_input:
            raise RuntimeError("Could not find caption input")

        # Clear existing text and enter new caption
        await caption_input.click()
        await asyncio.sleep(0.5)

        # Select all and delete
        await self._page.keyboard.press("Control+A")
        await self._page.keyboard.press("Backspace")
        await asyncio.sleep(0.3)

        # Type caption with human-like delays
        for char in full_caption:
            await self._page.keyboard.type(char, delay=self.config.typing_delay * 1000)

        logger.info(f"Caption entered ({len(full_caption)} chars)")
        await asyncio.sleep(self.config.action_delay)

    async def _click_post_button(self) -> None:
        """Click the post/publish button."""
        logger.info("Clicking post button...")

        post_button_selectors = [
            '[data-testid="post-button"]',
            'button:has-text("Post")',
            'button:has-text("Publish")',
            '.post-button',
            '[type="submit"]:has-text("Post")',
        ]

        post_button = None
        for selector in post_button_selectors:
            try:
                post_button = await self._page.wait_for_selector(
                    selector, timeout=5000, state="visible"
                )
                if post_button:
                    is_enabled = await post_button.is_enabled()
                    if is_enabled:
                        break
                    post_button = None
            except Exception:
                continue

        if not post_button:
            raise RuntimeError("Could not find post button")

        await post_button.click()
        logger.info("Post button clicked")

    async def _wait_for_post_completion(self) -> Optional[str]:
        """Wait for the post to complete and return the video URL if available."""
        logger.info("Waiting for post to complete...")

        max_wait = 120  # 2 minutes max
        start_time = time.time()

        while time.time() - start_time < max_wait:
            await asyncio.sleep(2)

            try:
                # Check for success indicators
                success_selectors = [
                    'text="Your video is being uploaded"',
                    'text="Posted"',
                    'text="Your video has been posted"',
                    '[data-testid="post-success"]',
                ]

                for selector in success_selectors:
                    try:
                        element = await self._page.query_selector(selector)
                        if element:
                            logger.info("Post completed successfully")
                            # Try to extract video URL from page
                            # This is TikTok-specific and may need adjustment
                            return await self._extract_video_url()
                    except Exception:
                        continue

                # Check for error indicators
                error_selectors = [
                    'text="Upload failed"',
                    'text="Error"',
                    '[data-testid="post-error"]',
                ]

                for selector in error_selectors:
                    try:
                        element = await self._page.query_selector(selector)
                        if element:
                            raise RuntimeError("Post failed")
                    except Exception:
                        continue

            except Exception as e:
                if "Post failed" in str(e):
                    raise
                logger.debug(f"Still waiting for post: {e}")

        logger.warning("Post completion timeout - video may still be processing")
        return None

    async def _extract_video_url(self) -> Optional[str]:
        """Try to extract the posted video URL."""
        try:
            # Look for links to the video
            video_link = await self._page.query_selector('a[href*="/video/"]')
            if video_link:
                return await video_link.get_attribute("href")
        except Exception as e:
            logger.debug(f"Could not extract video URL: {e}")
        return None

    async def _save_cookies(self) -> None:
        """Save browser cookies for session persistence."""
        if not self._context or not self.config.cookies_file:
            return

        try:
            cookies = await self._context.cookies()
            self.config.cookies_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self.config.cookies_file, "w") as f:
                json.dump(cookies, f)
            logger.info(f"Saved cookies to {self.config.cookies_file}")
        except Exception as e:
            logger.warning(f"Failed to save cookies: {e}")

    async def _load_cookies(self) -> None:
        """Load cookies from file for session persistence."""
        if not self._context or not self.config.cookies_file:
            return

        if not self.config.cookies_file.exists():
            return

        try:
            with open(self.config.cookies_file, "r") as f:
                cookies = json.load(f)
            await self._context.add_cookies(cookies)
            logger.info(f"Loaded cookies from {self.config.cookies_file}")
        except Exception as e:
            logger.warning(f"Failed to load cookies: {e}")


def create_uploader(config: TikTokConfig) -> TikTokUploader:
    """Factory function to create a TikTokUploader."""
    return TikTokUploader(config)


# Synchronous wrapper for CLI usage
def upload_video_sync(
    config: TikTokConfig,
    video_path: Path,
    caption: str,
    hashtags: Optional[list[str]] = None,
) -> UploadResult:
    """
    Synchronous wrapper for uploading a video.

    Args:
        config: TikTok configuration.
        video_path: Path to the video file.
        caption: Video caption.
        hashtags: Optional list of hashtags.

    Returns:
        UploadResult with upload status.
    """
    async def _upload():
        uploader = TikTokUploader(config)
        try:
            await uploader.initialize()
            return await uploader.upload_video(video_path, caption, hashtags)
        finally:
            await uploader.close()

    return asyncio.run(_upload())
