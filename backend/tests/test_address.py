import unittest

from app.services.address import normalize_url


class AddressTests(unittest.TestCase):
    def test_normalizes_hosts_and_default_ports(self) -> None:
        for address in [" example.com ", "HTTP://Example.com:80/", "http://example.com"]:
            self.assertEqual(normalize_url(address), "http://example.com/")
        self.assertEqual(normalize_url("https://EXAMPLE.com:443"), "https://example.com/")
        self.assertEqual(normalize_url("192.0.2.2:8080"), "http://192.0.2.2:8080/")

    def test_preserves_distinct_addresses(self) -> None:
        values = [
            "http://example.com",
            "https://example.com",
            "example.com:8080",
            "example.com/Admin",
            "example.com/admin",
            "example.com/docs?a=1#top",
        ]
        self.assertEqual(len(set(map(normalize_url, values))), len(values))

    def test_rejects_credentials_invalid_ports_and_schemes(self) -> None:
        for value in [
            "",
            "ftp://example.com",
            "javascript:alert(1)",
            "http://x@example.com",
            "example.com:99999",
            "http://",
            "a b",
            "http://example.com\\@evil",
            "example.com:0",
            "file:///tmp",
            "http://[broken",
            "https://a\nb",
        ]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_url(value)
