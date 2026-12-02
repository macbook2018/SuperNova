"""Deployment settings safe to display on the channel onboarding screen."""

from fastapi import HTTPException

from app.billing.credentials import resolve_platform_api_key
from app.core.config import Settings


def missing_audio_fields(settings: Settings) -> list[str]:
    return [
        "SUPERNOVA_" + name.upper()
        for name in (
            "audio_transcription_base_url",
            "audio_transcription_model",
            "audio_transcription_credential_ref",
        )
        if not (getattr(settings, name) or "").strip()
    ]


def missing_audio_configuration(settings: Settings) -> list[str]:
    missing = missing_audio_fields(settings)
    credential_ref = (settings.audio_transcription_credential_ref or "").strip()
    if credential_ref:
        try:
            resolve_platform_api_key(
                credential_ref,
                credentials_json=settings.platform_credentials_json,
            )
        except HTTPException:
            missing.append("SUPERNOVA_PLATFORM_CREDENTIALS_JSON")
    return missing
