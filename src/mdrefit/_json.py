"""Reusable JSON codecs. Stream writers own record separators and final newlines."""

from jsonyx import Decoder, Encoder, JSONSyntaxError

# jsonyx reports numeric limits and excessive nesting separately from syntax.
DECODE_ERRORS = (JSONSyntaxError, ValueError, RecursionError)

dumps = Encoder(end="", separators=(",", ":")).dumps
loads = Decoder().loads
