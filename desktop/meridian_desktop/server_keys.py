"""Named keys the desktop hands to the local Meridian server when it starts.

The Keys tab stores a custom key in the keychain, under the account key-<slug>. Only the two names below are passed on, and
only as environment variables of the local server's start call. A value never goes into the command line, the control log,
settings or any message. A key saved after the server started is used at its next start.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from meridian_desktop.api_keys import KEY_SERVICE, account_for
from meridian_desktop.secret_store import SecretStoreError

# The server reads these from its environment. The Keys tab name of each key is the same as its variable name.
SERVER_KEY_NAMES = ("MERIDIAN_REDIS_URL", "MERIDIAN_DB_URL")


def server_key_environment(secrets, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """This process's environment, plus each named key that is stored and not empty. A missing key adds nothing."""
    env = dict(os.environ if base is None else base)
    for name in SERVER_KEY_NAMES:
        try:
            value = secrets.get_secret(KEY_SERVICE, account_for(name))
        except SecretStoreError:
            continue
        if value:
            env[name] = value
    return env
