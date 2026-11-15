"""Optional AWS support. boto3 is an install extra, not a default dependency, so the default install stays small. The
desktop is not on PyPI, so the extra is installed from its source folder:

    pip install ".[aws]"

Nothing here imports boto3 until a caller asks for it. When it is missing, the caller gets AwsSupportMissing with the
install hint, which is safe to show. Pure Python: no Qt import.
"""

from __future__ import annotations

import importlib.util
from typing import Any

AWS_EXTRA = "aws"
INSTALL_HINT = 'AWS support is not installed. From the desktop source folder, run: pip install ".[aws]"'


class AwsSupportMissing(Exception):
    """boto3 is not installed. The message is the install hint, which is safe to show."""


def aws_support_installed() -> bool:
    """True when boto3 can be found. This does not import it."""
    return importlib.util.find_spec("boto3") is not None


def load_boto3() -> Any:
    """Import boto3 on demand. Raises AwsSupportMissing with the install hint when it is not installed."""
    try:
        import boto3  # noqa: PLC0415 - imported only when AWS support is used
    except ImportError as exc:
        raise AwsSupportMissing(INSTALL_HINT) from exc
    return boto3


__all__ = ["AWS_EXTRA", "INSTALL_HINT", "AwsSupportMissing", "aws_support_installed", "load_boto3"]
