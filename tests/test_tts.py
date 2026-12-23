from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cipereusz_premium.tts import TextToSpeech, length_scale


def make_tts(mode: str) -> TextToSpeech:
    return TextToSpeech(SimpleNamespace(
        voice_tts=mode, voice_tts_voice="pl-PL-MarekNeural", voice_tts_rate="+0%",
        voice_tts_local_voice="pl_PL-darkman-medium", voice_tts_model_dir="/tmp",
    ))


class TestTextToSpeech(unittest.IsolatedAsyncioTestCase):
    async def _engine_used(self, tts: TextToSpeech, *, broken: tuple[str, ...] = ()) -> str | None:
        def engine(name: str):
            async def save(_text: str, path: str) -> None:
                if name in broken:
                    await asyncio.sleep(30)
                Path(path).write_text(name)
            return save

        with mock.patch.object(tts.local, "save", engine("local")), mock.patch.object(tts, "_edge", engine("edge")), \
                mock.patch("cipereusz_premium.tts._EDGE_TIMEOUT", 0.05), mock.patch("cipereusz_premium.tts._LOCAL_TIMEOUT", 0.05):
            path = await tts.synthesize("elo")
        if path is None:
            return None
        self.addCleanup(Path(path).unlink)
        return Path(path).read_text()

    async def test_local_speaks_once_loaded_and_the_other_engine_is_a_backup(self) -> None:
        tts = make_tts("local")
        self.assertEqual(await self._engine_used(tts), "edge")
        tts.local._voice = object()
        self.assertEqual(await self._engine_used(tts), "local")
        self.assertEqual(await self._engine_used(tts, broken=("local",)), "edge")
        self.assertIsNone(await self._engine_used(tts, broken=("local", "edge")))

        edge = make_tts("edge")
        self.assertEqual(await self._engine_used(edge), "edge")
        self.assertEqual(await self._engine_used(edge, broken=("edge",)), "local")

    def test_rate_works_for_local_voice_too(self) -> None:
        self.assertAlmostEqual(length_scale("+25%"), 0.8)
        self.assertEqual((length_scale("+0%"), length_scale("szybko")), (1.0, 1.0))


if __name__ == "__main__":
    unittest.main()
