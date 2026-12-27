"""Default desktop feature panels for the Android companion."""

from duet.gui import companion_controls, companion_notifications, companion_sharing


def register_panels(panel, backend):
    """Attach the default feature views to the companion panel."""
    companion_sharing.register(panel, backend)
    companion_notifications.register(panel, backend)
    companion_controls.register(panel, backend)
