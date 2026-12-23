"""Shared HTTP endpoint validation used by the runner, provisioner and client."""

import unittest

from harness2.endpoint import http_url, loopback


class EndpointTests(unittest.TestCase):
    def test_loopback_hosts(self):
        for host in ("localhost", "LOCALHOST", "127.0.0.1", "127.8.9.10", "::1"):
            self.assertTrue(loopback(host), host)
        for host in ("example.com", "10.0.0.1", "localhost.example.com"):
            self.assertFalse(loopback(host), host)

    def test_http_urls_keep_their_value(self):
        for value in ("https://example.com/v1", "http://127.0.0.1:8080"):
            self.assertEqual(str(http_url(value, "Test")), value)

    def test_http_urls_reject_credentials_query_fragment_and_other_schemes(self):
        for value in (
            "ftp://example.com",
            "https://user:pass@example.com",
            "https://example.com?q=1",
            "https://example.com#fragment",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                http_url(value, "Test")

    def test_plain_http_needs_loopback_or_an_explicit_opt_in(self):
        with self.assertRaisesRegex(ValueError, "requires HTTPS outside loopback"):
            http_url("http://example.com", "Test")
        self.assertEqual(
            str(http_url("http://example.com", "Test", allow_insecure=True)),
            "http://example.com",
        )

    def test_invalid_urls_are_reported_with_the_label(self):
        with self.assertRaisesRegex(ValueError, "^invalid Test$"):
            http_url("https://[::1", "Test")
