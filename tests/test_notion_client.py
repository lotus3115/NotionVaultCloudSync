import io
import unittest
from datetime import UTC, datetime
from email.message import Message
from email.utils import format_datetime
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from src.config import Settings
from src.errors import SyncError
from src.notion_client import NotionClient, build_opener
from src.validator import Deadline

PAGE_ID = "00000000-0000-4000-8000-000000000001"


class Clock:
    time = 0.0

    def now(self):
        return self.time

    def sleep(self, delay):
        self.time += delay


def response_error(status, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("https://example.invalid/private", status, "private", headers, io.BytesIO(b"private"))


class Transport:
    def __init__(self, responses, clock):
        self.responses = iter(responses)
        self.clock = clock
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout, self.clock.now()))
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return io.BytesIO(result) if isinstance(result, bytes) else result


class NotionClientTest(unittest.TestCase):
    def make_client(self, *responses, budget=120):
        clock = Clock()
        transport = Transport(responses, clock)
        client = NotionClient(
            Settings(), Deadline(budget, clock=clock.now), opener=transport,
            environ={"NOTION_TOKEN": "offline-mock-token"},
            sleep=clock.sleep, jitter=lambda: 0.25, wall_time=clock.now,
        )
        return client, transport

    def test_explicit_get_contract_and_rate(self):
        client, transport = self.make_client(b"{}", b"{}", b"{}")
        client.read(PAGE_ID)
        base = "https://api.notion.com/v1/pages/" + PAGE_ID
        self.assertEqual([entry[0].full_url for entry in transport.calls], [base, base + "/markdown", base])
        self.assertEqual([entry[2] for entry in transport.calls], [0, 1, 2])
        for request, timeout, _ in transport.calls:
            self.assertEqual(request.get_method(), "GET")
            self.assertEqual(request.get_header("Authorization"), "Bearer offline-mock-token")
            self.assertEqual(request.get_header("Notion-version"), "2026-03-11")
            self.assertLessEqual(timeout, 15)

    def test_invalid_token_and_id_stop_before_transport(self):
        for environment in ({}, {"NOTION_TOKEN": ""}, {"NOTION_TOKEN": "secret\r\nx"}):
            with self.subTest(environment=bool(environment)), patch("src.notion_client.build_opener") as factory:
                with self.assertRaisesRegex(SyncError, "notion_token"):
                    NotionClient(Settings(), Deadline(120), environ=environment)
                factory.assert_not_called()
        client, transport = self.make_client()
        with self.assertRaises(SyncError):
            client.get_markdown("../other-endpoint")
        with self.assertRaisesRegex(SyncError, "api_endpoint"):
            client._get(PAGE_ID, "/unapproved")
        self.assertEqual(transport.calls, [])

    def test_retry_after_for_429_and_529_in_both_formats(self):
        date = format_datetime(datetime.fromtimestamp(6, UTC), usegmt=True)
        client, transport = self.make_client(response_error(429, "2"), response_error(529, date), b"{}")
        self.assertEqual(client.get_markdown(PAGE_ID), {})
        self.assertEqual([entry[2] for entry in transport.calls], [0, 2, 6])

    def test_transient_failures_are_bounded_and_respect_backoff(self):
        client, transport = self.make_client(URLError("private"), TimeoutError("private"), response_error(503))
        with self.assertRaisesRegex(SyncError, "api_unavailable"):
            client.get_markdown(PAGE_ID)
        self.assertEqual([entry[2] for entry in transport.calls], [0, 1.25, 3.5])

    def test_deadline_defers_retry_and_limits_request_timeout(self):
        client, transport = self.make_client(response_error(429, "10"), budget=3)
        with self.assertRaisesRegex(SyncError, "deadline"):
            client.get_markdown(PAGE_ID)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0][1], 3)

    def test_slow_response_exceeds_request_budget_and_is_retried(self):
        class SlowResponse(io.BytesIO):
            def read1(self, count):
                clock.time += 16
                return super().read1(count)

        client, transport = self.make_client(SlowResponse(b"{}"), b"{}")
        clock = transport.clock
        self.assertEqual(client.get_markdown(PAGE_ID), {})
        self.assertEqual([call[2] for call in transport.calls], [0, 17.25])

    def test_early_eof_with_remaining_content_length_is_retried(self):
        class ShortResponse(io.BytesIO):
            length = 10

        client, transport = self.make_client(ShortResponse(b"{}"), b"{}")
        self.assertEqual(client.get_markdown(PAGE_ID), {})
        self.assertEqual(len(transport.calls), 2)

    def test_terminal_errors_and_malformed_json_are_not_retried(self):
        for response, category in (
            (response_error(401), "api_401"),
            (response_error(403), "api_403"),
            (response_error(404), "api_404"),
            (response_error(302), "api_redirect"),
            (b"{private-broken-json", "api_response"),
            (b'{"markdown": "first", "markdown": "second"}', "api_response"),
        ):
            with self.subTest(category=category):
                client, transport = self.make_client(response)
                with self.assertRaisesRegex(SyncError, f"^{category}$"):
                    client.get_markdown(PAGE_ID)
                self.assertEqual(len(transport.calls), 1)

    def test_default_opener_has_no_redirect_fallback(self):
        from urllib.request import Request
        request = Request("https://api.notion.com/v1/pages/" + PAGE_ID)
        request.add_unredirected_header("Authorization", "Bearer offline-mock-token")
        opener = build_opener()
        headers = Message()
        headers["Location"] = "https://[malformed/secret"
        with patch.object(opener, "open", side_effect=AssertionError("redirect followed")):
            with self.assertRaises(HTTPError) as error:
                opener.error("http", request, io.BytesIO(), 302, "private", headers)
        self.assertEqual(error.exception.code, 302)
