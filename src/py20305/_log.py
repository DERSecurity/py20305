"""Loggers for the py20305 package that keep every record on one line.

A value from a peer can carry CR or LF: a server's response body, an href, an exception
message, an mDNS instance name. Written to a log as it is, the line break starts a new
line that a reader or a log parser takes for a separate entry, so a peer can forge log
entries (CWE-117, improper output neutralization for logs).

Every module in the package gets its logger from :func:`get_logger` instead of
:func:`logging.getLogger`. :func:`get_logger` returns the ordinary logger for the name and
adds :class:`OneLineFilter` to it. The filter runs when a record is handled, after the
logger has checked the level, so a disabled level formats nothing. It replaces the
record's message with the interpolated message, the formatted ``exc_info`` traceback
(chained exceptions included) and the ``stack_info`` stack, joined as a ``Formatter``
would join them, with CR and LF escaped. The record keeps its logger name, level and
caller, so per-logger configuration and record-based tests work as before.

A filter on the package's own loggers was chosen over the alternatives because it changes
nothing outside the package:

* ``logging.setLoggerClass`` and ``logging.setLogRecordFactory`` are process-wide, and
  would change the loggers and records of the application embedding the client.
* A ``logging.Logger`` subclass cannot be placed in the logger hierarchy under its
  ``py20305.<module>`` name without the global logger class or the manager's private
  state, and an application that called ``getLogger`` for that name first already holds a
  plain logger.
* A ``logging.LoggerAdapter`` is not a ``Logger``. It would have to repeat the logger's
  ``exc_info`` handling and adjust ``stacklevel`` so the caller is not reported as the
  adapter's own module.

The cost is that a handled record carries the text, not the exception: ``exc_info`` and
``stack_info`` are ``None`` and ``args`` is empty once the filter has run. A handler that
reads the exception object from the record, rather than the formatted text, no longer
gets it from this package's loggers. The message is also formatted once per handled
record even when every handler would drop it by its own level.
"""

from __future__ import annotations

import logging
import traceback


def one_line(text: str) -> str:
    """Return ``text`` with CR and LF escaped, so it cannot start a new log line.

    Use it on a value from a peer or a request before it reaches output that is not a
    package logger, such as a ``print`` or another library's logger. A package
    logger's filter escapes its records already; a call that logs a peer value
    through one still uses this function where static analysis has to see the
    value escaped. Escaping twice changes nothing.
    """
    return text.replace("\r", "\\r").replace("\n", "\\n")


class OneLineFilter(logging.Filter):
    """Rewrite a record as one line: message, traceback and stack, with CR and LF escaped."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Replace the record's message with its escaped full text; never drop the record."""
        try:
            text = record.getMessage()
        except Exception:  # pylint: disable=broad-exception-caught
            # The message does not interpolate. Leave the record as it is so the handler
            # reports the error through Handler.handleError, as it would without the filter.
            return True
        # Join the parts as logging.Formatter.format does.
        exc_text = record.exc_text
        if record.exc_info and not exc_text:
            exc_text = "".join(traceback.format_exception(*record.exc_info)).rstrip("\n")
        if exc_text:
            text = f"{text}\n{exc_text}"
        if record.stack_info:
            text = f"{text}\n{record.stack_info}"
        record.msg = one_line(text)
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


_ONE_LINE_FILTER = OneLineFilter()


def get_logger(name: str) -> logging.Logger:
    """Return the logger for ``name`` with :class:`OneLineFilter` added.

    Use it in place of :func:`logging.getLogger` for every logger in the package.
    Adding the filter again is a no-op.
    """
    logger = logging.getLogger(name)
    logger.addFilter(_ONE_LINE_FILTER)
    return logger
