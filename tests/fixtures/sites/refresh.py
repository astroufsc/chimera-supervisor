#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: 2014-present chimera-supervisor authors

"""Make the site checklist fixtures again from the site repositories.

    python tests/fixtures/sites/refresh.py --opd PATH --t80s PATH

Each PATH is a checkout of a site repository.  Every ``checklist/*.yaml``
in it is written to the fixture directory of the same name next to this
script, and fixture files that the site no longer has are removed.

The site repositories can be private, so the copies are sanitized: the YAML
is loaded and dumped again, which drops every comment, and in the values
host names, IP addresses, URLs, e-mail addresses, chat IDs, tokens and
absolute paths become placeholders.  Item names, conditions, durations and
thresholds are kept as they are.
"""

import argparse
import pathlib
import re
import sys

import yaml

HERE = pathlib.Path(__file__).resolve().parent

#: fixture directory -> repository name, for the header of each copy
SITES = {"opd": "lna40", "t80s": "t80s"}

#: keys whose value is a chimera location such as /Class/name
_LOCATION_KEYS = {"fan", "lamp"}

_URL = re.compile(r"\b(?:https?|ftp|file|rtsp)://[^\s'\"<>]*")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_TOKEN = re.compile(r"\b\d{6,}:[\w-]{30,}\b")
_CHAT_ID = re.compile(r"(?<![\w.])-?\d{9,}\b")
_HOST = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:br|cl|org|com|net|edu|io|local|lan)\b", re.IGNORECASE
)
_PATH = re.compile(r"(?<![\w.:/])(?:~|\$\{?\w+\}?)?(?:/[\w.${}@+-]+){2,}/?")
#: upper-case codes joined by slashes, such as queue or project names, which
#: can name people
_CODES = re.compile(r"\b[A-Z][A-Z0-9]+(?:/[A-Z][A-Z0-9]+)+\b")


def _basename(text: str) -> str:
    name = text.rstrip("/").rsplit("/", 1)[-1]
    return name.split("?", 1)[0].split("#", 1)[0] or "file"


def _placeholder_path(match: re.Match) -> str:
    return "/path/to/" + _basename(match.group(0))


def _placeholder_url(match: re.Match) -> str:
    scheme, rest = match.group(0).split("://", 1)
    name = _basename(rest.split("/", 1)[1]) if "/" in rest else "file"
    if scheme == "file":
        return "file:///path/to/" + name
    return "https://example.org/" + name


def sanitize_text(text: str) -> str:
    text = _URL.sub(_placeholder_url, text)
    text = _EMAIL.sub("user@example.org", text)
    text = _TOKEN.sub("TOKEN", text)
    text = _IPV4.sub("192.0.2.1", text)
    text = _HOST.sub(
        lambda m: m.group(0) if m.group(0).lower() == "example.org" else "example.org",
        text,
    )
    text = _PATH.sub(
        lambda m: (
            m.group(0) if m.group(0).startswith("/path/to/") else _placeholder_path(m)
        ),
        text,
    )
    text = _CHAT_ID.sub("CHAT_ID", text)
    return _CODES.sub("PROJECTS", text)


def sanitize_location(text: str) -> str:
    """Keep the /Class/name part of a chimera location, without a host."""
    match = re.search(r"/[\w-]+/[\w-]+$", text)
    return match.group(0) if match else sanitize_text(text)


def sanitize(value, key=None):
    """Sanitize every string in a loaded YAML document; keys stay as they are."""
    if isinstance(value, dict):
        return {k: sanitize(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(v, key) for v in value]
    if not isinstance(value, str):
        return value
    if key in _LOCATION_KEYS:
        return sanitize_location(value)
    return sanitize_text(value)


def render(source: pathlib.Path, repository: str) -> str:
    document = sanitize(yaml.safe_load(source.read_text()))
    header = (
        f"# Sanitized copy of checklist/{source.name} from the {repository}"
        " repository.\n"
        "# Made by tests/fixtures/sites/refresh.py: do not edit by hand.\n"
    )
    body = yaml.safe_dump(
        document, sort_keys=False, default_flow_style=False, allow_unicode=True
    )
    return header + body


def refresh(site: str, checkout: pathlib.Path) -> list[pathlib.Path]:
    sources = sorted((checkout / "checklist").glob("*.yaml"))
    if not sources:
        raise SystemExit(f"{checkout}/checklist has no *.yaml files")
    target = HERE / site
    target.mkdir(exist_ok=True)
    written = []
    for source in sources:
        destination = target / source.name
        destination.write_text(render(source, SITES[site]))
        written.append(destination)
    for old in target.glob("*.yaml"):
        if old not in written:
            old.unlink()
    return written


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for site, repository in SITES.items():
        parser.add_argument(
            f"--{site}",
            type=pathlib.Path,
            metavar="PATH",
            help=f"checkout of the {repository} repository",
        )
    args = parser.parse_args(argv)
    chosen = {site: getattr(args, site) for site in SITES if getattr(args, site)}
    if not chosen:
        parser.error("give at least one checkout")
    for site, checkout in chosen.items():
        for path in refresh(site, checkout.expanduser()):
            print(path.relative_to(HERE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
