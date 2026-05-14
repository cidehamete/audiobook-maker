from dataclasses import dataclass
from typing import List


@dataclass
class Voice:
    id: str
    name: str
    description: str
    kokoro_voice: str
    lang_code: str


VOICES: List[Voice] = [
    Voice(
        id="af_bella",
        name="Bella",
        description="American female · warm, expressive",
        kokoro_voice="af_bella",
        lang_code="a",
    ),
    Voice(
        id="af_sky",
        name="Sky",
        description="American female · light, clear",
        kokoro_voice="af_sky",
        lang_code="a",
    ),
    Voice(
        id="am_puck",
        name="Puck",
        description="American male · natural, steady",
        kokoro_voice="am_puck",
        lang_code="a",
    ),
    Voice(
        id="am_michael",
        name="Michael",
        description="American male · warm, measured",
        kokoro_voice="am_michael",
        lang_code="a",
    ),
    Voice(
        id="am_onyx",
        name="Onyx",
        description="American male · deep, resonant",
        kokoro_voice="am_onyx",
        lang_code="a",
    ),
]

VOICE_SAMPLE_TEXT = "The evening light fell across the page, and she began to read."
VOICES_DIR = "voices/samples"
OUTPUT_DIR = "output"
LOCAL_PORT = 8080
