"""Parse XML from a peer, and reject a name whose namespace prefix did not resolve.

A document conforms to Namespaces in XML 1.0 (§7, "namespace-well-formed") only when
every element and attribute name is a QName whose prefix is declared. libxml2 reports a
name that breaks this, such as ``<a:b>`` with ``a`` undeclared or ``<:>``, as a
namespace error, which is not fatal, and keeps the whole name, colon included, as the
local name. lxml raises :class:`lxml.etree.XMLSyntaxError` after a parse only when the
last message libxml2 logged is an error. A namespace warning logged later in the same
document, such as a relative namespace URI (``xmlns="1"``), is the last message
instead, and lxml returns the tree. ``lxml.etree.QName`` then raises ``ValueError`` for
the unresolved name, which code walking the tree does not expect.

:func:`parse_untrusted` parses with entity resolution and network access off, and
raises ``XMLSyntaxError`` for an unresolved name whatever else the document logs, so
callers handle such a body as they handle any other malformed one.
"""

from __future__ import annotations

from lxml import etree

_SAFE_PARSER = etree.XMLParser(resolve_entities=False, no_network=True)


def _resolved(name: str) -> bool:
    """Return whether a parsed name is ``local`` or ``{namespace}local`` with no colon."""
    return ":" not in name.rpartition("}")[2]


def parse_untrusted(xml: bytes) -> etree._Element:
    """Parse ``xml`` and return its root element.

    Raises:
        lxml.etree.XMLSyntaxError: The body is not well-formed, or an element or
            attribute name has an undeclared prefix or is not a valid QName.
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
                    f"Name {name!r} has an undeclared namespace prefix or is not a valid QName",
                    etree.ErrorTypes.NS_ERR_QNAME,
                    node.sourceline or 0,
                    0,
                )
    return root
