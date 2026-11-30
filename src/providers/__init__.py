from . import (
    amazon,
    ashby,
    eightfold,
    google,
    greenhouse,
    hackernews,
    lever,
    microsoft,
    simplify,
    smartrecruiters,
    workday,
    yc,
)

REGISTRY = {
    "greenhouse": greenhouse.fetch,
    "ashby": ashby.fetch,
    "lever": lever.fetch,
    "workday": workday.fetch,
    "smartrecruiters": smartrecruiters.fetch,
    "amazon": amazon.fetch,
    "eightfold": eightfold.fetch,
    "microsoft": microsoft.fetch,
    "google": google.fetch,
    "simplify": simplify.fetch,
    "hackernews": hackernews.fetch,
    "yc": yc.fetch,
}

__all__ = ["REGISTRY"]
