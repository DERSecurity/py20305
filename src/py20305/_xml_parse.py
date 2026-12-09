"""Parse XML from a peer, and reject a name that lxml cannot split into namespace and local name.

A document conforms to Namespaces in XML 1.0 (§7, "namespace-well-formed") only when
every element and attribute name is a QName whose prefix is declared, and every
namespace name is a URI reference. libxml2 reports a name or declaration that breaks
this as a namespace error, which is not fatal:

- A name with an undeclared prefix, such as ``<a:b>`` with ``a`` undeclared, or ``<:>``.
  libxml2 keeps the whole name, colon included, as the local name.
- A namespace name that is not a valid URI, such as ``xmlns="urn:x}"``. libxml2 keeps
  the declaration, so lxml reports the element's tag as ``{urn:x}}a``.

lxml raises :class:`lxml.etree.XMLSyntaxError` after a parse only when the last message
libxml2 logged is an error. A namespace warning logged later in the same document, such
as a relative namespace URI (``xmlns="1"``), is the last message instead, and lxml
returns the tree. ``lxml.etree.QName`` then raises ``ValueError`` for the bad name,
which code walking the tree does not expect.

:func:`parse_untrusted` parses with entity resolution and network access off, and
raises ``XMLSyntaxError`` for any element or attribute name that ``QName`` rejects,
whatever else the document logs, so callers handle such a body as they handle any
other malformed one.
"""

from __future__ import annotations

from lxml import etree

_SAFE_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)


def _resolved(name: str) -> bool:
    """Return whether ``lxml.etree.QName`` accepts a parsed element or attribute name."""
    try:
        etree.QName(name)
    except ValueError:
        return False
    return True


def parse_untrusted(xml: bytes) -> etree._Element:
    """Parse ``xml`` and return its root element.

    Raises:
        lxml.etree.XMLSyntaxError: The body is not well-formed, or an element or
            attribute name has an undeclared prefix, has a namespace that is not a
            valid URI, or is not a valid QName.
    """
    root = etree.fromstring(xml, parser=_SAFE_PARSER)
    for node in root.iter():
        # Comments and processing instructions have no tag string to check.
        if not isinstance(node.tag, str):
            continue
        for name in (node.tag, *node.attrib):
            if not _resolved(name):
                # lxml-stubs declares the LxmlError signature here; at runtime
                # ParseError takes (message, code, line, column).
                raise etree.XMLSyntaxError(  # type: ignore[call-arg]
                    f"Name {name!r} has an undeclared namespace prefix or an invalid "
                    "namespace URI, or is not a valid QName",
                    etree.ErrorTypes.NS_ERR_QNAME,
                    node.sourceline or 0,
                    0,
                )
    return root
