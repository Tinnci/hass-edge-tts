"""The speech service."""

import asyncio
import contextlib
import datetime as dt
import hashlib
import inspect
import logging
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import aiohttp

from homeassistant.components.tts import (
    CONF_LANG,
    TextToSpeechEntity,
    TTSAudioRequest,
    TTSAudioResponse,
    TtsAudioType,
    Voice,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import ulid

import edge_tts

from .const import (
    CONF_PITCH,
    CONF_RATE,
    CONF_VOICE,
    CONF_VOLUME,
    DATA_LAST_SYNTHESIS_TRACE,
    DEFAULT_LANG,
    DEFAULT_PITCH,
    DEFAULT_RATE,
    DEFAULT_VOICE,
    DEFAULT_VOLUME,
    DOMAIN,
    SUPPORTED_VOICES,
    TTS_SYNTHESIS_TRACE_SCHEMA_VERSION,
)
from .voices import async_get_voice_catalog, cached_catalog, voice_label

_LOGGER = logging.getLogger(__name__)

# Locale -> a representative default voice, used when only a language is given.
SUPPORTED_LANGUAGES = {
    **dict(zip(SUPPORTED_VOICES.values(), SUPPORTED_VOICES.keys(), strict=True)),
    DEFAULT_LANG: DEFAULT_VOICE,
}

# Style options removed by Microsoft; warn if anyone still passes them.
_STYLE_OPTIONS = ("style", "styledegree", "role")
_LRU_CACHE_MAX_ENTRIES = 96
_LRU_CACHE_MAX_CHARS = 64
_DISK_CACHE_MAX_CHARS = 64
_DISK_CACHE_MAX_FILES = 96
_PREWARM_PHRASES: tuple[tuple[str, str], ...] = (
    ("好的，请稍候。", "zh-CN"),
    ("抱歉，我现在无法处理这个请求。", "zh-CN"),
    ("已返回主界面。", "zh-CN"),
    ("已清除全部对话历史。", "zh-CN"),
    ("Returned to home screen.", "en-US"),
    ("Cleared all conversation history.", "en-US"),
)
_DEFAULT_FALLBACK_DIR = "/config/tts_fallback"
_CLARIFY_HINTS = ("哪", "哪个", "哪一", "请确认", "确认", "还是", "which", "clarify", "specify")
_DONE_HINTS = ("好的", "已", "完成", "ok", "okay", "done", "turned", "set")


def _pick_fallback_clip_name(message: str) -> str:
    low = message.strip().lower()
    if any(tok in low for tok in _CLARIFY_HINTS) or "?" in low or "？" in low:
        return "clarify.mp3"
    if len(low) <= 18 and any(tok in low for tok in _DONE_HINTS):
        return "done.mp3"
    if any(tok in low for tok in _DONE_HINTS):
        return "confirmation.mp3"
    return "tts_failed.mp3"


def _load_offline_fallback_mp3(message: str) -> tuple[bytes, str] | None:
    raw_dir = os.environ.get("EDGE_TTS_FALLBACK_DIR", _DEFAULT_FALLBACK_DIR).strip()
    if not raw_dir:
        return None
    base_dir = Path(raw_dir)
    if not base_dir.is_dir():
        return None
    preferred = _pick_fallback_clip_name(message)
    for name in (preferred, "done.mp3", "confirmation.mp3", "tts_failed.mp3"):
        candidate = base_dir / name
        if candidate.is_file():
            try:
                data = candidate.read_bytes()
            except OSError:
                continue
            if data:
                return data, name
    return None


class _SynthesisError(HomeAssistantError):
    """Internal synthesis error that carries a structured diagnostic trace."""

    def __init__(self, message: str, trace: dict[str, Any]) -> None:
        super().__init__(message)
        self.trace = trace


def _as_edge_value(value: str | float, unit: str) -> str:
    """Coerce a prosody option to the signed string Edge expects.

    Accepts integers/floats (``10`` -> ``"+10%"``) as well as strings that are
    already formatted (``"+10%"``, ``"-5Hz"``) or are bare numbers (``"10"``).
    """
    if isinstance(value, str):
        text = value.strip().replace(" ", "+")
        if text.endswith(("%", "Hz", "st")):
            return text
        try:
            number = int(float(text))
        except ValueError:
            # Leave it to edge_tts to validate and raise a clear error.
            return value
    else:
        number = int(value)
    return f"{'+' if number >= 0 else '-'}{abs(number)}{unit}"


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Edge TTS entity from a config entry."""
    entity = EdgeTTSEntity(hass, config_entry)
    async_add_entities([entity])


class EdgeTTSEntity(TextToSpeechEntity):
    """The Edge TTS entity."""

    _attr_name = "Edge TTS"

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize Edge TTS entity."""
        self.hass = hass
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}-tts"

        self._attr_device_info = {
            "identifiers": {(DOMAIN, self._config_entry.entry_id)},
            "name": "Edge TTS Service",
            "manufacturer": "Edge TTS Community",
            "model": "Cloud TTS",
            "sw_version": edge_tts.__version__,
            "entry_type": DeviceEntryType.SERVICE,
        }
        self._attr_extra_state_attributes = {}
        self._phrase_cache: OrderedDict[tuple[str, str, str, str, str], bytes] = OrderedDict()
        self._cache_lock = threading.Lock()

    async def async_added_to_hass(self) -> None:
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        domain_data["tts_entity_id"] = self.entity_id
        domain_data.setdefault(
            "access_tokens",
            {
                "temp": ulid.ulid_hex(),
                "long": self.hass.data["core.uuid"],
            },
        )
        # Tokens are runtime authentication material for the legacy proxy and
        # must never be exposed as entity attributes or Recorder history.

        # Warm the voice catalogue so the voice picker is populated. Failures
        # degrade to the bundled snapshot inside async_get_voice_catalog.
        await async_get_voice_catalog(self.hass)
        cfg = getattr(self.hass, "config", None)
        path_fn = getattr(cfg, "path", None)
        can_prewarm = False
        if callable(path_fn) and hasattr(self.hass, "async_create_background_task"):
            with contextlib.suppress(OSError, TypeError):
                can_prewarm = "testing_config" not in Path(path_fn()).parts
        if can_prewarm:
            self.hass.async_create_background_task(
                self._async_prewarm_common_phrases(),
                name="edge_tts_prewarm_phrases",
            )

    async def _async_prewarm_common_phrases(self) -> None:
        """Warm disk/RAM cache for common ack & UI phrases without blocking startup."""
        await asyncio.sleep(5.0)
        for phrase, lang in _PREWARM_PHRASES:
            try:
                _l, _v, _p, _r, _vol, cache_key, _opt = self._resolve_options(
                    phrase, lang, {}
                )
                if self._read_ram_phrase_cache(cache_key) is not None:
                    continue
                await self.hass.async_add_executor_job(
                    self._process_tts_audio, phrase, lang, {}
                )
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Edge TTS phrase prewarm skipped (%s)", type(err).__name__)

    @property
    def default_language(self) -> str:
        """Return the default language from options."""
        return self._config_entry.options.get(CONF_LANG, DEFAULT_LANG)

    @property
    def supported_languages(self) -> list[str]:
        """Return supported languages: locales plus raw voice names."""
        catalog = cached_catalog(self.hass)
        locales = sorted({entry["locale"] for entry in catalog})
        names = sorted(entry["short_name"] for entry in catalog)
        return [*locales, *names]

    @property
    def supported_options(self) -> list[str]:
        """Return a list of supported per-request options."""
        return [CONF_VOICE, CONF_PITCH, CONF_RATE, CONF_VOLUME]

    @callback
    def async_get_supported_voices(self, language: str) -> list[Voice] | None:
        """Return the voices selectable for a language in the HA UI."""
        catalog = cached_catalog(self.hass)
        matches = [entry for entry in catalog if entry["locale"] == language]
        if not matches:
            # ``language`` may itself be a raw voice name; offer its siblings.
            selected = next((e for e in catalog if e["short_name"] == language), None)
            if selected is not None:
                matches = [e for e in catalog if e["locale"] == selected["locale"]]
        if not matches:
            return None
        matches.sort(key=lambda entry: entry["short_name"])
        return [Voice(entry["short_name"], voice_label(entry)) for entry in matches]

    async def async_get_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> TtsAudioType:
        return "mp3", await self.async_process_tts_audio(message, language, options)

    async def async_process_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> bytes | None:
        try:
            audio, trace = await self.hass.async_add_executor_job(
                self._process_tts_audio,
                message,
                language,
                options,
            )
        except _SynthesisError as err:
            self._record_synthesis_trace(err.trace)
            raise
        self._record_synthesis_trace(trace)
        return audio

    def _resolve_options(
        self, message: str, language: str, options: dict[str, Any]
    ) -> tuple[str, str, str, str, str, tuple[str, str, str, str, str] | None, dict[str, Any]]:
        opt = {CONF_LANG: language}
        if language in SUPPORTED_VOICES:
            opt[CONF_LANG] = SUPPORTED_VOICES[language]
            opt[CONF_VOICE] = language
        opt = {**self._config_entry.options, **opt, **(options or {})}

        lang = opt.get(CONF_LANG) or language or DEFAULT_LANG
        voice = opt.get(CONF_VOICE) or SUPPORTED_LANGUAGES.get(lang) or DEFAULT_VOICE
        pitch = _as_edge_value(opt.get(CONF_PITCH, DEFAULT_PITCH), "Hz")
        rate = _as_edge_value(opt.get(CONF_RATE, DEFAULT_RATE), "%")
        volume = _as_edge_value(opt.get(CONF_VOLUME, DEFAULT_VOLUME), "%")

        for field in _STYLE_OPTIONS:
            if field in opt:
                _LOGGER.warning(
                    "Edge TTS options style/styledegree/role are no longer supported, "
                    "please remove them from your automation or script. "
                    "See: https://github.com/hasscc/hass-edge-tts/issues/8"
                )
                break

        cache_key: tuple[str, str, str, str, str] | None = None
        if 0 < len(message) <= _LRU_CACHE_MAX_CHARS:
            digest = hashlib.sha256(message.encode("utf-8")).hexdigest()[:16]
            cache_key = (voice, pitch, rate, volume, digest)
        return lang, voice, pitch, rate, volume, cache_key, opt

    def _disk_cache_dir(self) -> Path | None:
        cfg = getattr(self.hass, "config", None)
        path_fn = getattr(cfg, "path", None)
        if not callable(path_fn):
            return None
        try:
            root = Path(path_fn())
            if "testing_config" in root.parts:
                return None
            cache_dir = Path(path_fn(".cache", "edge_tts_phrases"))
            cache_dir.mkdir(parents=True, exist_ok=True)
            return cache_dir
        except (OSError, TypeError):
            return None

    def _disk_cache_file(self, cache_key: tuple[str, str, str, str, str]) -> Path | None:
        cache_dir = self._disk_cache_dir()
        if cache_dir is None:
            return None
        name = hashlib.sha256("|".join(cache_key).encode("utf-8")).hexdigest()[:24] + ".mp3"
        return cache_dir / name

    def _read_ram_phrase_cache(
        self, cache_key: tuple[str, str, str, str, str] | None
    ) -> bytes | None:
        if cache_key is None:
            return None
        with self._cache_lock:
            cached = self._phrase_cache.get(cache_key)
            if cached is not None:
                self._phrase_cache.move_to_end(cache_key)
                return cached
        return None

    def _store_ram_phrase_cache(
        self, cache_key: tuple[str, str, str, str, str] | None, mp3: bytes
    ) -> None:
        if cache_key is None or not mp3:
            return
        with self._cache_lock:
            self._phrase_cache[cache_key] = mp3
            self._phrase_cache.move_to_end(cache_key)
            while len(self._phrase_cache) > _LRU_CACHE_MAX_ENTRIES:
                self._phrase_cache.popitem(last=False)

    def _read_disk_phrase_cache(
        self, cache_key: tuple[str, str, str, str, str] | None
    ) -> bytes | None:
        if cache_key is None:
            return None
        disk_file = self._disk_cache_file(cache_key)
        if disk_file is not None and disk_file.is_file():
            try:
                data = disk_file.read_bytes()
            except OSError:
                data = b""
            if data:
                return data
        return None

    def _write_disk_phrase_cache(
        self,
        cache_key: tuple[str, str, str, str, str] | None,
        message: str,
        mp3: bytes,
    ) -> None:
        if cache_key is None or not mp3 or len(message) > _DISK_CACHE_MAX_CHARS:
            return
        disk_file = self._disk_cache_file(cache_key)
        if disk_file is None:
            return
        try:
            if not disk_file.exists():
                disk_file.write_bytes(mp3)
            files = sorted(
                disk_file.parent.glob("*.mp3"),
                key=lambda p: p.stat().st_mtime,
            )
            for stale in files[:-_DISK_CACHE_MAX_FILES]:
                with contextlib.suppress(OSError):
                    stale.unlink()
        except OSError:
            pass

    def _read_phrase_cache(
        self, cache_key: tuple[str, str, str, str, str] | None
    ) -> tuple[bytes, str] | None:
        if cached := self._read_ram_phrase_cache(cache_key):
            return cached, "ram"
        if data := self._read_disk_phrase_cache(cache_key):
            self._store_ram_phrase_cache(cache_key, data)
            return data, "disk"
        return None

    def _store_phrase_cache(
        self,
        cache_key: tuple[str, str, str, str, str] | None,
        message: str,
        mp3: bytes,
    ) -> None:
        self._store_ram_phrase_cache(cache_key, mp3)
        self._write_disk_phrase_cache(cache_key, message, mp3)

    def _process_tts_audio(
        self,
        message: str,
        language: str,
        options: dict[str, Any],
        communicate_instance: Any = None,
    ) -> tuple[bytes | None, dict[str, Any]]:
        lang, voice, pitch, rate, volume, cache_key, opt = self._resolve_options(
            message, language, options
        )

        start_time = time.perf_counter()
        if hit := self._read_phrase_cache(cache_key):
            cached, tier = hit
            trace = _synthesis_trace(
                status="ok",
                started_at=start_time,
                message=message,
                language=lang,
                requested_language=language,
                voice=voice,
                pitch=pitch,
                rate=rate,
                volume=volume,
                audio_bytes=len(cached),
                audio_chunks=1,
                metadata_chunks=0,
                cache_hit=True,
            )
            _LOGGER.info(
                "Edge TTS %s cache hit voice=%s chars=%d bytes=%d elapsed_ms=%.0f",
                tier,
                voice,
                len(message),
                len(cached),
                trace["elapsed_ms"],
            )
            return cached, trace

        _LOGGER.debug(
            "%s synthesis request: message_chars=%d options=%s",
            self.name,
            len(message),
            opt,
        )
        mp3 = b""
        audio_chunks = 0
        metadata_chunks = 0
        tts = (
            communicate_instance
            if communicate_instance is not None
            else edge_tts.Communicate(
                message,
                voice=voice,
                pitch=pitch,
                rate=rate,
                volume=volume,
            )
        )
        try:
            for chunk in tts.stream_sync():
                if chunk["type"] == "audio":
                    mp3 += chunk["data"]
                    audio_chunks += 1
                else:
                    metadata_chunks += 1
                    _LOGGER.debug("Edge TTS metadata: %s", chunk)
        except (
            edge_tts.exceptions.NoAudioReceived,
            aiohttp.ClientError,
            TimeoutError,
            OSError,
        ) as exc:
            fallback = _load_offline_fallback_mp3(message)
            if fallback is not None:
                fb_bytes, fb_name = fallback
                trace = _synthesis_trace(
                    status="fallback",
                    started_at=start_time,
                    message=message,
                    language=lang,
                    requested_language=language,
                    voice=voice,
                    pitch=pitch,
                    rate=rate,
                    volume=volume,
                    audio_bytes=len(fb_bytes),
                    audio_chunks=1,
                    metadata_chunks=metadata_chunks,
                    error_type=type(exc).__name__,
                    error_phase="stream",
                    fallback_used=True,
                    fallback_clip=fb_name,
                )
                _LOGGER.warning(
                    "Edge TTS failed (%s) for text length %d; serving offline fallback clip=%s bytes=%d",
                    type(exc).__name__,
                    len(message),
                    fb_name,
                    len(fb_bytes),
                )
                return fb_bytes, trace
            trace = _synthesis_trace(
                status="error",
                started_at=start_time,
                message=message,
                language=lang,
                requested_language=language,
                voice=voice,
                pitch=pitch,
                rate=rate,
                volume=volume,
                audio_bytes=len(mp3),
                audio_chunks=audio_chunks,
                metadata_chunks=metadata_chunks,
                error_type=type(exc).__name__,
                error_phase="stream",
            )
            _LOGGER.warning("No audio received for text length %d (%s)", len(message), type(exc).__name__)
            raise _SynthesisError(
                f"{self.name}: No audio received",
                trace,
            ) from exc

        if cache_key is not None and mp3:
            self._store_phrase_cache(cache_key, message, mp3)

        end_time = time.perf_counter()
        elapsed_time = (end_time - start_time) * 1000
        _LOGGER.info(
            "Edge TTS synthesized voice=%s chars=%d bytes=%d elapsed_ms=%.0f",
            voice,
            len(message),
            len(mp3),
            elapsed_time,
        )
        _LOGGER.debug("load tts elapsed_time: %sms", elapsed_time)
        trace = _synthesis_trace(
            status="ok",
            started_at=start_time,
            message=message,
            language=lang,
            requested_language=language,
            voice=voice,
            pitch=pitch,
            rate=rate,
            volume=volume,
            audio_bytes=len(mp3),
            audio_chunks=audio_chunks,
            metadata_chunks=metadata_chunks,
        )
        return mp3, trace

    def _record_synthesis_trace(self, trace: dict[str, Any]) -> None:
        """Publish the latest synthesis trace to entity attributes and hass data."""
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        domain_data[DATA_LAST_SYNTHESIS_TRACE] = dict(trace)
        self._attr_extra_state_attributes[DATA_LAST_SYNTHESIS_TRACE] = dict(trace)
        if self.entity_id:
            with contextlib.suppress(RuntimeError):
                self.async_write_ha_state()

    async def async_stream_tts_audio(
        self, request: TTSAudioRequest
    ) -> TTSAudioResponse:
        return TTSAudioResponse("mp3", self._process_tts_stream(request))

    async def _async_iter_clause_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> AsyncGenerator[bytes]:
        """Yield first-clause audio chunks incrementally when async stream() is available."""
        if "async_process_tts_audio" in self.__dict__:
            audio = await self.async_process_tts_audio(message, language, options)
            if audio:
                yield audio
            return

        lang, voice, pitch, rate, volume, cache_key, _opt = self._resolve_options(
            message, language, options
        )
        start_time = time.perf_counter()
        hit: tuple[bytes, str] | None = None
        if ram_cached := self._read_ram_phrase_cache(cache_key):
            hit = (ram_cached, "ram")
        elif cache_key is not None:
            if disk_cached := await self.hass.async_add_executor_job(
                self._read_disk_phrase_cache, cache_key
            ):
                self._store_ram_phrase_cache(cache_key, disk_cached)
                hit = (disk_cached, "disk")
        if hit is not None:
            cached, tier = hit
            trace = _synthesis_trace(
                status="ok",
                started_at=start_time,
                message=message,
                language=lang,
                requested_language=language,
                voice=voice,
                pitch=pitch,
                rate=rate,
                volume=volume,
                audio_bytes=len(cached),
                audio_chunks=1,
                metadata_chunks=0,
                cache_hit=True,
            )
            _LOGGER.info(
                "Edge TTS %s cache hit voice=%s chars=%d bytes=%d elapsed_ms=%.0f",
                tier,
                voice,
                len(message),
                len(cached),
                trace["elapsed_ms"],
            )
            self._record_synthesis_trace(trace)
            yield cached
            return

        tts = edge_tts.Communicate(
            message,
            voice=voice,
            pitch=pitch,
            rate=rate,
            volume=volume,
        )
        stream_fn = getattr(tts, "stream", None)
        if not inspect.isasyncgenfunction(stream_fn):
            try:
                audio, trace = await self.hass.async_add_executor_job(
                    self._process_tts_audio,
                    message,
                    language,
                    options,
                    tts,
                )
            except _SynthesisError as err:
                self._record_synthesis_trace(err.trace)
                raise
            self._record_synthesis_trace(trace)
            if audio:
                yield audio
            return

        chunks: list[bytes] = []
        audio_chunks = 0
        metadata_chunks = 0
        try:
            async for chunk in stream_fn():
                if chunk.get("type") == "audio":
                    data = chunk["data"]
                    if data:
                        chunks.append(data)
                        audio_chunks += 1
                        yield data
                else:
                    metadata_chunks += 1
        except (
            edge_tts.exceptions.NoAudioReceived,
            aiohttp.ClientError,
            TimeoutError,
            OSError,
        ) as exc:
            if not chunks:
                fallback = await self.hass.async_add_executor_job(
                    _load_offline_fallback_mp3, message
                )
                if fallback is not None:
                    fb_bytes, fb_name = fallback
                    trace = _synthesis_trace(
                        status="fallback",
                        started_at=start_time,
                        message=message,
                        language=lang,
                        requested_language=language,
                        voice=voice,
                        pitch=pitch,
                        rate=rate,
                        volume=volume,
                        audio_bytes=len(fb_bytes),
                        audio_chunks=1,
                        metadata_chunks=metadata_chunks,
                        error_type=type(exc).__name__,
                        error_phase="stream",
                        fallback_used=True,
                        fallback_clip=fb_name,
                    )
                    self._record_synthesis_trace(trace)
                    yield fb_bytes
                    return
            total_bytes = sum(len(c) for c in chunks)
            trace = _synthesis_trace(
                status="error",
                started_at=start_time,
                message=message,
                language=lang,
                requested_language=language,
                voice=voice,
                pitch=pitch,
                rate=rate,
                volume=volume,
                audio_bytes=total_bytes,
                audio_chunks=audio_chunks,
                metadata_chunks=metadata_chunks,
                error_type=type(exc).__name__,
                error_phase="stream",
            )
            self._record_synthesis_trace(trace)
            raise _SynthesisError(f"{self.name}: No audio received", trace) from exc

        mp3 = b"".join(chunks)
        if mp3 and cache_key is not None:
            self._store_ram_phrase_cache(cache_key, mp3)
            if len(message) <= _DISK_CACHE_MAX_CHARS:
                await self.hass.async_add_executor_job(
                    self._write_disk_phrase_cache, cache_key, message, mp3
                )
        trace = _synthesis_trace(
            status="ok",
            started_at=start_time,
            message=message,
            language=lang,
            requested_language=language,
            voice=voice,
            pitch=pitch,
            rate=rate,
            volume=volume,
            audio_bytes=len(mp3),
            audio_chunks=audio_chunks,
            metadata_chunks=metadata_chunks,
        )
        _LOGGER.info(
            "Edge TTS streamed voice=%s chars=%d chunks=%d bytes=%d elapsed_ms=%.0f",
            voice,
            len(message),
            audio_chunks,
            len(mp3),
            trace["elapsed_ms"],
        )
        self._record_synthesis_trace(trace)

    async def _process_tts_stream(
        self, request: TTSAudioRequest
    ) -> AsyncGenerator[bytes]:
        """Stream Clause 0 chunks incrementally while prefetching subsequent clauses 1 ahead."""
        _LOGGER.debug("Starting TTS Stream with options: %s", request.options)
        separators = [
            "\n",
            "。",
            ". ",
            "，",
            ", ",
            "；",
            "; ",
            "！",
            "! ",
            "？",
            "? ",
        ]
        # Up to 1 prefetched task queued + 1 active clause streamed (2 in flight total).
        queue: asyncio.Queue[tuple[str, Any] | object] = asyncio.Queue(maxsize=1)
        active_tasks: deque[asyncio.Task[bytes | None]] = deque()
        sentinel = object()

        async def _produce() -> None:
            buffer = ""
            clause_mins = (11, 24, 48)
            clause_idx = 0
            enqueued_clauses = 0

            async def _enqueue(msg: str) -> None:
                nonlocal enqueued_clauses
                if enqueued_clauses == 0:
                    enqueued_clauses += 1
                    await queue.put(("stream", msg))
                    return
                enqueued_clauses += 1
                task = asyncio.create_task(
                    self.async_process_tts_audio(
                        msg, request.language, request.options
                    )
                )
                active_tasks.append(task)
                await queue.put(("task", task))

            try:
                async for message in request.message_gen:
                    _LOGGER.debug("Streaming tts chunk: message_chars=%d", len(message))
                    min_len = clause_mins[min(clause_idx, len(clause_mins) - 1)]
                    for char in message:
                        buffer += char
                        msg = buffer.strip()
                        if len(msg) < min_len:
                            continue
                        if char in separators or buffer[-2:] in separators:
                            buffer = ""
                            clause_idx += 1
                            min_len = clause_mins[min(clause_idx, len(clause_mins) - 1)]
                            await _enqueue(msg)
                if msg := buffer.strip():
                    await _enqueue(msg)
            finally:
                await queue.put(sentinel)

        producer = asyncio.create_task(_produce())
        try:
            while True:
                item = await queue.get()
                if item is sentinel:
                    break
                kind, payload = item
                if kind == "stream":
                    async for audio_chunk in self._async_iter_clause_audio(
                        payload, request.language, request.options
                    ):
                        yield audio_chunk
                    continue
                task = payload
                assert isinstance(task, asyncio.Task)
                try:
                    audio = await task
                    if audio:
                        yield audio
                finally:
                    with contextlib.suppress(ValueError):
                        active_tasks.remove(task)
            await producer
        finally:
            if not producer.done():
                producer.cancel()
            for task in list(active_tasks):
                if not task.done():
                    task.cancel()
            to_await: list[asyncio.Future[Any]] = [producer, *active_tasks]
            if to_await:
                await asyncio.gather(*to_await, return_exceptions=True)


def _synthesis_trace(  # noqa: PLR0913 - trace fields mirror the public diagnostic schema.
    *,
    status: str,
    started_at: float,
    message: str,
    language: str,
    requested_language: str,
    voice: str,
    pitch: str,
    rate: str,
    volume: str,
    audio_bytes: int,
    audio_chunks: int,
    metadata_chunks: int,
    error_type: str = "",
    error_phase: str = "",
    cache_hit: bool = False,
    fallback_used: bool = False,
    fallback_clip: str = "",
) -> dict[str, Any]:
    """Return a bounded TTS synthesis trace without retaining spoken text."""
    elapsed_ms = round((time.perf_counter() - started_at) * 1000)
    trace: dict[str, Any] = {
        "schema_version": TTS_SYNTHESIS_TRACE_SCHEMA_VERSION,
        "generated_at": dt.datetime.now(tz=dt.UTC).isoformat(),
        "status": status,
        "provider": "edge-tts",
        "requested_language": requested_language,
        "language": language,
        "voice": voice,
        "prosody": {
            "pitch": pitch,
            "rate": rate,
            "volume": volume,
        },
        "message_chars": len(message),
        "audio_format": "mp3",
        "audio_bytes": audio_bytes,
        "audio_chunks": audio_chunks,
        "metadata_chunks": metadata_chunks,
        "elapsed_ms": elapsed_ms,
        "cache_hit": cache_hit,
        "fallback_used": fallback_used,
    }
    if error_type:
        trace["error_type"] = error_type
    if error_phase:
        trace["error_phase"] = error_phase
    if fallback_clip:
        trace["fallback_clip"] = fallback_clip
    return trace
