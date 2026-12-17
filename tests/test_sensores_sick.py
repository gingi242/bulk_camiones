import asyncio
from ipaddress import IPv4Address, IPv4Interface
import unittest
from unittest.mock import Mock, patch

from escanear_camiones import parse_binary_lmdscandata, parse_lmdscandata
from sensores_sick import ColaConnection, discovery_addresses, parse_discovery_reply


REQUEST_ID = bytes.fromhex("12345678")
MAC = bytes.fromhex("000677010203")
XML_ANSWER = (
    b'<NetScanResult MACAddr="00:06:77:01:02:03">'
    b'<Item key="IPAddress" value="192.168.1.13"/>'
    b'<Item key="DeviceType" value="LMS511-20100"/>'
    b'<Item key="HostPortNo" value="2112"/>'
    b'</NetScanResult>'
)


def autoip_answer(body: bytes, request_id: bytes = REQUEST_ID) -> bytes:
    return b"\x90\x00" + len(body).to_bytes(2, "big") + MAC + request_id + b"\x00\x00" + body


class AutoIPTests(unittest.TestCase):
    def test_sopas_xml_answer_preserves_ip_model_and_port(self):
        device = parse_discovery_reply(autoip_answer(XML_ANSWER), REQUEST_ID)
        self.assertIsNotNone(device)
        self.assertEqual(device.ip, IPv4Address("192.168.1.13"))
        self.assertEqual(device.model, "LMS511-20100")
        self.assertEqual(device.ports, (2112,))

    def test_tagged_answer_remains_supported(self):
        body = b"EIPa\x00\x04\xc0\xa8\x01\x0c"
        device = parse_discovery_reply(autoip_answer(body), REQUEST_ID)
        self.assertEqual(device.ip, IPv4Address("192.168.1.12"))

    def test_invalid_xml_answer_is_ignored(self):
        self.assertIsNone(parse_discovery_reply(autoip_answer(XML_ANSWER)[:-8], REQUEST_ID))

    def test_discovery_listens_on_sopas_port_and_sends_legacy_request(self):
        with patch("sensores_sick.socket.socket") as sockets, patch(
            "sensores_sick.os.urandom", return_value=REQUEST_ID
        ):
            sock = sockets.return_value.__enter__.return_value
            sock.recvfrom.side_effect = [(autoip_answer(XML_ANSWER), ("192.168.1.13", 30718)), TimeoutError]
            devices = discovery_addresses({IPv4Interface("192.168.1.4/24")}, 0.5)
            sock.bind.assert_called_once_with(("", 30718))
            request = bytes.fromhex("10000000ffffffffffff123456780000")
            sock.sendto.assert_any_call(request, ("255.255.255.255", 30718))
            extended = bytes.fromhex("10000008ffffffffffff123456780102c0a80104ffffff00")
            sock.sendto.assert_any_call(extended, ("192.168.1.255", 30718))
            self.assertIn(IPv4Address("192.168.1.13"), devices)


class BinaryScanTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_documented_binary_subscription_ack_with_fragmentation(self):
        frame = bytes.fromhex("0202020200000011734541204c4d447363616e6461746120013c")
        reader = asyncio.StreamReader()
        connection = ColaConnection(reader, Mock(spec=asyncio.StreamWriter), True)
        receiving = asyncio.create_task(connection.receive())
        reader.feed_data(frame[:5])
        await asyncio.sleep(0)
        reader.feed_data(frame[5:])
        self.assertEqual(await receiving, b"sEA LMDscandata \x01")

    def test_binary_and_ascii_scans_produce_the_same_profile(self):
        binary = bytes.fromhex(
            "0001 0000 0089a27f 0200 0343 0347 27477ba9 2747813b"
            " 0000 0700 0000 00001388 00000168 0000 0001"
            " 4449535431 3f800000 00000000 ffff3cb0 1388 0002 000f 08a1 0000"
        )
        ascii_fields = (
            b"sSN LMDscandata 1 0 89A27F 2 0 343 347 27477BA9 2747813B "
            b"0 0 7 0 0 1388 168 0 1 DIST1 3F800000 0 FFFF3CB0 1388 2 F 8A1 0"
        ).split()
        self.assertEqual(parse_binary_lmdscandata(binary), parse_lmdscandata(ascii_fields))
