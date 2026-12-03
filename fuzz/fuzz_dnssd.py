"""Fuzz the DNS-SD reader used for server discovery (IEEE 2030.5 §7, RFC 6762, RFC 6763).

Both halves of the multicast code read datagrams from an unauthenticated source:

- The advertiser decodes each query it receives with ``decode_questions``. A
  malformed query raises :class:`~py20305.client.dnssd.wire.DnsDecodeError`.
- ``discover`` decodes the replies to its queries and builds the servers they
  describe. It drops a malformed reply and raises nothing.

Input layout: a two-byte big-endian length ``n``, then ``n`` bytes answering the
first-round PTR query, then the bytes answering each second-round query. Any
exception other than the one named above, a hang or unbounded memory use is a
defect.
"""

from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Sequence

import atheris

with atheris.instrument_imports(include=["py20305"]):
    from py20305.client.dnssd.discover import discover
    from py20305.client.dnssd.wire import MDNS, DnsDecodeError, MulticastTransport, decode_questions

#: The responder address a reply arrives from (RFC 5737 documentation range).
RESPONDER = "192.0.2.10"


class FuzzedReplies:
    """Answer each discovery query with fuzzed bytes, as a packet source for ``discover``.

    Each reply is given the transaction id of the query it answers. ``discover``
    drops a reply whose id it did not send, and the ids are random, so without
    this the fuzzer would never get past the id check.
    """

    def __init__(self, first: bytes, rest: bytes) -> None:
        self._rounds = [first, rest]

    def exchange(  # pylint: disable=unused-argument
        self,
        transport: MulticastTransport,
        queries: Sequence[bytes],
        timeout: float,
        interface: str | None,
    ) -> list[tuple[bytes, str]]:
        """Return one reply per query, from the next round of fuzzed bytes."""
        if not self._rounds:
            return []
        payload = self._rounds.pop(0)
        return [(query[:2] + payload[2:], RESPONDER) for query in queries]


def test_one_input(data: bytes) -> None:
    """Decode the input as a received query, then run discovery against it."""
    with contextlib.suppress(DnsDecodeError):
        decode_questions(data)

    split = 2 + int.from_bytes(data[:2], "big")
    source = FuzzedReplies(data[2:split], data[split:])
    for server in discover(MDNS, timeout=3.0, source=source):
        # The client builds its DeviceCapability URL from these.
        _ = (server.dcap_url, server.function_set_path, server.is_2018)


def main() -> None:
    """Run the fuzzer with libFuzzer's command-line arguments."""
    logging.disable(logging.CRITICAL)
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
