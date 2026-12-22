"""Tests for XML serialization/deserialization."""

import pytest
from lxml import etree

from py20305.models.csipaus.tariff import CsipausTimeTariffIntervalList
from py20305.models.sep.sep import (
    Dercapability,
    DercontrolBase,
    DeviceCapability,
    EndDeviceList,
    Registration,
    Time,
)
from py20305.server_profile import Edition, ServerProfile
from py20305.telemetry.der_capability import build_der_capability
from py20305.xml.serialization import (
    APPLICATION_SEP_XML,
    XmlParseError,
    from_xml,
    to_xml,
    validate_xml,
)
from tests.conftest import make_time
from tests.legacy_readings import readings_from


def test_application_sep_xml_constant():
    assert APPLICATION_SEP_XML == "application/sep+xml"


def test_time_roundtrip():
    """A Time model can be serialized to XML and deserialized back."""
    original = make_time(1234567890, 5)
    xml_bytes = to_xml(original)
    assert b"1234567890" in xml_bytes
    restored = from_xml(xml_bytes, Time)
    assert restored.current_time.value == original.current_time.value
    assert restored.quality == original.quality


def test_to_xml_returns_bytes():
    result = to_xml(make_time(100))
    assert isinstance(result, bytes)


def test_from_xml_accepts_string():
    original = make_time(42, 1)
    xml_bytes = to_xml(original)
    xml_str = xml_bytes.decode("utf-8")
    restored = from_xml(xml_str, Time)
    assert restored.current_time.value == 42


def test_xml_contains_namespace():
    xml_bytes = to_xml(make_time())
    assert b"urn:ieee:std:2030.5:ns" in xml_bytes


def test_validate_time_against_xsd():
    """Serialized Time passes XSD validation."""
    xml_bytes = to_xml(make_time(1000, 3))
    errors = validate_xml(xml_bytes)
    assert errors == []


def test_validate_device_capability_against_xsd():
    """Serialized DeviceCapability passes XSD validation."""
    dc = DeviceCapability()
    xml_bytes = to_xml(dc)
    errors = validate_xml(xml_bytes)
    assert errors == []


def test_validate_registration_against_xsd():
    """Serialized Registration passes XSD validation."""
    from py20305.models.sep.sep import Pintype, TimeType

    reg = Registration(
        date_time_registered=TimeType(value=1000),
        p_in=Pintype(value=12345),
    )
    xml_bytes = to_xml(reg)
    errors = validate_xml(xml_bytes)
    assert errors == []


def test_validate_end_device_list_against_xsd():
    """Serialized EndDeviceList passes XSD validation."""
    edl = EndDeviceList(**{"all": 0, "results": 0})
    xml_bytes = to_xml(edl)
    errors = validate_xml(xml_bytes)
    assert errors == []


def test_validate_invalid_xml_returns_errors():
    """Invalid XML returns a non-empty error list."""
    bad_xml = b'<Time xmlns="urn:ieee:std:2030.5:ns"><bogusElement>x</bogusElement></Time>'
    errors = validate_xml(bad_xml)
    assert len(errors) > 0


# --- CSIP-AUS namespace tests ---


def test_to_xml_excludes_csipaus_by_default():
    """Default to_xml() does NOT include csipaus namespace."""
    xml_bytes = to_xml(make_time())
    assert b"csipaus" not in xml_bytes
    assert b"https://csipaus.org/ns" not in xml_bytes


def test_to_xml_includes_csipaus_when_requested():
    """to_xml(include_csipaus=True) includes the CSIP-AUS namespace declaration."""
    xml_bytes = to_xml(make_time(), include_csipaus=True)
    assert b"csipaus" in xml_bytes
    assert b"https://csipaus.org/ns" in xml_bytes


# --- IEEE 2030.5-2018 compatibility tests ---


def test_to_xml_includes_schema_ver_by_default():
    """Models with schemaVer include it by default."""
    dc = DeviceCapability()
    xml_bytes = to_xml(dc)
    assert b'schemaVer="2.2"' in xml_bytes


def test_to_xml_2018_compat_omits_schema_ver():
    """A 2018 profile leaves schemaVer off the root element."""
    dc = DeviceCapability()
    xml_bytes = to_xml(dc, profile=ServerProfile(base=Edition.E2018))
    assert b"schemaVer" not in xml_bytes


def test_to_xml_2018_compat_preserves_other_attributes():
    """A 2018 profile only leaves off 2023-specific attributes."""
    dc = DeviceCapability()
    xml_bytes = to_xml(dc, profile=ServerProfile(base=Edition.E2018))
    assert b"pollRate" in xml_bytes
    assert b"schemaVer" not in xml_bytes


def test_to_xml_2018_compat_omits_subscribable():
    """A 2018 profile leaves subscribable off MirrorUsagePoint."""
    from py20305.telemetry.mup import create_mup

    mup = create_mup(
        "a" * 40,
        readings_from({"W": 1000, "Var": 0, "Hz": 60, "V": 240, "PF": 1, "VA": 1000, "A": 4}),
        300,
    )
    xml_bytes = to_xml(mup, profile=ServerProfile(base=Edition.E2018))
    assert b"subscribable" not in xml_bytes
    assert b"schemaVer" not in xml_bytes
    # Core content still present
    assert b"<MirrorUsagePoint" in xml_bytes
    assert b"<deviceLFDI>" in xml_bytes


def test_to_xml_includes_subscribable_by_default():
    """MirrorUsagePoint includes subscribable by default."""
    from py20305.telemetry.mup import create_mup

    mup = create_mup(
        "a" * 40,
        readings_from({"W": 1000, "Var": 0, "Hz": 60, "V": 240, "PF": 1, "VA": 1000, "A": 4}),
        300,
    )
    xml_bytes = to_xml(mup)
    assert b'subscribable="0"' in xml_bytes


# -- XmlParseError --------------------------------------------------------------
#
# from_xml is on the network boundary: any byte string the upstream server
# returns lands here. Each of these cases used to surface as an xsdata
# ParserError traceback in the polling loop's logs. After the wrapping change
# they raise XmlParseError with a one-line operator-facing message so callers
# can log without exc_info=True.


def test_from_xml_empty_body_raises_xml_parse_error():
    """Empty 200 responses are the headline operational case: the server
    replied successfully but the body is zero bytes. xsdata's
    XMLSyntaxError 'no element found' should not reach polling code."""
    with pytest.raises(XmlParseError) as excinfo:
        from_xml(b"", Time)
    err = excinfo.value
    assert err.model_name == "Time"
    assert err.body_length == 0
    assert "empty body" in str(err)
    # Original xsdata error preserved for callers that want to introspect.
    assert excinfo.value.__cause__ is not None


def test_from_xml_garbage_bytes_raises_xml_parse_error():
    """Non-XML bytes (e.g. an HTML error page leaked through) produce a
    parse error rather than a generic ValueError."""
    with pytest.raises(XmlParseError) as excinfo:
        from_xml(b"<!doctype html><body>500 Internal Server Error</body>", Time)
    err = excinfo.value
    assert err.model_name == "Time"
    assert err.body_length > 0
    # Snippet of the body appears in the message for log diagnosis.
    assert "Internal Server Error" in str(err)


def test_from_xml_truncated_xml_raises_xml_parse_error():
    """Well-formed prefix but truncated mid-element."""
    truncated = b'<DeviceCapability xmlns="urn:ieee:std:2030.5:ns"><pollRate>30'
    with pytest.raises(XmlParseError):
        from_xml(truncated, DeviceCapability)


@pytest.mark.parametrize(
    ("body", "model"),
    [
        (b'<Time xmlns="urn:ieee:std:2030.5:ns"><currentTime>1</currentTime>x</Time>', Time),
        (
            b'<DeviceCapability xmlns="urn:ieee:std:2030.5:ns" href="/dcap">'
            b'<TimeLink href="/tm"/>x</DeviceCapability>',
            DeviceCapability,
        ),
        (
            b'<DeviceCapability xmlns="urn:ieee:std:2030.5:ns" href="/dcap">'
            b'x<TimeLink href="/tm"/></DeviceCapability>',
            DeviceCapability,
        ),
        (
            b'<DeviceCapability xmlns="urn:ieee:std:2030.5:ns" href="/dcap">'
            b'<TimeLink href="/tm"/><EndDeviceListLink href="/edev" all="1"/>x'
            b'<MirrorUsagePointListLink href="/mup" all="0"/></DeviceCapability>',
            DeviceCapability,
        ),
        (
            b'<DeviceCapability xmlns="urn:ieee:std:2030.5:ns" href="/dcap">'
            b'<!-- note -->x<TimeLink href="/tm"/></DeviceCapability>',
            DeviceCapability,
        ),
        (
            b'<DeviceCapability xmlns="urn:ieee:std:2030.5:ns" href="/dcap">'
            b'<TimeLink href="/tm"/>&#160;</DeviceCapability>',
            DeviceCapability,
        ),
    ],
)
def test_from_xml_stray_text_beside_a_child_raises_xml_parse_error(body, model):
    """Text before, between or after the child elements of a 2030.5 element is rejected.

    Text beside a comment counts, and so does a non-breaking space, which XML
    treats as character data rather than whitespace.
    """
    with pytest.raises(XmlParseError, match="beside the child elements"):
        from_xml(body, model)


def test_from_xml_whitespace_between_children_is_accepted():
    """Indentation and line breaks between child elements are not stray text."""
    body = (
        b'<DeviceCapability xmlns="urn:ieee:std:2030.5:ns" href="/dcap">\n'
        b'  <TimeLink href="/tm"/>\n'
        b"</DeviceCapability>\n"
    )
    dcap = from_xml(body, DeviceCapability)
    assert dcap.time_link is not None
    assert dcap.time_link.href == "/tm"


@pytest.mark.parametrize(
    "namespace",
    [
        "https://csipaus.org/ns",
        "https://csipaus.org/ns/v1.3",
        "https://csipaus.org/ns/v1.3-beta/storage",
    ],
)
def test_from_xml_stray_text_in_a_csipaus_extension_raises_xml_parse_error(namespace):
    """Text beside the children of a CSIP-AUS extension element is rejected in each namespace."""
    body = (
        f'<DERControlBase xmlns="urn:ieee:std:2030.5:ns" xmlns:csipaus="{namespace}">'
        "<csipaus:opModImpLimW><multiplier>0</multiplier>x<value>5</value></csipaus:opModImpLimW>"
        "</DERControlBase>"
    ).encode()
    with pytest.raises(XmlParseError, match="beside the child elements"):
        from_xml(body, DercontrolBase)


@pytest.mark.parametrize("node", ["<!-- note -->", "<?vendor note?>"])
def test_from_xml_comment_inside_a_simple_value_is_accepted(node):
    """A comment or processing instruction is not a child element, so the value's text is valid."""
    body = (
        '<Time xmlns="urn:ieee:std:2030.5:ns">'
        f"<currentTime>1{node}</currentTime><dstEndTime>0</dstEndTime>"
        "<dstOffset>0</dstOffset><dstStartTime>0</dstStartTime>"
        "<quality>7</quality><tzOffset>0</tzOffset></Time>"
    ).encode()
    assert from_xml(body, Time).current_time.value == 1


@pytest.mark.parametrize("namespace", ["urn:example:vendor", "urn:ieee:std:2030.5:ns:vendor"])
def test_from_xml_text_inside_a_foreign_extension_element_is_not_checked(namespace):
    """Mixed text inside an element from another namespace, carried in a wildcard, parses.

    A namespace that only starts with the IEEE 2030.5 URI is a different namespace.
    """
    body = (
        '<DeviceCapability xmlns="urn:ieee:std:2030.5:ns" href="/dcap">'
        '<TimeLink href="/tm"/>'
        f'<v:note xmlns:v="{namespace}">see <v:b>this</v:b> text</v:note>'
        "</DeviceCapability>"
    ).encode()
    dcap = from_xml(body, DeviceCapability)
    assert dcap.time_link is not None


def test_xml_parse_error_is_value_error():
    """XmlParseError extends ValueError so callers expecting a generic
    'bad data' exception continue to work without typed handling."""
    with pytest.raises(ValueError):
        from_xml(b"", Time)


def test_from_xml_wrong_root_element_raises_xml_parse_error():
    """xsdata-pydantic silently produces a partial instance when the
    root element is not the expected one, which then fails pydantic
    field validation. The wrapper folds both stages into one typed
    error so the polling loop logs a single coherent diagnostic."""
    body = b'<Wrong xmlns="urn:ieee:std:2030.5:ns"/>'
    with pytest.raises(XmlParseError) as excinfo:
        from_xml(body, Time)
    err = excinfo.value
    assert err.model_name == "Time"
    assert err.body_length == len(body)


def test_csipaus_limits_parse_as_typed_models_in_a_fresh_process():
    """The parser types an extension element only when its class is imported.

    Importing ``py20305.xml`` registers the CSIP-AUS models, so a limit parses
    as ``OpModExpLimW`` whichever module loaded first. Run in a fresh
    interpreter: in this process the models are long since imported.
    """
    import subprocess
    import sys

    script = (
        "from py20305.xml import from_xml\n"
        "from py20305.models.sep.sep import Dercontrol1\n"
        'xml = (\'<DERControl xmlns="urn:ieee:std:2030.5:ns" '
        'xmlns:csipaus="https://csipaus.org/ns">\'\n'
        "  '<mRID>0EE636B34F9D1068005092C41C70C83E</mRID><creationTime>1</creationTime>'\n"
        "  '<EventStatus><currentStatus>1</currentStatus><dateTime>1</dateTime>'\n"
        "  '<potentiallySuperseded>false</potentiallySuperseded></EventStatus>'\n"
        "  '<interval><duration>600</duration><start>1</start></interval>'\n"
        "  '<DERControlBase><csipaus:opModExpLimW><multiplier>3</multiplier>'\n"
        "  '<value>2000</value></csipaus:opModExpLimW></DERControlBase></DERControl>')\n"
        "control = from_xml(xml.encode(), Dercontrol1)\n"
        "print(type(control.dercontrol_base.other_element[0]).__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=120
    )
    assert result.stdout.strip() == "OpModExpLimW"


# --- CSIP-AUS 1.3 ---

CSIPAUS_V13 = "https://csipaus.org/ns/v1.3"

# csipaus-core-v1.3.xsd extends TimeTariffInterval with a csipaus summary and a
# mandatory RateComponentLink in the IEEE 2030.5 namespace.
_CSIPAUS_13_TTI_LIST = b"""<?xml version="1.0" encoding="UTF-8"?>
<TimeTariffIntervalList xmlns="urn:ieee:std:2030.5:ns"
    xmlns:csipaus="https://csipaus.org/ns/v1.3" href="/tp/1/rc/1/tti" all="1" results="1">
  <TimeTariffInterval href="/tp/1/rc/1/tti/1">
    <mRID>0123456789ABCDEF0123456789ABCDEF</mRID>
    <creationTime>1700000000</creationTime>
    <EventStatus><currentStatus>0</currentStatus><dateTime>1700000000</dateTime>
      <potentiallySuperseded>false</potentiallySuperseded></EventStatus>
    <interval><duration>3600</duration><start>1700000000</start></interval>
    <ConsumptionTariffIntervalListLink href="/tp/1/rc/1/tti/1/cti" all="1"/>
    <touTier>1</touTier>
    <csipaus:ConsumptionTariffIntervalListSummary>
      <csipaus:price>12</csipaus:price>
    </csipaus:ConsumptionTariffIntervalListSummary>
    <RateComponentLink href="/tp/1/rc/1"/>
  </TimeTariffInterval>
</TimeTariffIntervalList>"""


def test_csipaus_13_time_tariff_interval_list_parses_with_its_rate_component_link():
    """A CSIP-AUS 1.3 interval carries a RateComponentLink, and the client reads it."""
    intervals = from_xml(_CSIPAUS_13_TTI_LIST, CsipausTimeTariffIntervalList)
    assert len(intervals.time_tariff_interval) == 1
    link = intervals.time_tariff_interval[0].rate_component_link
    assert link is not None
    assert link.href == "/tp/1/rc/1"


def test_time_tariff_interval_without_rate_component_link_still_parses():
    """Plain IEEE 2030.5 servers send no RateComponentLink; it stays optional."""
    body = _CSIPAUS_13_TTI_LIST.replace(b'<RateComponentLink href="/tp/1/rc/1"/>', b"")
    intervals = from_xml(body, CsipausTimeTariffIntervalList)
    assert intervals.time_tariff_interval[0].rate_component_link is None


def _doe_modes_supported_capability() -> Dercapability:
    return build_der_capability({"rtgMaxW": 5000}, csip_aus_mode=True)


def test_to_xml_writes_csipaus_extensions_in_the_given_namespace():
    """A CSIP-AUS 1.3 server reads the extensions only in its own namespace."""
    body = to_xml(
        _doe_modes_supported_capability(), include_csipaus=True, csipaus_namespace=CSIPAUS_V13
    )
    root = etree.fromstring(body)
    assert root.find(f"{{{CSIPAUS_V13}}}doeModesSupported") is not None
    assert b'"https://csipaus.org/ns"' not in body


def test_to_xml_keeps_the_pre_13_csipaus_namespace_by_default():
    body = to_xml(_doe_modes_supported_capability(), include_csipaus=True)
    root = etree.fromstring(body)
    assert root.find("{https://csipaus.org/ns}doeModesSupported") is not None
