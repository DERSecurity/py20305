<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/DERSecurity/py20305/main/docs/assets/satori-dark.png">
    <img src="https://raw.githubusercontent.com/DERSecurity/py20305/main/docs/assets/satori.png" alt="Satori" height="88">
  </picture>
</p>

<p align="center">
  <a href="https://sunspec.org/"><picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/DERSecurity/py20305/main/docs/assets/sunspec-white.png">
    <img src="https://raw.githubusercontent.com/DERSecurity/py20305/main/docs/assets/sunspec.png" alt="SunSpec Alliance" height="60">
  </picture></a>
  &nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://dersec.io/"><picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/DERSecurity/py20305/main/docs/assets/dersec-white.png">
    <img src="https://raw.githubusercontent.com/DERSecurity/py20305/main/docs/assets/dersec-dark.png" alt="DER Security" height="32">
  </picture></a>
</p>

# py20305

**The IEEE 2030.5 / CSIP client of [Project Satori](https://open-satori.org)** —
an open-source project led by the SunSpec Alliance, DER Security,
and industry consortium members.

[![CI](https://github.com/DERSecurity/py20305/actions/workflows/ci.yml/badge.svg)](https://github.com/DERSecurity/py20305/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FDERSecurity%2Fpy20305%2Fbadges%2F.github%2Fbadges%2Ftests.json)](https://github.com/DERSecurity/py20305/actions/workflows/ci.yml)
[![Coverage](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FDERSecurity%2Fpy20305%2Fbadges%2F.github%2Fbadges%2Fcoverage.json)](https://github.com/DERSecurity/py20305/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/py20305)](https://pypi.org/project/py20305/)
[![Python](https://img.shields.io/pypi/pyversions/py20305)](https://pypi.org/project/py20305/)
[![License](https://img.shields.io/github/license/DERSecurity/py20305)](https://github.com/DERSecurity/py20305/blob/main/LICENSE)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/DERSecurity/py20305/badge)](https://scorecard.dev/viewer/?uri=github.com/DERSecurity/py20305)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/17412/badge)](https://www.bestpractices.dev/projects/17412)
[![Project Satori](https://img.shields.io/badge/Project-Satori-b7410e)](https://open-satori.org)

An open IEEE 2030.5 client for distributed energy resources, with CSIP-AUS
support. It speaks the utility's protocol so your device doesn't have to.

Point it at an IEEE 2030.5 server and it registers, discovers what the server
exposes, runs the DERControl schedule it is given, applies the resulting
setpoints to a device, and posts telemetry back.

## Install

```bash
pip install py20305
```

The base install is the protocol client. Extras add what you may not need:
`sunspec` for Modbus devices, `api` for the HTTP management API, or `all`.

## Running it as a service

```bash
pip install "py20305[cli,sunspec]"
py20305 --config client.yaml --check   # validate, print your LFDI
py20305 --config client.yaml           # run
```

One YAML or JSON file describes the server, the certificate and the devices. It
retries the connection while the server is down, registers itself only if the
server does not already know it, and stops cleanly on SIGTERM. See
[Running a client](https://dersecurity.github.io/py20305/running/)
and [`examples/client.example.yaml`](https://github.com/DERSecurity/py20305/blob/main/examples/client.example.yaml).

## Running it in a container

```bash
docker build -t py20305 .
docker run -d -v "$PWD/config:/etc/py20305:ro" py20305
```

The image carries the client and nothing else -- configuration and certificates
are mounted, never baked in. It runs unprivileged and stops in order on
`SIGTERM`. See [Running in a container](https://dersecurity.github.io/py20305/docker/)
and [`examples/docker-compose.yml`](https://github.com/DERSecurity/py20305/blob/main/examples/docker-compose.yml).

## Embedding it: talking to a server in five minutes

IEEE 2030.5 is mutual TLS throughout, and the server identifies your client by
its certificate. Your LFDI — the identifier the utility registers — is derived
from it:

```python
from pathlib import Path
from py20305.security import compute_lfdi

print(compute_lfdi(Path("certs/client.pem").read_text()))
```

Give that to whoever runs the server, then:

```bash
python examples/quickstart.py \
  --url https://server.example.com:8443 \
  --cert certs/client.pem --key certs/client.key --ca certs/ca.pem
```

That drives the print connector, which needs no hardware — it logs the controls
it would have applied. So you can exercise the whole discovery, event and
telemetry path against a real server before an inverter is wired up.

Swap in `SunSpecDeviceConfig` when you have one. Full walkthrough in the
[quickstart](https://dersecurity.github.io/py20305/quickstart/).

## What's in it

| | |
|---|---|
| **Protocol client** | Resource discovery, registration, mTLS transport, retry with backoff, redirect probing, server timebase |
| **Finding a server** | DNS-SD query over mDNS or xmDNS when no server URL is configured, as IEEE 2030.5 §6.9.2 asks of a client; optional announcement of this client so an operator can find it on their own network |
| **Event engine** | DERControl five-state machine, supersession across programs, randomized start and duration, `Response` acknowledgments |
| **Pricing** | IEEE 2030.5 Pricing function set, off by default: discovers the tariff tree and relays each active interval's price to connectors as it changes; relay-only, so the client does not act on price, the connector decides |
| **Telemetry** | DERStatus, DERCapability, DERSettings, DERAvailability, metered readings as MirrorUsagePoints, started and rediscovered for you by the runner; site and DER meters mirrored with their own roleFlags |
| **Connectors** | SunSpec Modbus over TCP, RTU and TLS, for inverters and meters; a no-hardware print connector; your own by subclass or factory |
| **Subscriptions** | Subscribe/notify as an alternative to polling, with a notification listener |
| **Runner** | A CLI, config file, connection retry and signal-handled shutdown |
| **Management API** | Optional HTTP API for observing and nudging a running client |
| **Several processes as one client** | For an embedding application: split the EndDevices between processes, share the subscription set, the event state and the request budget, hand notifications from the listener to the process acting for the device, and move devices between processes without repeating a Response or a control |
| **Observers** | Optional hooks that hand an embedding application a record of every HTTP exchange, connection event, protocol anomaly, device read and write, and audit record |

## Standards

**IEEE 2030.5-2018 and 2030.5-2023.** Both XSDs ship with the package and
validation runs against them, layered so a body that carries CSIP-AUS
extensions is checked against both the IEEE 2030.5 and the CSIP-AUS schemas. The generated bindings track 2023; a
server schema profile (`server.schema`) sends a 2018 server only what 2018
defines, plus any function it borrows from 2023, such as import and export
limits.

**CSIP-AUS**, including DOE (dynamic operating envelope) limits. The client
writes its CSIP-AUS extensions in the namespace the server declares, so it works
with servers on CSIP-AUS 1.3 (`https://csipaus.org/ns/v1.3`) and on earlier
versions (`https://csipaus.org/ns`).

The client maps one certificate identity to one end device. It registers and
drives that device, and does not fan a server-side EndDevice out across several
local ones.

## Certification

py20305 is not SunSpec CSIP certified, and using it does not make a product
certified. Certification is a property of the *product* -- the assembled
client device or system, tested as a whole -- not of a library inside it.

If you are building a client product that needs SunSpec CSIP certification,
follow the SunSpec Alliance's certification process:
[IEEE 2030.5 / CSIP certification](https://sunspec.org/ieee-2030-5-csip-certification/).

## Project Satori

*Any certified DER. Any utility program.* Satori — “awakening” — is an
open-source initiative to make any certified DER a compliant participant in
utility DER programs: point it at the Modbus port of a UL 1741 SB device —
inverter, battery, or EV — and it joins a program without a firmware rewrite.
The bundle builds on SunSpec-certified implementations contributed by
DER Security, and this repository is its IEEE 2030.5 half:

| Project | Role |
|---|---|
| [PySunSpec2](https://github.com/sunspec/pysunspec2) | SunSpec Modbus reference library, used in more than 80% of inverter-based products shipped globally |
| **py20305** (this repository) | IEEE 2030.5 client stack with CSIP and CSIP-AUS support, and a SunSpec Modbus bridge |
| Satori Scout | Phone app that finds DER on a network: a SunSpec Modbus sweep of the local subnet, and IEEE 2030.5 discovery over mDNS. A reference implementation rather than an open-source component |

Project website: <https://open-satori.org>

## Documentation

<https://dersecurity.github.io/py20305/>

## Development

```bash
uv sync --extra dev             # installs the versions uv.lock pins
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pytest tests -q                 # unit tests, no network
ruff check src tests examples scripts fuzz
mypy
mkdocs serve                    # docs at http://127.0.0.1:8000
```

There is also an end-to-end suite that runs this client against
[envoy](https://github.com/bsgip/envoy), the open-source CSIP-AUS utility
server from the Australian National University — the implementation ANU's
certification program runs on. It needs Docker:

```bash
python scripts/e2e_server.py up
pytest tests/e2e -v
python scripts/e2e_server.py down
```

The unit suite proves this client does what we believe the standard requires.
That one proves the belief survives contact with an implementation nobody here
wrote. See [Testing](https://dersecurity.github.io/py20305/testing/).

See [CONTRIBUTING.md](https://github.com/DERSecurity/py20305/blob/main/CONTRIBUTING.md).

The repository is mirrored, read-only, to
[Codeberg](https://codeberg.org/DERSecurity/py20305), which receives `main` and every
tag after each change here. Open issues and pull requests on GitHub.

## License

Apache-2.0. See [LICENSE](https://github.com/DERSecurity/py20305/blob/main/LICENSE) and [NOTICE](https://github.com/DERSecurity/py20305/blob/main/NOTICE).
