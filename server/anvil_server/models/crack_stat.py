"""Platform-wide crack-rate offset ledger.

Single-row table that accumulates the number of UNIQUE hashes (and unique
cracked hashes) that have been permanently deleted via the "Delete hashes"
purge. The dashboard crack rate is computed from the live `hashes` table as
COUNT(DISTINCT hash_value); purged hashes are gone from that table, so without
this ledger a purge would silently drop them from the all-time rate.

We deliberately store only COUNTS here, never the purged hash values — deleting
hash data should not leave the values lying around. The tradeoff is that the
ledger cannot deduplicate across separate purges (or against a later re-upload
of the same hash), so in those rare cases a hash may be counted twice. Hashes
are customer-scoped, so this is uncommon in practice.
"""
from __future__ import annotations

from sqlalchemy import Integer
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base


class CrackStatOffset(Base):
    __tablename__ = "crack_stat_offsets"

    # Singleton row (id == 1). get_or_create keeps exactly one row.
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    purged_unique_hashes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    purged_unique_cracked: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
