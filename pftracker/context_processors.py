"""
Template context processors for Vault Finance.
"""


def household_config(request):
    """Inject the HouseholdConfig for the current user's group into every template."""
    if not hasattr(request, 'user') or not request.user.is_authenticated:
        return {}
    group_id = getattr(request.user, 'group_id', None)
    if group_id is None:
        # Unsaved defaults, matching feature_enabled() which allows everything without a group.
        from tracker.models import HouseholdConfig
        return {'household_config': HouseholdConfig()}
    from pftracker.utils import get_household_config
    return {'household_config': get_household_config(group_id)}
