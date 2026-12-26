from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional

import edge_tts

from app.domain.repositories import ITtsService
from app.infrastructure.config import logger, settings

MAX_CACHE_FILES = 500
MAX_CACHE_BYTES = 50 * 1024 * 1024

AVAILABLE_VOICES: List[Dict[str, str]] = [
    {"id": "local-offline", "label": "Voz local sin conexión", "accent": "Español", "gender": "Variable", "provider": "Local"},
    {
        "id": "es-CO-SalomeNeural",
        "label": "Salomé — Español (Colombia · Femenina)",
        "accent": "Colombia",
        "gender": "Femenina",
        "provider": "Neural (Edge TTS)",
    },
    {
        "id": "gtts-es-co",
        "label": "Voz Colombia Estándar — Español (Colombia · Femenina)",
        "accent": "Colombia",
        "gender": "Femenina",
        "provider": "Google TTS",
    },
    {
        "id": "es-CO-GonzaloNeural",
        "label": "Gonzalo — Español (Colombia · Masculina)",
        "accent": "Colombia",
        "gender": "Masculina",
        "provider": "Neural (Edge TTS)",
    },
    {
        "id": "es-MX-DaliaNeural",
        "label": "Dalia — Español (México · Femenina)",
        "accent": "México",
        "gender": "Femenina",
        "provider": "Neural (Edge TTS)",
    },
    {
        "id": "es-ES-ElviraNeural",
        "label": "Elvira — Español (España · Femenina)",
        "accent": "España",
        "gender": "Femenina",
        "provider": "Neural (Edge TTS)",
    },
    {
        "id": "es-AR-ElenaNeural",
        "label": "Elena — Español (Argentina · Femenina)",
        "accent": "Argentina",
        "gender": "Femenina",
        "provider": "Neural (Edge TTS)",
    },
    {
        "id": "es-VE-PaolaNeural",
        "label": "Paola — Español (Venezuela · Femenina)",
        "accent": "Venezuela",
        "gender": "Femenina",
        "provider": "Neural (Edge TTS)",
    },
]

SPANISH_VOICE_TOKENS = (
    "es-co",
    "es_co",
    "es-mx",
    "es_mx",
    "es-es",
    "es_es",
    "es-419",
    "spanish",
    "español",
    "espanol",
    "sabina",
    "helena",
    "paloma",
    "salome",
    "raul",
    "pablo",
)


def _slugify_voice(voice_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", voice_id.strip()) or "default"


class HybridSpanishTtsService(ITtsService):
    """Síntesis con caché compartida y respaldo local."""

    def __init__(self, audio_dir: str = settings.AUDIO_DIR, voice: str = settings.TTS_VOICE) -> None:
        self._audio_dir = Path(audio_dir)
        self._audio_dir.mkdir(parents=True, exist_ok=True)
        self._voice = voice
        self._inflight: dict[str, asyncio.Task] = {}
        self._online_failures = 0
        self._circuit_until = 0.0
        self._half_open = False
        self._sapi_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tts-sapi")

    def _key(self, phrase: str, voice: Optional[str] = None) -> tuple[str, str, str]:
        selected = (voice or self._voice or settings.TTS_VOICE).strip()
        normalized = " ".join(phrase.split())
        rate = os.getenv("TTS_RATE", "+2%")
        digest = hashlib.sha256(f"{selected}|{rate}|{normalized}".encode()).hexdigest()[:16]
        return f"tts_{digest}_{_slugify_voice(selected)}", normalized, selected

    def get_cached_audio(self, phrase: str, voice: Optional[str] = None) -> Optional[str]:
        key, _, _ = self._key(phrase, voice)
        for ext in ("mp3", "wav"):
            path = self._audio_dir / f"{key}.{ext}"
            try:
                if path.stat().st_size > 0:
                    try:
                        os.utime(path, None)
                    except OSError:
                        pass
                    return path.name
            except OSError:
                pass
        return None

    async def synthesize_deposit_phrase(self, phrase: str, tx_hash: str = "", voice: Optional[str] = None,
                                        local_only: bool = False) -> Optional[str]:
        key, normalized, selected = self._key(phrase, voice)
        cached = self.get_cached_audio(normalized, selected)
        if cached:
            return cached
        private = local_only or selected == "local-offline" or os.getenv("TTS_LOCAL_ONLY", "").lower().strip() in ("1", "true", "yes", "on")
        # Privacy-sensitive requests must never join an online request in progress.
        flight_key = f"{key}:{private}"
        task = self._inflight.get(flight_key)
        if task is None:
            task = asyncio.create_task(self._generate(key, normalized, selected, private))
            self._inflight[flight_key] = task
            def finished(done: asyncio.Task) -> None:
                if self._inflight.get(flight_key) is done:
                    self._inflight.pop(flight_key, None)
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _attempt(self, key: str, ext: str, producer) -> Optional[str]:
        fd, name = tempfile.mkstemp(prefix=".tts_", suffix=f".{ext}", dir=self._audio_dir)
        os.close(fd)
        path = Path(name)
        try:
            await producer(path)
            if path.stat().st_size <= 0:
                return None
            target = self._audio_dir / f"{key}.{ext}"
            os.replace(path, target)
            self._evict_cache()
            return target.name if target.exists() else None
        except Exception as exc:
            logger.warning("Error de síntesis TTS: %s", exc)
            return None
        finally:
            path.unlink(missing_ok=True)

    def _evict_cache(self) -> None:
        entries = []
        for path in self._audio_dir.glob("tts_*"):
            try:
                stat = path.stat()
                if path.is_file():
                    entries.append((stat.st_mtime_ns, stat.st_size, path))
            except OSError:
                continue
        entries.sort(key=lambda item: item[0])
        total = sum(entry[1] for entry in entries)
        count = len(entries)
        for _, size, path in entries:
            if count <= MAX_CACHE_FILES and total <= MAX_CACHE_BYTES:
                break
            try:
                path.unlink()
                total -= size
                count -= 1
            except OSError:
                continue

    async def _generate(self, key: str, phrase: str, voice: str, private: bool) -> Optional[str]:
        now = time.monotonic()
        online = not private and now >= self._circuit_until and not self._half_open
        probing = online and self._circuit_until > 0
        if probing:
            self._half_open = True
        try:
            if online:
                async def edge(path: Path) -> None:
                    await asyncio.wait_for(edge_tts.Communicate(phrase, voice, rate=os.getenv("TTS_RATE", "+2%")).save(str(path)), settings.TTS_TIMEOUT_SECONDS)
                if voice != "gtts-es-co":
                    result = await self._attempt(key, "mp3", edge)
                    if result:
                        self._online_failures = 0
                        self._circuit_until = 0
                        return result
                async def google(path: Path) -> None:
                    # The worker owns its temporary file until it finishes, even after timeout.
                    def run() -> bytes:
                        fd, name = tempfile.mkstemp(prefix=".tts_worker_", suffix=".mp3", dir=self._audio_dir)
                        os.close(fd)
                        temp = Path(name)
                        try:
                            self._synthesize_gtts_blocking(phrase, temp)
                            return temp.read_bytes()
                        finally:
                            temp.unlink(missing_ok=True)
                    data = await asyncio.wait_for(asyncio.to_thread(run), max(settings.TTS_TIMEOUT_SECONDS, 6.0))
                    path.write_bytes(data)
                result = await self._attempt(key, "mp3", google)
                if result:
                    self._online_failures = 0
                    self._circuit_until = 0
                    return result
                self._online_failures += 1
                if self._online_failures >= 2:
                    self._circuit_until = time.monotonic() + 60
            return await self._offline(key, phrase)
        finally:
            if probing:
                self._half_open = False

    async def _offline(self, key: str, phrase: str) -> Optional[str]:
        piper = shutil.which("piper")
        model_path = os.getenv("PIPER_MODEL_PATH")
        models = ([Path(model_path)] if model_path else []) + list(Path("data/piper").glob("*.onnx"))
        model = next((p for p in models if p.is_file() and p.suffix == ".onnx"), None)
        async def command(args: list[str], path: Path, stdin: bytes | None = None) -> None:
            proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(proc.communicate(stdin), timeout=max(settings.TTS_TIMEOUT_SECONDS, 6.0))
            except BaseException:
                proc.kill()
                await proc.wait()
                raise
            if proc.returncode:
                raise RuntimeError(f"TTS process exited {proc.returncode}")
        if piper and model:
            async def run_piper(path: Path) -> None:
                await command([piper, "--model", str(model), "--output_file", str(path)], path, phrase.encode())
            result = await self._attempt(key, "wav", run_piper)
            if result:
                return result
        if sys.platform == "win32":
            async def sapi(path: Path) -> None:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(self._sapi_executor, self._synthesize_sapi5_blocking, phrase, path)
            result = await self._attempt(key, "wav", sapi)
            if result:
                return result
        espeak = shutil.which("espeak-ng") or shutil.which("espeak")
        if espeak:
            async def run_espeak(path: Path) -> None:
                await command([espeak, "-v", "es", "-w", str(path), phrase], path)
            return await self._attempt(key, "wav", run_espeak)
        return None

    async def prewarm_common_amounts(self, voice: Optional[str] = None) -> int:
        from app.domain.services import build_tts_phrase
        amounts = (1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 10000, 12000, 15000,
                   20000, 25000, 30000, 35000, 40000, 45000, 50000, 60000, 70000,
                   80000, 100000, 150000, 200000)
        semaphore = asyncio.Semaphore(2)
        async def warm(amount: int) -> int:
            async with semaphore:
                try:
                    return int(bool(await self.synthesize_deposit_phrase(build_tts_phrase(Decimal(amount)), voice=voice)))
                except Exception as exc:
                    logger.warning("No se pudo precalentar TTS: %s", exc)
                    return 0
        return sum(await asyncio.gather(*(warm(amount) for amount in amounts)))

    @staticmethod
    def _synthesize_gtts_blocking(phrase: str, target_mp3: Path) -> None:
        from gtts import gTTS

        tts = gTTS(text=phrase, lang="es", tld="com.co", slow=False)
        tts.save(str(target_mp3))

    @staticmethod
    def _synthesize_sapi5_blocking(phrase: str, target_wav: Path) -> bool:
        import pyttsx3

        engine = pyttsx3.init()
        engine.setProperty("rate", 155)
        engine.setProperty("volume", 1.0)

        voices = engine.getProperty("voices") or []
        chosen_voice = None

        # Priorizar voces femeninas en español (Sabina, Helena, Paloma, etc.)
        for voice in voices:
            voice_name = (getattr(voice, "name", "") or "").lower()
            voice_id = (getattr(voice, "id", "") or "").lower()
            languages = " ".join(str(lang).lower() for lang in (getattr(voice, "languages", None) or []))
            haystack = f"{voice_name} {voice_id} {languages}"
            if any(token in haystack for token in SPANISH_VOICE_TOKENS):
                chosen_voice = voice
                if any(fem in haystack for fem in ("sabina", "helena", "paloma", "salome", "female")):
                    break

        if chosen_voice is None:
            logger.warning(
                "Windows no tiene paquetes de voz SAPI5 en español instalados. "
                "Se omite SAPI5 para evitar pronunciación en inglés; el navegador usará síntesis local."
            )
            engine.stop()
            return False

        engine.setProperty("voice", chosen_voice.id)
        engine.save_to_file(phrase, str(target_wav))
        engine.runAndWait()
        engine.stop()
        return True
