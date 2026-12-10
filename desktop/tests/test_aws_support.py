"""AWS support is an optional install: boto3 is not a default dependency, and the helper says how to install it.

No network and no AWS call: the tests only check the packaging declaration and the missing-package path.
"""

import sys
from pathlib import Path

import pytest

from meridian_desktop.aws_support import INSTALL_HINT, AwsSupportMissing, aws_support_installed, load_boto3

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_boto3_is_an_optional_extra_pinned_to_a_released_version_not_a_default_dependency():
    text = PYPROJECT.read_text(encoding="utf-8")
    dependencies = text.split("dependencies = [", 1)[1].split("]", 1)[0]
    assert "boto3" not in dependencies
    assert 'aws = [\n    "boto3==1.43.123",' in text


def test_load_boto3_names_the_install_command_when_the_package_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(AwsSupportMissing) as caught:
        load_boto3()
    assert str(caught.value) == INSTALL_HINT
    assert 'pip install ".[aws]"' in str(caught.value)


def test_the_installed_check_reports_a_boolean_without_importing_boto3(monkeypatch):
    monkeypatch.setitem(sys.modules, "boto3", None)
    assert isinstance(aws_support_installed(), bool)
