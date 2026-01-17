"""
Text-to-Speech module.

Provides pluggable TTS implementations for converting scripts to audio.
"""

import logging

from reddit_mc_tiktok.tts.base_tts import BaseTTS
from reddit_mc_tiktok.tts.local_tts import LocalTTS
from reddit_mc_tiktok.tts.api_tts_placeholder import APITTS, ElevenLabsTTS
from reddit_mc_tiktok.config import TTSConfig


logger = logging.getLogger(__name__)

__all__ = ["BaseTTS", "LocalTTS", "APITTS", "ElevenLabsTTS", "get_tts_provider"]


def get_tts_provider(config: TTSConfig) -> BaseTTS:
    """
    Factory function to create the appropriate TTS provider based on config.

    Args:
        config: TTSConfig with provider settings.

    Returns:
        Configured TTS provider instance.
    """
    provider = config.provider.lower()

    if provider == "local":
        return LocalTTS(
            voice_id=config.local_voice_id or None,
            rate=config.local_rate,
            volume=config.local_volume,
        )
    elif provider == "elevenlabs":
        if not config.elevenlabs_api_key:
            raise ValueError(
                "ElevenLabs TTS provider requires ELEVENLABS_API_KEY "
                "environment variable to be set."
            )
        logger.info(f"Using ElevenLabs TTS with voice: {config.elevenlabs_voice_id}")
        return ElevenLabsTTS(
            api_key=config.elevenlabs_api_key,
            voice_id=config.elevenlabs_voice_id,
            model_id=config.elevenlabs_model_id,
        )
    elif provider == "api":
        if not config.api_key or not config.api_url:
            raise ValueError(
                "API TTS provider requires TTS_API_KEY and TTS_API_URL "
                "environment variables to be set."
            )
        return APITTS(
            api_key=config.api_key,
            api_url=config.api_url,
            voice=config.api_voice,
            audio_format=config.api_format,
        )
    else:
        # Default to local
        logger.info("Using local TTS provider")
        return LocalTTS()
