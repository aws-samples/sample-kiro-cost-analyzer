"""IAM Identity Center identifier shapes.

Single definition of what an Identity Center user id looks like. Two callers
need it and they must agree:

- ``etl/reconcile_users_handler.py`` uses it to decide whether a userId's
  absence from ``ListUsers`` is evidence of deletion (it only is for ids IDC
  can vouch for; a ``crew-...`` id proves nothing).
- ``backend/auth/identity.py`` uses it to decide whether a federated SAML
  subject can be used directly as the Identity Center user id, or whether the
  id has to be resolved from the user's email address instead.

AWS does not document the format of the SAML ``${user:subject}`` attribute,
so the second caller treats a match as an optimisation and never as a
guarantee -- see ``backend/auth/identity.py``.
"""

from __future__ import annotations

import re

# Identity Center UserIds are UUIDs, optionally with a 10-hex-digit first group.
IDC_ID_RE = re.compile(
    r"^[0-9a-f]{8,10}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


def is_idc_user_id(value: str) -> bool:
    """Return True when *value* has the shape of an Identity Center user id.

    Args:
        value: The candidate identifier. May be empty or None-ish.

    Returns:
        True if the value matches the Identity Center user id shape.
    """
    if not value:
        return False
    return bool(IDC_ID_RE.match(value))
