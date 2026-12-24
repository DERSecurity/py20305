# Changelog

Notable changes to this project, newest first. Versions follow
[semantic versioning](https://semver.org/spec/v2.0.0.html): a breaking change
bumps the major version, and the release note below says so explicitly.

## [Unreleased]

Nothing yet.

## [1.3.1] - 2026-12-24

### Fixed

- **`tls_policy.connection_details()` reports the group as `None` when OpenSSL cannot give it, instead of raising (#182).** On Python 3.15 built against OpenSSL older than 3.2, `SSLSocket.group()` raises `NotImplementedError`, so a caller that logged or reported a connection's negotiated values failed on such a platform. The version, cipher suite and signature schemes are still reported.

### Security

- **`TlsPolicy` refuses an OpenSSL list operator or keyword in `ciphersuites`, `groups` and `sigalgs` (#182).** Each entry must be exactly one name. Before, an entry such as `?X25519MLKEM768`, `*X25519MLKEM768`, `X25519MLKEM768/secp256r1`, `-X25519` or `DEFAULT` in `groups`, or `ECDSA+SHA256` in `sigalgs`, was passed to OpenSSL, which read it as an instruction to add, remove or reorder names the policy did not list. `ciphers` already accepted only TLS 1.2 suites this OpenSSL offers.

## [1.3.0] - 2026-12-23

### Added

- **A TLS policy can replace the IEEE 2030.5 TLS defaults, with a post-quantum mode (#179).**
  The `tls` section, `TlsConfig.policy` and the new `py20305.tls_policy.TlsPolicy` take
  `min_version`, `max_version`, `ciphers`, `ciphersuites`, `groups` and `sigalgs`; each list
  replaces the default list for that setting instead of adding to it. `pqc: true` restricts the
  client and its notification listener to TLS 1.3 with ML-KEM key exchange (`X25519MLKEM768`,
  `SecP256r1MLKEM768`, `SecP384r1MLKEM1024`), ML-DSA signatures and `TLS_AES_256_GCM_SHA384`,
  and requires an ML-DSA client certificate. Anything beyond TLS 1.2 is outside IEEE 2030.5 §6.4,
  so it is off unless configured. The TLS 1.3 settings need Python 3.15 or later and `pqc` needs
  OpenSSL 3.5 or later; on an older platform the configuration is refused rather than ignored.
  Connection events and `SocketPair` now also report the negotiated group and signature schemes
  (`tls_group`, `tls_server_sigalg`, `tls_client_sigalg`) on Python 3.15 or later.
  The 112-bit floor on the server's certificate chain accepts ML-DSA keys and signatures. A
  policy that negotiates no CCM-8 suite, `pqc` included, runs at OpenSSL security level 2 instead
  of the level 0 the IEEE 2030.5 cipher string sets.

### Deprecated

- **`additional_ciphers` is deprecated in favor of the policy's `ciphers` list (#179).** It keeps
  working as before and now logs that it is deprecated; it cannot be combined with `ciphers` or
  `pqc`.

### Fixed

- **`from_xml` rejects text beside the child elements of an IEEE 2030.5 or CSIP-AUS element with `XmlParseError` on every supported xsdata release, and the lock moves to xsdata 26.12 and xsdata-pydantic 26.12 (#178).** xsdata 26.12 accepts and drops stray text after a child element in a type with a wildcard, such as `<DeviceCapability><TimeLink href="/tm"/>x</DeviceCapability>`, where earlier releases raised. `from_xml` now checks for that text itself before xsdata parses the body. The check matches the IEEE 2030.5 and CSIP-AUS namespace URIs exactly, so text inside an element from any other namespace, carried in a wildcard, is not checked. Only XML whitespace (space, tab, carriage return and line feed) is allowed beside child elements, so a non-breaking space is rejected. A comment or processing instruction is not a child element, so `<currentTime>1<!-- note --></currentTime>` still parses.

### Security

- **The client now refuses a server whose certificate chain is weaker than 112-bit security
  (#164).** The mandatory AES-128-CCM-8 suite needs OpenSSL's security level 0, which also
  switches off OpenSSL's own key-size and signature checks during chain verification, so a
  server chain with a 1024-bit RSA key or a SHA-1 signature was accepted. Right after the
  handshake, before any request is sent, every certificate in the server's verified chain, the
  root included, must now have at least a 2048-bit RSA or DSA key or a 224-bit elliptic-curve
  key, and be signed with SHA-256, SHA3-256 or longer. These are the checks of OpenSSL's security
  level 2, except that SHA-224 signatures are refused too. As at level 2, a self-signed root's
  own signature hash is not checked, since the root is trusted by being in the trust store. On
  Python 3.11 and 3.12, which cannot return the verified chain, the server's own certificate is
  checked. A connection that fails the check, including one whose certificate cannot be parsed,
  is closed and the request fails with a certificate error that names the certificate and the
  reason. The check is always on and has no setting to turn it off. This is a security fix
  rather than a breaking change, so it ships in a minor release: a client that reaches a server
  with a weaker chain on 1.2.1 is refused on 1.3.0, so reissue that server's certificates before
  upgrading.

## [1.2.1] - 2026-12-17

### Fixed

- **Schema validation reports a namespace URI with a brace as a parse error instead of raising
  `ValueError` (#157).** A body that declared a namespace such as `xmlns="urn:x}"` and then a
  relative namespace URI passed the parse, because libxml2 logs the bad URI as a non-fatal error
  and lxml returns the tree when the last message is only a warning. lxml then reported a tag
  such as `{urn:x}}DeviceCapability`, and `validate_xml`, which is documented to raise nothing,
  raised `ValueError`. `ServerProfile.borrowed_in` raised it instead of `XMLSyntaxError`. Every
  element and attribute name is now checked with `lxml.etree.QName` at parse time, so any name it
  rejects is an XML parse error. The `fuzz_schema_validation` target found it.

- **A client whose resources are all subscribed now detects an upstream restart or failover and
  rediscovers (#158).** Subscriptions suppress the resource polls, and only those polls counted
  toward restart detection, so the connectivity heartbeat could fail for any length of time
  without the recovery that follows a sustained outage. The heartbeat now counts: three failed
  probes followed by an answer trigger full rediscovery. Separately, the periodic SubscriptionList
  reconcile now treats a 404 on the client's own SubscriptionList, or a 403 when the server also
  refuses the EndDevice that links it or serves another device's EndDevice at its path, as a
  server that does not hold the client's registration, such as a failover to a server without its
  state, and triggers rediscovery. A 403 on the list alone, from a server that still serves the
  EndDevice, is logged and the reconcile skipped, as before, also when that EndDevice is outside
  the client's device filter. Before, a 403 was always logged and ignored, and a 404 was read as an
  empty list, so every subscription was POSTed again to a server that could not accept them, while
  the client kept using resource paths and subscriptions that server did not hold. On that refusal
  the client now forgets the subscriptions the server does not hold, so rediscovery subscribes
  again even when the server serves the same paths with an empty list. Before rediscovery after a
  refusal or an upstream restart, the client registers its own EndDevice if the server no longer
  lists it, as comms-loss recovery already did. All three recoveries now read the EndDeviceList
  link from a fresh DeviceCapability, so a server that lists EndDevices at another path is checked
  and registered with at the right one, and they register one at a time, so two recoveries that
  start together send one registration, not two.

  **Rediscovery started by a scheduled poll now completes (#158).** Rediscovery stops every poll
  task before rebuilding, including the poll that started it, so a restart detected by a poll, or
  a 404 on a polled resource, cancelled its own recovery part way and left no poll scheduled.
  `shutdown()` now also stops a rediscovery a poll started, within its `timeout`, and no
  rediscovery starts once shutdown has begun. A rediscovery running in a task of the host's is
  left to that task.

  These fixes add backward-compatible API: `SubscriptionManager.forget_refused()`, the
  keyword-only `raise_on_refusal` argument of `SubscriptionManager.reconcile_with_server()`
  (default `False`), and `PollScheduler.detached_caller`.

## [1.2.0] - 2026-12-04

### Added

- **The notification listener can send `Retry-After` when the host does not take a notification (#132).** `NotificationServer(forward_retry_after=...)` takes a whole number of seconds. When `forward` raises, the listener's 503 then carries `Retry-After: <seconds>` (RFC 9110 §10.2.3), so a server that honors the header knows when to deliver the notification again. A value that is not a positive whole number is refused when the listener is built. Without it, the 503 carries no `Retry-After`, as before.

  **One client process can fetch the DERPrograms that several processes share, and feed them to the others (#132).** A host application that runs several client processes for one certificate and splits the EndDevices between them used to have each process fetch, poll and subscribe to the DERPrograms of its own EndDevices, so a program serving EndDevices in several processes was read once per process. `CsipClient(assignments=[...])` builds a process that walks no EndDevice: it reads the FunctionSetAssignments it is given by href (or the DeviceCapability's DERProgramListLink), the DERProgramLists they name, and each DERProgram once, with its DERControlList, DefaultDERControl and DERCurveList; polls them; subscribes to them when it has a subscription manager; applies and answers no control; and awaits `on_programs_read` with the assignments it has just read. `set_assignments()` changes the set at run time without a rediscovery, reading only what is new. `CsipClient(program_source=...)` builds a process that walks its EndDevices and FunctionSetAssignments as before but takes the DERPrograms, with their controls, from a `ProgramSource` (`programs_for(assignment_href)`) instead of the server; it subscribes to none of them, does not act on notifications about them, and runs its event processing on them as on programs it fetched. A client built with `assignments` is a `ProgramSource`, and `program_record()` and `program_from_record()` convert a program's state to and from JSON types for a host that passes programs between processes. Both options are off by default. See "Fetch shared programs once" in the guide "Running one client in several processes".

- **The SunSpec connector applies the voltage and frequency ride-through curves (#135).**
  `opModLVRTMustTrip`, `opModLVRTMayTrip`, `opModLVRTMomentaryCessation`, the three
  HVRT curves, and the LFRT and HFRT must-trip and may-trip curves are written to
  SunSpec models 707 to 710 instead of being answered "not supported". The curves
  of one model share a curve set, so they are staged and adopted together, and then
  the function is enabled. A curve no control sets keeps the device's own points.
  The device's own curves and enable state come back when the controls end; that
  record is kept in memory, so a restart during an active ride-through control
  records the curves then in force as the device's own. A
  device without the trip model, without a writable curve set, or without the curve
  a control sets still answers "not supported" (status 251). A point that does not
  fit its register, or a curve with more points than the device holds, is refused
  before anything is written (status 253). The model 702 `CtrlModes` trip bits are
  now reported as the matching ride-through bits of `modesSupported` and
  `modesEnabled`, for the curves the device implements in a writable curve set.

- **The SunSpec connector applies the IEEE 2030.5-2023 var, VA and delta controls (#136).**
  `opModTargetVar` is written to model 704 `VarSet` in the `VARS` mode. `opModDeltaW`
  and `opModDeltaVar` add the delta to the model 701 `W` or `Var` reading taken when the
  control starts and write the sum as an absolute setpoint; the same delta applied again
  does not add it twice, and `bidirectional` 2 (SHALL NOT) stops the setpoint at zero.
  Withdrawing one of the controls that share a model 704 setpoint while another still holds
  it writes the remaining control's setpoint again instead of lowering the enable (the
  record of which controls hold a setpoint is in memory, so after a restart or handover it
  covers only the controls applied since), and
  `opModTargetW` now writes its setpoint before raising the enable.
  `opModMaxLimPctWAbsorb` is a percent of the device's own `WChaRteMax` (setMaxChargeRateW)
  from before the first charge limit, held to `WChaRteMaxRtg`, and shares model 702
  `WChaRteMax` with the other charge limits, the lowest applying. `opModMaxLimVarInject`,
  `opModMaxLimVarAbsorb`, `opModMaxLimPctVarInject`, `opModMaxLimPctVarAbsorb`,
  `opModMaxLimPctVAInject` and `opModMaxLimPctVAAbsorb` lower the model 702 `VarMaxInj`,
  `VarMaxAbs`, `VAMax` and `VAChaRteMax` settings while in force: two limits on one setting
  hold the lower, nothing goes above the device's own value or the rating, and the device's
  own value is written back when the last limit clears. That record is kept in memory, so
  after a restart during such a limit the clear leaves the setting as it is. A percent var
  limit of `%statVarAvail` is declined, since a fixed setting cannot follow it. Fixed active
  and reactive power now also report the target and delta bits of `modesSupported` and
  `modesEnabled` on a device with model 704's absolute setpoint, and the DERControlType2
  limits are offered only for the settings the device implements with a non-zero rating.
  `opModFreqWatt`, `opModWattPF`, `opModTargetV`, `opModFixedV` and the grid-connect and
  island permits stay unsupported, because no SunSpec DER model expresses them.

- **The OpenSSF Scorecard checks now run on `main` and the score is public (#138).** A workflow
  scores the repository's security practices after each push to `main` and weekly, publishes the
  result to <https://scorecard.dev/viewer/?uri=github.com/DERSecurity/py20305>, and reports the
  findings as code scanning alerts. The README shows the score as a badge, beside the project's
  OpenSSF Best Practices badge (<https://www.bestpractices.dev/projects/17412>).

- **The parsers that read data from a server or the local network are fuzzed with ClusterFuzzLite
  (#139).** Atheris targets in `fuzz/` cover XML deserialization of IEEE 2030.5 resources, the
  notification listener's body handling, schema validation of received XML, and DNS-SD discovery
  replies and queries. The `fuzz` workflow runs them for ten minutes on pushes to `main` that
  change the package, and on demand, and builds them without running them on pull requests that
  change the targets or their build. The build image is pinned by digest and kept current by
  Dependabot. CI also measures branch coverage. `docs/testing.md` explains how to run a target
  locally in Docker.

- **`py20305.connectors.shared_link` gives a connector the per-port lock the SunSpec connector uses (#145).** `serial_link(serial_port)` returns the one `SharedLink` a process has for that port: a fair, first-in-first-out thread lock, used as a context manager around one request and response, with `acquire(timeout)`, `release()` and `guard(callable)`, and with `port_name`, the name to open the port under (the first name given for it). A connector outside this package that drives devices on a serial port the SunSpec connector also uses must take its lock from here, because a lock of its own would not order its requests against the SunSpec connector's. `shared_link(key)` is the same registry for a link that is not a serial port.

### Changed

- **The management API routes now carry their own summaries and plain descriptions (#140).** Every route of the client router has a written summary in place of one generated from its function name, and each description says what the call does and returns. Descriptions no longer refer to a particular console's buttons or banners, design notes moved into code comments, and the conformance-test routes say which test they serve. Routes, parameters and responses are unchanged.

- **A serial SunSpec device's `endpoint_id` now includes its unit ID (#145).** It was `rtu:<serial_port>`, the same for every device on a port, so device telemetry records, diagnostics entries and the meter-role hint merged the devices on one RS-485 trunk. It is now `rtu:<serial_port>#<unit_id>`, for example `rtu:/dev/ttyUSB0#2`. A consumer that matches the `endpoint` of device telemetry records against the old form must be updated. Modbus TCP endpoints are unchanged (`host:port`).

- **CI tests Python 3.15, the version the published image runs (#147).** The Linux test matrix is 3.11, 3.12, 3.13 and 3.15, with 3.12 on Windows and macOS, and the package classifiers list 3.15.

### Fixed

- **A status=1 notification for a subscription the client does not hold no longer stops it from subscribing to the resource (#131).** A server may answer the client's own DELETE of a subscription with a status=1 notification, and one that hands a subscription number out again may send one naming a URI the client holds for another resource. The client took either as a server cancellation and skipped the resource in auto-subscribe until the next reconnect. It now ignores a status=1 notification whose `subscriptionURI` is not an active subscription of its own to the notified resource. The URIs are compared by path and query, so a server that names the subscription by an absolute URI where its `Location` gave a path, or the other way round, still has its cancellation honored as before.

- **A DERProgram poll that runs during or after an incomplete rediscovery no longer cancels events the server still serves (#133).** The poll could run while a rediscovery was rebuilding the discovered state, or after one failed partway, prune a program the walk had not reached, and cancel its events, so an acknowledged event got no further Response. A DERProgram refresh now waits for a running rediscovery to finish rebuilding the state, and a rediscovery waits for a refresh already running before it clears the state. After a failed rediscovery, the poll refreshes only the controls of the programs it already knows and leaves program removal to the next rediscovery that completes. A failed rediscovery is now retried on its own, after 30 seconds and then at doubling intervals up to 10 minutes, so a single failed pass no longer leaves the state partial until a notification or a reconnect. A rediscovery that completes after failed passes compares against the programs held before the first failure, so a program removed meanwhile still has its events cancelled.

- **A mode no event or default governs reverts to the device's own setting, and a
  value removed from a DefaultDERControl stops at once (#137).** When an event ends
  and no DefaultDERControl names a mode it set, the mode is withdrawn, connect and
  energize included, so a device an event disconnected no longer stays
  disconnected (IEEE 2030.5-2023 §10.10.4.2.1; CSIP §4.4.2). A value the server
  removes from a DefaultDERControl falls to the next program's default that names
  it, or is withdrawn, and the removal is answered with status 6 when the
  default's responseRequired asks for it. After a server status=1 cancellation, a
  re-established subscription or a short loss of contact, the client reads the
  affected subscribed resources at once rather than at the next scheduled poll
  (IEEE 2030.5-2023 §8.9.3.4 f and g).

- **`from_xml` raises `XmlParseError` for text between child elements (#139).** xsdata raises
  `TypeError` for well-formed XML with stray text after a child element in a type that has a
  wildcard, such as `<Time><currentTime>1</currentTime>x</Time>`. `from_xml` wrapped only
  `ValueError`, so a server could make `HttpClient.get` raise a bare `TypeError` instead of
  `Sep2PayloadError`. The fuzzer found it.

- **SunSpec devices that share a serial port no longer interleave their Modbus requests (#145).** Two or more `transport: rtu` devices with the same `serial_port` and different `unit_id`s were serialized per device only, while pysunspec2 keeps one serial client per port, so requests from different devices overlapped on the RS-485 trunk and nearly every read failed with a CRC error or a response timeout. Every device on a port now shares one lock per port, held for a single request and response and covering the scan at construction, reads, writes and reopening the port. Waiters take the port in the order they asked, so a device that does not answer costs the others one response timeout per request and cannot starve them. Each serial device runs its requests on a worker thread of its own, so devices waiting for a busy port do not hold the threads of the event loop's default executor, which host name lookups and other blocking work also use. A serial port that fails (an adapter unplugged, for one) is now closed and reopened on the next request, including during the scan of a device created after the failure; before, the connector's reconnect did nothing for a serial device, and the port stayed dead until the process restarted. The connector decides that the port failed by asking the open handle for its input count, not from the error a request raised, because on Linux an unplugged adapter first fails with `termios.error`, which is not an `OSError`. The port is reopened once per failure, however many devices saw it. A response timeout or a CRC error does not reopen the port. Port names are compared after resolving symbolic links on POSIX, and without case or the `\\.\` prefix on Windows, and every name for a port reaches one open handle, opened under the first name given. A name looked up before its adapter is plugged in is resolved again once the adapter appears. A device whose `baudrate` or `parity` differs from the port's now fails at creation with a permanent `ConnectorConnectionError`, instead of a pysunspec2 error that the registry retried on every access. A port that cannot be opened at creation raises a `ConnectorConnectionError` that is retried. Modbus TCP devices are unchanged: each has its own connection, so unit IDs behind one Modbus TCP gateway are still sent concurrently and the gateway orders them. Not exercised against RS-485 hardware; the tests run pysunspec2 against a simulated half-duplex trunk.

- **Follow-ups to the shared-program, status=1 and management API changes (#147).** `set_assignments()` no longer makes `acts_for_resource()` return True for every href while it reads the new assignments: it took the rediscovery lock, so a host that routes notifications by `acts_for_resource()` saw the process claim resources of the assignments it was dropping. Status 2, 3 and 4 notifications now end the subscription the client holds when the server names it by an absolute URI where its `Location` gave a path, or the other way round, as status 1 already did. A program that is gone after a rediscovery also drops the last DefaultDERControl read for it, so a program served again later under the same href does not fall back to the old one when its default cannot be read. The management API's `POST /logevents` and `POST /certtype` read a JSON body sent with `Content-Type: application/json; charset=utf-8` instead of ignoring it, and `POST /certtype` without both `cert_path` and `key_path` answers with an error instead of `{"status": "ok"}`.

  **Clearing a SunSpec charge or discharge rate limit restores the installation's setting instead of the nameplate rating (#147).** `WChaRteMax` and `WDisChaRteMax` are the device's `setMaxChargeRateW` and `setMaxDischargeRateW`, settings the installer makes (IEEE 2030.5-2023 10.10.4.4.3), and CSIP 4.4.2 returns a DER with no control in force to the setting the interconnection specifies. When the last opModMaxLimWAbsorb, opModMaxLimPctWAbsorb or CSIP-AUS opModLoadLimW clears, `WChaRteMax` now goes back to its value from before the first limit, and when opModMaxLimWInject clears, so does `WDisChaRteMax`. Both used to be set to their ratings, which raised a device the installer had set below nameplate to its full rate. A clear with no limit in force writes nothing, so an event end that clears modes the event never set leaves both settings alone. The value is held in memory: after a restart during an event, the clear leaves the setting as it is, unless it reads 0 W, an ended 0 W limit that would stop the battery, which the clear sets to the rating.

- **`validate_xml` reports a name with an undeclared namespace prefix as a parse error
  instead of raising `ValueError` (#148).** libxml2 treats an unresolved name such as `<a:b>`
  or `<:>` as a non-fatal namespace error, and lxml returned the tree when a namespace warning,
  such as a relative namespace URI, followed it in the same body. `validate_xml` then raised
  `ValueError` rather than returning its errors, and `ServerProfile.borrowed_in` raised
  `ValueError` rather than `lxml.etree.XMLSyntaxError`. Both now treat such a body as malformed
  XML. The fuzzer found it.

### Security

- **Two XML parses no longer expand entities, and two log lines escape line breaks in peer values
  (#138).** `validate_notification` and `schema_editions.borrowed_items` parsed their input
  with lxml's default parser, which expands entities declared in the document. Both now use the
  parser every other inbound parse uses, with entity resolution and network access off, so a
  DOCTYPE cannot add elements the checks then act on. `diagnostics.report` and the notification
  listener's `xsi:type` debug line escape CR and LF before logging, so a value from a server or a
  request cannot forge log entries through those two lines. With `exc_info`, `report` logs the
  traceback, including chained exceptions, escaped on the same line as the message, because an
  exception message can carry a server's response body; the record no longer sets `exc_info`.
  The diagnostics store keeps the original message.

- **Every log record from the package's own loggers is now one line, with CR and LF escaped
  (#141).** Many log lines carry values a peer controls: an href, a server's response body, an
  exception message, an mDNS instance name. A CR or LF in such a value used to start a new line
  in the log, so a server or a device on the network could forge log entries. Each `py20305.*`
  logger now escapes CR as `\r` and LF as `\n` in the final message, after `%`-interpolation. A
  traceback from `exc_info` or `logger.exception`, chained exceptions included, and a stack from
  `stack_info` are appended to the message on the same line and escaped with it. Records keep
  their logger name, level and caller, so per-logger configuration is unaffected, and nothing is
  formatted for a level that is disabled. The package sets no logger class or record factory and
  installs no handler or formatter: it adds a filter to its own loggers only. A handler that read
  `record.exc_info`, `record.stack_info` or `record.args` from these loggers now finds them empty;
  the traceback, stack and arguments are in the message text. Loggers of other libraries, such as
  aiohttp's, are not changed.

- **The container image, the release build and CI now install only pinned, hash-checked dependencies (#142).**
  The image's dependencies are the versions `uv.lock` pins, the ones CI tests
  against, and pip checks each file against the hash recorded in the lock, so a
  rebuild of the same release installs the same versions rather than whatever was
  newest that day. The base images are pinned by digest, the GitHub Actions the
  workflows use are pinned to full commit hashes, and the sdist and wheel are
  built with the setuptools version the lock pins instead of one downloaded at
  build time. `pip install py20305` is unchanged: it still resolves the ranges in
  `pyproject.toml`. Building from source now requires setuptools 77 or later,
  the first release that reads the `license = "Apache-2.0"` expression the
  package metadata uses; the previous floor of 68 could not build it.

- **The `--discover` listing escapes CR and LF in what a DNS-SD answer supplies (#147).** The instance name, DeviceCapability URL, transport, level and function-set path come from mDNS records any host on the segment can publish, and were printed as received, so a crafted record could add lines to the listing an operator reads to choose a server.

## [1.1.0] - 2026-11-30

### Added

- **The SunSpec connector writes an `opModFixedVar` with `refType` `%setMaxW` as model 704 `VarSetMod` `W_MAX_PCT` (#107).** It was declined with status 251, although model 704 has a matching mode. Model 704 does not say whether `W_MAX_PCT` is a percent of `WMax` or of `WMaxRtg`, so the base is the device's own. Closes #106.

- **A client can adopt the subscriptions the server already holds for it instead of creating them again (#109).** A client that takes over from another instance of itself, with the same certificate and notification address, used to POST a further subscription for every resource, and a server that does not treat that POST as a renewal (IEEE 2030.5-2023 §8.9.3.4) delivered every notification once per set. With `subscription.adopt_existing: true` the client reads every page of its EndDevice's SubscriptionList when it connects, takes over each subscription whose notificationURI is its own and whose resource it subscribes to, and POSTs only for the rest. The notificationURI comparison ignores the case of the scheme and host, an explicit default port, percent-encoding case and a trailing slash, so a server that echoes an equivalent form is still recognized. `subscription.remove_duplicates: true` also DELETEs further copies of its own subscriptions. A subscription with any other notificationURI is never adopted or removed, nor taken as ours when the client later reconciles with the SubscriptionList, and a server that does not return the list is logged and the client subscribes as before. Embedding code can call `CsipClient.adopt_subscriptions()` or `SubscriptionManager.adopt_existing()`. Both settings are off by default. An adopted subscription is renewed at once under `renewal_method: put`, and on the renewal task's first pass under `post`.

  **A client can stop without DELETEing its subscriptions (#109).** `subscription.unsubscribe_on_close: false`, or `CsipClient.shutdown(unsubscribe=False)`, leaves the subscriptions on the server, for an instance that hands over to another instance with the same identity, which adopts them. The default, `true`, keeps the DELETE on shutdown.

- **`ConnectorDispatcher` takes an optional `command_intercept`, which can take a translated write before it reaches the connector (#110).** A host application implements `CommandIntercept.intercept(write)` and receives an `InterceptedWrite` (LFDI, control, parameters, origin, apply path, and the applied and causing mRIDs) after the command gate has permitted the write, for every write that names a device by LFDI. Returning `True` takes the write: the connector is not called, the command observer records nothing, no device write is reported to telemetry, the write history keeps the write with the new outcome `intercepted`, and the caller sees success. Returning `False` applies the write as before. An exception is kept in the write history as a failed write and raised to the caller. With no intercept, nothing changes.

- **The SunSpec connector reports the state of charge (#111).** `SunSpecModbusConnector.fetch_monitoring()` adds `SoC`, in percent, from the first source the device has and populates: model 713 `SoC`, model 802 `SoC`, model 713 `WHAvail` over `WHRtg`, then model 124 `ChaState`. The first three are energy-based; model 124 is last because `ChaState` is a percent of the amp-hour rating. Model 802 and model 124 are read only when no earlier source gave a value, and a failed read of either is skipped for the same interval as model 713. `SunSpecConnector.fetch_status()` reports the same value as DERStatus `stateOfChargeStatus`, in hundredths of a percent.

- **The repository is mirrored, read-only, to Codeberg at
  <https://codeberg.org/DERSecurity/py20305> (#112).** A workflow pushes `main` and every
  tag there after each change on GitHub, which gives the project a copy hosted in the EU.
  Issues and pull requests stay on GitHub.

- **Several client processes can share one subscription set (#113).** A host application that runs several client processes for one certificate has one EndDevice and one SubscriptionList at the server, and each process used to subscribe to every resource again, so the server delivered each notification once per process. `SubscriptionManager(store=...)` takes a `SubscriptionStore`; give every process the same one and a process makes no POST for a resource another process subscribed to, and classifies a notification by a record another process wrote. The manager writes each renewal, new href and server cancellation back to the store, and writes a renewal back only if no cancellation was recorded while it was in flight. A cancellation by the server with status 1 stops every process sharing the store from subscribing to that resource again until a reconnect. Records use the `to_checkpoint()` entry format, which now also carries `is_list_subscription` and `resubscribe_suppressed`. The default, `MemorySubscriptionStore`, keeps the records in the process as before. See the guide "Running one client in several processes".

- **A host application can split one client's EndDevices between processes (#114).** Four optional parameters, each off by default: `CsipClient(device_filter=...)` (a callable, or a `DeviceSet` of hrefs and LFDIs) limits the EndDevices a process discovers, acts for and responds for, and a process with a filter never cancels a subscription another process may need; `CsipClient(own_end_device=False)` leaves the client's own-EndDevice work (subscription renewal, reconciliation and cancellation, EndDevice registration and re-registration, telemetry for the client's own LFDI, including a site meter mirrored under it) to another process, and sets the new `SubscriptionManager(maintains_set=False)`, so the process never renews, cancels or removes a shared subscription, even when asked to with `shutdown(unsubscribe=True)`; `NotificationServer(forward=...)` hands each notification's body to the host and answers 201 only after the host has taken it, 503 if it could not, and `CsipClient.process_notification()` acts on it in the process that reads it and raises any error from acting on it, a failed rediscovery or DERControl fetch included, so the host can retry it; `CsipClient(request_limiter=...)` is awaited before every request to the server, so processes can share one request budget; an exception from the limiter reaches the caller unchanged, without a retry.

- **EndDevices can move from one client process to another without a repeated Response or control (#115).** With `CsipClient(event_state_store=...)` the event processor saves a snapshot of each EndDevice's events, randomized timing, applied default and loss-of-communications boundary to a shared `EventStateStore`, and records each Response as it is posted. `release_devices()` waits for event work already running for the devices, then hands them over without posting or writing anything, and raises if their state cannot be saved; `take_over_devices()` loads their state, rediscovers, carries each event on with its timing, applies a running event only to a device that never received it, and returns False without resuming anything when its rediscovery failed. A Response already posted for a device is not posted again even when no snapshot was saved, and a loss-of-communications boundary or opt-out carried by a device applies to that device only. Each device's randomization offsets for an event are shared through the store, so a device moved to another process keeps the timing it drew. Without a store nothing changes.

- **The client reads the aggregation an EndDevice represents (#116).** IEEE 2030.5-2023 §8.7 lets an EndDevice represent several devices, with a `distribution` (AggregationDistributionType: Uniform, Prorate or Priority) that says how its controls are shared among the members. Discovery now reads, for each EndDevice that carries a non-zero `distribution` or an aggregation link, its AggregatedDeviceList and, for a Priority distribution, its AggregationPriority, as Annex C.3 describes, and reads them again on each EndDeviceList refresh and on a poll of their own at the list's `pollRate`, which a subscription never suppresses. The result is an `AggregationInfo` on the EndDevice's state, also returned by `CsipClient.aggregation(lfdi)`: the distribution, the members (with the ones the server marked disabled before removal, §8.7.3.1) and the priority order. A list or a priority that cannot be read, including on a timeout, is logged; the previous read's members and priority are kept. `CsipClient.register_aggregated_device` POSTs a member to an AggregatedDeviceList, after an `sFDI` query (§8.7.3.2) so a member the list already holds is never posted again. Sharing a control across the members stays with the application; see the guide "Aggregations".

- **`Sep2Client.seconds_since_contact()` and `get_list(..., absent_as_empty=False)` (#127).** `seconds_since_contact()` returns the seconds since the last reachable round-trip on the monotonic clock, or `None` before the first. `get_list` with `absent_as_empty=False` raises the new `Sep2ListNotFoundError` (a `Sep2ProtocolError` with status 404) for a first-page 404 instead of returning an empty list, for a caller that must tell a list the server does not serve from an empty one.

### Changed

- **CI tests a locked set of dependencies, and the release SBOM says so (#98).** `uv.lock` pins the versions CI installs, so a new upstream release cannot change what CI tests until a Dependabot pull request updates the lock. The lock does not ship: `pip install py20305` still resolves the ranges in `pyproject.toml`, and a weekly `Latest dependencies` workflow tests the newest versions those ranges allow. Set up a development environment with `uv sync --extra dev`. The release SBOM now records its dependency resolution as `tested-lock`: the versions the lock pins and the test suite runs against, which a consumer resolving the ranges may not get.

- **The default `doeModesSupported` and `doeModesEnabled` follow the DOE limits a connector implements (#99, closes #62).**
  A connector that did not return the bitmaps made a CSIP-AUS server read all four limits as supported
  and the export and import limits as enabled, whether or not it implemented them. Both now default to
  the limits whose `update_op_mod_*_lim_w` method the connector overrides (a plugin-backed connector
  counts the limits its live offer carries), so a connector implementing none reports `0`. A connector
  that implements all four now defaults `doeModesEnabled` to `0x0F` instead of `0x03`. A value the
  connector returns still wins.

- **A DefaultDERControl now sets the modes no active event controls, including on a device that has an event running (#100).** IEEE 2030.5-2023 §10.10.4.2.1 manages each control mode by the default when no active DERControl holds it. The initial default pass used to leave out every device with an active event, so a default that arrived or changed during an event reached none of its modes until the event ended. It now sends each device the default without the modes the running events hold there, as the end-of-event fallback already does, and a default naming only held modes writes nothing. A default that names no control mode still waits for the device's events to end. A mode is also left out when the default of a higher-priority program names it, and a mode freed after the default was written without it is written on the next poll. This changes what the client writes to a device during an event. Closes #64.

- **Each EndDevice now draws its own event randomization (#115).** This changes what a single-process client does too. Before, a client drew one randomizeStart and one randomizeDuration offset per event and moved every EndDevice it acts for as one block. IEEE 2030.5-2023 §10.2.3.2.2 and §10.2.3.2.3 have each device draw its own, to keep a group of devices from acting at the same moment (§10.2.3.1). Each device is now dispatched, answered for with ACTIVE and COMPLETED, and fallen back to its DefaultDERControl at its own randomized start and end; the event is ACTIVE from the first device's start to the last device's end, and supersession compares each device's own window. A successive event starts on each device where the earlier one ended on it (§10.2.2.3 rule m.1), and an event received after its start begins on each device at the current time plus that device's start offset (rule k), which the client did not apply before. A device whose own window has already ended when the event arrives is answered EXPIRED and not dispatched (rule j). Events without randomization behave as before. Under a `group_lookup` the program's devices share one draw. `EventStateStore.claim_offsets` and `forget_offsets` now take the device href, and `RandomizationCache` keys its offsets by event and device.

- **The container image is built on Python 3.13 (#124).** The base moves from
  `python:3.12-slim` to `python:3.13-slim`, the top of the range this project
  supports and tests. An image built before this change keeps working; nothing
  in the client's behavior depends on the interpreter's minor version, and the
  wheel installed inside the image is the same one PyPI serves. The pinned
  development and documentation dependencies and the workflow actions move to
  their current releases in the same change.

- **The price stream relays an interval that ends with no interval after it (#127).** When the active TimeTariffInterval ends, is cancelled or is removed with its RateComponent or TariffProfile, and none follows, connectors' `notification_price` now receives it with transition `completed` (its effective end has passed) or `cancelled`, as the control stream does. Before, nothing was relayed and a connector kept the expired price through the gap. A connector that ignores `transition` re-applies the ended price, so it behaves as before.

### Fixed

- **A client built from `CsipClient` alone now writes CSIP-AUS extensions to a CSIP-AUS server (#99, closes #79).**
  Discovery detected CSIP-AUS but never copied the result to `Sep2Client.csip_aus_mode`, so the
  DERCapability PUT carried no `doeModesSupported` unless the embedding application set the flag
  itself. The HTTP client now follows what each discovery detects, so rediscovery picks up a server
  that adds or drops the CSIP-AUS declaration. A value assigned to `Sep2Client.csip_aus_mode`, or
  implied by a configured `extensions` list, still wins over detection in both directions. Assigning
  `None` returns the flag to following discovery. An embedding application that copied
  `state.csip_aus_mode` into `Sep2Client.csip_aus_mode` after `connect()` should drop the copy, since
  an assigned value now pins the flag.

  **A refused readings POST no longer costs two posting intervals of readings (#99, closes #90).**
  A 400 or 404 on the readings POST dropped that cycle's readings, and the next cycle only re-created
  the MirrorUsagePoint. The cycle now re-POSTs the MirrorUsagePoint once and posts the same readings
  to the new location, with `nextUpdateTime` from the read-back postRate. A second refusal or a
  failed re-POST resets the state and retries on the next cycle as before, and a 403 still blocks
  the device.

  **`GET /api/v1/time` answers when the head-end publishes Time only on its FunctionSetAssignments (#99, closes #11).**
  With no DeviceCapability Time the client held one observation per FSA and no global one, and the
  endpoint answered 503. It now answers from the FSA observation with the lowest `quality`, preferring
  one still being renewed and then the most recent. The response gains `scope` (`global` or `fsa`),
  `fsa_href` and `spread_seconds`, the largest difference between the FSA offsets, counting only
  fresh observations while any is fresh; `local_time` and the time zone fields come from that FSA's
  Time resource. A rediscovery that cannot read an EndDevice's FSA list keeps the observations of the
  FSAs that device listed before. The 503 for no observation of any scope is unchanged.

- **A device withdrawn from a DERProgram stops receiving that program's controls on the next program poll (#100).** The refresh used to prune whole programs only, so a device whose function set assignment was withdrawn kept being a dispatch target until a full rediscovery. `DeviceMapping` gains `remove_pair`, and the refresh drops each (program, device) pair no current assignment names. A device whose program list could not be read or was not served keeps its pairs, and a device mapped through the DeviceCapability program list is not unmapped. Closes #13.

  **The event that takes a mode from a superseded event can release it when it ends (#100).** The superseded event kept its registration for the modes taken from it until it ended, so when the superseding event ended first, or a third event was running on the device, the mode stayed on the device. `ActiveModeTracker.release` removes named modes from one registration, and supersession now calls it. Closes #60.

  **A control whose every mode the connector does not implement is answered as rejected, not reported ACTIVE (#100).** The dispatcher raises `ModeNotSupportedError` when a DERControl or DefaultDERControl translates to at least one mode and the connector implements none of them, which is reported as status 251 (252 for a 2018 server). A control that applies at least one mode behaves as before. A mode the connector declines while applying it, such as `opModMaxLimWAbsorb` on a device with no absorb limit, is skipped the same way: the control's other modes are still written, and it is rejected only when no mode was applied (#107). A default control with no implemented mode is no longer retried and warned about on every poll. Closes #63.

- **The SunSpec Modbus connector reports and writes the IEEE 2030.5 values it was getting wrong, and declines controls it cannot apply (#101).**
  DERCapability and DERSettings `modesSupported` and `modesEnabled` are now the DERControlType
  bits of the controls the connector applies, not the SunSpec `CtrlModes` bits, and
  `rtgNormalCategory` and `rtgAbnormalCategory` count from 1 as IEEE 2030.5 numbers them. A
  curve's `yRefType` now selects the SunSpec curve reference, and a curve whose `yRefType` has
  no SunSpec equivalent is declined. A volt-var curve with no `vRef` writes 100% of nominal
  instead of 0, `autonomousVRefTimeConstant` is written in seconds instead of hundredths of a
  second, and a frequency droop `pMin` is written as a percent of the rating instead of a raw
  watts value. An unsupported `opModFixedVar` `refType`, and an `opModTargetW` on a device
  with no percent base, are declined with status 251 instead of reported as applied. Curve and
  droop functions are enabled after the curve is written and adopted, so a refused write no
  longer leaves one enabled on its previous curve. An `opModMaxLimW` percent stays a percent of
  the device's own maximum power while an `opModMaxLimWInject` limit is in force, so the two no
  longer compound, and clearing `opModMaxLimWInject` returns the discharge rate limit to its
  rating. Writes to model 704 registers a device does not implement were already declined by
  an earlier release.

- **A device withdrawn from a DERProgram no longer keeps a running event's control (#107).** The end-of-event release walked the program's current devices, so a device withdrawn during the event kept the event's setpoints and its tracker registration after the event ended. The release now covers every device the event is registered on, and a withdrawal found by the program poll ends the control on that device at once (IEEE 2030.5-2023 §8.8.3): the event's modes are disabled where no other default carries them and the default that now governs the device is applied, while the event keeps running on its other devices. No response is posted for the withdrawn device, because the standard has no status for a withdrawal. Events cancelled because their whole program was removed release their modes the same way. `refresh_der_programs` takes an optional `withdrawn` list that receives the dropped pairs. Closes #102.

  **A DefaultDERControl mode comes from the lowest-primacy default that names it, at the end of an event as well as at the first pass (#107).** The fallback sent one program's default per device and the default tracker blocked a lower-priority default whole, so a mode only a lower-priority program's default named was never applied (IEEE 2030.5-2023 §10.10.4.2.1). One selection now serves both paths. Only the lowest-primacy default carries the settings that are not modes, such as `setGradW`. Closes #103.

  **Overlapping events that carry CSIP-AUS limits supersede mode by mode (#107).** `opModExpLimW`, `opModImpLimW`, `opModGenLimW` and `opModLoadLimW` were invisible to supersession, so two overlapping events carrying only limits were compared as equal and superseded each other even for different limits, and no superseded modes were recorded. They now supersede only for a limit they share (CSIP-AUS v1.1a §5.2.4.1, IEEE 2030.5-2023 §10.2.2.3 rule q). Events with no CSIP-AUS elements are compared as before. Closes #104.

  **The SunSpec connector declines an `opModMaxLimWInject` with no percent base and an `opModMaxLimWAbsorb` with no absorb capability (#107).** Both wrote nothing and returned normally, so the server was told the control was in force. They are now answered with status 251 (252 for a 2018 server). Closes #105.

  **A negative `opModFixedVar` `%setMaxW` setpoint is declined, and a missing `refType` is no longer read as `%setMaxW` (#107).** IEEE 2030.5-2023 makes a negative `%setMaxW` value a percent of `%setMaxChargeRateW`, which no model 704 `VarSetMod` expresses. Closes #106.

- **A cancelled event's delayed fallback to the DefaultDERControl now runs (#115).** When a running event is cancelled, IEEE 2030.5 §10.2.3.3 has the client wait out the greater of the absolute randomizeStart and randomizeDuration before falling back. The timer that waits it out skipped its callback because the event was already cancelled, so the fallback never ran and the device stayed on the cancelled control until the event left the store. Finished timers were also never forgotten, so a pending-timer check stayed true for the life of the event and held back the default for the whole program. Both are fixed, and the fallback now counts as event work, so a process handing its devices over waits for its writes before saving their state.

- **A change notified within 5 s of the previous change to the same resource is no longer lost (#127).** The client skips a data-change notification for a resource it processed in the last 5 s, so a burst of notifications costs one re-poll. A later notification in that window could report a newer change, and skipping it left the client on the old state until the next scheduled poll, which for tariffs is hourly. A skipped notification now schedules one follow-up re-poll for when the window ends, and further notifications in the window join it. A parent DERProgram or DERProgramList notification sent with a DERControlList change is not re-polled at once, since the targeted DERControlList fetch is under way, but it is re-polled when the window ends: that fetch does not read the program or its default (#107). A notification the list/non-list filter rejects no longer starts the window. TariffProfileList and TimeTariffIntervalList notifications skip the 5 s check, as DERControlList notifications do. Pending follow-ups are cancelled at shutdown.

  **A control or price notification that arrives during a rediscovery is re-polled after it (#127).** The re-poll was dropped on the assumption that the rediscovery would read the change, but the rediscovery may already have read that list. While subscriptions suppress polling, the change then waited for the heartbeat poll.

  **A price interval that starts or ends between tariff polls is relayed at that moment (#127).** The tariff processor ran only on the tariff poll, so a new interval's price reached connectors up to one pollRate late, often an hour. A timer now runs the processor at the next interval boundary on the server timebase. A failed ConsumptionTariffInterval fetch is retried after 5 s, doubling to 60 s, instead of at the next poll. A failed read of a TariffProfileList, RateComponentList or TimeTariffIntervalList, during a poll or a rediscovery, keeps the schedule already held instead of installing an empty one; only a successful read removes a price. Each TariffProfileList is read once per refresh, so a failed read through one FSA cannot undo a removal a successful read through another confirmed.

  **Tariff re-polls run one at a time, and a refresh no longer exposes a partial tariff tree (#127).** Re-polls from the schedule, from notifications and from the boundary timer could interleave, so an older read could be relayed after a newer one. `refresh_tariffs` now builds the tree separately and assigns it when the walk completes; a failed walk keeps the previous tree.

  **A DefaultDERControl modified in place is written to the device again (#127).** A modified default keeps its mRID, and the client compared only the mRID, primacy and modes, so the device kept the old settings until an event on the program ended. The client now compares a digest of the default's settings; a new version with the same settings causes no write. A device handed to another process keeps the modes each default wrote, so a higher-priority default no longer blocks a lower-priority default that supplies other modes after the handover. A default restored from an older saved state is written once more to record its modes (#107).

  **A DER control missed by a paged or out-of-date read is no longer cancelled (#127).** A server that adds or removes a control between two page reads shifts the later pages, and the read misses a control the server still serves. Cancellation is final, so a control missing from a list read in more than one page is now cancelled only if an immediate second read also misses it. A 404 for a DERControlList no longer counts as an empty list, so a server restart cannot cancel every event of a program; a 204 or an empty list still does. A notification's strict refresh raises that 404 instead of reporting the notification handled. Before each cancellation the client checks the program's current list again, so a control a newer read restored is kept. A DERControlList, DefaultDERControl or DERCurveList read that finishes after a read that started later is discarded instead of replacing the newer result.

  **Subscriptions are renewed one interval after they were created or renewed (#127).** The renewal loop woke once per interval and skipped a subscription younger than the interval, so a subscription created or adopted after the loop started waited almost two intervals, past the 36 h after which a server may drop it. The loop now checks every 1/24 of the interval, once an hour at the default 24 h interval, and renews each subscription that is due, so a renewal is at most one check late.

  **Elapsed-time checks use the monotonic clock (#127).** A wall-clock step (an NTP correction, or an operator setting the clock) could start comms-loss handling with no real silence, hide a real one, skip the connection heartbeat probe, stretch the notification dedup window, or move the cancellation wind-down to fallback controls. These now measure elapsed time on the monotonic clock. `seconds_since_last_contact` in the status API does too.

  **A connector receives each schedule notification stream in the order it was relayed (#127).** `ConnectorDispatcher` delivered every relay as an independent task, so a slow delivery of an older price, control or DOE notification could finish after a newer one and leave the connector on the old value. Deliveries to one connector on one stream now run one after another in relay order; other connectors and streams are not held up, and event processing never waits for delivery. The order is taken when the relay starts, so a newer relay waits for an older one still resolving its connectors, and then for an older one that reaches the same connector, even for another device. Delivery to other connectors does not wait (#107).

### Security

- **Dependabot now proposes every new dependency release, not only security fixes (#98).** A weekly pull request per ecosystem groups the minor and patch releases of the locked Python dependencies, the GitHub Actions and the container base image. Each major release gets its own pull request.

## [1.0.2] - 2026-11-16

### Fixed

- **An unreachable or unresponsive server no longer holds a client's shutdown for 15 to 30 s (#108).**
  `CsipClient.shutdown()` waited for every subscription DELETE without a bound, so a server
  that accepted the connection and never answered held it for the HTTP read timeout (15 s),
  and one that could not be reached for every connection attempt and retry. The DELETEs now
  get 2 s in all (`subscription_cancel_timeout`, `None` for the old behavior), and one
  still unanswered is abandoned. `NotificationServer.stop()` likewise waits at most 2 s
  (`shutdown_timeout`) for a notification still being received, where aiohttp's default
  held it for 60 s.

## [1.0.1] - 2026-11-10

### Fixed

- **A fixed power factor sent as opModFixedPFInjectW now writes the excitation it asks for to model 704 (#94).**
  The SunSpec Modbus connector wrote `PFWInj.Ext` inverted: `excitation` false (inject
  reactive power) wrote 1 (under-excited), so a model 704 device absorbed reactive power when
  told to inject it, and the reverse. Both sides now write `Ext` 1 when `excitation` is true
  and 0 when it is false, as IEEE 2030.5 and SunSpec define them. opModFixedPFAbsorbW was
  already correct.

- **A poll that sends no request no longer hides a server outage (#96).**
  A poll that sent no request, such as the backstop poll of FSA lists that are all
  subscribed, counted as contact with the server and cleared the poll-failure streak, so an
  outage never reached the restart threshold: the reconnect listeners did not run and no
  rediscovery followed. A poll now counts as contact only when the server answered a request
  while it ran, read from the new `Sep2Client.contacts`.

- **The backstop poll refreshes FSA lists that are all subscribed (#97).**
  With every FSA list subscribed, the backstop poll that runs in place of the suppressed FSA
  poll skipped each subscribed list and fetched nothing, so a change whose notification the
  server failed to send was not picked up until a rediscovery. It now refreshes every FSA
  list; the regular poll still skips the subscribed ones.

## [1.0.0] - 2026-11-06

### Added

- **Observers report every exchange, connection, anomaly, device read and write,
  and audit record (#85).** `py20305.observers` defines frozen records and the
  callables that receive them, all optional and off by default:

  - `ExchangeRecord`, one per HTTP exchange: each attempt of each request,
    including one that received no response, and each notification POSTed to
    the listener. It carries the request and response bytes exactly as sent and
    received, headers with `Authorization`, `Cookie` and `Set-Cookie` redacted,
    method, URL, status, wall-clock and monotonic send and receive times, the
    attempt number, the error kind and text, the local and remote endpoints, the
    server host, the TLS version, cipher and peer certificate SHA-256 where the
    transport exposes them, the client LFDI and SFDI, the device LFDI and
    EndDevice href the exchange concerns, the resource type, and the layered
    schema validation result of each body. Body capture and validation can be
    turned off.
  - `ConnectionEvent` for connections made, failed and lost, and notification
    requests accepted or refused.
  - `ProtocolAnomaly` for bodies that cannot be used or fail validation,
    unexpected statuses, and notifications refused or dropped.
  - `DeviceRecord` for each read from and write to a device through a connector,
    through `DeviceTelemetryEmitter`, and `AuditRecord` for the control audit
    trail, through `AuditEmitter`.

  Every record carries `record_version`; fields are only added, and a removal
  follows one minor release of deprecation. An observer that raises never
  affects the exchange: `ObserverGuard` catches and counts the exception.
  `QueuedObserver` hands records to a slow observer through a bounded queue on a
  background thread, counting what it drops. Attach them with
  `CsipClient.attach_observers(Observers(...))`. See `docs/observers.md`.

- **A subscription can be renewed with a PUT to its own href (#88).**
  `subscription.renewal_method: put` or `SubscriptionManager(renewal_method="put")`
  PUTs the Subscription to its href (IEEE 2030.5 Annex A.2.7.2 lists PUT on a
  Subscription as Mandatory) instead of re-POSTing it to its list. A 404 or 405
  means the server no longer holds that href, so a new subscription is POSTed to
  the list it was created on, without a rediscovery. Each subscription now
  records that list, since a server may place the subscription outside it. The
  default stays `post`.

  **The backstop poll of subscribed resources has a configurable interval (#88).**
  `subscription.backstop_poll_seconds`, `CsipClient(heartbeat_seconds=...)` and
  `PollScheduler(heartbeat_seconds=...)` set how often a resource with an active
  subscription is still polled, for a server that stops notifying while it still
  lists the subscription. It is never faster than the resource's pollRate. The
  default stays 900 s.

  **DERCapability and DERSettings can be PUT on change only (#88).**
  `telemetry.der_resource_put_policy: on_change`,
  `TelemetryCoordinator(der_resource_put_policy=...)` or
  `DerResourceManager(put_policy="on_change")` PUTs each once, then only when it
  changes; a changed DERCapability also resends DERSettings, and a rediscovery
  does not resend an unchanged one (CSIP G29). Under the coordinator, a reconnect
  after a sustained loss of contact resends both. `CsipClient(on_reconnect=...)`
  and `CsipClient.add_reconnect_listener()` report that reconnect, before the
  rediscovery that follows, and `forget_sent()` resends both for a host that
  builds its own manager. The default stays `periodic`, which PUTs DERCapability
  every cycle.

  **A `signed_as_reported` reading profile (#88).** W, var and power factor are
  posted with the sign the connector reports (negative W while a DER absorbs, a
  battery charging), flowDirection is omitted from every ReadingType that does
  not state one, and no energy totals are given a slot. Its readings use mRIDs
  of their own (slots 71 to 77 and 80 to 97, and hashed mRIDs that cover the
  profile), so a device
  switched to it from another profile starts new reading series in the same
  MirrorUsagePoint. A cycle with no reading to post sends no readings POST (CSIP
  G27). Selected with `telemetry.reading_profile: signed_as_reported` or
  `ReadingProfile.SIGNED_AS_REPORTED`.

  **A connector can declare the readings a device provides (#88).**
  `BaseConnector.declared_readings()` returns the readings as identities (the
  `ReadingIdentity` that sets a reading's mRID, or a `Reading` standing for it);
  under `signed_as_reported` the MirrorUsagePoint registers exactly those from the
  first cycle, also one with no values, and is not re-posted when a reading
  appears. A returned reading that was not declared is not posted and is logged
  once.
  `DeviceSnapshot.declared_readings` carries the declaration, and
  `readings.declared_readings_of()` reads it from a connector defensively. Other
  profiles ignore it.

- **A server schema profile describes which IEEE 2030.5 schemas a server speaks (#89).**
  `server.schema` holds `base` (`auto`, `2018` or `2023`), `features` and
  `extensions`. A `ServerProfile` answers every edition question the client has:
  the response status table, the DERStatus connect fields, `schemaVer`,
  `modesResponded`, multiple DER objects and the control mode bitmaps. A feature
  is one entry in `py20305.server_profile.FEATURES`: the elements it borrows from
  another edition, the schema that defines them and the DERControlType2 bits it
  permits. The first is `import_export_limits`: `opModMaxLimWAbsorb` and
  `opModMaxLimWInject` for a 2018 server, with bits 7 and 8 in DERCapability
  `modesSupported2`, DERSettings `modesEnabled2` and DERControlResponse
  `modesResponded2`. Features are configured, never detected. Inbound, the client
  reads any element either edition defines and logs which borrowed elements a
  server actually sends. Outbound, it sends a 2023 element to a 2018 server only
  when an enabled feature covers it. The per-parent tables of what 2023 added are
  derived from the two bundled schemas (`py20305.schema_editions`), covering
  elements and attributes, so `UsagePointLink` is caught inside
  `MirrorUsagePoint` and `updatedTime` inside `DefaultDERControl`.

  **A connector says which additional control modes it can apply (#89).**
  DERCapability `modesSupported2` and DERControlResponse `modesResponded2` report
  DERControlType2 bits for the controls a connector implements (for example
  `update_op_mod_max_lim_w_inject` sets bit 8), limited to what the server profile
  permits. A connector that implements a method it cannot honor on the device
  defines `supported_modes2()` and returns the bitmap; the SunSpec connector
  leaves out bit 7 for a device with no charge-rate limit (model 702 `WChaRteMax`
  unimplemented or a zero `WChaRteMaxRtg`). A response reads the bits only from a
  connector that is already constructed, so it never waits on a device.
  `to_xml` masks the bitmaps of a prebuilt model to the profile as well.
  DERSettings `modesEnabled2` is sent when `fetch_configuration` returns it, never
  beyond the supported bits, and as 0 when the connector reports 0 and an
  additional mode is available, so the server learns the modes are disabled.

  **A pre-release tag is published as a pre-release (#89).** `release.yml` passes
  `--prerelease` to `gh release create` for a PEP 440 pre-release (`a`, `b`, `rc`
  or `dev`, alone or combined, as in `v1.0.0rc1.dev1`), so `v1.0.0b1` is not marked as the latest release.

### Changed

- **Validation is layered, so a body with CSIP-AUS extensions validates (#85).**
  `validate_xml` and `validate_xml_result` validated against the IEEE 2030.5-2023
  schema alone, which does not declare the CSIP-AUS extension elements, so a
  CSIP-AUS body with an extension outside a schema wildcard position (for example
  `DERCapability` or `DERSettings`) was reported invalid, including in the
  validation result of each captured exchange of that kind. Without `schema_path` they now set aside every element
  outside the IEEE 2030.5 namespace, at any depth and position, validate the rest
  against the IEEE 2030.5-2023 schema, and validate each element set aside on its
  own against its namespace's schema (`csipaus-ext.xsd` for
  `https://csipaus.org/ns` and `https://csipaus.org/ns/v1.3`,
  `csipaus-ext-v1.3-beta_storage.xsd` for its namespace). An element of a
  namespace with no known schema is an error naming the namespace and the
  element. Profile requirements, such as a mandatory CSIP-AUS element, are not
  checked. A body whose root element is outside the IEEE 2030.5 namespace is an
  error, except the CSIP-AUS `ConnectionPoint` resource. A new `schema_dir`
  argument supplies the schema files; a directory that holds `csipaus-ext.xsd`
  without the IEEE 2030.5-2018 schema it imports uses the packaged copy. Passing
  `schema_path` keeps the single-schema check.

  **The connector contract is IEEE 2030.5 throughout (#85).** Every key and value
  a connector exchanges with the client is an IEEE 2030.5 element name and value.
  This breaks every connector outside the package; the print connector is
  updated. See "Writing your own" in `docs/connectors.md`.

  - `fetch_monitoring` returns a list of `Reading` (`py20305.connectors.base` or
    `py20305.connectors.reading`) instead of a dict keyed by SunSpec point names.
    Each reading states its `uom`, `phase`, `kind`, `data_qualifier`,
    `accumulation_behaviour`, optional `flow_direction`, `multiplier` and
    `quality_flags`. `ACType`, the `"<key>__quality"` keys, `ReadingOverride` and
    `BaseConnector.reading_overrides()` are removed: each reading carries what
    they set.
  - A reading's MirrorMeterReading mRID is derived from its ReadingType. Readings
    that 0.16 registered keep their mRIDs through a fixed table of 0.16 slots, so
    a server holding a 0.16 registration keeps receiving them; any other
    ReadingType gets an mRID hashed from it. A reading 0.16 registered with a
    `ReadingOverride` that changed its ReadingType gets a new mRID, since its
    ReadingType is not the one 0.16 registered for that slot.
  - A MirrorUsagePoint registers the readings the connector supplies, not a fixed
    set of quantities. When a reading first appears after registration, the
    client posts the MirrorUsagePoint again under both reading profiles, with
    every registered ReadingType unchanged, before posting readings for it.
    Readings are posted only for registered mRIDs.
  - `fetch_nameplate` and `fetch_configuration` use DERCapability and DERSettings
    element names (`rtgMaxW`, `rtgMaxVA`, `modesSupported`, `setMaxW`,
    `setGradW`, `modesEnabled`, `doeModesSupported`, `doeModesEnabled`, ...).
    `WMaxOvrExt` and `WMaxUndExt` are removed: no DERSettings element carries
    them.
  - Controls arrive through one method per IEEE 2030.5 element,
    `update_<element in snake case>` (`update_op_mod_volt_var`,
    `update_op_mod_max_lim_w`, `update_op_mod_fixed_pf_inject_w`,
    `update_op_mod_exp_lim_w`, `update_set_grad_w`, ...), with
    `{"enabled": ..., "value": ..., "rampTms": ...}` where `value` is the
    element's value in IEEE 2030.5 terms. The old methods (`update_qv`,
    `update_p_lim`, `update_const_pf`, `update_fixed_w`, `update_connect`,
    `update_es_permit_service`, `update_pricing_mode`, ...) and their SunSpec
    parameter names are removed. `opModConnect` and `opModEnergize` now arrive
    separately, and the may-trip curves and `opModWattPF` reach a connector for
    the first time. A clear or an event end sends `{"enabled": False}`, and an
    event end now withdraws every element the ended event set except connect,
    energize and the permits, where it used to withdraw only the elements the
    old method table covered.
    `apply_operation` takes the new control names (`op_mod_max_lim_w`).
  - A command observer, `WriteHistory`, the audit trail and device records now
    receive the new vocabulary. `CommandObserver.record_command`, `WriteHistory`,
    `AuditRecord` and `DeviceRecord` carry `control="op_mod_max_lim_w"` with
    `{"enabled", "value", "rampTms"}` where they carried `p_lim` with
    `{"p_lim_mode_enable", "p_lim_w"}`. The same holds for every control: the
    name is the method without `update_` (`op_mod_volt_var`, `op_mod_fixed_w`,
    ...) and the values are the connector contract's. Code that filters or
    stores records by the old names must change.
  - A connector class that defines an `update_*` method the client no longer
    calls (for example one written for the old method table) is logged once at
    WARNING, naming each such method. The controls for the elements it does not
    define are not applied.
  - A control element marked `disabled="true"` now withdraws its mode
    (`{"enabled": False}`) instead of being skipped. IEEE 2030.5-2023 says a
    disabled DERControl mode follows the rules as if it were not disabled, so it
    takes part in event precedence, and the curve or setpoint of a superseded
    event no longer stays on the device.
  - The DefaultDERControl settings (`update_set_grad_w`, `update_set_soft_grad_w`
    and the enter-service settings) update the setting and are never withdrawn.
  - `modesSupported` and `modesEnabled` must be an `int` from 0 to 4294967295.
    Any other value is logged as a warning and reported as `00000000`
    (`modesSupported`) or left out (`modesEnabled`).
  - `rtgMaxVarNeg` and `setMaxVarNeg` are negative in IEEE 2030.5. The print
    connector and the SunSpec adapter now send them negative; they sent the
    magnitude.
  - `fetch_monitoring` readings that differ only in multiplier are two readings:
    the snapshot keeps both, the second keyed by its `reading_key` plus
    `:m<multiplier>`.
  - `PointEntry` holds the `Reading` it was acquired as, and `DeviceSnapshot`
    entries are keyed by `reading_key`. `DeviceSnapshot.reading_overrides`,
    `split_quality`, `typed_overrides` and `QUALITY_SUFFIX` are removed.
  - In `py20305.telemetry.mup`, `create_mup` and `create_meter_reading_list` take
    the readings and a `registered` map from `plan_registration`;
    `registration_slots`, `ac_type_of`, `READING_TYPE_SPECS`,
    `PHASED_SLOT_BY_SYSTEM_SLOT` and the override arguments are removed.

- **The SunSpec Modbus connector stays, as an adapter on the IEEE 2030.5 connector
  contract (#87).** It moves to `py20305.connectors.sunspec` (`SunSpecConnector`,
  `SunSpecDeviceConfig`) and keeps everything SunSpec inside that package. For its
  users:

  - The `sunspec` device type, `SunSpecDeviceConfig` with its transports and the
    meter-only `power_sign`, the meter reader and its power-sign calibration, and
    the `sunspec` extra are unchanged. `all` and the container image include the
    extra.
  - `fetch_monitoring` returns readings. The system voltage carries the wiring's
    line-to-line PhaseCode and the system current its total PhaseCode, so under
    the default reading profile both register under new mRIDs; every other
    reading keeps the mRID 0.16 registered for it. The line-to-line voltages and
    the state of energy are posted under the default profile too.
  - Ratings and settings use the `rtg*` and `set*` names, with `rtgMaxA` from the
    model 702 current rating. Status uses the DERStatus codes: `inverterStatus`
    is the model 701 state plus one, `operationalModeStatus` is off (1) or
    operational (2), `connectStatus` and `genConnectStatus` are the 2023 and
    2018 bitmaps, and only the alarms IEEE 2030.5 names reach `alarmStatus`.
  - Controls arrive as `update_<element>` calls. `opModConnect` and
    `opModEnergize` are now applied, through the model 703 enter-service permit.
  - `ConnectorSunSpec` and `py20305.connectors.sunspec_core` are gone. The Modbus
    core, `SunSpecModbusConnector`, with its SunSpec-named points and `update_*`
    methods, is now `py20305.connectors.sunspec.SunSpecModbusConnector`, for an
    application that keeps its own conversion. `py20305.connectors.translation`
    and the points list are removed.
  - `ConnectorConfigRegistry` takes a `reading_profile` and passes it to the
    connector.

- **Two defaults change with the server schema profile (#89).**
  A server whose DeviceCapability has no `schemaVer`, or one below 2.2, and a
  default configuration now get 2018-shaped messages. Before, the default was
  2023-shaped messages unless `server_2018_compat` was set. A server that
  implements 2023 but omits `schemaVer` needs `server.schema.base: 2023`. The
  decision and its evidence are logged at INFO. Until that decision is made, an
  `auto` profile acts as 2018 as well, so a host that sends before discovery
  sends the same shape. The synthetic URI for a created
  subscription whose response has no Location header is now its own option,
  `server.missing_location_fallback`, and is off unless it or the deprecated
  `server_2018_compat: true` is set; both editions require the header.

  **The internal functions take `profile=` in place of `server_2018_compat` (#89).**
  `to_xml`, `build_der_status`, `create_log_event_xml`,
  `translate_code_for_revision` and `compat_hint_suffix` take a `ServerProfile`.
  `to_xml` leaves 2023 elements and attributes off the model before it
  serializes, instead of removing `schemaVer` and `subscribable` from the root tag
  afterwards, and it does so for every element the profile does not permit, not
  only those two attributes. `Sep2Client`, `CsipClient` and `SubscriptionManager`
  keep `server_2018_compat` as a deprecated keyword (see the deprecation entry).

### Deprecated

- **`server_2018_compat` is deprecated (#89).**
  In the configuration (`server.server_2018_compat`) and as a keyword of
  `Sep2Client`, `CsipClient` and `SubscriptionManager`, `true` means base 2018
  plus the missing-Location fallback (`server.missing_location_fallback`, or
  `missing_location_fallback=True`), and `false` means base 2023. Setting it
  raises a `DeprecationWarning`; the configuration also logs a warning that names
  the replacement. Passing it to a constructor together with `profile` is a
  `TypeError`, and an explicit `server.schema.base` wins over it in the
  configuration. It is kept for one release line.

### Removed

- **The forwarders package, the MQTT transport and the `forwarders` configuration
  section are removed (#85).** py20305 no longer publishes traffic itself; it
  hands records to observers (see the `added` entry), and an embedding
  application publishes them on whatever transport it uses. Removed:

  - `py20305.forwarders`: `ForwarderManager`, `MQTTForwarder`,
    `MQTTForwarderAdapter`, the `ProtocolMessage` envelope and its types, the
    OCSF Network Activity builder, the connection-telemetry emitter, LFDI
    extraction, and the forwarder configuration models;
  - the `forwarders` section of the client configuration, which is now refused
    with a message naming the replacement, and the runner's forwarder wiring;
  - the `mqtt` extra (aiomqtt), which `all` and the container image no longer
    include;
  - `py20305.client.observer.ConnectionObserver` and the `connection_observer`
    argument and property of `Sep2Client`, and the `forwarder` property;
  - `NotificationServer.connection_observer`.

  A configuration file that used `forwarders` now fails to start. The runner
  attaches no observers, so a deployment that published traffic from the
  configuration file has to embed the client in an application instead: build
  `CsipClient`, call `attach_observers(Observers(...))` with callables that publish
  the records, and run it. See `docs/observers.md`.

  `py20305.forwarders.audit` moves to `py20305.audit`, and its `AuditEmitter`
  takes an observer instead of a forwarder.

### Fixed

- **DERCapability carries `rtgMaxA` (#83).** A connector's nameplate may report
  `rtgMaxA`, the maximum continuous AC current in amperes RMS, as a number or a
  value and multiplier. It is sent as DERCapability `rtgMaxA`, and omitted when
  absent.

- **A phased system voltage or current is registered under its own mRID (#84).**
  A reading's mRID now follows its whole ReadingType, so a system voltage or
  current that carries a phase code is a different reading from the unphased
  one and is registered under a different mRID. IEEE 2030.5-2023 §10.11.3 Rule n
  forbids changing a reading's ReadingType once created, and a server holding the
  unphased reading keeps it until it removes it.

- **DERStatus values are checked against their IEEE 2030.5 types (#85).**
  `build_der_status` leaves out, with a warning, an `inverterStatus` outside 0 to
  10, an `operationalModeStatus` outside 0 to 3, a `localControlModeStatus`
  outside 0 to 1, a `storageModeStatus` outside 0 to 2, a `stateOfChargeStatus`
  outside 0 to 10000, a `connectStatus` with bits other than 0 and 1, a
  `genConnectStatus` or `storConnectStatus` with bits above 4, and an
  `alarmStatus` with bits above 10, instead of sending a code the server would
  take as fact. Each edition sends only the connect field the connector supplied for it:
  `connectStatus` to a 2023 server, which never receives `genConnectStatus` or
  `storConnectStatus` (that edition forbids them), and `genConnectStatus` and
  `storConnectStatus` to a 2018 server, which never receives `connectStatus`. The
  bitmaps are not converted into each other, so a field the connector does not
  supply is not sent. This is a behavior change: the earlier release sent
  `connect_data or gen_connect_data`, one value, to both editions. A server now
  receives only its own edition's field. Every payload sent to a 2023
  server carries `schemaVer="2.2"`. The print connector reports a running device
  (`inverterStatus` 4, `operationalModeStatus` 2).

  **A poll that loses lines 2 and 3 no longer moves a multi-phase device's
  readings (#85).** Under the signed-load convention the reading profile now
  decides the wiring from something stable: a device is multi-phase once any
  poll showed a line 2 or line 3 reading, a phase total or a line-to-line
  voltage, or once a line 2, line 3 or multi-phase total reading is registered.
  A later poll with only line 1 posts it under line 1's mRID, never under the
  system total's. When two readings of one poll resolve to the same mRID, the
  reading dropped is logged instead of silently skipped. The SunSpec adapter
  keeps the last `ACType` it read, so a read that omits it keeps the wiring.

  **An exchange that fails after its status arrived is recorded as failed (#85).**
  A body cut short or a connection reset after the headers produces an
  `ExchangeRecord` with `status` and also `error_kind` and `error`, and a `lost`
  `ConnectionEvent`. It was recorded as a success. Protocol-level errors
  (an error status, a redirect, a rate limit, an unusable body) still leave
  `error_kind` empty.

  **Net readings keep their sign under the signed-load convention (#85).** A
  connector reading of real or reactive power with flowDirection 4 (Net) is signed
  by the role like any other power reading instead of being posted as a
  magnitude.

  **A hashed MirrorMeterReading mRID depends on the reading profile (#85).** Each
  profile derives a different ReadingType from the same reading, and a
  ReadingType never changes under an mRID.

  **Exchanges under a discovered EndDevice name its LFDI (#85).** The client
  registers each discovered EndDevice href with its LFDI after discovery and
  rediscovery, so `device_lfdi` and `end_device_href` are set on those records
  without the embedder registering prefixes.

  **`QueuedObserver.close(timeout=...)` returns within the timeout (#85).** It
  blocked forever when the queue was full and the target stuck. A record offered
  while the observer closes is queued or counted in `dropped`, and the records
  left queued when `close` gives up are counted too.

  **The SunSpec adapter says it does not apply `rampTms` (#85).** The ramp time is
  ignored, with one INFO line per device, instead of being passed to a core that
  never read it.

  **The print connector supplies the 2018 connect status too (#85).** It reports
  `genConnectStatus` beside `connectStatus` (connected), so a 2018 server receives a
  connect status from it.

  **Registered readings survive a restart (#85).** IEEE 2030.5-2023 section
  10.10.3 rule n) says that once created, the ReadingType of a MirrorMeterReading
  SHALL NOT be modified. Under the default reading profile a power reading's
  flowDirection comes from the sign of its value when it is registered, so a client
  that restarted while a battery was charging registered the same mRID as Reverse
  (19) where it had registered Forward (1). `TelemetryManager`
  and `TelemetryCoordinator` now have `to_checkpoint()` and
  `restore_from_checkpoint()` for the registered readings of every device, with a
  version field. Restore ignores, with a warning, data of another version or shape,
  data written under another reading profile or power direction, and any device or
  reading it cannot parse. `set_on_registration_change()` calls back after the set of
  registered readings changes. In the runner, the new `telemetry.state_file` setting
  (and `--telemetry-state-file`) names a file that is loaded at start, written
  atomically after each registration change and at shutdown, and shown by `--check`.
  It is off when unset. With no saved registration for a device (an upgrade from
  0.16, a lost file, or the setting unset) the readings register from the current sign
  as before, and the client logs one warning per device saying so. A registration
  made by 0.16 cannot be recovered this way: the first start with a state file records
  whatever the current sign gives.

- **MirrorUsagePoint exchanges name the mirrored device (#86).** A
  MirrorUsagePoint is POSTed to the MirrorUsagePointList and its readings to the
  location the server returns, and neither path names an EndDevice, so every
  device's meter readings were attributed to the client certificate's LFDI. A
  MirrorUsagePoint whose `deviceLFDI` names a device registered with
  `update_device_lfdi_prefixes` is now attributed to that device, and so is every
  readings POST to its location, including after rediscovery; the exchange
  record carries it as `device_lfdi` and `end_device_href`. A `deviceLFDI` that
  names no registered device names no device.

- **Supersession compares only events whose programs reach a common device (#92).**
  `compute_supersession` compared every pair of active and scheduled events and
  worked out both events' compared modes again for each pair, so its cost grew
  with the square of the events held, across every program. It runs after each
  control fetch, so a client relaying many programs, each reaching its own
  devices, spent its event loop there and answered notifications late. A pair
  can only supersede when its programs reach a common device, so only those
  pairs are compared now, and each event's modes are worked out once. The
  results, and the order they are returned in, are unchanged.

## [0.16.2] - 2026-10-29

### Fixed

- **CSIP-AUS extensions are written in the namespace the server declares (#80).**
  `doeModesSupported`, `doeModesEnabled` and `ConnectionPoint` were always written
  in `https://csipaus.org/ns`. CSIP-AUS 1.3 (`csipaus-ext-v1.3.xsd`) moved them to
  `https://csipaus.org/ns/v1.3`, so a 1.3 server refused the DERCapability PUT or
  dropped the extension. Discovery now records the CSIP-AUS namespace the
  DeviceCapability declares, and `Sep2Client.csipaus_namespace` holds it. A server
  that declares the pre-1.3 namespace, or none, receives the same bodies as before.

  **A CSIP-AUS 1.3 TimeTariffIntervalList parses (#80).** CSIP-AUS 1.3
  (`csipaus-core-v1.3.xsd`) adds a mandatory `RateComponentLink` to each
  TimeTariffInterval. The model had no such field, so the list failed to parse and
  the client found no tariff intervals. Discovery now parses tariff lists with
  `CsipausTimeTariffIntervalList` (`py20305.models.csipaus.tariff`), whose intervals
  have an optional `rate_component_link`, left empty for servers that do not send
  it.

- **An href is requested exactly as the server wrote it, percent-escapes included (#81).** aiohttp re-quotes a URL given as a string, which decoded escapes such as `%3B` and `%3A` in a server's href to `;` and `:` before the request was sent. A server that reads `;` as the start of a path parameter then stripped the rest of the segment and answered 404 for a resource it had listed itself, while Live Traffic showed the href as written. Every request now sends the href's escapes unchanged, and only characters that cannot appear in a URI at all, or a `%` that does not start an escape, are encoded.

## [0.16.1] - 2026-10-23

### Fixed

- **`ResponseCode` numbers the superseded and resumed statuses as IEEE 2030.5
  does (#78).** `SUPERSEDED_ALTERNATE_SERVER`, `SUPERSEDED_ALTERNATE_PROGRAM`
  and `RESUMED` were 12, 13 and 14, one below the standard's 13, 14 and 15
  (IEEE 2030.5-2018 Table 27 and -2023 Table 31; 15 is defined only in 2023,
  and 2018 reserves 15 to 251). 12 is "Cannot be displayed", a messaging
  status. Only the constants are corrected: this client emits none of the
  three, so nothing it posts to a server changes.
- **A site meter's real and reactive power carry the right sign under the signed
  load convention profile (#78).** `signed_load_convention` negated W and var for
  every device, because a DER's connector reports them positive for its output.
  A site meter reports them import positive, from the grid to the premises, which
  is already the load convention, so its import was posted as export and its
  export as import, and the power factor took the same wrong sign. A site meter's
  W and var are now posted as the meter reports them: import positive, export
  negative. A DER and a DER meter are unchanged. Under the `default` profile,
  `power_direction: net` and `split` already posted a site meter's import as
  positive Net and as Forward; tests now pin that. `create_meter_reading_list`
  takes the device's `role`, which `TelemetryManager` passes; a caller that builds
  readings for a site meter itself must pass `role=DeviceRole.SITE_METER`.

## [0.16.0] - 2026-10-21

### Added

- **A battery's real and reactive power can be mirrored with its direction kept (#75).**
  Under the default reading profile, a MirrorMeterReading's flowDirection was set
  once, from the sign when the MirrorUsagePoint was created, and later readings
  posted the magnitude. IEEE 2030.5 does not let a ReadingType change, so a
  battery that registered while discharging and later charged was still reported
  as delivering power. `telemetry.power_direction` (and `PowerDirection` on
  `TelemetryManager` and `TelemetryCoordinator`) now chooses how W and var carry
  their direction: `default` keeps the historical encoding, `net` posts
  flowDirection 4 with the sign on the value, and `split` posts a Forward (1) and
  a Reverse (19) reading for each quantity, each a magnitude. `net` and `split`
  use new mRIDs, so switching modes never posts a value under a ReadingType
  registered for another mode. The option applies to total and per-line W and var
  under the default profile, and is refused with `signed_load_convention`.

- **A SunSpec meter can be configured as the site meter or as a DER's meter (#76).**
  Each device now has a `role`. `der`, the default, changes nothing. `site_meter`
  is the meter at the premises point of delivery: its MirrorUsagePoint carries
  roleFlags 0x03 (isMirror, isPremisesAggregationPoint), the value CSIP-AUS v1.1a
  Annex A lists for the site readings, and carries the client's own EndDevice LFDI
  in deviceLFDI unless `mirror_under: own` says to use the meter's `lfdi`. `der_meter`
  is a meter on one DER's circuit, mirrored with roleFlags 0x49 under its own
  `lfdi`. `revenue_quality: true` adds isRevenueQuality (0x10). A meter's mRIDs
  always derive from its own `lfdi`, so a site meter under the site's EndDevice
  never collides with the DER mirrored under the same LFDI. A meter takes no
  controls and gets no DER resources: no DERCapability, DERSettings, DERStatus or
  DERAvailability, and no LogEvents. A control addressed to a meter is answered
  with status 252 (Not Applicable), and a control fanned out across several local
  devices skips the meters. The SunSpec connector reads models 201-204, 211-214
  and 220 for a meter, reports real and reactive power import positive for a site
  meter and output positive for a DER meter, and adds two energy totals in Wh
  (accumulationBehaviour 9, flowDirection 1 and 19) in new mRID slots 61 and 62.
  The meter models do not say which sign of `W` is import, so `power_sign: auto`
  learns it from which of `TotWhImp` and `TotWhExp` rises and posts no real or
  reactive power until it has; `import_positive` and `export_positive` set it. A
  device configured as a meter that exposes no meter model fails at scan naming
  the models it has, and a DER that exposes only meter models is warned about
  once. The operations history keeps site meter readings in a series of their
  own, `site_intervals`, which `GET /api/v1/history/intervals` and
  `/api/v1/history/baseline` return with `series=site`; responses without the
  parameter are unchanged apart from naming their series.

## [0.15.0] - 2026-10-20

### Fixed

- **The MQTT forwarder reconnects after the broker closes the connection, instead of failing every later publish until the process restarts (#71).**
  The forwarder opened one broker connection at start and never reconnected. When
  the broker dropped it, every publish failed, first with "The client is not
  currently connected." and then with "Message queue full.", and the forwarder
  kept reporting itself connected, because it marked the link down only when an
  error message contained the word "connection". Connection events released into
  that dead client were lost. Now any MQTT client error or socket error from a
  publish, or the client's own report that its socket closed, marks the link
  down. The forwarder stops publishing, keeps buffered items in its existing
  bounded queues, and reconnects with exponential backoff and jitter
  (`reconnect_initial_delay_seconds`, default 1, doubling up to
  `reconnect_max_delay_seconds`, default 60), reusing its client ID and loading
  its TLS files again on each attempt. The backoff resets only once a new
  connection is stable, meaning a publish succeeded on it or it stayed up for
  `reconnect_max_delay_seconds`, so a broker that accepts the connection and
  drops it at once is retried at the growing delay. The message whose publish
  failed is sent first after reconnecting. A message whose publish loses the
  connection three times in a row is dropped, counted as a publish error and
  logged with its topic, so a message the broker answers by closing the
  connection cannot hold back the queue.
  `connected`, `can_deliver` and `can_deliver_events` stay false while the link
  is down, so held connection events wait and go out after the reconnect. A loss
  logs one warning, an outage logs a reminder and sends a connection failure
  event at most every five minutes, and a reconnect logs one info line with the
  downtime and attempt count. A connection that keeps dropping right after it is
  made is reported at the same five-minute rate. A broker that refuses the
  connection for bad credentials or missing authorization is logged as an error.
  Stopping the forwarder during a connect attempt closes a connection that
  completes afterwards. The forwarder's statistics add `disconnects`,
  `reconnects`, `last_disconnect_reason` and `reconnect_backoff_seconds`. A full
  queue now logs its warning once until the queue drains, rather than once per
  dropped item. **Behavior change:** when the first broker connection fails,
  `MQTTForwarder.start()` now reports the failure and returns with the forwarder
  running and retrying in the background, so `ForwarderManager` no longer lists
  it in `failed_forwarders()` and items queued during the outage are kept rather
  than dropped. Set `require_initial_connection: true` to keep the old behavior,
  in which `start()` raises and `forwarders.retry_interval_seconds` governs the
  retry. A missing aiomqtt or TLS files that do not load still make `start()`
  raise.

- **The operations history is safe to read while readings arrive, and its file is readable by its owner only (#72).**
  The interval part kept its unfinished intervals in memory with no lock, so a
  query on a management API thread could fail with "dictionary changed size during
  iteration" while the event loop recorded a reading, and an interval that ended
  between a query's database read and its look at memory could be missed. The
  running sums are now guarded by a lock held only for in-memory work. Each write
  batch is numbered, each unfinished interval records the batch that stored it,
  and a query adds the copy from memory only when its database read does not
  include that batch, so an interval ending during a query is counted exactly
  once. The file format is unchanged. A read now waits only for the writes queued
  before it, so a steady stream of writes cannot hold a read off, and for at
  most 10 s: past that it reads without them and logs a warning, so a writer that
  stops making progress cannot hang every read. A new history
  file is created 0600, exclusively, so a file that appears at the path first is
  tightened rather than opened with its own mode, and its directory 0700 when the history creates it. On
  POSIX an existing file loses its group and other permissions and keeps its
  owner's, so a read-only file stays read-only. SQLite gives its journal files the
  database file's mode.

- **Discovery reads every page of the DER lists, and reports a list that fails between pages as an error (#73).** A list GET without `l` returns one entry (IEEE 2030.5 GEN.019), and discovery read the DERList with a plain GET, so a server that lists more than one DER, as a 2018 server may, had its later DERs missed. Discovery now pages the DERList with `s` and `l`, and the SubscriptionList read for its `pollRate` asks for one entry explicitly. A 404 or 204 that arrives after a list's first page means the server stopped serving a list it had begun; discovery and refresh logged it as a missing list, and now log it as an error.

## [0.14.0] - 2026-10-20

### Added

- **The client keeps an operations history on disk: event lifecycles and responses, device writes, and measured intervals (#68).**
  One SQLite file (`history.path`, default `py20305-history.sqlite3` in the
  working directory) with three parts, each on by default and each switched off
  on its own under `history.events`, `history.writes` and `history.intervals`;
  `history.enabled: false` keeps no history and writes no file. Events keep every
  audit-trail lifecycle record whether or not the trail is published, the
  control's description and settings, and every DERControlResponse posted or
  failed. Writes keep each device write, including failed and gate-refused ones,
  with the mRID of the control and of the event that caused it. Intervals
  integrate telemetry readings into 15-minute intervals with energy by sign,
  coverage, and curtailed energy where the device reports available power, and
  compute comparison-day baselines that leave out event days. Rows are kept for
  `history.retention_days` (400). New read endpoints under `/api/v1/history`.
  **Upgrading:** the history is on by default, so an upgraded client starts
  writing the file in its working directory. In a container, mount the
  `py20305` home on a volume to keep it, or set `history.enabled: false`. A file
  that cannot be opened is logged and the client runs without a history.
  Published audit records are unchanged.

### Fixed

- **A server-issued control that the command gate refuses is answered with status 252 (Not Applicable), not status 2 (Active) (#69).** When a `CommandGate` refused the IEEE 2030.5 origin for a device, the dispatcher recorded the refusal and returned, and the event processor then told the server the event had started on a device that was never written. `ConnectorDispatcher.apply_control` and `apply_control_by_lfdi` now raise `CommandNotPermittedError` after offering every mode to the gate, so each refused write is still recorded. The event processor reports the device as rejected and leaves it out of the event's Completed response (IEEE 2030.5-2023 Table 31). Table 31 has no code for a refusal by local configuration; 252 is the code for a control the device is not set up to take, as for `DeviceNotConfiguredError`. This is a breaking change for a caller of `apply_control` or `apply_control_by_lfdi` outside the event processor, which now has to handle the exception. A refused default control or clear is still reported and dropped, since neither sends a response.

## [0.13.0] - 2026-10-16

### Added

- **The SunSpec connector enforces the CSIP-AUS load limit, opModLoadLimW, on
  storage devices (#65).** It was accepted and silently ignored. The limit is the
  maximum charge rate, written in watts to model 702 `WChaRteMax`; when
  `opModMaxLimWAbsorb` is active too, the lower of the two is written. A limit
  above `WChaRteMaxRtg` is written as the rating, for the absorb limit as well,
  instead of being refused. A device that does not declare charge-rate limiting
  reports the control as not supported (251).

- **Connection events now say which link they describe, who produced them, and can be logged one per attempt (#67).** Every connection event carries one role label in `metadata.labels` -- `role:northbound`, `role:southbound`, `role:management`, `role:server` or `role:telemetry` -- alongside the direction already in `connection_info.direction_id`, so a consumer can separate the IEEE 2030.5 link from device, console, listener and broker connections without guessing from ports.

  `ConnectionTelemetryEmitter` takes `product_name` and `vendor_name`, so an application embedding the library is named as the producer in `metadata.product` instead of `py20305`; the default is unchanged. Its new `record_connection` and `record_connection_failure` methods report any other link through the same topic, coalescing successes per link (role, direction, service and destination, plus the source address for inbound connections) and never coalescing failures.

  `forwarders.connection_telemetry.coalesce_successes` (default `true`) can be set to `false` where every connection attempt must be logged as its own record. The runner now also reports the forwarder's own broker connection (`role:telemetry`) and each request to the notification listener (`role:server`). `tests/fixtures/connection_events.json` holds one emitted event per role for testing a consumer's parser.

### Changed

- **`doeModesSupported` and `doeModesEnabled` include the load limit (bit 3) on a
  SunSpec device that declares charge-rate limiting (#65).** A storage inverter
  with `WMaxLimPct` reports `0C`; a PV inverter still reports `04`.

- **Breaking: a coalescing `Window` carries `src` and `dst` endpoints instead of `socket` (#67).** `CoalescingWindow.record(now_ms, src, dst)` takes the two `Endpoint`s in place of a `SocketPair`, because a window now describes any link, not only the IEEE 2030.5 client's socket. Code that builds `Window` or calls `CoalescingWindow.record` directly passes `src=`/`dst=`; the emitter's own entry points are unchanged.

- **Connection events produced while the broker is unreachable are held and sent when it recovers, instead of being dropped (#67).** This is what lets a failed broker connection be reported at all: its record is delivered once the connection succeeds, with the time it actually failed. The hold keeps up to 1,000 events and drops the oldest beyond that. Held events go out with the next event, or when the host calls `ConnectionTelemetryEmitter.flush_expired()` or `release_held()`.

### Fixed

- **A cleared charge-rate limit no longer stays on a SunSpec device (#65).** When
  no charge limit (`opModLoadLimW` or `opModMaxLimWAbsorb`) remains, the connector
  writes `WChaRteMaxRtg` to `WChaRteMax`, as IEEE 2030.5-2018 10.10.4.2, CSIP
  4.4.2 and CSIP-AUS 4.4 require of a mode the DefaultDERControl does not carry.
  It does so on every clear, so a clear after a connector restart still releases
  the battery. Before, the absorb limit left its value in force after the event.
  The discharge-rate setting `opModMaxLimWInject` writes is not released yet (#66).

## [0.12.0] - 2026-10-12

### Added

- **The SunSpec connector enforces the CSIP-AUS generation limit, opModGenLimW (#61).**
  It was accepted and silently ignored. The limit is converted to a percent of WMax
  and merged into model 704 `WMaxLimPct` with opModMaxLimW, the more restrictive
  value winning, and it is re-expressed whenever an inject limit moves WMax so the
  watts it allows stay fixed. A device without `WMaxLimPct`, or without WMax and
  WMaxRtg, reports the control as not supported (251).

### Fixed

- **A superseded event no longer leaves its modes on the device when it ends
  (#54).** A device goes into an event's superseded set when another event takes
  over any one of its modes there, and the end-of-event pass left out every such
  device, which conflated two things. Nothing was unregistered, so the tracker
  went on believing the ended event owned those modes and the event that took
  them over released nothing when it ended. And nothing was released, so on a
  device taken over for only some of its modes the rest were never disabled
  either. The event's registration is now removed for every device it targeted,
  and the device is passed over only while another event is still running on it,
  so whichever of the two ends last releases it. The fallback write is still
  withheld for a device another event took over entirely, where the superseding
  event's own activation is the write that moves it. What counts as "entirely" is
  measured in the same terms the supersession recorded, which leave out connect
  and energize and do not reach the CSIP-AUS limits -- measuring it against every
  mode an event sets would read a device taken over whole as only partly taken
  over, and for an event carrying nothing but a CSIP-AUS limit it would do so
  every time.

- **A DefaultDERControl is no longer written over a mode another event is still
  running (#57).** Two events can hold the same device for different modes
  without either superseding the other. When one ended, the default that came
  back was written whole, so a mode the default named and the other event was
  running was taken from the event that owned it. The default now goes out
  naming only the modes nothing is controlling: the one still being run is left
  to the event running it, and the rest are set as the program says. Where the
  default names nothing but modes another event is running there is nothing to
  send, and the modes the ending event released are disabled instead so none is
  left on with no event behind it. A default sent without some of its modes is
  not recorded as the program's default being in place, so the whole of it is
  written when the other event ends. Under a group lookup the default reaches
  every local device of its program, so what counts as being controlled is read
  across the program's devices rather than the one the default was chosen for.

- **A DefaultDERControl no longer reaches past the devices it was decided for
  (#58).** Eligibility for a program's initial default is settled one
  server-side device at a time, and a device with an active event is not a
  target. Under a group lookup the write is not sent that way: each target fans
  out to every local device of the program, so a device correctly left out as a
  target was written to anyway as part of another target's fan-out. What is
  being controlled is now read from everything the write will touch -- the local
  devices it fans out to, and the events of any program that resolves to one of
  them, which need not be a program this one names -- and the default goes out
  without those modes, or not at all when it names nothing else. The
  end-of-event fallback reads the same way, from the program whose default was
  chosen rather than from the event that ended, since those can differ and it is
  the first that decides where the write lands. What counts as being controlled is read from the devices the write
  actually lands on: without a group lookup an event registered on a program's
  other devices is not controlling this one, which it never was where the event
  was refused there.

- **The SunSpec connector reports `doeModesSupported` and `doeModesEnabled` as
  opModGenLimW only (`0x04`), or as no limits on a device without model 704
  `WMaxLimPct` (#61).** It reported opModExpLimW (`0x01`), a limit it never
  enforced.

## [0.11.0] - 2026-10-12

### Added

- **A control audit trail, behind one forwarder switch (#46).** With
  `forwarders.audit.enabled`, each device write carries `origin`, `applied_mrid`
  and `cause_mrid` in `protocol_data.extra`, linking it to the event that produced
  it, and a rejected write carries `error_type`. Event lifecycle transitions
  (scheduled, active, completed, cancelled, superseded, opted out, expired,
  skipped), the outcome of a dispatch that missed its deadline, and
  loss-of-communications entry, recovery and exit are published, in order, as
  flat JSON records on `out/der-events`. A write the command gate refused is
  recorded with `error_type: refused`. Every audit record carries the client's
  `boot_id` and `seq`, so a lost record shows as a gap. The switch publishes writes without device
  reads; `device_telemetry` keeps publishing reads and writes as before, now with
  the cause fields. Events dropped while the forwarder is stopped, or by a
  forwarder whose broker was unreachable at start, are counted in
  `events_dropped_not_running` and `events_dropped_by_forwarder`. See [Forwarding](docs/forwarding.md).

### Changed

- **`ControlDispatcher` takes a `cause_mrid` keyword on its default-control and
  clear methods (#46).** `apply_default_control`, `apply_default_control_by_lfdi`,
  `clear_control` and `clear_control_by_lfdi` gain `cause_mrid: bytes | None =
  None`, the event whose end or opt-out led to the write, and the event processor
  passes it. A dispatcher of your own that implements the protocol must accept the
  keyword, or those calls raise `TypeError`.

  **Device telemetry records a refused write, and the forwarder manager skips a
  forwarder whose start failed (#46).** With `device_telemetry` on, a write the
  command gate refused now appears as a write record with `is_valid: false` and
  `error_type: refused`, where before it was absent. `ForwarderManager` no longer
  hands messages, telemetry or events to a forwarder whose start raised and has
  not since been retried successfully; events it skips are counted in
  `events_dropped_by_forwarder`.

### Fixed

- **An ended event's modes that the default does not carry are now disabled
  (#51).** When an event completed or was cancelled, the processor applied the
  DefaultDERControl, which writes only the modes it names, so a mode the event
  had set and the default did not mention (a fixed setpoint, an export limit)
  stayed in effect on the connector and the device. The processor now disables
  those modes through the dispatcher's new `disable_modes` /
  `disable_modes_by_lfdi`, with the origin `CommandOrigin.EVENT_END`. Under a
  group lookup a mode is left alone while another event still holds it on any of
  the program's devices, or a restored default carries it. With no default on
  any program the processor disables everything the event released instead of
  taking no action. The CSIP-AUS limits are tracked by element name so they are
  released too. `ControlDispatcher` gains the two methods; a dispatcher of your
  own needs them.
- **A CSIP-AUS limit is translated whichever module loaded first (#50).** The
  parser types an extension element (`opModExpLimW` and the other limits) only
  when its class is already imported, and left it a generic element otherwise,
  which the translation did not read: a control received before anything had
  imported the CSIP-AUS models activated with no modes. `py20305.xml` now
  imports the models, and the translation, the active-mode tracking and the
  JSON form read a typed model and a generic element alike through
  `models.csipaus.elements`.

- **A DefaultDERControl is no longer written to a device twice after an event
  ends (#47).** The fallback recorded the ended event's mRID where the default's own
  belonged, so the next poll's initial-default pass took the default for a new
  one and wrote it again. A default the server actually changes is still applied.

## [0.10.0] - 2026-10-06

### Changed

- **A command origin is any string, and an application names its own (#44).**
  `apply_operation`, `CommandGate.may_command`, `CommandObserver.record_command`
  and `CommandRecord.origin` took a `CommandOrigin`, a closed list, so an
  application that put another command interface in front of the same devices had
  to have that interface added to this package before it could issue a command.
  They now take a `str`. The dispatcher hands the origin to the gate and the
  observer and prints it in diagnostics, and does nothing else with it, so nothing
  here has to learn an interface's name first. `CommandOrigin` remains, holding the
  origins this package produces itself, and its members are strings, so existing
  calls that pass one are unchanged.

  A gate or an observer written against the old signatures needs its `origin`
  parameter annotated `str`. Compare origins with `==`: an origin that arrives as a
  plain string is equal to a member with the same value and is not the same
  object. A gate should deny an origin it does not recognize, so that a mistyped
  name fails closed.

- **Server-advertised poll rates are no longer capped at 7200 s (#45).** Every pollRate above
  two hours used to be cut to 7200 s, so a server asking for a daily Time poll was polled 12
  times as often. A rate is now honored however long it is, so a consumer that relied on
  never waiting more than two hours between polls waits as long as the server says. A rate
  over a day is logged as a warning naming the resource, so a resource that stops refreshing
  has a stated reason. The safety-net poll for a subscribed resource,
  `max(900 s, interval)`, stretches with it. The 10 s lower bound is unchanged.

### Removed

- **`CommandOrigin.LOCAL_API` and `CommandOrigin.SUNSPEC` are removed (#44).**
  Neither is an origin this package produces: both named interfaces of an
  application built on it, listed here only because the list was closed. With an
  origin now any string, an application passes its own name for each interface it
  has. Replace `CommandOrigin.LOCAL_API` with `"local_api"` and
  `CommandOrigin.SUNSPEC` with `"sunspec"` to keep recorded origins reading as they
  did, or choose new names and use them in the gate and the observer too.

- **`MAX_POLL_RATE` is removed from `py20305.client.poll_rate` (#45).** It held the 7200 s cap
  that no longer exists, and importing it now fails. Nothing replaces it; code that read it
  to bound its own waits should use the rate the server advertised.

### Fixed

- **A device with no connector is reported once, not once per control (#43).** A server
  can list a device this process has no connector for, and every control aimed at it
  reached the connector lookup, which logged `No connector found for LFDI ...` each
  time. The dispatcher now reports the condition when it first sees it, clears the
  standing diagnostic if the device later gains a connector, and reports again only if
  the device then loses it. The message now also says that controls for the device are
  not applied.

- **Meter readings are posted at the postRate the server returns on the MirrorUsagePoint
  (#45).** The rate was read back after the MUP POST but never reached the posting loop or
  the device read cadence, so both stayed at the EndDevice or configured rate (300 s by
  default), and a rediscovery reset the stored rate as well. Both now follow the server's
  rate. Because that rate now sets how often the device is read, a server cannot push it
  below 30 s, nor below the rate the client itself posted with if that is shorter, so a
  server echoing a client's own short rate is left alone. A warning is logged when the
  minimum applies. A postRate of 0 is ignored, and a failed readback is logged as a
  warning.

  **The Time resource is polled at its own pollRate (#45).** The Time poll used the
  DeviceCapability rate. It now runs at the shortest pollRate any Time resource advertises,
  global or per-FSA, since one poll refreshes them all. A Time resource advertising 0 is
  left out rather than switching off the poll the others need, and the DeviceCapability rate
  applies only when no Time resource gives a usable rate. The connectivity heartbeat, which
  also GETs Time, is unaffected.

## [0.9.0] - 2026-10-02

### Added

- **Every tagged release now carries a software bill of materials, in CycloneDX
  1.6 and SPDX 2.3, attached as release assets (#40).** The documents name each
  dependency with its version, PURL and license, so a consumer can run a
  vulnerability scan against the exact set resolved when this release was
  built instead of re-resolving the declared ranges and hoping the answer
  matches. The release job cross-checks the tag against the version in
  `pyproject.toml`, so a mismatch fails the build rather than publishing a
  document labeled for a release it does not describe.

- **A `telemetry.reading_profile` setting, also accepted by `TelemetryManager` and
  `TelemetryCoordinator`; the new `signed_load_convention` profile carries the sign
  on every MirrorMeterReading value instead of in flowDirection (#42).** Under it,
  flowDirection is 0, active power is negative on export and reactive power
  negative on injection, power factor takes the reactive power sign, commodity,
  dataQualifier and kind are Not Applicable, totals carry a phase code from
  `ACType`, current is in whole amperes, and values are scaled from the effective
  multiplier and rounded half away from zero. It also posts line-to-line voltage
  and State of Energy (model 713 `WHAvail`) when the device supplies them,
  re-POSTing the MirrorUsagePoint so each new reading is registered before it is
  posted. The default profile's output is unchanged; the SunSpec connector now
  also reads those points under it, skipping model 713 for ten minutes after a
  failed read.

### Fixed

- **A release no longer carries the "Nothing yet." placeholder into the new section (#39).** `build_changelog.py --release` folded the whole `[Unreleased]` body, placeholder included, so a release began with the placeholder and left `[Unreleased]` bare, which the 0.8.1 release had to correct by hand. The placeholder is stripped from what is folded and written back under `[Unreleased]`, and the release test now pins where it ends up.

- **A release removes only the leading "Nothing yet." placeholder (#41).** The strip introduced in #39 removed every standalone placeholder line from the `[Unreleased]` body, which could have edited a hand-written entry; only the one standing first under the heading is removed now, and the release guide says so.

## [0.8.1] - 2026-09-30

### Changed

- **Changelog entries are now files in `changelog.d/` rather than edits to `CHANGELOG.md` (#36).** Two pull requests adding entries used to insert at the same line under `[Unreleased]`, so they conflicted on every pair even though the resolution was always "keep both". Each entry is its own file now, so there is no shared hunk to conflict on.

  `changelog.d/README.md` has the naming rules and the reasoning. A release folds the pending fragments in with `python scripts/build_changelog.py --release X.Y.Z`, which also empties `[Unreleased]` and names the fragments it consumed so they can be deleted in the same commit.

### Fixed

- **An absolute `Location` header is now followed rather than appended to the server URL (#37).** HTTP permits a server to answer a POST with a full URL instead of a path, and the client prefixed every returned `Location` with the base URL on the next request, producing a URL that named the host twice. Against such a server, every readings POST after the MirrorUsagePoint POST failed and no telemetry was delivered; subscription URIs were affected the same way. A `Location` is now resolved against the URL that was POSTed to, as RFC 3986 specifies, and reduced to its path, so a relative one such as `upt/7` also resolves correctly rather than being appended to the server URL with no separator. When the server URL itself carries a path, that path is removed from the result, so it is not repeated on the next request. A `Location` on another origin cannot be reached through the configured server, so it is treated as absent and the caller takes its existing no-`Location` path.

  **A request URL the HTTP library rejects is reported as invalid, not as the server being unreachable (#37).** The rejection was retried three times as a transient connection failure and surfaced as `Cannot reach <host>`, which pointed diagnosis at the network when the fault was in the client. It now raises `Sep2Error` ("Invalid request URL") at once.

## [0.8.0] - 2026-09-18

- The SunSpec connector no longer writes control registers a device reports as
  unimplemented. Almost every setpoint in model 704 is optional, so a device can
  implement the model and none of the individual registers, and until now every
  control path assigned to its target regardless. That went wrong two ways.
  Where the point's scale factor happened to be implemented the write was
  accepted and the head-end was told a control had been applied to a register
  the device never advertised. Where the scale factor was unimplemented too,
  pysunspec2 raised out of the `cvalue` setter — after the enable point beside
  it had already been written, leaving an enable standing over a setpoint that
  was never set.
- Each control now checks its target points before writing anything, including
  before the enable, and a device that cannot accept the control is told so
  rather than written to. This covers `opModMaxLimW`, `opModFixedVar`,
  `opModFixedW`, `opModTargetW` and the two power-factor controls. Disabling is
  unaffected: lowering an enable is safe whether or not the setpoint exists, and
  refusing to would leave a device stuck in whatever state it was already in.
- **The refusal reaches the server.** A declined control raises
  `ModeNotSupportedError`, which the event layer reports as Table 31
  `NOT_SUPPORTED` (251). Withholding the write alone would have left the
  dispatch completing normally, so the head-end would still have been told the
  control was in force, with only a local log line to show otherwise — the
  symptom this change exists to remove. The operator-facing log is emitted once
  per control per connector; the refusal is sent every event, since a head-end
  re-sending a control needs each dispatch answered rather than only the first.
- `opModTargetW` prefers whichever form the device implements. Absolute watts go
  to `WSet` where it exists, and to `WSetPct` as a percent of `WMax` where only
  the percent form does, rather than declining a control the device could
  actually honour.
- **Behavior change.** A control that previously appeared to apply on such a
  device now reports as unsupported. That is the point — the head-end was being
  told a limit was in force that nothing was holding — but an operator watching
  a device of this kind will see controls stop claiming success.
- A device that maps a model 702 rate setting without supporting it is no longer
  sent a limit it cannot apply. 0.7.0 decided a device could be limited through
  `WDisChaRteMax` / `WChaRteMax` by reading whether the register was
  implemented, which a device of this kind answers with a number — usually 0 —
  rather than by reporting the point as absent. The write then came back as a
  Modbus exception and the limit went unapplied, on devices the
  percent-of-`WMax` fallback had been enforcing correctly before 0.7.0. The
  question is now put to the nameplate: a device that can limit a direction
  publishes a non-zero maximum rate rating for it (`WDisChaRteMaxRtg`,
  `WChaRteMaxRtg`), and zero, absent or missing is taken as no declared
  capability. The setting register is not consulted for this, since zero is a
  legitimate setting on a device that can hold it and reading it would misjudge
  a device currently limited to zero as one that cannot be limited at all.
- **`opModMaxLimWAbsorb` can lose enforcement on one device shape.** Model 704
  has no absorb-direction active-power limit, so absorb has no fallback: where
  inject reroutes, absorb is simply not applied. A device that implements
  `WChaRteMax` but leaves the optional `WChaRteMaxRtg` rating unimplemented had
  its absorb limit applied under 0.7.0 and is now refused instead. Neither
  rating point is mandatory, so this is a real shape rather than a hypothetical
  one. It is still the better trade than answering a head-end with a Modbus
  exception, and it matches pre-0.7.0 behavior, where absorb was never applied
  at all — but for absorb specifically, erring towards the fallback costs
  enforcement rather than preserving it. The warning is emitted once per
  connector, so it appears when the control is first enabled rather than on
  every dispatch.
- Erring towards the fallback, and towards declining, is deliberate everywhere
  else. A device misjudged that way keeps behaving as it did before; one
  misjudged the other way silently fails to enforce a limit the head-end
  believes is in force.

## [0.7.0] - 2026-09-18

- The SunSpec connector now applies `opModMaxLimWInject` and
  `opModMaxLimWAbsorb` to the model 702 rate settings. Both controls are
  `UnsignedActivePowerControlType` — absolute watts — so each now maps onto the
  setting carrying the same quantity in the same units: inject limits
  generation, which is the discharge direction (`WDisChaRteMax`), and absorb
  limits absorption, which is the charge direction (`WChaRteMax`).
  `opModMaxLimW`, which is genuinely a `PerCent`, is unaffected and remains the
  only routine writer of `WMaxLimPct`.
- This is a behavior change for `opModMaxLimWInject`, which previously converted
  its watts to a percent of `WMax` and merged that into the model 704
  `WMaxLimPct`. The conversion lost precision to the percent register's
  resolution, and it put two semantically distinct IEEE 2030.5 controls in
  contention for one SunSpec register.
- `opModMaxLimWAbsorb` is enforced for the first time. Model 704 has no
  absorb-direction active-power limit, so the control had nowhere to go and was
  recorded for diagnostics but never written; a device implementing
  `WChaRteMax` now gets the limit applied.
- `opModMaxLimWInject` also writes `WMax`, in the same model write as
  `WDisChaRteMax`. Some PV systems implement no charge/discharge rate points at
  all and honour only `WMax`, so a limit sent solely to the rate setting would
  not be enforced on them; where both are honoured the two agree and the extra
  write is inert. The mirrored value is clamped to `WMaxRtg`, since a `WMax`
  above nameplate is meaningless and a device that rejects it would fail the
  whole model write. `WMax` is itself optional in model 702, so it is written
  only where the device implements it.
- The mirrored `WMax` is restored when the inject control clears, back to the
  value the device held before the event lowered it. The rate settings stay
  where the event put them, but `WMax` is different in kind: no head-end control
  writes it, and the connector lowered it on its own initiative, so the
  connector puts it back — the same reasoning that has the fallback route drive
  `WMaxLimPctEna` low on teardown. It also matters because `WMax` is the base
  that `WMaxLimPct` is a percent of: leaving it lowered would size a later
  `opModMaxLimW` to an event that has ended.
- Neither model 702 rate setting carries an IEEE 1547 standards tag, so a device
  need not implement either. Where `WDisChaRteMax` is absent, inject falls back
  to the previous percent-of-`WMax` route, so no existing deployment loses
  inject-limit enforcement. Absorb has no fallback, for the same reason it had
  no home before, and still logs once per device when it cannot be applied.
- Clearing either control writes nothing to model 702. These are settings
  registers with no enable bit, and restoring a captured baseline would fight
  whatever the DefaultDERControl establishes on revert, so the post-event state
  is left to that control. The fallback route still drives `WMaxLimPctEna` low,
  since that lever is one the connector raised itself.
- A watts limit that is negative, non-numeric or cannot be encoded into the
  `uint16` register at the device's `W_SF` is now refused before any write and
  reported as Table 31 status 253, rather than failing inside the encoder
  partway through. The negative and non-numeric checks run before the route is
  chosen, so they also cover the fallback, where a negative would previously
  have been divided into a percent and clamped to 0 — commanding a full
  curtailment nobody asked for. Unlike the percent route, which clamps a derived
  value above 100, an unencodable watts value has nothing faithful to write.
- `WDisChaRteMax` and `WDisChaRteMaxRtg` are now read back in
  `fetch_configuration` and `fetch_nameplate`. Both were already declared on the
  connector base and mapped into DERSettings and DERCapability, but no SunSpec
  connector populated them, so a head-end could not read back the discharge-rate
  limit it had set.
- A client can now be told to simulate a loss of communications with its
  head-end, so loss-of-communications behavior can be verified against a
  production server without taking that server out of service.
  `CsipClient.simulate_comm_loss(duration_seconds)` fails outbound requests as
  though the network were gone and stops acting on notifications;
  `clear_comm_loss_simulation()` restores the link and drives recovery.
  Everything downstream of the silence is the ordinary machinery: the detector,
  the diagnostics, the retry ladder and the recovery path all run for real,
  because the simulation supplies only the input they already react to. The
  window always closes — it expires on its own, and a restart clears it — and
  the client applies no policy beyond that, leaving whether simulation is
  permitted at all, and for how long, to whatever drives it.
- Activation waits for work already in progress before reporting the link down.
  A request already talking to the server, or a notification handler already
  running, would otherwise finish just afterwards and refresh the contact clock
  or apply a setpoint to a device the operator believes is isolated. The
  returned status says whether both drains completed, so an isolation that was
  not clean is visible rather than assumed.
- Clearing a simulation drives recovery rather than waiting for the schedule.
  The detector only leaves loss-of-communications mode once a request actually
  reaches the server, which waits on the connectivity heartbeat and then a probe
  tick — on default settings, more than two minutes in which a restored link
  looks like a failed one. That recovery runs under the same per-key lock as the
  scheduled probe, because recovery checks for and may re-POST the client's own
  EndDevice before it reaches the rediscovery lock, and two overlapping runs
  would send a live head-end two registrations for the same device.
- The loss-of-communications diagnostic carries a `simulated` marker when the
  injected failure is what produced the silence. Attribution follows the
  failures themselves rather than whether a window happened to be open, so a
  link already down when a simulation is armed, or a request that was in flight
  and fails on its own, is still reported as the genuine outage it is. The
  marker is on that entry specifically, not on every diagnostic emitted during a
  window: a real fault occurring while a simulation runs must stay legible as a
  real fault rather than being filed as a test artifact.

## [0.6.1] - 2026-09-10

No functional changes. The README has been updated.

## [0.6.0] - 2026-09-08

- An event that disappears from a server's DERControlList is now cancelled
  rather than left running to its end. IEEE 2030.5-2023 §10.2.2.3 rule p) is
  explicit that "Clients SHALL consider Events removed from the server before
  the end of their Effective Scheduled Period as cancelled", and equally
  explicit that this is a change from earlier revisions, where setting
  `EventStatus.currentStatus` to 2 was the only way a server could call an
  event off. Both signals now end an event, which matters because head-end
  systems differ on which one they send: an operator cancelling an active event
  by editing it out of the list had no way to stop the device, and the client
  went on holding a control the utility believed it had withdrawn. The
  cancellation takes the path a status change already took, so the wind-down
  randomization of §10.2.3.3, the revert to the DefaultDERControl, and the
  "The event has been cancelled" response are unchanged. An event the server
  drops once it is already over still completes normally: the rule is scoped to
  removal before the end of the Effective Scheduled Period, and reporting
  status 6 for an event that ran its course would be wrong twice over, since
  the status 3 it owes would never be sent.
- Reconciliation runs only against a DERControl list that was fetched in full.
  A fetch that fails or does not parse leaves the client with no list, and a
  list of no events is what a server sends when it has withdrawn all of them —
  so acting on the two alike would revert every device on one transient error.
  `DerProgramState.der_controls_complete` marks a list as served rather than
  merely empty, and only a marked list can cancel anything.

- The client can now locate an IEEE 2030.5 server on the local network instead
  of being told where one is. IEEE 2030.5 6.9.2 puts this on the client --
  "Clients SHALL locate local services by performing DNS service discovery
  (DNS-SD) queries to the local network" -- and it was the one part of Clause 7
  this client did not implement. `server.url` is now optional; leave it out and
  the client queries at startup, following the sequence Annex C describes: a
  subtype query for the server already holding this client's own EndDevice,
  keyed by its SFDI, and only then a query for any server at all. Asking the
  narrow question first matters on a network with several servers, because the
  one holding your registration is the one to talk to and a generic query
  returns it alongside servers that have never heard of this device. A
  configured `server.url` still wins and suppresses the query entirely, which
  is not a shortcut: 7.6 a) lists "use known URI(s) to DeviceCapability
  resource(s) of interest" as one of three equally valid ways to find a server,
  so an operator who named one has already answered the question. `--discover`
  runs the query, prints what answers and exits without connecting.
- The four TXT rules of 7.4 are applied as the standard states them, because
  each one fails silently when it is not. A record whose `txtvers` is anything
  but 1, or whose `dcap` or `level` is absent or empty, is discarded. The
  `https` key is read as the three states it has: absent means the server
  offers only plain HTTP, present with no value means HTTPS on 443, and present
  with a value means that port. Collapsing the middle state into "absent" is
  the natural mistake, and it downgrades a TLS-only server to a plaintext
  connection. Relatedly, the TLS port comes from that key and never from the
  SRV record: 7.5 fixes the SRV port as the one "specified for the default
  (http) scheme" and requires every SRV record on a device to be identical, so
  an implementation reaching for `srv.port` over TLS is using a number the
  standard guarantees is wrong. A server advertising only plain HTTP is skipped
  with a warning rather than connected to, since IEEE 2030.5 is mutual TLS
  throughout and this client has no way to use one.
- A discovered server's schema extensibility level is reported, and 5.7 ties it
  to an edition: `S1` is IEEE 2030.5-2018 and `S2` is IEEE 2030.5-2023. That
  makes it the server's own statement about which edition it implements, which
  is a better answer than asking an operator to know it -- so the client acts
  on it, and a discovered `-S1` sets `server_2018_compat` where the
  configuration has not. An explicit setting still wins either way, because an
  operator who answered the question should not be overruled by a record
  arriving off a multicast group.
- The DeviceCapability path travels with the discovered URL. 7.4 gives the TXT
  `dcap` key as the path of that resource, so a server advertising
  `dcap=/smartenergy/dcap` is contacted there rather than at the configured
  `server.dcap_path` -- without which a server not using `/dcap` is discovered,
  logged correctly and then asked for a resource it does not serve. The value
  must be a path rooted at `/`; an absolute URL, a bare word or a
  protocol-relative `//host/x` is discarded, since it arrives unauthenticated
  and becomes part of a URL this client then requests.
- A single reply can name more instances than a segment plausibly holds, and
  each name costs a follow-up query multicast to the whole group. The client
  considers the first sixteen and logs what it dropped, so one packet from an
  unauthenticated source cannot turn into a burst on the link.
- `--discover` honors the switches that silence discovery. `discovery.enabled:
  false` and `--multicast-transport off` now stop the diagnostic from querying,
  rather than only stopping the client from querying at startup.
- Announcement joins its multicast group on the configured `interface`, not
  only sending on it. Joining on the default interface while sending on the
  chosen one gives a responder that announces where it was told to and listens
  somewhere else, which presents as one that answers nothing.
- The client can announce itself on the local network, so an inventory tool, a
  commissioning laptop or a passive monitor on the same segment can find it
  without probing. Off by default. This is **not** part of IEEE 2030.5 and is
  not claimed to be: the standard gives the advertising role to servers and the
  querying role to clients, and no clause describes a client publishing a
  record about itself. It is here because operators need to know what is
  running on a network they own. The default service name is `_py20305._tcp`
  rather than the registered `_smartenergy._tcp` for that reason -- announcing
  under the registered name would make every conformant client on the link
  believe it had found a server and then fail against a DeviceCapability
  resource this process does not serve. The records follow the standard's own
  conventions where they apply: the instance name ends with the SFDI as 7.2
  requires, rendered as 12 decimal digits with leading zeros, and the TXT
  record leads with `txtvers=1`. Announcement discloses this client's LFDI and
  SFDI to the segment. Both already cross the wire in the clear on every TLS
  handshake it makes, so this is not a new secret, but it does make collecting
  them much easier, which is the reason the default is off.
- Both halves take a transport, because the two editions of the standard
  disagree about which multicast carries the exchange: `mdns` is normative in
  IEEE 2030.5-2023 (`.local`, RFC 6762), `xmdns` is the 2018 transport
  (`.site`, site-local `FF05::FB`) and is "DEPRECATED but still normative" in
  2023, and `both` uses each in turn. The records are byte-for-byte the same in
  both editions -- the same service name, the same Table 17 subtypes, the same
  TXT keys down to `txtvers=1` -- so this is a multicast group and a domain,
  not a record format, and it is one setting rather than a schema version.
  `--multicast-transport mdns|xmdns|both|off` overrides both at once.
- Queries are sent from an ephemeral port rather than from 5353. RFC 6762 6.7
  has a responder treat a query whose source port is not 5353 as a legacy query
  and answer it by unicast, which is what lets this run without binding the
  well-known port and joining the group -- a client library that bound 5353
  would fight the host's own responder for it and lose on most systems. The
  announcer does try for 5353, since it has to receive queries to answer them,
  and falls back to announcing from an ephemeral port when the port is taken,
  which leaves the client advertised but unable to answer a later query.
- The second discovery round asks one QTYPE ANY question per instance rather
  than a separate SRV and TXT question. Beyond saving a round trip, this is what
  keeps compressed names readable: a compression pointer is an offset from the
  start of the message that wrote it, so SRV and TXT records collected from two
  different datagrams cannot be read as though they shared one buffer. Asking
  one question that returns both records means every name resolves against the
  bytes it was written against.
- Announcement publishes only an address a receiver can connect to. A
  link-local IPv6 address is not one: the scope identifier that would make it
  usable is meaningful only on the host that holds it and cannot travel in a
  record. A host with no routable IPv6 address now announces over IPv4 alone
  rather than publishing an `fe80::` address nothing off-host can dial, which
  is also what §7.1 requires of xmDNS, where IEEE 2030.5 "SHALL use global
  addresses or Unique Local Addresses (IETF RFC 4193)".
- Responses are rate limited. Multicast answers are capped at one per second
  per interface, which RFC 6762 §6 states as a MUST NOT. Unicast answers are
  capped at ten per second, which the standard does not ask for: a UDP source
  address is trivially spoofed, and an unbounded responder is a small amplifier
  aimed at whoever an attacker names. One exchange is all a genuine querier
  needs.
- A unicast answer keeps the full source address. `recvfrom` on an IPv6 socket
  returns a scope identifier alongside the host and port, and sending to a
  link-local peer without it fails, which would have left the querier waiting
  out its timeout with no indication why.
- Retrying a discovery query that found nothing follows the existing
  `connection` block rather than a switch of its own. "The server is not there
  yet" is the same situation whether a query goes unanswered or a connection is
  refused, and an operator who set `retry_forever: false` so a supervisor owns
  restarts meant that for both.
- Multicast traffic goes out with the TTL and hop limit RFC 6762 §11 requires,
  255 on both address families. That is not a routing decision -- the scope is
  already fixed by the group address -- but a value a receiver checks to tell a
  packet that genuinely came from the local link from one that did not, and a
  responder is permitted to discard anything else.
- A unicast answer to a querier whose source port is not 5353 uses the legacy
  encoding of RFC 6762 §6.7: the query's transaction id, its question echoed
  back, and TTLs capped at ten seconds. That querier is an ordinary DNS
  resolver as far as it knows, so it matches the reply to its request by id.
  Answering with id zero left the reply unmatchable, including by this
  package's own discovery side, which drops replies carrying an id it did not
  send -- so the two halves could not have talked to each other.
- A name inside a record may not run past that record. `read_name` works
  against the whole message, because a compression pointer legitimately reaches
  backwards outside the record, but the uncompressed part of a name is now
  bounded by RDLENGTH. Without that check a short RDLENGTH let a name consume
  the record following it, and the result was accepted as a valid target.
- Announcement no longer falls back to an ephemeral source port when UDP 5353
  is already held. RFC 6762 §6 requires an mDNS response to be sent *from*
  5353 and has receivers ignore responses from any other source port, so the
  fallback produced packets a conformant listener discards while the log
  claimed the client was advertised. The transport is now reported unavailable,
  naming the likely cause: a responder already running on the host owns the
  port.
- A port is inferred for announcement only when its listener is bound to an
  address something else can reach. `api.host` defaults to `127.0.0.1`, so the
  previous behavior published the API's port alongside the LAN address in the
  SRV record, advertising an endpoint that refuses every connection. An
  explicit `advertise.port` is still taken on trust, since an operator naming
  one may have a proxy in front of a loopback listener.
- A configured `discovery.subtype` reaches the query. It was being used only to
  suppress the SFDI lookup, after which a generic `_smartenergy._tcp` query ran
  -- so an operator asking about one function set silently got every server
  instead. The subtype goes into the PTR name, so it has to be part of the
  question rather than a filter applied to the answer.
- The second discovery round now runs when either the SRV or the TXT record is
  missing, rather than only when SRV is. A PTR answered with an SRV and no TXT
  is just as unusable as one with neither, and treating it as a rejection lost
  the server silently.
- A link-local source address is no longer accepted as a server's host. A
  responder on IPv6 commonly answers from one, and the scope identifier that
  would make it dialable does not survive the source tuple, so accepting it
  produced a URL like `https://[fe80::1]:8443` that fails at connect. This is
  the same rule already applied to a link-local AAAA record, now applied to the
  fallback as well.
- Announcement starts before discovery rather than after it. A client with no
  configured URL retries its query until a server answers, so building the
  advertiser afterwards left it invisible during exactly the local outage where
  someone would go looking for it.
- The DNS decoder only follows a compression pointer that points strictly
  backwards. A forward or self-referential pointer is the shape every
  "malformed DNS packet hangs the parser" bug takes, and bounding the iteration
  count instead would still let a crafted datagram cost far more work than it
  took to send. A multicast group is the one place on this path where bytes
  arrive from an unauthenticated source.

## [0.5.0] - 2026-08-25

- Telemetry can no longer evict captured protocol traffic from the MQTT
  forwarder under broker backpressure. One queue carried all three payload
  kinds and dropped the oldest item when full regardless of kind, so a
  measurement arriving on a timer could displace a captured exchange or an OCSF
  event -- records nothing will send again -- and the item it displaced could
  belong to an unrelated device. The forwarder now holds two buffers with the
  policies the kinds actually want: captured messages and events keep the
  bounded FIFO and its drop-oldest eviction, unchanged, while telemetry is held
  newest-per-device and never touches the capture buffer. A second frame for a
  device supersedes the first rather than queueing behind it, which is correct
  for a measurement and wrong for a capture. The publish loop drains capture
  first, in bounded runs, so sustained protocol traffic delays measurements
  rather than starving them. `MQTTForwarder` takes a `telemetry_device_limit`
  (default 1000) bounding that buffer by device count, and statistics gain
  `capture_queue_size`, `telemetry_pending`, `telemetry_superseded` and
  `telemetry_dropped` -- the counters seeded at zero, like `events_queued`, so
  the schema does not depend on what has happened to arrive. `telemetry_queued`
  joins them on `AbstractForwarder` for the same reason. `queue_size` still
  reports everything buffered and `messages_dropped` still counts only lost
  capture, so both mean what they did.
- **Fixed: events drifted with the local clock while the reported offset stayed
  correct.** Event classification and timer firing read the FSA-scoped offset
  (IEEE 2030.5 §9.2.3), but only the global offset was refreshed. The per-FSA
  observation was taken once at discovery and never renewed, so on a host
  without NTP the client gradually reverted to scheduling on its own drifting
  clock -- while `/status` and `GET /time`, which report the global scope, stayed
  correct throughout. A control scheduled a minute out could be answered
  `EXPIRED` and never fire. `_do_poll_time` now refreshes every scope the
  timebase serves, fetching each distinct href once so a server that points
  DeviceCapability and all its FSAs at one `/tm` is polled once rather than once
  per FSA, and one unreachable Time resource no longer costs the others their
  refresh. A poll where *every* Time resource fails still raises, so a server
  answering nothing is not mistaken for a reachable one.
- The Time poll is now scheduled when either DeviceCapability or an FSA
  advertises a `TimeLink`. It was gated on the DeviceCapability link alone, so a
  server publishing per-FSA Time resources and no global one never polled Time
  at all, and its FSA observations stayed frozen at discovery.
- The Time poll now drives off the FSA Time hrefs the server *advertises*,
  rather than the resources previously read from them. An FSA Time endpoint
  that was down or 404 during discovery left no record, so nothing scheduled
  the poll that would have retried it and nothing asked again until the next
  rediscovery. An FSA the server withdraws is now dropped from the poll and the
  timebase instead of being fetched forever.
- An error the poll-recovery path exists to act on -- a redirect, or any
  protocol error on the global Time href -- is raised even when other Time
  scopes refreshed successfully, and is selected up front rather than being
  whichever failure came last, so it no longer depends on href iteration order.
  Isolating those was the same silent stall one level up: the global href
  moves, the refresh quietly stops, and the rediscovery that repairs it never
  runs. A 404 or 204 on an *FSA's* Time href stays benign absence, the reading
  discovery already gives it.
- A per-FSA observation older than `fsa_stale_seconds` now yields to a newer
  global one. §9.2.3 specificity is worth having only while
  the FSA's Time resource is being kept current; past that it is the more
  precise way to be wrong, and it fails silently because a frozen offset is
  indistinguishable from a fresh one where it is used. Staleness is measured on
  the monotonic clock, so stepping the wall clock -- exactly what a device
  syncing its RTC from this client does -- does not age an observation. The
  threshold follows the cadence Time is actually polled at (three poll
  intervals, and never less than an hour) rather than a fixed hour, because a
  server advertising a slow `pollRate` would otherwise retire a healthy FSA
  scope between two successful refreshes; `server.fsa_stale_seconds` overrides
  it. The fallback is no longer silent: `/status` marks the bypassed `per_fsa`
  entry `"stale": true` and reports the threshold, and the client raises a
  warning naming the FSA the first time each scope is bypassed.

## [0.4.0] - 2026-08-21

- **Behavior change:** `telemetry.enabled` now defaults to `true`. A
  deployment that never set the field starts reading its devices and
  reporting them after upgrading, which means writing to the utility server
  and polling its devices on a schedule. Set it to `false` to keep observing
  and dispatching without reporting.
- **Compatibility:** `queue_telemetry` joins `BaseForwarder`, so a forwarder that
  satisfies that protocol structurally -- without inheriting `AbstractForwarder`
  -- must define it to keep satisfying `isinstance`. Inheriting the abstract base
  needs no change, since it declines by default. This follows `queue_event` in
  0.3.0 rather than making telemetry a second-class kind routed by capability
  check.
- A device that joins a DERProgram the client already knows is now mapped onto
  it during a refresh. `refresh_der_programs` branched on whether the *program*
  was new, while the entry that needs creating is the *(program, device)* pair,
  so such a device received none of that program's controls and appeared in no
  response until a full discovery rebuilt the mapping. `DeviceMapping.add` now
  tests membership on the device's program list rather than the program's device
  list, which is the short side of that relation: a refresh of one program
  shared by 5000 devices costs 0.74 ms instead of 58 ms.
- `GET /api/v1/time` returns the head-end's current time with the observed
  clock offset already applied, for field devices that have no NTP and can
  reach nothing but the utility server. `?format=text` returns bare epoch
  seconds for consumers that cannot comfortably parse JSON. When no Time
  resource has been observed it answers 503 rather than falling back to the
  local clock, so a caller about to set its RTC cannot mistake an
  unsynchronized reading for a synchronized one. `ServerTimebase.server_now()`
  is the accessor behind it, distinct from `now()` in that it returns `None`
  instead of the local clock and reports the server's time even when the
  client is configured not to follow it. The response carries
  `Cache-Control: no-store`, since a cached clock reading is wrong in a way
  the consumer cannot detect.
- The `timebase` block in `/status` now measures `age_seconds` on the
  monotonic clock rather than the wall clock, so a device stepping its own RTC
  no longer changes how old an existing observation appears. A backward step
  previously made a stale reading look fresh, or negative.
- Duplicate `EventStarted` responses. Status 2 is posted per device as each
  device's apply settles, concurrently, and the dedup check was separated from
  its mark by the POST itself -- so two targets resolving to one LFDI both got
  through and the server saw one `EventReceived`, two `EventStarted` and one
  `EventCompleted` for a single event. The tracker now reserves the
  `(mrid, code, lfdi)` key before posting and releases it in a `finally`, so a
  failed or cancelled POST still leaves the response retryable. A caller that
  arrives while another is posting waits for that POST's outcome and sends only
  if it failed -- the status-2 path runs once per state transition and has no
  retry driver, so a missing `EventStarted` would be permanent.
- `ResponseTracker.already_sent` now reports an in-flight response as sent, so a
  concurrent caller does not send a second copy. `has_responded` is unchanged
  and still answers whether anything reached the server, so the two disagree
  for the duration of a POST. `ResponseTracker.reserve` is a coroutine.
- A device reachable through discovery twice -- two function set assignments
  naming one program, or a program repeated across pages -- was added to the
  program's device mapping twice, so the control was applied to it twice and
  answered for twice. `DeviceMapping.add` now admits a pair once, and the
  dispatch fan-out no longer trusts a repeated target.
- The runner now PUTs DERCapability, DERSettings and DERStatus, and posts
  LogEvents and DERAvailability. The managers behind them existed and were
  tested; nothing constructed them, so a deployment reported readings and
  nothing else. `telemetry.post_rate_seconds` gains two companions,
  `der_capability_poll_rate_seconds` and `der_settings_poll_rate_seconds`.
- The server's `EndDevice.postRate` now takes precedence over the configured
  posting rate, per IEEE 2030.5.
- Telemetry survives rediscovery: every href is re-read after a rediscovery
  completes, whatever triggered it, and a MirrorUsagePointList that appears
  only in a later DeviceCapability starts metering without a restart.
- `py20305.telemetry.TelemetryCoordinator` composes both telemetry managers --
  which devices, at what rate, to which discovered hrefs -- so an embedding
  application starts telemetry the way the runner does rather than
  reimplementing it. `CsipClient.set_on_structural_change()`,
  `CsipClient.set_on_rediscovered()`, `ClientAPIService.attach_telemetry()`
  and `DerResourceManager.stop_device()` are the seams it needs.
- The management API now reports telemetry for a runner that started it, and
  keeps reporting it when a late MirrorUsagePointList creates the metering
  manager after startup. Previously its telemetry endpoints answered
  "not initialized" for the lifetime of the process.
- A command gate on the write path: an application serving more than one command
  interface can now enforce which of them may command a device, through
  `CommandGate` passed as `command_gate` to `ConnectorDispatcher`. Checked at the
  one funnel every apply path shares, so translated controls, default-control
  fallbacks, comms-loss clears and directly named controls are all covered. A
  refusal is reported and dropped rather than raised, and is not recorded as a
  command. Omitted, every origin may command everything, as before.
- `ConnectorDispatcher.apply_operation` applies one named control to one device,
  for a caller that already knows which control it wants rather than a DERControl
  to translate. It goes through the same funnel, so the command is recorded with
  its origin and a failure is recorded as rejected and re-raised.
- An inherited `BaseConnector` no-op no longer counts as an implemented mode. A
  connector that overrides nothing is no longer credited with accepting every
  command; a mode that resolves to nothing at all still reports the actionable
  warning, and an inherited no-op is skipped quietly. This also applies to the
  clear fan-out, which touches every mode and is recorded.
- Measured device state travels the forwarder transport as `TelemetryFrame`,
  alongside protocol messages and events, publishing to `out/telemetry` under the
  forwarder's topic base with its own queue counter. Values carry the time the
  device was read rather than the time they were published, and the device's own
  quality separately from freshness. Forwarders that carry only protocol messages
  decline it by default.
- `CommandOrigin.SUNSPEC`, for a SunSpec Modbus master writing a control register.
- `CommandNotPermittedError`, raised by `apply_operation` when a gate refuses the
  write. A caller that named one control needs to tell a refusal from a failure;
  a server-issued control is still reported and dropped rather than raised.
- Connection-telemetry hardening: peer-controlled content stays off the
  metadata topic (protocol errors report the status code alone, payload
  errors report where and how big, a redirect's Location is stripped to
  scheme/host/path, and the retained server URL drops userinfo, query and
  fragment); plain-HTTP sessions report their sockets through the observer
  seam too; a failure closes an expired success window so buffered attempts
  do not wait for a next success that may never come; and a never-opened
  failure no longer wears an earlier attempt's local port.

## [0.3.0] - 2026-08-19

- Connection telemetry: the client reports its own connection outcomes as
  OCSF Network Activity (4001) events on their own MQTT topic
  (`forwarders.connection_telemetry`, off by default). Transport failures
  report `Fail`/`Refuse` with the reason; application-layer failures over a
  connection that opened stay `Open` with a `Failure` status; successes are
  coalesced into windows, failures never are. Where a connection was
  established during the request, the record carries the client's own source
  address and port. Embedders attach the same machinery through the new
  `Sep2Client.connection_observer` seam, or implement
  `py20305.client.observer.ConnectionObserver` to route outcomes elsewhere.
- Southbound telemetry coverage: the DER resource manager and the telemetry
  manager report the nameplate, configuration, status and availability reads
  they issue themselves, and clear-control writes are audited through the
  same path as every other control -- including the comms-loss safe default.
- Wire correction: the device-telemetry envelope's catch-all `protocol` value
  is `generic`, the spelling the consumer contract parses. It was `other`,
  which failed enum parsing and schema validation on the receiving side.
- Telemetry topic hygiene: `topic_suffix` fields reject MQTT wildcards, the
  connection-telemetry topic rejects the protocol-message topic, and the two
  telemetry channels refuse to share one effective topic.
- Intrusion-detection wire tests: a scriptable MQTT 3.1.1 broker double joins
  the scenario servers, and the three channels -- upstream 2030.5 capture,
  connection-outcome session tracking, downstream device telemetry -- are
  asserted end to end on the bytes that reach the broker.

## [0.2.0] - 2026-08-19

- Subscribe/notify from the runner: a `subscription:` section constructs the
  subscription manager and notification listener and wires them into the
  client. Off by default; enabling it requires `notification_external_host`,
  the address the server delivers notifications to.
- A lightweight SunSpec 700-series Modbus TCP server for wire tests,
  packing its register image with sunspec2's own model definitions
  (Common, 701, 702, 704). The connector is exercised over a real
  socket -- scan, scaled measurement reads, nameplate, control writes,
  Modbus exceptions -- and one test closes the whole loop: an IEEE
  2030.5 control arriving over mutual TLS ends as registers written
  into the controls model, with the Response posted back.
- Registration PINs from the runner: `registration_pins` maps a device
  LFDI to the PIN its Registration resource should carry, verified at
  discovery. Scenario coverage for the auto-registration flow: register
  once when absent, never duplicate, and report a PIN mismatch without
  taking the device off the program.
- Scenario integration tests: a scriptable IEEE 2030.5 test double under
  `tests/scenario/` serves a resource tree over real mutual TLS, records
  every request, and injects faults on demand. The client is driven end
  to end through discovery, control dispatch and Response posting,
  in-band registration and its refusals, error bursts, malformed
  payloads, an outage with recovery, a CA rotation, and a real
  HTTP-to-HTTPS redirect.
- `POST /api/v1/proxy/http-probe`: issue an HTTP GET to the configured
  server, follow its 301/302 to HTTPS, and report both legs -- the
  instrumentation call the IEEE 2030.5 error-handling conformance test
  drives. Targets only the configured server host.
- Two management-API endpoints, `GET /api/v1/subscriptions` and
  `GET /api/v1/notifications`, reporting the client's active subscriptions
  and received notifications.
- A public seam for embedders: `CsipClient.attach_subscriptions()` and a
  `subscription_manager` property replace reaching into private attributes.

## [0.1.1] - 2026-08-19

No functional changes. The README now uses absolute image and link
addresses, so the PyPI project page renders the project banner and
badges rather than their alt text — PyPI resolves no relative URLs.

## [0.1.0] - 2026-08-18

First release.

### Protocol client

- IEEE 2030.5 discovery from a DeviceCapability document, through
  EndDevice, FunctionSetAssignments, DERProgram and DERControl.
- Mutual-TLS transport with retry and exponential backoff, redirect probing,
  and a connection heartbeat.
- In-band EndDevice registration for the client's own certificate identity,
  performed only when the server does not already have that device, so a
  restart cannot create a duplicate.
- Server timebase: time-sensitive behavior follows the server's `Time`
  resource, and the host clock is never modified.
- LFDI and SFDI derivation from a client certificate.

### Event engine

- DERControl scheduling as a five-state machine, with supersession across
  overlapping programs and across DERControl and DefaultDERControl.
- Randomized start and duration per the standard's randomization fields.
- `Response` acknowledgments at each state transition, gated on what the
  server asked to be told about.
- Communication-loss detection over a configurable silence window, which gates
  control application while upstream contact is lost and, on recovery, resumes
  at the schedule that follows the outage rather than replaying it.
- Pricing: TariffProfile and TimeTariffInterval, off by default.

### Telemetry

- DERStatus, DERCapability, DERSettings and DERAvailability posting.
- Metered readings published as MirrorUsagePoints, with scaling and quality
  flags applied per reading type.
- LogEvent posting.

### Connectors

- SunSpec Modbus over TCP, RTU and TLS.
- A print connector that needs no hardware, for exercising the full discovery,
  event and telemetry path before a device is wired up.
- Custom connectors by subclass or by factory, resolved from configuration.
- Control-mode translation between the standard's vocabulary and device
  points.

### Subscriptions

- Subscribe/notify as an alternative to polling, with a notification listener,
  renewal ahead of server-side expiry, and reconciliation against the server's
  subscription list.
- An active subscription suppresses the corresponding poll, with a slow
  heartbeat poll retained as a safety net for missed notifications.

### Runner

- A `py20305` command driven by one YAML or JSON configuration file.
- `--check` validates the configuration, resolves the certificate and prints
  the LFDI without connecting.
- Connection retry while the server is unreachable, and ordered shutdown on
  `SIGINT` or `SIGTERM`.
- Exit codes distinguish a configuration error from a runtime failure, so a
  supervisor can decline to restart on the former.

### Optional surfaces

- Telemetry posting from the runner, off by default: each configured device is
  read on a schedule and its readings mirrored upstream. This is also what
  makes southbound read telemetry observable from the packaged command, since
  nothing else drives a device read.

- An HTTP management API for observing and nudging a running client, mountable
  into a host application's own app. Requires the `api` extra.
- MQTT forwarding of captured protocol exchanges. Requires the `mqtt` extra.
- Southbound device telemetry, off by default: the Modbus reads and control
  writes between this client and its device, reported on the same channel and
  in the same envelope as the 2030.5 traffic, distinguished by `protocol`.
  Rejected writes are reported with their error; failed and empty reads are
  not reported at all.

### Standards

- IEEE 2030.5-2018 and IEEE 2030.5-2023. Both schemas ship with the package
  and validation runs against them; generated bindings track 2023, and a
  compatibility flag adjusts behavior for servers still on 2018.
- CSIP-AUS, including dynamic operating envelope limits.

### Container

- A `Dockerfile` building an image that carries the client alone: the wheel is
  built in one stage and installed in another, so no build backend or source
  tree reaches the runtime. Runs as a non-root user with a fixed uid, takes its
  configuration from a mounted directory, and receives `SIGTERM` directly so it
  shuts down in order rather than being killed. A compose example is in
  `examples/`.

### Supported Python

- 3.11, 3.12 and 3.13, on Linux, macOS and Windows.
