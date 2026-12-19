import hashlib
import hmac
import json
import unittest
from urllib.parse import urlencode

from group_intelligence.bot.webapp import validate_init_data


class TelegramInitDataTests(unittest.TestCase):
    def make_init_data(self, token, *, auth_date=1_800_000_000, user=None):
        values = {
            "auth_date": str(auth_date),
            "query_id": "AAExample",
            "user": json.dumps(user or {"id": 123, "first_name": "Test"},
                               separators=(",", ":")),
        }
        check = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        values["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        return urlencode(values)

    def test_accepts_valid_signed_data(self):
        token = "123:secret"
        data = self.make_init_data(token)
        user = validate_init_data(data, token, now=1_800_000_010)
        self.assertEqual(user["id"], 123)

    def test_rejects_modified_user_payload(self):
        token = "123:secret"
        data = self.make_init_data(token).replace("Test", "Other")
        with self.assertRaises(ValueError):
            validate_init_data(data, token, now=1_800_000_010)

    def test_rejects_expired_data(self):
        token = "123:secret"
        data = self.make_init_data(token, auth_date=1_700_000_000)
        with self.assertRaises(ValueError):
            validate_init_data(data, token, now=1_800_000_000)

    def test_rejects_future_data(self):
        token = "123:secret"
        data = self.make_init_data(token, auth_date=1_800_000_100)
        with self.assertRaises(ValueError):
            validate_init_data(data, token, now=1_800_000_000)


if __name__ == "__main__":
    unittest.main()
