#!/usr/bin/env python3
"""Entrypoint wrapper for the AGY Thread Token Dashboard (Web UI & Terminal CLI)."""

from __future__ import annotations

from agy_dashboard.__main__ import _print_pairing_info, main, parse_args

__all__ = ["_print_pairing_info", "main", "parse_args"]


if __name__ == "__main__":
    main()
