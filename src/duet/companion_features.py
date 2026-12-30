"""Default worker features for the Android companion."""

from duet.companion import controls, notifications, sharing


def default_features():
    return (*sharing.features(), *notifications.features(), *controls.features())
