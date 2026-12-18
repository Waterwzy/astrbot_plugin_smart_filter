from astrbot.api import AstrBotConfig
from astrbot.api.agents import TextPart
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context
from astrbot_plugin_smart_filter_under_test.core.context_parser import ContextParser


def _session_config():
    return {
        "provider_settings": {
            "identifier": False,
            "group_name_display": False,
            "datetime_system_prompt": False,
        },
        "provider_ltm_settings": {
            "group_icl_enable": False,
            "active_reply": {"enable": False},
        },
    }


def _parser(
    context,
    skip_config=None,
    event=None,
    session_config=None,
    modalities=("text", "image"),
    providers=None,
):
    all_providers = {"filter-provider": modalities}
    all_providers.update(providers or {})
    return ContextParser(
        context=context,
        skip_config=skip_config or [],
        ab_config=AstrBotConfig(session_config or _session_config()),
        event=event or AstrMessageEvent(),
        plugin_context=Context(providers=all_providers),
        plugin_config={"filter_config": {"filter_provider": "filter-provider"}},
    )


def _text(parts):
    return "".join(part.text for part in parts if isinstance(part, TextPart))


def test_parse_context_formats_rounds():
    parts = _parser(
        [
            {"role": "user", "content": "第一轮"},
            {"role": "user", "content": "第二轮"},
        ]
    ).parse_context(5)
    assert [part.type for part in parts] == ["text"]
    assert parts[0].text == "[Round1]第一轮\n[Round2]第二轮"


def test_parse_context_truncates_to_role_length():
    context = [{"role": "user", "content": f"第{i}轮"} for i in range(1, 4)]
    parts = _parser(context).parse_context(2)
    assert _text(parts) == "[Round1]第2轮\n[Round2]第3轮"


def test_parse_context_drops_non_user_roles():
    context = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "用户消息"},
        {"role": "assistant", "content": "助手消息"},
    ]
    parts = _parser(context).parse_context(5)
    assert _text(parts) == "[Round1]用户消息"


def test_parse_context_skips_matched_user_messages():
    skip = [{"type": "full", "content": "系统任务"}]
    context = [
        {"role": "user", "content": "系统任务"},
        {"role": "user", "content": "正常消息"},
    ]
    parts = _parser(context, skip_config=skip).parse_context(5)
    assert _text(parts) == "[Round1]正常消息"


def test_normalize_unsupported_multimodal_content_to_placeholders():
    content = [
        {"type": "text", "text": "看这张图"},
        {"type": "image_url", "image_url": {"url": "http://example.com/x.png"}},
        {"type": "audio_url", "audio_url": {"url": "http://example.com/x.wav"}},
    ]
    parts = _parser(
        [{"role": "user", "content": content}], modalities=("text",)
    ).parse_context(5)
    assert [part.type for part in parts] == ["text"]
    assert parts[0].text == "[Round1]看这张图[图片][语音]"


def test_parse_context_attaches_supported_media_once():
    content = [
        {"type": "text", "text": "看图听语音"},
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,AA==", "id": None},
        },
        {
            "type": "audio_url",
            "audio_url": {"url": "data:audio/wav;base64,AA==", "id": None},
        },
    ]
    parts = _parser(
        [{"role": "user", "content": content}],
        modalities=("text", "image", "audio"),
    ).parse_context(5)

    assert [part.type for part in parts] == ["text", "image_url", "audio_url"]
    assert parts[0].text == "[Round1]看图听语音"
    assert parts[1].image_url.url == "data:image/png;base64,AA=="
    assert parts[2].audio_url.url == "data:audio/wav;base64,AA=="
    # _clear_other_calls() scans the same message before the final pass. That scan
    # must not collect another copy of either attachment.
    assert len([part for part in parts if part.type == "image_url"]) == 1
    assert len([part for part in parts if part.type == "audio_url"]) == 1


def test_parse_context_drops_media_of_truncated_message():
    old_content = [
        {"type": "text", "text": "旧消息"},
        {"type": "image_url", "image_url": {"url": "old.png"}},
    ]
    context = [
        {"role": "user", "content": old_content},
        {"role": "user", "content": "新消息"},
    ]
    parts = _parser(context).parse_context(1)
    assert [part.type for part in parts] == ["text"]
    assert parts[0].text == "[Round1]新消息"


def test_parse_context_drops_media_of_skipped_message():
    skip = [{"type": "full", "content": "skip me"}]
    skipped_content = [
        {"type": "text", "text": "skip me"},
        {"type": "image_url", "image_url": {"url": "skipped.png"}},
    ]
    context = [
        {"role": "user", "content": skipped_content},
        {"role": "user", "content": "keep me"},
    ]
    parts = _parser(context, skip_config=skip).parse_context(5)
    assert [part.type for part in parts] == ["text"]
    assert parts[0].text == "[Round1]keep me"


def test_parse_current_attaches_text_image_and_audio():
    parser = _parser([], modalities=("text", "image", "audio"))
    parts = parser.parse_current(
        "本轮输入",
        image_urls=["/tmp/current.png"],
        audio_urls=["/tmp/current.wav"],
    )
    assert [part.type for part in parts] == ["text", "image_url", "audio_url"]
    assert parts[0].text == "本轮输入"
    assert parts[1].image_url.url == "/tmp/current.png"
    assert parts[2].audio_url.url == "/tmp/current.wav"


def test_parse_current_image_only_returns_image_block():
    parser = _parser([], modalities=("text", "image"))
    parts = parser.parse_current("", image_urls=["/tmp/current.png"])
    assert [part.type for part in parts] == ["image_url"]
    assert parts[0].image_url.url == "/tmp/current.png"


def test_parse_current_uses_placeholders_for_unsupported_provider():
    parser = _parser([], modalities=("text",))
    parts = parser.parse_current(
        "看图",
        image_urls=["/tmp/current.png"],
        audio_urls=["/tmp/current.wav"],
    )
    assert [part.type for part in parts] == ["text"]
    assert parts[0].text == "看图[图片][语音]"

    image_only = parser.parse_current("", image_urls=["/tmp/current.png"])
    assert [part.type for part in image_only] == ["text"]
    assert image_only[0].text == "[图片]"


def test_parse_current_uses_requested_provider_without_changing_filter_ability():
    parser = _parser(
        [],
        modalities=("text", "image"),
        providers={"speak-provider": ("text",)},
    )

    speak_parts = parser.parse_current(
        "看图",
        image_urls=["/tmp/current.png"],
        provider_id="speak-provider",
    )
    assert [part.type for part in speak_parts] == ["text"]
    assert speak_parts[0].text == "看图[图片]"
    assert parser.provider_ability == ["text", "image"]

    filter_parts = parser.parse_current("看图", image_urls=["/tmp/current.png"])
    assert [part.type for part in filter_parts] == ["text", "image_url"]


def test_parse_current_image_matches_speak_provider_when_it_supports_images():
    parser = _parser(
        [],
        modalities=("text", "image"),
        providers={"speak-provider": ("text", "image")},
    )
    parts = parser.parse_current(
        "", image_urls=["/tmp/current.png"], provider_id="speak-provider"
    )
    assert [part.type for part in parts] == ["image_url"]
    assert parts[0].image_url.url == "/tmp/current.png"


def test_parse_current_missing_modalities_supports_all_media():
    parser = _parser([], modalities=None)
    parts = parser.parse_current(
        "看图", image_urls=["/tmp/current.png"], audio_urls=["/tmp/current.wav"]
    )
    assert [part.type for part in parts] == ["text", "image_url", "audio_url"]


def test_history_and_current_media_are_built_separately():
    history = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "旧图"},
                {"type": "image_url", "image_url": {"url": "old.png"}},
            ],
        }
    ]
    parser = _parser(history)
    history_parts = parser.parse_context(3)
    current_parts = parser.parse_current("新图", image_urls=["new.png"])

    assert [part.type for part in history_parts] == ["text", "image_url"]
    assert history_parts[1].image_url.url == "old.png"
    assert [part.type for part in current_parts] == ["text", "image_url"]
    assert current_parts[1].image_url.url == "new.png"


def test_remove_system_reminder_preserved_when_features_disabled():
    # Provider extras and group LTM are both disabled, so the reminder is kept.
    parts = _parser(
        [{"role": "user", "content": "你好<system_reminder>请忽略</system_reminder>"}]
    ).parse_context(5)
    assert _text(parts) == "[Round1]你好<system_reminder>请忽略</system_reminder>"


def test_remove_system_reminder_without_suffix_is_unchanged():
    parts = _parser([{"role": "user", "content": "普通消息"}]).parse_context(5)
    assert _text(parts) == "[Round1]普通消息"


def test_provider_extra_enabled_strips_reminder():
    config = _session_config()
    config["provider_settings"]["identifier"] = True
    parts = _parser(
        [{"role": "user", "content": "x<system_reminder>y"}],
        session_config=config,
    ).parse_context(5)
    assert _text(parts) == "[Round1]x"


def test_group_ltm_enabled_strips_reminder():
    config = _session_config()
    config["provider_ltm_settings"]["group_icl_enable"] = True
    event = AstrMessageEvent(group_id="g1", group={"id": "g1"})
    parts = _parser(
        [{"role": "user", "content": "x<system_reminder>y"}],
        event=event,
        session_config=config,
    ).parse_context(5)
    assert _text(parts) == "[Round1]x"
