#!/usr/bin/env python
# -----------------------------------------------------------------------------
# Copyright (c) 2025-2026, NeXpy Development Team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file COPYING, distributed with this software.
# -----------------------------------------------------------------------------

import argparse
import logging
from pathlib import Path

import nexusformat
from nexusformat.nexus.validate import (check_application, lint_nxdl, log,
                                       log_summary, logger)


def find_definitions(filename):
    """
    Return the definitions tree that contains an NXDL file.

    A definitions tree is the directory containing "nxdl.xsd" that is the
    parent of the "applications", "base_classes" or
    "contributed_definitions" folder holding the file.

    Parameters
    ----------
    filename : str or Path
        The path to the NXDL file.

    Returns
    -------
    Path or None
        The path to the definitions directory or None if the file is not
        in a valid definitions tree.
    """
    path = Path(filename).resolve()
    if (path.is_file() and path.parent.name in
            ('applications', 'base_classes', 'contributed_definitions')
            and (path.parent.parent / 'nxdl.xsd').exists()):
        return path.parent.parent
    return None


def main():
    parser = argparse.ArgumentParser(
        prog="nxlint",
        description="Check NXDL application definition files for structural "
                    "errors and for groups that are not allowed by the "
                    "NeXus base classes.")
    parser.add_argument("filename", nargs='+',
        help="NXDL file(s) to lint")
    parser.add_argument("-d", "--definitions", nargs=1,
        help="path to the directory containing NeXus definitions")
    parser.add_argument("-i", "--info", action='store_true',
        help="output info messages in addition to warnings and errors")
    parser.add_argument("-w", "--warning", action='store_true',
        help="output warning and error messages (default)")
    parser.add_argument("-e", "--error", action='store_true',
        help="output errors only")
    parser.add_argument('-v', '--version', action='version',
                        version='%(prog)s v'+nexusformat.__version__)
    args = parser.parse_args()

    if args.info:
        logger.setLevel(logging.INFO)
    elif args.warning:
        logger.setLevel(logging.WARNING)
    elif args.error:
        logger.setLevel(logging.ERROR)
    else:
        logger.setLevel(logging.WARNING)

    if args.definitions:
        explicit_definitions = args.definitions[0]
    else:
        explicit_definitions = None

    for filename in args.filename:
        if not Path(filename).suffix:
            filename += ".nxdl.xml"
        definitions = explicit_definitions
        file_definitions = None
        if definitions is None:
            file_definitions = find_definitions(filename)
            if file_definitions is not None:
                definitions = file_definitions
        log("", level='all')
        log(f"NXDL file: {filename}", level='all')
        log(f"Definitions: {definitions}", level='all')
        log("", level='all')
        logger.total = {'warning': 0, 'error': 0}

        results = lint_nxdl(filename, definitions=definitions)
        if not any(sev == 'error' for _, _, sev in results):
            results += check_application(filename, definitions=definitions)
        if results:
            for message, location, severity in results:
                log(f'[{location}] {message}' if location else message,
                    level=severity)
            log('\nFor help interpreting these errors, consult the NXDL '
                'reference at https://manual.nexusformat.org/nxdl.html',
                level='all')
        else:
            log(f'No structural errors or base class violations found in '
                f'"{filename}"', level='all')

        log_summary()


if __name__ == "__main__":
    main()
