"""Microsoft 365 connector (Outlook, Calendar, To Do, OneDrive) over Microsoft Graph.

Discovered by hub.connectors.registry (``connectors()``). Tools: ``tools``; risk policy + approval cards:
``policy``; auth (device code): ``auth``; proactive signals: ``poll``. Docs: docs/connectors/microsoft.md.
"""


def connectors() -> list:
    from hub.connectors.microsoft.connector import get_connector
    return [get_connector()]
