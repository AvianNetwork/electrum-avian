import unittest

from electrum.interface import (
    ServerAddr, _ExplainedNewlineFramer, MessageTooLargeError)

from . import ElectrumTestCase


class TestServerAddr(ElectrumTestCase):

    def test_from_str(self):
        self.assertEqual(ServerAddr(host="104.198.149.61", port=80, protocol="t"),
                         ServerAddr.from_str("104.198.149.61:80:t"))
        self.assertEqual(ServerAddr(host="ecdsa.net", port=110, protocol="s"),
                         ServerAddr.from_str("ecdsa.net:110:s"))
        self.assertEqual(ServerAddr(host="2400:6180:0:d1::86b:e001", port=50002, protocol="s"),
                         ServerAddr.from_str("[2400:6180:0:d1::86b:e001]:50002:s"))
        self.assertEqual(ServerAddr(host="localhost", port=8080, protocol="s"),
                         ServerAddr.from_str("localhost:8080:s"))

    def test_from_str_with_inference(self):
        self.assertEqual(None, ServerAddr.from_str_with_inference("104.198.149.61"))
        self.assertEqual(None, ServerAddr.from_str_with_inference("ecdsa.net"))
        self.assertEqual(None, ServerAddr.from_str_with_inference("2400:6180:0:d1::86b:e001"))
        self.assertEqual(None, ServerAddr.from_str_with_inference("[2400:6180:0:d1::86b:e001]"))

        self.assertEqual(ServerAddr(host="104.198.149.61", port=80, protocol="s"),
                         ServerAddr.from_str_with_inference("104.198.149.61:80"))
        self.assertEqual(ServerAddr(host="ecdsa.net", port=110, protocol="s"),
                         ServerAddr.from_str_with_inference("ecdsa.net:110"))
        self.assertEqual(ServerAddr(host="2400:6180:0:d1::86b:e001", port=50002, protocol="s"),
                         ServerAddr.from_str_with_inference("[2400:6180:0:d1::86b:e001]:50002"))

        self.assertEqual(ServerAddr(host="104.198.149.61", port=80, protocol="t"),
                         ServerAddr.from_str_with_inference("104.198.149.61:80:t"))
        self.assertEqual(ServerAddr(host="ecdsa.net", port=110, protocol="s"),
                         ServerAddr.from_str_with_inference("ecdsa.net:110:s"))
        self.assertEqual(ServerAddr(host="2400:6180:0:d1::86b:e001", port=50002, protocol="s"),
                         ServerAddr.from_str_with_inference("[2400:6180:0:d1::86b:e001]:50002:s"))

    def test_to_friendly_name(self):
        self.assertEqual("104.198.149.61:80:t",
                         ServerAddr(host="104.198.149.61", port=80, protocol="t").to_friendly_name())
        self.assertEqual("ecdsa.net:110",
                         ServerAddr(host="ecdsa.net", port=110, protocol="s").to_friendly_name())
        self.assertEqual("ecdsa.net:50001:t",
                         ServerAddr(host="ecdsa.net", port=50001, protocol="t").to_friendly_name())
        self.assertEqual("[2400:6180:0:d1::86b:e001]:50002",
                         ServerAddr(host="2400:6180:0:d1::86b:e001", port=50002, protocol="s").to_friendly_name())
        self.assertEqual("[2400:6180:0:d1::86b:e001]:50001:t",
                         ServerAddr(host="2400:6180:0:d1::86b:e001", port=50001, protocol="t").to_friendly_name())


class TestMessageSizeFramer(unittest.IsolatedAsyncioTestCase):
    """The framer that turns aiorpcx's opaque over-size warning into advice.

    Does not use ElectrumTestCase: its setUpClass calls constants.set_testnet(),
    which this fork does not define.
    """

    async def test_oversize_message_raises_explained_error(self):
        framer = _ExplainedNewlineFramer(max_size=1000)
        framer.received_bytes(b'x' * 5000)
        with self.assertRaises(MessageTooLargeError) as ctx:
            await framer.receive_message()
        # the text has to name the setting, or it is no better than aiorpcx's
        self.assertIn('network_max_incoming_msg_size', str(ctx.exception))
        self.assertIn('1,000', str(ctx.exception))

    async def test_normal_message_unaffected(self):
        framer = _ExplainedNewlineFramer(max_size=1000)
        framer.received_bytes(b'hello world\n')
        self.assertEqual(b'hello world', await framer.receive_message())

    async def test_stream_resynchronises_after_a_drop(self):
        # aiorpcx sets synchronizing=True before raising, and relies on the
        # next newline to recover. Wrapping the exception must not break that.
        framer = _ExplainedNewlineFramer(max_size=100)
        framer.received_bytes(b'y' * 500)
        with self.assertRaises(MessageTooLargeError):
            await framer.receive_message()
        framer.received_bytes(b'tail-of-dropped-message\ngood\n')
        self.assertEqual(b'good', await framer.receive_message())

    async def test_is_a_memory_error(self):
        # aiorpcx only catches MemoryError; a plain Exception subclass would
        # escape _process_messages_loop and kill the session.
        self.assertTrue(issubclass(MessageTooLargeError, MemoryError))
