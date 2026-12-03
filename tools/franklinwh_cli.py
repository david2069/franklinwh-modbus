#!/usr/bin/env python3
"""FranklinWH Modbus CLI, run from a source checkout.

The CLI lives in ``franklinwh_modbus.cli`` (#166). When the package is
installed, the same CLI is the ``franklinwh-modbus`` command.

    python tools/franklinwh_cli.py -i 192.0.2.110 --status
"""
import os
import sys

# Use this checkout's src/ (not an installed copy) when run from the repo
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'src'))

from franklinwh_modbus.cli import *  # noqa: F401,F403  (create_parser, print_status, ...)
from franklinwh_modbus.cli import main

if __name__ == '__main__':
    main()
