import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from PIL import Image

    from cipereusz_premium.gallery import Gallery
    from cipereusz_premium.memes import (
        ANIMATIONS, EFFECTS, FONTS, MEME_MAX_BYTES, check_image, clean_meme_text, parse_meme_line, render_meme, thumbnail,
    )
    from cipereusz_premium.memory import MemoryStore
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")


def picture(color: str = "red", size: tuple[int, int] = (191, 156)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


def gif(frames: int = 5, size: tuple[int, int] = (120, 90)) -> bytes:
    images = [Image.new("RGB", size, (index * 3 % 256, 0, 0)) for index in range(frames)]
    buffer = io.BytesIO()
    images[0].save(buffer, "GIF", save_all=True, append_images=images[1:], duration=70, loop=0)
    return buffer.getvalue()


def length_ms(data: bytes) -> int:
    image = Image.open(io.BytesIO(data))
    total = 0
    for index in range(image.n_frames):
        image.seek(index)
        total += image.info["duration"]
    return total


class TestRender(unittest.TestCase):
    def test_text_above_picture_in_every_font(self) -> None:
        for font in FONTS:
            with self.subTest(font=font):
                data, name = render_meme(picture(), "o żesz kurwa ja pierdolę", font)
                meme = Image.open(io.BytesIO(data)).convert("RGB")
                self.assertEqual(name, "mem.jpg")
                self.assertGreater(min(meme.getpixel((2, 2))), 240)
                bottom = meme.getpixel((meme.width // 2, meme.height - 5))
                self.assertTrue(bottom[0] > 200 and bottom[1] < 60)

    def test_animations_and_gifs_stay_moving(self) -> None:
        for animation in ANIMATIONS[1:]:
            with self.subTest(animation=animation):
                gradient = io.BytesIO()
                Image.linear_gradient("L").convert("RGB").rotate(30, fillcolor="red").save(gradient, "PNG")
                data, name = render_meme(gradient.getvalue(), "zagęszczaj ruchy", "comic", animation)
                self.assertEqual(name, "mem.gif")
                self.assertGreater(Image.open(io.BytesIO(data)).n_frames, 5)
        for frames in (5, 130):
            source = gif(frames)
            data, name = render_meme(source, "gif", "pixel")
            self.assertEqual(name, "mem.gif")
            self.assertLessEqual(Image.open(io.BytesIO(data)).n_frames, 60)
            self.assertEqual(length_ms(data), length_ms(source))

    def test_strange_shapes_and_long_text_fit(self) -> None:
        for size in ((2000, 20), (20, 2000), (1, 1)):
            data, _name = render_meme(picture(size=size), "słowo " * 60 + "x" * 200, "pixel")
            self.assertLess(len(data), MEME_MAX_BYTES)
            self.assertGreaterEqual(Image.open(io.BytesIO(data)).width, 320)
        render_meme(picture(), "x" * 160, "pixel")

    def test_bad_input(self) -> None:
        for data, text in ((b"to nie obrazek", "tekst"), (picture(), "😂 ")):
            with self.assertRaises(Exception):
                render_meme(data, text)
        self.assertEqual(clean_meme_text("„no *kurde* 😂\u200b @all”"), "no kurde @all")

    def test_parse_line(self) -> None:
        self.assertEqual(parse_meme_line("lobster | zoom | elegancko"), ("lobster", "zoom", "brak", "elegancko"))
        self.assertEqual(parse_meme_line("sam tekst"), ("anton", "brak", "brak", "sam tekst"))
        self.assertEqual(parse_meme_line("arial | brak | a | b"), ("anton", "brak", "brak", "a b"))
        self.assertEqual(parse_meme_line("comic | tekst"), ("comic", "brak", "brak", "tekst"))
        self.assertEqual(parse_meme_line("comic | brak | smazony | tekst"), ("comic", "brak", "smazony", "tekst"))

    def test_effects_change_the_picture_and_need_no_text(self) -> None:
        source = picture("teal", (300, 200))
        plain = Image.open(io.BytesIO(source)).convert("RGB").getpixel((150, 100))
        for effect in EFFECTS:
            if effect == "brak":
                continue
            with self.subTest(effect=effect):
                data, name = render_meme(source, "", effect=effect)
                fried = Image.open(io.BytesIO(data))
                self.assertEqual((name, fried.size), ("mem.jpg", (800, 533)))
                self.assertNotEqual(fried.resize((1, 1)).getpixel((0, 0)), plain)
                self.assertEqual(render_meme(gif(), "x", effect=effect)[1], "mem.gif")
                for size in ((2000, 20), (20, 2000), (1, 1)):
                    render_meme(picture(size=size), "", effect=effect)
        with self.assertRaises(ValueError):
            render_meme(source, "", effect="zmyslony")

    def test_thumbnail_is_small_jpeg(self) -> None:
        self.assertEqual(check_image(thumbnail(gif())), ("jpg", False))
        self.assertEqual(check_image(gif()), ("gif", True))
        self.assertLessEqual(max(Image.open(io.BytesIO(thumbnail(picture(size=(3000, 100))))).size), 768)


class TestGallery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = MemoryStore(str(self.root / "db.sqlite3"))
        await self.store.open()
        self.addAsyncCleanup(self.store.close)
        self.gallery = Gallery(self.store, str(self.root / "obrazki"), 10_000_000)
        await self.gallery.open()

    async def add(self, color: str, user_id: int = 10, **extra) -> bool:
        defaults = dict(guild_id=1, channel_id=5, user_id=user_id, username=f"osoba{user_id}")
        return await self.gallery.add(picture(color), **{**defaults, **extra})

    def files(self) -> int:
        return sum(path.is_file() for path in (self.root / "obrazki").rglob("*"))

    async def test_saves_once_and_survives_restart(self) -> None:
        self.assertTrue(await self.add("red"))
        self.assertFalse(await self.add("red"))
        self.assertTrue(await self.add("red", guild_id=2))
        self.assertFalse(await self.gallery.add(b"smiec", guild_id=1, channel_id=5, user_id=1, username="x"))
        await self.gallery.open()
        self.assertEqual(await self.gallery.count(), (2, 0))
        self.assertEqual(len(await self.gallery.find(1)), 1)

    async def test_finds_by_person_and_topic_and_lets_pictures_rest(self) -> None:
        await self.add("red", 10)
        await self.add("blue", 20, caption="to filip", people={"30"})
        await self.add("green", 20)
        blue = (await self.gallery.find(1, ["30"]))[0]
        self.assertEqual(blue.caption, "to filip")
        self.assertEqual((await self.gallery.find(1, ["10"]))[0].user_id, "10")
        await self.gallery.save_description(blue.id, "szlifierka w tramwaju")
        self.assertEqual((await self.gallery.find(1, topic="gdzie szlifierki"))[0].id, blue.id)

        await self.gallery.mark_used(blue.id)
        self.assertNotIn(blue.id, [found.id for found in await self.gallery.find(1, ["30"], rested=True)])
        self.assertEqual((await self.gallery.find(1, ["30"]))[0].id, blue.id)

    async def test_description_queue_has_daily_limit_and_waits_after_failure(self) -> None:
        for color in ("red", "blue", "green"):
            await self.add(color)
        first, second = await self.gallery.undescribed(per_day=2, limit=6)
        await self.gallery.save_description(first.id, "")
        [left] = await self.gallery.undescribed(per_day=2, limit=6)
        self.assertNotEqual(left.id, first.id)
        await self.gallery.save_description(second.id, "opis")
        self.assertEqual(await self.gallery.undescribed(per_day=2, limit=6), [])
        await self.store._db.execute("UPDATE images SET tried_at = '2026-01-01' WHERE id = ?", (first.id,))
        self.assertIn(first.id, [found.id for found in await self.gallery.undescribed(per_day=9, limit=6)])

    async def test_many_failures_only_slow_retries_down(self) -> None:
        await self.add("red")
        [red] = await self.gallery.undescribed(per_day=9, limit=6)
        for hours, waiting in ((3, 0), (25, 1)):
            tried = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            await self.store._db.execute("UPDATE images SET tries = 99, tried_at = ? WHERE id = ?", (tried, red.id))
            self.assertEqual(len(await self.gallery.undescribed(per_day=9, limit=6)), waiting)

    async def test_forget_and_space_limit_remove_files(self) -> None:
        await self.add("red", 10)
        await self.add("blue", 20, people={"10"})
        await self.add("green", 20)
        self.assertEqual(await self.gallery.forget_user("10"), 2)
        self.assertEqual(self.files(), 1)

        self.gallery.max_bytes = len(picture("green")) + 1
        await self.add("yellow", 20)
        self.assertEqual((await self.gallery.count())[0], self.files())
        self.assertEqual(self.files(), 1)


if __name__ == "__main__":
    unittest.main()
