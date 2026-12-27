"""Default worker features for the Android companion."""

from duet.companion import sharing


def default_features():
    return sharing.features()
