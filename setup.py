"""Metadata lives in pyproject.toml. This shim repeats the essentials because older pips (such as the
21.x that ships with macOS's /usr/bin/python3) don't read [project] and would install the package as
"UNKNOWN 0.0.0" with no console scripts. With a current pip/setuptools, pyproject.toml takes precedence."""
from setuptools import setup

setup(
    name="hermes-chrome-bridge",
    version="0.7.0",
    packages=["relay"],
    package_data={"relay": ["sites/*/*.js"]},
    python_requires=">=3.9",
    install_requires=["websockets>=13"],
    extras_require={"pdf": ["pypdf"], "gif": ["pillow"]},
    entry_points={"console_scripts": ["hermes-bridge = relay.__main__:main", "hermes-bridge-mcp = relay.mcp_server:main"]},
)
