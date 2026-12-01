"""Unit-test fixtures.

send_command() and reset_control_state() first check 17022 and release 17000
dispatch if it is on (#157). Tests that drive Model 704 through mock devices
can't answer that read, so the check is stubbed out unless a test is marked
real_17000.
"""
from contextlib import ExitStack
from unittest.mock import patch

import pytest

import franklinwh_modbus.controller as _controller


@pytest.fixture(autouse=True)
def _stub_17000_release(request):
    if request.node.get_closest_marker('real_17000'):
        yield
        return
    # Some smoke tests reload the package, so patch the class this test module
    # imported as well as the current one.
    classes = {_controller.FranklinWHController,
               getattr(request.module, 'FranklinWHController', _controller.FranklinWHController)}
    with ExitStack() as stack:
        for cls in classes:
            stack.enter_context(patch.object(cls, '_release_17000_if_active', return_value=True))
        yield
