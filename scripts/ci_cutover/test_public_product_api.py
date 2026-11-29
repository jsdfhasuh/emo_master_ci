import io
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from public_product_api import BASE, MetadataReadError, fetch


class PublicMetadata(unittest.TestCase):
    def test_token_is_sent_only_to_pinned_endpoint(self):
        with patch.dict("os.environ", {"PUBLIC_ACTIONS_READ_TOKEN": "ephemeral"}), \
             patch("public_product_api.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b'{"id":1343796337}')
            self.assertEqual(fetch("")["id"], 1343796337)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, BASE)
            self.assertEqual(request.get_header("Authorization"), "Bearer ephemeral")
            self.assertIsNone(opener.call_args.args[0].redirect_request(None))
            with self.assertRaisesRegex(MetadataReadError, "^invalid_path$"):
                fetch("//unrelated.example/")
            self.assertEqual(opener.return_value.open.call_count, 1)

    def test_refuses_without_token_instead_of_falling_back_to_anonymous(self):
        with patch.dict("os.environ", {}, clear=True), patch("public_product_api.build_opener") as opener:
            with self.assertRaisesRegex(MetadataReadError, "^credential_unavailable$"):
                fetch("/actions/runs/123")
            opener.assert_not_called()

    def test_http_failure_retains_only_status(self):
        with patch.dict("os.environ", {"PUBLIC_ACTIONS_READ_TOKEN": "ephemeral"}), \
             patch("public_product_api.build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(
                BASE, 403, "hidden request details", {}, None)
            with self.assertRaisesRegex(MetadataReadError, "^http_403$"):
                fetch("/actions/runs/123")
