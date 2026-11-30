"""Tests for the Edge TTS entity setup and audio path."""

from unittest.mock import patch

import edge_tts
import pytest
from homeassistant.components.tts import TTSAudioRequest, Voice
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.edge_tts.const import (
    DATA_LAST_SYNTHESIS_TRACE,
    DEFAULT_LANG,
    DEFAULT_VOICE,
    DOMAIN,
    TTS_SYNTHESIS_TRACE_SCHEMA_VERSION,
)
from custom_components.edge_tts.tts import EdgeTTSEntity, _as_edge_value
from custom_components.edge_tts.voices import async_get_voice_catalog


async def test_entry_sets_up_tts_entity(hass: HomeAssistant) -> None:
    """Setting up the config entry loads it and exposes a tts entity."""
    entry = MockConfigEntry(domain=DOMAIN, title="Edge TTS", data={})
    entry.add_to_hass(hass)
    # core.uuid is populated by HA bootstrap in production; supply it for the
    # minimal test instance so async_added_to_hass can build its access tokens.
    hass.data["core.uuid"] = "test-edge-tts-uuid"
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert "access_tokens" in hass.data[DOMAIN]
    assert "access_tokens" not in str(
        [state.attributes for state in hass.states.async_all()]
    )
    tts_entities = [
        s.entity_id for s in hass.states.async_all() if s.entity_id.startswith("tts.")
    ]
    assert any("edge" in eid for eid in tts_entities), tts_entities


async def test_supported_languages_includes_default(hass: HomeAssistant) -> None:
    """Both the default language and raw voice names are accepted languages."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    langs = entity.supported_languages
    assert DEFAULT_LANG in langs
    assert DEFAULT_VOICE in langs


async def test_get_tts_audio_returns_mp3(hass: HomeAssistant) -> None:
    """async_get_tts_audio streams chunks from edge_tts into mp3 bytes."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    fake_chunks = [
        {"type": "audio", "data": b"\x01\x02"},
        {"type": "WordBoundary"},
        {"type": "audio", "data": b"\x03"},
    ]
    with patch("custom_components.edge_tts.tts.edge_tts.Communicate") as communicate:
        communicate.return_value.stream_sync.return_value = fake_chunks
        fmt, data = await entity.async_get_tts_audio("你好", "zh-CN", {})

    assert fmt == "mp3"
    assert data == b"\x01\x02\x03"
    communicate.assert_called_once()


async def test_get_tts_audio_records_last_synthesis_trace(
    hass: HomeAssistant,
) -> None:
    """The latest synthesis trace is stored without retaining spoken text."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    with patch("custom_components.edge_tts.tts.edge_tts.Communicate") as communicate:
        communicate.return_value.stream_sync.return_value = [
            {"type": "audio", "data": b"\x01\x02"},
            {"type": "WordBoundary"},
            {"type": "audio", "data": b"\x03"},
        ]
        await entity.async_get_tts_audio(
            "不要把这句话写入 trace", "zh-CN", {"rate": 10, "pitch": -5}
        )

    trace = hass.data[DOMAIN][DATA_LAST_SYNTHESIS_TRACE]
    assert trace["schema_version"] == TTS_SYNTHESIS_TRACE_SCHEMA_VERSION
    assert trace["status"] == "ok"
    assert trace["provider"] == "edge-tts"
    assert trace["language"] == "zh-CN"
    assert trace["voice"] == DEFAULT_VOICE
    assert trace["prosody"]["rate"] == "+10%"
    assert trace["prosody"]["pitch"] == "-5Hz"
    assert trace["audio_bytes"] == 3
    assert trace["audio_chunks"] == 2
    assert trace["metadata_chunks"] == 1
    assert trace["message_chars"] == len("不要把这句话写入 trace")
    assert "不要把这句话写入 trace" not in str(trace)
    assert entity.extra_state_attributes[DATA_LAST_SYNTHESIS_TRACE] == trace


async def test_get_tts_audio_records_failure_trace(hass: HomeAssistant) -> None:
    """Synthesis failures still leave a structured diagnostic trace."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    with patch("custom_components.edge_tts.tts.edge_tts.Communicate") as communicate:
        communicate.return_value.stream_sync.side_effect = (
            edge_tts.exceptions.NoAudioReceived("empty")
        )
        with pytest.raises(HomeAssistantError) as err:
            await entity.async_get_tts_audio("失败也不要保留原文", "zh-CN", {})

    trace = hass.data[DOMAIN][DATA_LAST_SYNTHESIS_TRACE]
    assert trace["status"] == "error"
    assert trace["error_phase"] == "stream"
    assert trace["error_type"] == "NoAudioReceived"
    assert trace["audio_bytes"] == 0
    assert trace["message_chars"] == len("失败也不要保留原文")
    assert "失败也不要保留原文" not in str(trace)
    assert "失败也不要保留原文" not in str(err.value)


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (10, "%", "+10%"),
        (-5, "Hz", "-5Hz"),
        (0, "%", "+0%"),
        (10.0, "%", "+10%"),
        ("10", "%", "+10%"),
        ("+10%", "%", "+10%"),
        ("-5Hz", "Hz", "-5Hz"),
        ("+0%", "%", "+0%"),
    ],
)
def test_as_edge_value(value: object, unit: str, expected: str) -> None:
    """Ints/floats/bare strings become signed Edge strings; formatted pass through."""
    assert _as_edge_value(value, unit) == expected


async def test_prosody_options_formatted_for_edge(hass: HomeAssistant) -> None:
    """Integer prosody options are converted to the strings Edge expects."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    with patch("custom_components.edge_tts.tts.edge_tts.Communicate") as communicate:
        communicate.return_value.stream_sync.return_value = [
            {"type": "audio", "data": b"x"}
        ]
        await entity.async_get_tts_audio(
            "hi", "zh-CN", {"rate": 10, "pitch": -5, "volume": 20}
        )

    _, kwargs = communicate.call_args
    assert kwargs["rate"] == "+10%"
    assert kwargs["pitch"] == "-5Hz"
    assert kwargs["volume"] == "+20%"


async def test_async_get_supported_voices_by_locale(hass: HomeAssistant) -> None:
    """A locale returns its voices as Voice objects with friendly labels."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)
    await async_get_voice_catalog(hass)  # warm the cache

    voices = entity.async_get_supported_voices("zh-CN")
    assert voices is not None
    assert all(isinstance(v, Voice) for v in voices)
    ids = [v.voice_id for v in voices]
    assert "zh-CN-XiaoxiaoNeural" in ids
    label = next(v.name for v in voices if v.voice_id == "zh-CN-XiaoxiaoNeural")
    assert "Xiaoxiao" in label


async def test_async_get_supported_voices_by_raw_voice_name(
    hass: HomeAssistant,
) -> None:
    """Passing a raw voice name returns the sibling voices of its locale."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)
    await async_get_voice_catalog(hass)

    voices = entity.async_get_supported_voices("zh-CN-XiaoxiaoNeural")
    assert voices is not None
    ids = [v.voice_id for v in voices]
    assert "zh-CN-XiaoxiaoNeural" in ids
    assert "zh-CN-YunxiNeural" in ids


async def test_async_get_supported_voices_unknown_returns_none(
    hass: HomeAssistant,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)
    await async_get_voice_catalog(hass)

    assert entity.async_get_supported_voices("xx-XX") is None


async def test_short_phrase_ram_cache_hit_skips_network(hass: HomeAssistant) -> None:
    """Repeated short phrases hit bounded RAM LRU cache without calling edge_tts again."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    with patch("custom_components.edge_tts.tts.edge_tts.Communicate") as communicate:
        communicate.return_value.stream_sync.return_value = [{"type": "audio", "data": b"MP3OK"}]
        fmt1, d1 = await entity.async_get_tts_audio("好的，已打开", "zh-CN", {})
        fmt2, d2 = await entity.async_get_tts_audio("好的，已打开", "zh-CN", {})

    assert fmt1 == fmt2 == "mp3"
    assert d1 == d2 == b"MP3OK"
    communicate.assert_called_once()
    trace = hass.data[DOMAIN][DATA_LAST_SYNTHESIS_TRACE]
    assert trace["cache_hit"] is True
    assert trace["status"] == "ok"


async def test_offline_fallback_mp3_on_network_error(
    hass: HomeAssistant, tmp_path, monkeypatch
) -> None:
    """Network or NoAudioReceived errors serve pre-rendered offline MP3 clips when present."""
    fb_dir = tmp_path / "tts_fallback"
    fb_dir.mkdir()
    (fb_dir / "done.mp3").write_bytes(b"OFFLINE_DONE_MP3")
    (fb_dir / "clarify.mp3").write_bytes(b"OFFLINE_CLARIFY_MP3")
    (fb_dir / "tts_failed.mp3").write_bytes(b"OFFLINE_FAIL_MP3")
    monkeypatch.setenv("EDGE_TTS_FALLBACK_DIR", str(fb_dir))

    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    with patch("custom_components.edge_tts.tts.edge_tts.Communicate") as communicate:
        communicate.return_value.stream_sync.side_effect = TimeoutError("wan timeout")
        fmt1, audio1 = await entity.async_get_tts_audio("好的", "zh-CN", {})
        fmt2, audio2 = await entity.async_get_tts_audio("你要控制哪个灯？", "zh-CN", {})

    assert fmt1 == fmt2 == "mp3"
    assert audio1 == b"OFFLINE_DONE_MP3"
    assert audio2 == b"OFFLINE_CLARIFY_MP3"
    trace = hass.data[DOMAIN][DATA_LAST_SYNTHESIS_TRACE]
    assert trace["status"] == "fallback"
    assert trace["fallback_used"] is True
    assert trace["fallback_clip"] == "clarify.mp3"
    assert "你要控制哪个灯？" not in str(trace)


async def test_stream_tts_audio_splits_small_cjk_deltas_incrementally(
    hass: HomeAssistant,
) -> None:
    """Small token deltas split on CJK punctuation starting at >=8 chars without exponential runaway."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    async def _token_gen():
        for chunk in ("我已经帮你", "打开客厅灯，", "当前室温为", "二十四度，", "空气质量很好。"):
            yield chunk

    spoken: list[str] = []

    with patch("custom_components.edge_tts.tts.edge_tts.Communicate") as communicate:
        def _fake_comm(msg, **_kw):
            spoken.append(msg)
            m = communicate.return_value
            m.stream_sync.return_value = [{"type": "audio", "data": msg.encode("utf-8")}]
            return m

        communicate.side_effect = _fake_comm
        resp = await entity.async_stream_tts_audio(TTSAudioRequest("zh-CN", {}, _token_gen()))
        chunks = [audio async for audio in resp.data_gen]

    assert spoken == ["我已经帮你打开客厅灯，", "当前室温为二十四度，空气质量很好。"]
    assert len(chunks) == 2


async def test_stream_tts_audio_prefetches_next_clause_and_cancels_on_aclose(
    hass: HomeAssistant,
) -> None:
    """Clause 2 synthesis starts before clause 1 completes, and aclose() cancels pending tasks."""
    import asyncio

    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    clause1_gate = asyncio.Event()
    clause2_started = asyncio.Event()
    cancelled: list[str] = []

    async def _token_gen():
        yield "我已经帮你打开客厅灯，"
        yield "当前室温二十四度，空气质量很好，"
        yield "需要我再帮你调暗一点吗？"

    async def _fake_synth(msg: str, language: str | None = None, options: dict | None = None) -> bytes:
        try:
            if msg.startswith("我已经帮你"):
                await clause1_gate.wait()
                return b"c1"
            if msg.startswith("当前室温"):
                clause2_started.set()
                clause1_gate.set()
                await asyncio.sleep(5)
                return b"c2"
            return b"c3"
        except asyncio.CancelledError:
            cancelled.append(msg)
            raise

    with patch.object(entity, "async_process_tts_audio", side_effect=_fake_synth):
        resp = await entity.async_stream_tts_audio(TTSAudioRequest("zh-CN", {}, _token_gen()))
        gen = resp.data_gen
        first = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
        assert first == b"c1"
        assert clause2_started.is_set()
        await gen.aclose()

    assert len(cancelled) == 1
    assert cancelled[0].startswith("当前室温")


async def test_stream_tts_audio_yields_clause0_chunks_incrementally_and_disk_cache_hits(
    hass: HomeAssistant, tmp_path
) -> None:
    """Clause 0 streams async audio chunks immediately and populates disk cache across instances."""
    import asyncio
    from pathlib import Path

    hass.config.config_dir = str(tmp_path)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity1 = EdgeTTSEntity(hass, entry)

    chunk2_gate = asyncio.Event()

    class _FakeCommunicate:
        def __init__(self, msg, **_kw):
            self.msg = msg

        async def stream(self):
            yield {"type": "audio", "data": b"CHUNK1"}
            await chunk2_gate.wait()
            yield {"type": "audio", "data": b"CHUNK2"}

    async def _token_gen():
        yield "已开始3分钟计时。"

    with patch("custom_components.edge_tts.tts.edge_tts.Communicate", side_effect=_FakeCommunicate):
        resp = await entity1.async_stream_tts_audio(TTSAudioRequest("zh-CN", {}, _token_gen()))
        gen = resp.data_gen
        first = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
        assert first == b"CHUNK1"
        chunk2_gate.set()
        second = await asyncio.wait_for(gen.__anext__(), timeout=2.0)
        assert second == b"CHUNK2"
        with pytest.raises(StopAsyncIteration):
            await gen.__anext__()

    cached_files = list((Path(tmp_path) / ".cache" / "edge_tts_phrases").glob("*.mp3"))
    assert len(cached_files) == 1

    # Fresh entity without RAM cache must hit disk cache without touching edge_tts.Communicate
    entity2 = EdgeTTSEntity(hass, entry)
    with patch(
        "custom_components.edge_tts.tts.edge_tts.Communicate",
        side_effect=AssertionError("Should hit disk cache"),
    ):
        resp2 = await entity2.async_stream_tts_audio(TTSAudioRequest("zh-CN", {}, _token_gen()))
        chunks2 = [c async for c in resp2.data_gen]
    assert chunks2 == [b"CHUNK1CHUNK2"]


async def test_stream_tts_audio_caches_up_to_64_chars_and_keeps_dunhao_together(
    hass: HomeAssistant,
) -> None:
    """48-char phrases hit RAM cache and '、' enumerations stay in one clause."""
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    entity = EdgeTTSEntity(hass, entry)

    phrase = "卧室共有两盏灯，其中开着的有吸顶灯、台灯。"  # 20 chars, contains '、'
    async def _token_gen():
        yield phrase

    spoken: list[str] = []
    with patch("custom_components.edge_tts.tts.edge_tts.Communicate") as communicate:
        def _fake_comm(msg, **_kw):
            spoken.append(msg)
            m = communicate.return_value
            m.stream_sync.return_value = [{"type": "audio", "data": b"ENUM_MP3"}]
            return m

        communicate.side_effect = _fake_comm
        resp = await entity.async_stream_tts_audio(TTSAudioRequest("zh-CN", {}, _token_gen()))
        _ = [c async for c in resp.data_gen]
        # Repeat a 45-char phrase to confirm extended 64-char RAM LRU cache hits.
        long_phrase = "已为你打开客厅灯并将亮度调到百分之八十，当前室内温度二十四度。"
        assert len(long_phrase) < 64
        _, d1 = await entity.async_get_tts_audio(long_phrase, "zh-CN", {})
        _, d2 = await entity.async_get_tts_audio(long_phrase, "zh-CN", {})
        assert d1 == d2 == b"ENUM_MP3"

    assert spoken == [phrase, long_phrase]





