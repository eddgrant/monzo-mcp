"""Nicknames for accounts, kept locally because Monzo has none to give.

Monzo lists a parent as the holder of each child's account and names the child
nowhere, so two children's accounts differ only by ID. `account_nicknames.json`
in the config directory maps account IDs to names, such as
`{"acc_0000AbC": "Alex"}`. It is read on every call, so an edit applies without
a restart, and a missing or unreadable file means no nicknames.
"""

import json
import logging

from .config import ACCOUNT_NICKNAMES_PATH
from .errors import AmbiguousNickname

logger = logging.getLogger(__name__)


def load_nicknames() -> dict[str, str]:
    """Account ID to nickname, keeping only non-empty string pairs."""
    try:
        data = json.loads(ACCOUNT_NICKNAMES_PATH.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        # The basename, never the path: a log line can reach a bug report.
        logger.warning("%s is unreadable; no nicknames apply", ACCOUNT_NICKNAMES_PATH.name)
        return {}
    if not isinstance(data, dict):
        logger.warning("%s is not a JSON object; no nicknames apply", ACCOUNT_NICKNAMES_PATH.name)
        return {}
    return {
        account_id: name.strip()
        for account_id, name in data.items()
        if isinstance(account_id, str) and isinstance(name, str) and name.strip()
    }


def resolve_account_id(value: str | None, nicknames: dict[str, str] | None = None) -> str | None:
    """An `account_id` argument as an account ID, accepting a nickname in its place.

    An ID wins over a nickname that happens to spell it. A nickname matches
    whatever its case. One that two accounts share names neither, so it is
    refused rather than resolved to whichever is listed first.
    """
    if value is None:
        return None
    if nicknames is None:
        nicknames = load_nicknames()
    if value in nicknames:
        return value
    wanted = value.strip().casefold()
    matches = [account_id for account_id, name in nicknames.items() if name.casefold() == wanted]
    if len(matches) > 1:
        raise AmbiguousNickname(
            f"The nickname {value!r} is given to more than one account: {', '.join(matches)}"
        )
    return matches[0] if matches else value
