import sqlite3
import tempfile
import unittest
from pathlib import Path

try:
    from cipereusz_premium.memory import MemoryStore, MessageRecord
except ImportError as exc:
    raise unittest.SkipTest(f"brak zaleznosci: {exc}")

GUILD = 1


class TestMemory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = str(Path(self._dir.name) / "db.sqlite3")
        self.store = MemoryStore(self.path)
        self.addAsyncCleanup(self.store.close)

    def _make_old_database(self) -> None:
        db = sqlite3.connect(self.path)
        db.executescript(
            """
            CREATE TABLE user_profiles (user_id TEXT PRIMARY KEY, discord_name TEXT NOT NULL, general_vibe TEXT NOT NULL);
            CREATE TABLE user_dirt (user_id TEXT NOT NULL, date TEXT NOT NULL, memory_text TEXT NOT NULL);
            INSERT INTO user_profiles VALUES ('100000000000000010', 'Zenobi', 'lubi cesarza | Używa wulgaryzmów. | Wysyła gify.');
            INSERT INTO user_dirt VALUES ('100000000000000010', '2026-10-01T00:00:00+00:00', 'zgubił szlifierkę w tramwaju');
            INSERT INTO user_dirt VALUES ('100000000000000010', '2026-10-02T00:00:00+00:00', 'zgubił szlifierkę w tramwaju');
            INSERT INTO user_dirt VALUES ('100000000000000010', '2026-10-03', 'Nazwał Klaksona szarym cipereuszkiem.');
            INSERT INTO user_dirt VALUES ('123', '2026-10-03', 'konkretny przypal');
            INSERT INTO user_profiles VALUES ('123', 'nick', 'krotki opis');
            """
        )
        db.commit()
        db.close()

    async def test_migrates_old_database_once_with_backup(self) -> None:
        self._make_old_database()
        await self.store.open()
        await self.store.close()
        await self.store.open()

        stats = await self.store.get_stats()
        self.assertEqual((stats["profiles"], stats["lore"]), (1, 1))
        self.assertEqual((await self.store.get_profile("100000000000000010")).profile, "lubi cesarza")
        entries = await self.store.recall(GUILD, ["100000000000000010"], "")
        self.assertEqual([entry.text for entry in entries], ["Zenobi: zgubił szlifierkę w tramwaju"])

        backup = sqlite3.connect(f"{self.path}.przed-v2.sqlite3")
        self.assertEqual(backup.execute("SELECT COUNT(*) FROM user_dirt").fetchone()[0], 4)
        backup.close()

    async def test_recall_by_topic_person_and_guild(self) -> None:
        await self.store.open()
        await self.store.add_lore(GUILD, "obietnica", "Zenobi obiecał wszystkim grzańca", ["10"])
        await self.store.add_lore(GUILD, "zart", "Koyomi ogląda dedkoka zamiast uczyć się", ["20"])
        await self.store.add_lore(2, "zart", "grzaniec z innego serwera", ["10"])

        by_topic = await self.store.recall(GUILD, ["99"], "kto pił grzaniec")
        self.assertEqual([entry.text for entry in by_topic], ["Zenobi obiecał wszystkim grzańca"])
        by_person = await self.store.recall(GUILD, ["20"], "elo")
        self.assertEqual([entry.user_ids for entry in by_person], [{"20"}])
        self.assertEqual(await self.store.recall(GUILD, ["99"], "minecraft"), [])

    async def test_used_entry_rests_but_search_finds_it(self) -> None:
        await self.store.open()
        await self.store.add_lore(GUILD, "dlug", "Filip wisi cipkowi pięćdziesiąt złotych", ["30"])
        entries = await self.store.recall(GUILD, ["30"], "złotych")
        self.assertEqual(await self.store.mark_used(entries, "elo mordo"), 0)
        self.assertEqual(await self.store.mark_used(entries, "filip oddawaj te pięćdziesiąt złotych"), 1)
        self.assertEqual(await self.store.recall(GUILD, ["30"], "złotych"), [])
        self.assertEqual(len(await self.store.search_lore(GUILD, "złotych")), 1)

    async def test_tags_find_entry_without_shared_words(self) -> None:
        await self.store.open()
        await self.store.add_lore(GUILD, "dlug", "Filip jest winien 50 zł", ["30"], tags=["kasa", "hajs", "wisi"])
        self.assertEqual(len(await self.store.recall(GUILD, ["99"], "kto mi wisi kasę")), 1)

    async def test_duplicates_are_skipped(self) -> None:
        await self.store.open()
        self.assertTrue(await self.store.add_lore(GUILD, "przypal", "Zenobi zgubił szlifierkę w tramwaju", ["10"]))
        self.assertFalse(await self.store.add_lore(GUILD, "przypal", "Zenobi zgubił w tramwaju szlifierkę!", ["10"]))
        self.assertTrue(await self.store.add_lore(GUILD, "przypal", "Zenobi spalił frytki", ["10"]))

    async def test_debts_with_other_amount_or_direction_are_kept(self) -> None:
        await self.store.open()
        debts = [
            "Bartek wisi Oli 50 zł",
            "Bartek wisi Oli 200 zł",
            "Ola wisi Bartkowi 50 zł",
            "Bartek wisi Ani 50 zł",
            "Bartek wisi Oli pięćdziesiąt złotych",
            "Bartek wisi Oli sto złotych",
        ]
        for text in debts:
            self.assertTrue(await self.store.add_lore(GUILD, "dlug", text, ["10", "20"]), text)
        for text in [*debts, "bartek wisi Oli 50 zł!"]:
            self.assertFalse(await self.store.add_lore(GUILD, "dlug", text, ["10", "20"]), text)

    async def test_other_number_or_doer_is_not_duplicate(self) -> None:
        await self.store.open()
        for text in ("Bartek obiecał Oli 5 piw", "Bartek obiecał Oli 15 piw", "Ola obiecała Bartkowi 5 piw"):
            self.assertTrue(await self.store.add_lore(GUILD, "obietnica", text, ["10", "20"]), text)
        self.assertFalse(await self.store.add_lore(GUILD, "obietnica", "Bartek obiecał 5 piw Oli", ["10", "20"]))

    async def test_profile_is_replaced_and_aliases_merge(self) -> None:
        await self.store.open()
        await self.store.save_profile("10", "Zenobi", "stary opis", ["cesarz"])
        await self.store.save_profile("10", "zenobiusz", "nowy opis", ["Cesarz", "zenbi"])
        profile = await self.store.get_profile("10")
        self.assertEqual(profile.profile, "nowy opis")
        self.assertEqual(profile.aliases, ["cesarz", "Zenobi", "zenbi"])
        self.assertEqual(await self.store.find_people("co tam u cesarza"), ["10"])

    async def test_forget(self) -> None:
        await self.store.open()
        await self.store.save_profile("10", "Zenobi", "opis")
        await self.store.add_lore(GUILD, "przypal", "Zenobi spalił frytki", ["10"])
        await self.store.add_lore(GUILD, "przypal", "Zenobi utopił telefon", ["10"])
        await self.store.add_pending(MessageRecord(1, GUILD, 5, "10", "Zenobi", "elo", "2026-12-19"))
        await self.store.save_hit(7, GUILD, "10", "elo", "spadaj", 3)
        first = (await self.store.user_lore(GUILD, ["10"]))[0]

        self.assertTrue(await self.store.forget_entry(first.id))
        self.assertFalse(await self.store.forget_entry(first.id))
        self.assertEqual(await self.store.forget_user("10"), 1)
        self.assertEqual(set((await self.store.get_stats()).values()), {0})
        self.assertEqual(await self.store.search_lore(GUILD, "frytki telefon"), [])

    async def test_health_check_leaves_nothing(self) -> None:
        await self.store.open()
        self.assertEqual(await self.store.health_check(), {"ok": True, "profile_ok": True, "lore_ok": True})
        self.assertEqual(set((await self.store.get_stats()).values()), {0})


if __name__ == "__main__":
    unittest.main()
