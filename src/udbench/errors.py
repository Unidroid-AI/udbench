# Copyright (c) 2026, Unidroid
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Errors. They also derive from the built-in types that callers already catch around bundle loading."""

from __future__ import annotations


class BenchHubError(Exception):
    """Base class of every error this package raises on purpose."""


class BundleError(BenchHubError, ValueError):
    """The bundle or archive is invalid, unsafe, or not the one that was asked for."""


class BundleNotFound(BenchHubError, FileNotFoundError):
    """There is no such bundle, or no such file in it, on this machine."""
