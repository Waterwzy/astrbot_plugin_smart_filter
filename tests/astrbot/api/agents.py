"""Minimal stand-ins for the ``astrbot.api.agents`` message types used by tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar


@dataclass
class TextPart:
    text: str = ""
    type: str = field(default="text", init=False)


@dataclass
class _MediaURL:
    url: str
    id: str | None = None
    tool_result_index: int | None = None


@dataclass
class ImageURLPart:
    image_url: _MediaURL | dict[str, Any]
    type: str = field(default="image_url", init=False)

    ImageURL: ClassVar[_MediaURL] = _MediaURL

    def __post_init__(self) -> None:
        if isinstance(self.image_url, dict):
            self.image_url = _MediaURL(**self.image_url)

    @classmethod
    def model_validate(cls, value: Any) -> "ImageURLPart":
        if isinstance(value, cls):
            return value
        return cls(image_url=value["image_url"])


@dataclass
class AudioURLPart:
    audio_url: _MediaURL | dict[str, Any]
    type: str = field(default="audio_url", init=False)

    AudioURL: ClassVar[_MediaURL] = _MediaURL

    def __post_init__(self) -> None:
        if isinstance(self.audio_url, dict):
            self.audio_url = _MediaURL(**self.audio_url)

    @classmethod
    def model_validate(cls, value: Any) -> "AudioURLPart":
        if isinstance(value, cls):
            return value
        return cls(audio_url=value["audio_url"])


@dataclass
class _MessageSegment:
    content: list[Any] = field(default_factory=list)


@dataclass
class UserMessageSegment(_MessageSegment):
    role: str = field(default="user", init=False)


@dataclass
class AssistantMessageSegment(_MessageSegment):
    role: str = field(default="assistant", init=False)


@dataclass
class SystemMessageSegment(_MessageSegment):
    role: str = field(default="system", init=False)


__all__ = [
    "AssistantMessageSegment",
    "AudioURLPart",
    "ImageURLPart",
    "SystemMessageSegment",
    "TextPart",
    "UserMessageSegment",
]
