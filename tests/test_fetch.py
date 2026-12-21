"""Exercise the outbound HTTP policy without external DNS or sockets."""
import socket
import unittest
from unittest.mock import Mock, call, patch

import server


def addresses(*ips):
    return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM,
             socket.IPPROTO_TCP, "", (ip, 443)) for ip in ips]


def response(status=200, headers=(), body=b""):
    reply = Mock(status=status)
    reply.getheaders.return_value = headers
    reply.read.return_value = body
    return reply


class FetchPolicy(unittest.TestCase):
    def setUp(self):
        self.resolve = self.enterContext(patch("server.socket.getaddrinfo", return_value=addresses("1.1.1.1")))
        self.connect = self.enterContext(patch("server.socket.create_connection"))
        self.http = self.enterContext(patch("server.http.client.HTTPConnection"))
        self.conn = self.http.return_value
        self.conn.getresponse.return_value = response()
        self.tls = self.enterContext(patch("server.ssl.create_default_context")).return_value

    def test_invalid_targets_are_refused_before_dns(self):
        for url in ("ftp://example.org/", "https:///path", "http://[broken", "https://user:pw@example.org/",
                    "http://example.org:0/", "https://example.org:8080/", "http://example.org:65536/",
                    "https://example.org:abc/"):
            with self.subTest(url=url), self.assertRaises(server.Refused):
                server.fetch(url, "agent")
        self.resolve.assert_not_called()
        self.connect.assert_not_called()

    def test_failed_or_empty_dns_is_a_refusal(self):
        self.resolve.side_effect = [socket.gaierror(), []]
        for case in ("error", "no answers"):
            with self.subTest(case=case), self.assertRaises(server.Refused):
                server.fetch("https://example.org", "agent")
        self.connect.assert_not_called()

    def test_every_dns_answer_must_be_public_unicast(self):
        for ip in ("0.0.0.0", "10.0.0.1", "100.64.0.1", "127.0.0.1", "169.254.1.1",
                   "192.0.2.1", "224.0.0.1", "240.0.0.1", "::", "::1", "fc00::1",
                   "fe80::1", "ff02::1", "::ffff:127.0.0.1", "2001:db8::1"):
            self.resolve.return_value = addresses("1.1.1.1", ip)
            with self.subTest(ip=ip), self.assertRaises(server.Refused):
                server.fetch("https://example.org", "agent")
        self.connect.assert_not_called()

    def test_https_pins_checked_address_but_keeps_hostname_for_tls_and_http(self):
        self.resolve.return_value = addresses("2606:4700:4700::1111", "1.1.1.1")
        server.fetch("https://example.org/page?q=1#section", "agent", rng="bytes=0-3")
        self.resolve.assert_called_once_with("example.org", 443, type=socket.SOCK_STREAM)
        self.connect.assert_called_once_with(("2606:4700:4700::1111", 443), timeout=server.TIMEOUT)
        self.tls.wrap_socket.assert_called_once_with(self.connect.return_value, server_hostname="example.org")
        self.http.assert_called_once_with("example.org", 443, timeout=server.TIMEOUT)
        self.assertIs(self.conn.sock, self.tls.wrap_socket.return_value)
        self.assertEqual(self.conn.request.call_args.args, ("GET", "/page?q=1"))
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["Range"], "bytes=0-3")

    def test_redirects_recheck_even_the_same_host(self):
        for location in ("/next", "//other.example/"):
            with self.subTest(location=location):
                self.connect.reset_mock()
                self.resolve.side_effect = [addresses("1.1.1.1"), addresses("::1")]
                self.conn.getresponse.return_value = response(302, [("Location", location)])
                with self.assertRaises(server.Refused):
                    server.fetch("http://example.org/start", "agent")
                self.connect.assert_called_once_with(("1.1.1.1", 80), timeout=server.TIMEOUT)

    def test_redirects_cannot_change_to_a_disallowed_scheme_or_port(self):
        for target in ("ftp://example.org/file", "https://example.org:8080/file"):
            self.connect.reset_mock()
            self.conn.getresponse.return_value = response(307, [("Location", target)])
            with self.subTest(target=target), self.assertRaises(server.Refused):
                server.fetch("https://example.org", "agent")
            self.connect.assert_called_once()

    def test_redirect_budget_bounds_requests(self):
        self.conn.getresponse.return_value = response(308, [("Location", "/loop")])
        with self.assertRaisesRegex(server.Refused, "too many redirects"):
            server.fetch("https://example.org", "agent", hops=2)
        self.assertEqual(self.conn.close.call_args_list, [call()] * 3)
        self.assertEqual(self.connect.call_count, 3)

    def test_cap_distinguishes_exact_length_and_truncation(self):
        for body, truncated in ((b"1234", False), (b"12345", True)):
            reply = response(200, [("Content-Type", "text/html")], body)
            self.conn.getresponse.return_value = reply
            result = server.fetch("http://example.org", "agent", cap=4)
            reply.read.assert_called_once_with(5)
            self.assertEqual(result[1:], (200, {"content-type": "text/html"}, b"1234", truncated))

    def test_read_failure_releases_connection(self):
        self.conn.getresponse.return_value.read.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            server.fetch("http://example.org", "agent")
        self.conn.close.assert_called_once()

    def test_inspection_checks_media_hosts_too(self):
        for key in ("og:image", "og:video"):
            self.connect.reset_mock()
            self.resolve.side_effect = [addresses("1.1.1.1"), addresses("1.1.1.1"), addresses("10.0.0.1")]
            page = f'<meta property="{key}" content="https://media.example/file">'.encode()
            self.conn.getresponse.return_value = response(body=page)
            with self.subTest(tag=key), self.assertRaises(server.Refused):
                server.inspect("https://example.org")
            self.assertEqual(self.resolve.call_args.args, ("media.example", 443))
            self.assertEqual(self.connect.call_count, 2)
