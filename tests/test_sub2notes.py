"""sub2api 备注格式、解析和邮箱匹配。"""

from __future__ import annotations

import unittest

from app.parsing import parse_account_line
from app.sub2notes import (
    BLOCK_END,
    BLOCK_START,
    account_email,
    base_email,
    build_account_index,
    build_notes_text,
    describe_account,
    mask_line,
    match_accounts,
    parse_notes_line,
    primary_email,
)

SECRET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
URL = "http://23.148.180.244:28017/api/plus/v4/getcode?id=a@b.com"


def make_line(email="a@b.com", password="pw-1", url=URL):
    suffix = f"----{url}" if url else ""
    return parse_account_line(f"{email}----{password}----{SECRET}{suffix}")


class NotesFormatTests(unittest.TestCase):
    def test_empty_notes_store_plain_line(self):
        line = make_line()
        self.assertEqual(build_notes_text("", line), line.canonical)
        self.assertEqual(build_notes_text(None, line), line.canonical)

    def test_existing_plain_line_is_replaced(self):
        old = make_line(password="old")
        new = make_line(password="new")
        self.assertEqual(build_notes_text(old.canonical, new), new.canonical)

    def test_other_text_is_preserved_with_marker_block(self):
        line = make_line()
        existing = "管理员说明：重点账号"
        updated = build_notes_text(existing, line)
        self.assertTrue(updated.startswith(existing))
        self.assertIn(BLOCK_START, updated)
        self.assertIn(BLOCK_END, updated)
        self.assertEqual(parse_notes_line(updated).canonical, line.canonical)

    def test_marker_block_replaced_idempotently(self):
        first = make_line(password="one")
        second = make_line(password="two")
        existing = f"说明\n\n{BLOCK_START}\n{first.canonical}\n{BLOCK_END}\n结尾"
        updated = build_notes_text(existing, second)
        self.assertIn(second.canonical, updated)
        self.assertNotIn(first.canonical, updated)
        self.assertTrue(updated.startswith("说明"))
        self.assertTrue(updated.endswith("结尾"))
        self.assertEqual(build_notes_text(updated, second), updated)

    def test_plain_line_without_code_url(self):
        line = make_line(url="")
        self.assertEqual(build_notes_text("", line), line.canonical)
        parsed = parse_notes_line(line.canonical)
        self.assertEqual(parsed.code_url, "")
        self.assertEqual(parsed.canonical, line.canonical)

    def test_parse_notes_fallbacks(self):
        line = make_line()
        self.assertIsNone(parse_notes_line(""))
        self.assertIsNone(parse_notes_line("纯文字备注"))
        mixed = f"账号信息如下\n{line.canonical}\n联系人：张三"
        self.assertEqual(parse_notes_line(mixed).canonical, line.canonical)

    def test_mask_line_hides_secrets(self):
        masked = mask_line(make_line(password="SuperSecret"))
        self.assertNotIn("SuperSecret", masked)
        self.assertNotIn(SECRET, masked)
        self.assertIn("a@b.com", masked)


class AccountDescribeTests(unittest.TestCase):
    def account(self, **overrides):
        line = make_line()
        base = {
            "id": 101,
            "name": "a@b.com",
            "status": "error",
            "schedulable": True,
            "group_ids": [75],
            "credentials": {"email": "A@b.com"},
            "extra": {"email": "a@b.com"},
            "notes": line.canonical,
        }
        base.update(overrides)
        return base

    def test_primary_email_prefers_credentials(self):
        self.assertEqual(primary_email(self.account()), "a@b.com")
        self.assertEqual(
            primary_email({"name": "X@Y.com", "credentials": {}, "extra": {}}),
            "x@y.com",
        )
        self.assertEqual(account_email({"notes": make_line().canonical}), "a@b.com")

    def test_describe_ok_and_relogin(self):
        info = describe_account(self.account())
        self.assertEqual(info["email"], "a@b.com")
        self.assertEqual(info["notes_state"], "ok")
        self.assertTrue(info["notes_has_code_url"])
        self.assertTrue(info["can_relogin"])
        self.assertIn("***", info["notes_preview"])
        self.assertNotIn("pw-1", info["notes_preview"])

    def test_describe_empty_and_unparsed_and_mismatch(self):
        empty = describe_account(self.account(notes=""))
        self.assertEqual(empty["notes_state"], "empty")
        self.assertFalse(empty["can_relogin"])

        unparsed = describe_account(self.account(notes="临时备注"))
        self.assertEqual(unparsed["notes_state"], "unparsed")
        self.assertFalse(unparsed["can_relogin"])

        mismatch = describe_account(
            self.account(notes=make_line(email="other@b.com").canonical)
        )
        self.assertEqual(mismatch["notes_state"], "email_mismatch")
        self.assertFalse(mismatch["can_relogin"])

    def test_describe_inactive_cannot_relogin(self):
        info = describe_account(self.account(status="inactive"))
        self.assertFalse(info["can_relogin"])

    def test_plus_alias_notes_are_not_treated_as_mismatch(self):
        account = self.account(
            credentials={"email": "a@b.com"},
            notes=make_line(email="a+tag@b.com").canonical,
        )
        info = describe_account(account)
        self.assertEqual(info["notes_state"], "ok")
        self.assertTrue(info["can_relogin"])


class AccountMatchingTests(unittest.TestCase):
    def test_base_email_strips_plus_suffix(self):
        self.assertEqual(base_email("User.Name+tag@iCloud.com"), "user.name@icloud.com")
        self.assertEqual(base_email("plain@b.com"), "plain@b.com")

    def test_match_exact_then_unique_base(self):
        index = build_account_index(
            [
                {"id": 1, "credentials": {"email": "a@b.com"}},
                {"id": 2, "credentials": {"email": "c@b.com"}},
                {"id": 3, "credentials": {"email": "dup+one@b.com"}},
                {"id": 4, "credentials": {"email": "dup+two@b.com"}},
            ]
        )
        matches, hint = match_accounts(index, "a@b.com")
        self.assertEqual([m["id"] for m in matches], [1])
        self.assertEqual(hint, "")
        matches, hint = match_accounts(index, "a+newtag@b.com")
        self.assertEqual([m["id"] for m in matches], [1])
        self.assertTrue(hint)
        matches, hint = match_accounts(index, "missing@b.com")
        self.assertEqual(matches, [])
        self.assertEqual(hint, "")
        matches, hint = match_accounts(index, "dup@b.com")
        self.assertEqual(matches, [])
        self.assertIn("多个", hint)


if __name__ == "__main__":
    unittest.main()
