"""Tests for the member-log card showing old name/class (no Discord or Google access needed)."""
from __future__ import annotations

import threading
import unittest
from unittest import mock

from ro_guild_bot import bot as botmod
from ro_guild_bot.sheets import GuildSheetStore, MemberProfile


def _profile(name: str = "Grey", klass: str = "Knight") -> MemberProfile:
    return MemberProfile(
        discord_user_id="532527889544118292",
        discord_display_name="",
        character_name=name,
        character_class=klass,
        real_nickname="บอส",
        created_at="",
        updated_at="2026-11-29T06:46:27+00:00",
        member_id="P139",
    )


def _fields(embed) -> dict[str, str]:
    return {f.name: f.value for f in embed.fields}


class MemberLogEmbedTest(unittest.TestCase):
    def test_name_change_shows_old_and_new_name(self):
        embed = botmod._member_log_embed(
            "<@1>", _profile(name="-Grey-"), "เปลี่ยนชื่อตัวละคร", previous=_profile(name="Grey")
        )
        fields = _fields(embed)
        self.assertEqual(fields["ชื่อตัวละครเดิม"], "Grey")
        self.assertEqual(fields["ชื่อตัวละครใหม่"], "-Grey-")
        self.assertEqual(fields["อาชีพ"], "Knight")
        self.assertNotIn("อาชีพเดิม", fields)

    def test_class_change_shows_old_and_new_class(self):
        embed = botmod._member_log_embed(
            "<@1>", _profile(klass="Lord Knight"), "เปลี่ยนอาชีพ", previous=_profile(klass="Knight")
        )
        fields = _fields(embed)
        self.assertEqual(fields["อาชีพเดิม"], "Knight")
        self.assertEqual(fields["อาชีพใหม่"], "Lord Knight")
        self.assertEqual(fields["ตัวละคร"], "Grey")
        self.assertNotIn("ชื่อตัวละครเดิม", fields)

    def test_without_previous_layout_is_unchanged(self):
        fields = _fields(botmod._member_log_embed("<@1>", _profile(), "ลงทะเบียน"))
        self.assertEqual(
            list(fields), ["สมาชิก", "รหัสสมาชิก", "ตัวละคร", "อาชีพ", "ชื่อเล่น"]
        )


class StoreReturnsPreviousTest(unittest.TestCase):
    def _store(self, row: list[str]) -> GuildSheetStore:
        store = GuildSheetStore.__new__(GuildSheetStore)
        store._lock = threading.RLock()
        store.members = mock.Mock()
        store.members.row_values.return_value = row
        store._find_member_row = mock.Mock(return_value=5)
        store._write_member = mock.Mock()
        store._append_name_change = mock.Mock()
        return store

    def test_update_name_returns_previous_and_updated(self):
        store = self._store(["1", "Grey", "Knight", "บอส", "P139"])
        previous, updated = store.update_character_name("1", "-Grey-")
        self.assertEqual(previous.character_name, "Grey")
        self.assertEqual(updated.character_name, "-Grey-")

    def test_update_class_returns_previous_and_updated(self):
        store = self._store(["1", "Grey", "Knight", "บอส", "P139"])
        previous, updated = store.update_character_class("1", "Lord Knight")
        self.assertEqual(previous.character_class, "Knight")
        self.assertEqual(updated.character_class, "Lord Knight")

    def test_unknown_member_returns_none(self):
        store = self._store([])
        store._find_member_row.return_value = None
        self.assertIsNone(store.update_character_name("1", "x"))


if __name__ == "__main__":
    unittest.main()
