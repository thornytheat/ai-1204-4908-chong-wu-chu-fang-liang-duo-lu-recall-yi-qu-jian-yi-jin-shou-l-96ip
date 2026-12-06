"""M8 first-visit source governance.

Codifies the role of group shared popularity in new-campus first-visit candidates,
the campus x species switch to own-clinic repurchase after maturity, immutable
delivered prescription snapshots (late backfill never rewrites lists), and
prescription-idempotent replay without new reconciliation ledger records.
"""

from pet_rx_recall.first_visit_sourcing.contracts import (
    ClinicRepurchaseRecord,
    FirstVisitPolicyConfig,
    FirstVisitRecommendation,
    GroupPopularityEpoch,
    GroupPopularitySignal,
    OwnRepurchaseAggregate,
    PolicyScreeningItem,
    PrescriptionRequest,
    RecommendedOffer,
    SourceModeDecision,
)
from pet_rx_recall.first_visit_sourcing.service import FirstVisitRecommendationService

__all__ = [
    "ClinicRepurchaseRecord",
    "FirstVisitPolicyConfig",
    "FirstVisitRecommendation",
    "FirstVisitRecommendationService",
    "GroupPopularityEpoch",
    "GroupPopularitySignal",
    "OwnRepurchaseAggregate",
    "PolicyScreeningItem",
    "PrescriptionRequest",
    "RecommendedOffer",
    "SourceModeDecision",
]
