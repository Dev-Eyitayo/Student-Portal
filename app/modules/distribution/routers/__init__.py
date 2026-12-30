"""Composed routers for Result Distribution & Email Webhooks."""

from app.modules.distribution.routers.publication import publication_distribution_router
from app.modules.distribution.routers.results import results_router
from app.modules.distribution.routers.webhooks import webhooks_router

__all__ = [
    "publication_distribution_router",
    "results_router",
    "webhooks_router",
]
