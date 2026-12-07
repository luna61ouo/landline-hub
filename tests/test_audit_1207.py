"""Regression tests for the 2026-12-07 security review."""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from landline_hub import config as config_mod
from landline_hub.domain.number import Kind, TaiwanPolicy
from landline_hub.domain.permissions import Client, ClientRole, may_dial
from landline_hub.line.sip_uac import OutboundSip
from landline_hub.line.sip_uas import InboundSip, SipServer
from landline_hub.service import Hub

P = TaiwanPolicy()
AGENT = Client("bot", ClientRole.AGENT)
PHONE = Client("alex", ClientRole.HANDSET)
GW = "192.0.2.10"


def hub_with(extra: str = "") -> Hub:
    d = Path(tempfile.mkdtemp())
    (d / "config.toml").write_text(f'[gateway]\nhost = "{GW}"\n{extra}', encoding="utf-8")
    return Hub(config_mod.load(d / "config.toml"), log=lambda *a, **k: None)


class Numbers(unittest.TestCase):
    def test_international_is_its_own_kind(self):
        for raw in ("0021234567", "009 1 650 555 0100", "0161234567", "+886 0021234567"):
            with self.subTest(raw=raw):
                self.assertEqual(P.parse(raw).kind, Kind.INTERNATIONAL)

    def test_a_program_cannot_call_abroad_a_person_can(self):
        n = P.parse("0021234567")
        self.assertFalse(may_dial(AGENT, n))
        self.assertTrue(may_dial(PHONE, n))

    def test_trunk_zero_after_country_code(self):
        self.assertEqual(P.parse("+886 (0)7 123 4567").digits, "071234567")

    def test_only_ascii_digits_reach_the_gateway(self):
        self.assertEqual(P.parse("０２１２３４５６７８").digits, "0212345678")
        self.assertFalse(hasattr(P.parse("02١٢٣٤٥٦٧٨"), "kind"))
        self.assertFalse(hasattr(P.parse("0٢04123456"), "kind"))

    def test_too_short_is_not_a_number(self):
        self.assertFalse(hasattr(P.parse("02123456"), "kind"))

    def test_emergency_and_premium_unchanged(self):
        for raw in ("110#", "(110)", "+886110", "00886110", "0110"):
            self.assertEqual(P.parse(raw).kind, Kind.EMERGENCY)
        self.assertEqual(P.parse("0204123456").kind, Kind.PREMIUM)


class Limits(unittest.IsolatedAsyncioTestCase):
    async def test_agent_calls_per_hour(self):
        h = hub_with("[limits]\nagent_calls_per_hour = 2\n")
        self.assertTrue(h._rate_ok(AGENT))
        self.assertTrue(h._rate_ok(AGENT))
        self.assertFalse(h._rate_ok(AGENT))
        self.assertTrue(h._rate_ok(PHONE))

    async def test_history_a_program_sees_only_its_own(self):
        h = hub_with()
        with h.calls_log.open("a") as f:
            for owner in ("bot", "alex", None):
                f.write(json.dumps({"call_id": owner or "in", "owner": owner}) + "\n")
        self.assertEqual([r["owner"] for r in h.history_for(AGENT)], ["bot"])
        self.assertEqual(len(h.history_for(PHONE)), 3)

    async def test_data_dir_is_private(self):
        h = hub_with()
        self.assertEqual(h.cfg.data_dir.stat().st_mode & 0o777, 0o700)


class FakeTransport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append((data, addr))

    def get_extra_info(self, k):
        return ("0.0.0.0", 5555)

    def close(self):
        pass


def sip(start: str, call_id: str, extra=()) -> bytes:
    lines = [start, "Via: SIP/2.0/UDP 192.0.2.10:5062;branch=z9hG4bKx", "From: <sip:a@x>;tag=1",
             "To: <sip:b@y>;tag=2", f"Call-ID: {call_id}", "CSeq: 1 BYE", *extra, "Content-Length: 0"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


class OutboundSource(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.line = OutboundSip(GW, 5062)
        self.line.peer_ip = GW
        self.line.sip_t = FakeTransport()

    async def test_bye_from_elsewhere_is_ignored(self):
        self.line._on_sip(sip("BYE sip:hub@x SIP/2.0", self.line.call_id), ("203.0.113.66", 5060))
        self.assertFalse(self.line.ended.is_set())

    async def test_bye_for_another_dialog_is_ignored(self):
        self.line._on_sip(sip("BYE sip:hub@x SIP/2.0", "other@x"), (GW, 5062))
        self.assertFalse(self.line.ended.is_set())

    async def test_response_from_elsewhere_is_ignored(self):
        self.line._on_sip(sip("SIP/2.0 200 OK", self.line.call_id), ("203.0.113.66", 5060))
        self.assertTrue(self.line._resp.empty())

    async def test_gateway_bye_still_ends_the_call(self):
        self.line._on_sip(sip("BYE sip:hub@x SIP/2.0", self.line.call_id), (GW, 5062))
        self.assertTrue(self.line.ended.is_set())


class InboundMedia(unittest.TestCase):
    def test_audio_goes_to_the_gateway_whatever_the_sdp_says(self):
        uas = SipServer(GW, lambda c: None, 5090, range(40100, 40200, 2))
        body = "v=0\r\nc=IN IP4 203.0.113.66\r\nm=audio 4000 RTP/AVP 0\r\n"
        h = {"call-id": ["c1"], "from": ["<sip:110@gw>;tag=9"], "to": ["<sip:hub@x>"], "cseq": ["1 INVITE"],
             "via": ["SIP/2.0/UDP 192.0.2.10"]}
        call = InboundSip(uas, h, (GW, 5062), body)
        self.assertEqual(call.rtp_dst, (GW, 4000))


if __name__ == "__main__":
    unittest.main()
