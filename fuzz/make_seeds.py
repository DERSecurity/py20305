"""Write the seed corpus of each fuzz target as ``<target>_seed_corpus.zip``.

    python fuzz/make_seeds.py OUT_DIR

The XML seeds are the files in ``fuzz/corpus/``. The DNS-SD seeds are built here
with the package's own encoder: a reply that announces one server, and one that
answers a second-round query. Needs the package and Atheris installed, because it
reads the model list from the XML target.
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

from fuzz_xml_models import MODELS

from py20305.client.dnssd.discover import service_labels
from py20305.client.dnssd.wire import (
    MDNS,
    TYPE_A,
    TYPE_PTR,
    TYPE_SRV,
    TYPE_TXT,
    Record,
    encode_address,
    encode_name,
    encode_response,
    encode_srv,
    encode_txt,
)

HERE = Path(__file__).resolve().parent


def xml_seeds() -> list[bytes]:
    """Return the XML seed files."""
    return [path.read_bytes() for path in sorted((HERE / "corpus").glob("*.xml"))]


def dnssd_seeds() -> list[bytes]:
    """Return framed DNS-SD inputs in the layout ``fuzz_dnssd`` reads."""
    service = service_labels(MDNS)
    instance = (b"server", *service)
    host = (b"server-host", MDNS.domain)
    txt = encode_txt({"txtvers": "1", "dcap": "/dcap", "level": "-S1", "https": "8443"})
    complete = encode_response(
        [
            Record(service, TYPE_PTR, 120, encode_name(instance), unique=False),
            Record(instance, TYPE_SRV, 120, encode_srv(8443, host), unique=True),
            Record(instance, TYPE_TXT, 120, txt, unique=True),
            Record(host, TYPE_A, 120, encode_address("192.0.2.10"), unique=True),
        ]
    )
    ptr_only = encode_response(
        [Record(service, TYPE_PTR, 120, encode_name(instance), unique=False)]
    )
    srv_txt = encode_response(
        [
            Record(instance, TYPE_SRV, 120, encode_srv(8443, host), unique=True),
            Record(instance, TYPE_TXT, 120, txt, unique=True),
        ]
    )

    def framed(first: bytes, rest: bytes = b"") -> bytes:
        return len(first).to_bytes(2, "big") + first + rest

    return [framed(complete), framed(ptr_only, srv_txt)]


def write_zip(path: Path, seeds: list[bytes]) -> None:
    """Write ``seeds`` to a zip file, one entry per seed."""
    with zipfile.ZipFile(path, "w") as archive:
        for number, seed in enumerate(seeds):
            archive.writestr(f"seed_{number:04d}", seed)


def main(argv: list[str]) -> int:
    """Write every seed corpus to the directory named in ``argv``."""
    if len(argv) != 2:
        print(__doc__)
        return 2
    out = Path(argv[1])
    out.mkdir(parents=True, exist_ok=True)
    xml = xml_seeds()
    # Each XML seed under every model index, so both the matching model and the
    # mismatched ones start with a valid body.
    model_seeds = [bytes([index]) + body for body in xml for index in range(len(MODELS))]
    write_zip(out / "fuzz_xml_models_seed_corpus.zip", model_seeds)
    write_zip(out / "fuzz_notification_seed_corpus.zip", xml)
    write_zip(out / "fuzz_schema_validation_seed_corpus.zip", xml)
    write_zip(out / "fuzz_dnssd_seed_corpus.zip", dnssd_seeds())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
