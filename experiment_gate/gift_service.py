"""Compatibility import for the trial-gift domain module."""

from .trial_gift import *  # noqa: F401,F403
from .trial_gift import (  # noqa: F401
    cancel_registration,
    get_registration_status,
    redeem_gift,
    register_visitor,
    update_pickup_point_capacity,
    upsert_campaign,
)
