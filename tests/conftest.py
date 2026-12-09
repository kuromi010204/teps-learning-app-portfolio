"""Test-ID helper for the public snapshot.

pytest puts the running test's ID into the PYTEST_CURRENT_TEST environment variable. On Windows an environment
variable may not be longer than 32,767 characters, so parametrized cases whose value is a very long byte string
(size-limit and deep-nesting checks) stopped with a setup error there. Long values get a short, stable ID instead
(argument name, length and a hash prefix). Test values and checks are unchanged.
"""

import hashlib

MAX_ID = 60


def pytest_make_parametrize_id(config, val, argname):
    if isinstance(val, (bytes, str)) and len(repr(val)) > MAX_ID:
        raw = val if isinstance(val, bytes) else val.encode("utf-8")
        return f"{argname}-{len(raw)}{'b' if isinstance(val, bytes) else 'c'}-{hashlib.sha256(raw).hexdigest()[:8]}"
    return None
