import asyncio
import os
from pathlib import Path

from app.infrastructure import tts_service as tts


def run(coro):
    return asyncio.run(coro)


def test_cache_and_legacy_signature(tmp_path, monkeypatch):
    service = tts.HybridSpanishTtsService(str(tmp_path))
    calls = []
    class Edge:
        def __init__(self, phrase, voice, rate):
            calls.append((phrase, voice, rate))
        async def save(self, path):
            Path(path).write_bytes(b'audio')
    monkeypatch.setattr(tts.edge_tts, 'Communicate', Edge)
    first = run(service.synthesize_deposit_phrase('  hola   mundo ', 'transaction', 'voice'))
    assert first == service.get_cached_audio('hola mundo', 'voice')
    assert run(service.synthesize_deposit_phrase('hola mundo', 'another', 'voice')) == first
    assert calls == [('hola mundo', 'voice', '+2%')]
    assert first.startswith('tts_')


def test_coalesces_concurrent_requests(tmp_path, monkeypatch):
    service = tts.HybridSpanishTtsService(str(tmp_path))
    calls = []
    class Edge:
        def __init__(self, *args, **kwargs):
            calls.append(1)
        async def save(self, path):
            await asyncio.sleep(.02)
            Path(path).write_bytes(b'audio')
    monkeypatch.setattr(tts.edge_tts, 'Communicate', Edge)
    async def exercise():
        return await asyncio.gather(service.synthesize_deposit_phrase('hola'), service.synthesize_deposit_phrase('hola'))
    a, b = run(exercise())
    assert a == b and len(calls) == 1
    assert not service._inflight


def test_breaker_and_cooldown(tmp_path, monkeypatch):
    service = tts.HybridSpanishTtsService(str(tmp_path))
    now = [100.0]
    calls = []
    monkeypatch.setattr(tts.time, 'monotonic', lambda: now[0])
    class Edge:
        def __init__(self, *args, **kwargs):
            calls.append(1)
        async def save(self, path):
            raise RuntimeError('offline')
    monkeypatch.setattr(tts.edge_tts, 'Communicate', Edge)
    def fail(*args):
        raise RuntimeError('offline')
    monkeypatch.setattr(service, '_synthesize_gtts_blocking', fail)
    async def offline(*args):
        return None
    monkeypatch.setattr(service, '_offline', offline)
    async def exercise():
        for n in range(3):
            await service.synthesize_deposit_phrase(str(n))
        assert len(calls) == 2
        now[0] += 61
        await service.synthesize_deposit_phrase('retry')
        assert len(calls) == 3
    run(exercise())


def test_private_modes(tmp_path, monkeypatch):
    service = tts.HybridSpanishTtsService(str(tmp_path))
    monkeypatch.setattr(tts.edge_tts, 'Communicate', lambda *a, **k: (_ for _ in ()).throw(AssertionError('online')))
    async def offline(*args):
        return None
    monkeypatch.setattr(service, '_offline', offline)
    async def exercise():
        await service.synthesize_deposit_phrase('one', local_only=True)
        await service.synthesize_deposit_phrase('two', voice='local-offline')
        monkeypatch.setenv('TTS_LOCAL_ONLY', 'yes')
        await service.synthesize_deposit_phrase('three')
    run(exercise())


def test_atomic_failure_and_success(tmp_path):
    service = tts.HybridSpanishTtsService(str(tmp_path))
    async def exercise():
        async def fail(path):
            path.write_bytes(b'partial')
            raise ValueError('failed')
        assert await service._attempt('tts_key', 'mp3', fail) is None
        assert not list(tmp_path.iterdir())
        async def success(path):
            path.write_bytes(b'complete')
            assert not (tmp_path / 'tts_key.mp3').exists()
        assert await service._attempt('tts_key', 'mp3', success) == 'tts_key.mp3'
    run(exercise())
    assert [p.name for p in tmp_path.iterdir()] == ['tts_key.mp3']


def test_lru_limits(tmp_path, monkeypatch):
    service = tts.HybridSpanishTtsService(str(tmp_path))
    monkeypatch.setattr(tts, 'MAX_CACHE_FILES', 2)
    monkeypatch.setattr(tts, 'MAX_CACHE_BYTES', 5)
    for i in range(3):
        path = tmp_path / f'tts_{i}.wav'
        path.write_bytes(b'abc')
        os.utime(path, (i + 1, i + 1))
    service._evict_cache()
    assert [p.name for p in tmp_path.iterdir()] == ['tts_2.wav']


def test_prewarm_tolerates_failures_and_limits_concurrency(tmp_path, monkeypatch):
    service = tts.HybridSpanishTtsService(str(tmp_path))
    active = 0
    maximum = 0
    calls = []
    async def synth(phrase, tx_hash='', voice=None, local_only=False):
        nonlocal active, maximum
        calls.append((phrase, voice))
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0)
        active -= 1
        if len(calls) % 3 == 0:
            raise RuntimeError('offline')
        return 'cached.wav'
    monkeypatch.setattr(service, 'synthesize_deposit_phrase', synth)
    result = run(service.prewarm_common_amounts('voice'))
    assert len(calls) == 24 and 0 < result < 24
    assert maximum <= 2 and all(voice == 'voice' for _, voice in calls)
