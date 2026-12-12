"""Request/authored bodies for the Prompt 12 HTTP boundary.

Only two bodies exist because only two routes take one. ``extra="forbid"`` keeps
an attempted field injection a clean ``422`` rather than a silently ignored
parameter, and every identifier is a UUID so an arbitrary string cannot reach SQL.
"""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RequestCreate(BaseModel):
    """``POST /jobs/{id}/requests`` — the worker being offered the work.

    No employer, job-owner or payment-mode field is accepted: ownership comes from
    the authenticated principal and the mode from the captured offer (D-12-04).
    """

    model_config = ConfigDict(extra="forbid")

    worker_id: uuid.UUID = Field(description="The worker to solicit")
    #: Provenance of the solicitation. ``match_blast`` records that the employer
    #: reached this worker through a Prompt 11 blast; it is not a new act.
    source: Literal["employer_search", "match_blast"] = "employer_search"


__all__ = ["RequestCreate"]
