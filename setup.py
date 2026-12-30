#!/usr/bin/env python3
"""Compatibility shim for legacy build environments (e.g., macOS system setuptools < 61)."""

from __future__ import annotations

import setuptools

_MAJOR = int((setuptools.__version__.split(".", 1)[0] or "0") if setuptools.__version__[0].isdigit() else "61")

if _MAJOR >= 61:
    setuptools.setup()
else:
    setuptools.setup(
        name="agy-dashboard",
        version="0.1.0",
        description="Zero-dependency local observability dashboard, terminal monitor, and Tailscale mobile gateway for Antigravity (agy), Codex, DeepSeek, and Colab GPUs.",
        python_requires=">=3.9",
        license="MIT",
        packages=setuptools.find_packages(where=".", include=["agy_dashboard*"]),
        include_package_data=True,
        package_data={
            "agy_dashboard": [
                "fingerprints/*.json",
                "static/*",
                "static/css/*",
                "static/js/*",
            ]
        },
        entry_points={
            "console_scripts": [
                "agy-dashboard = agy_dashboard.__main__:main",
            ]
        },
    )
