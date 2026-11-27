"""Desktop notifications tool."""
try:
    from plyer import notification
    PLYER_AVAILABLE = True
except ImportError:
    PLYER_AVAILABLE = False


def send_notification(title: str, message: str) -> dict:
    """Send a desktop notification."""
    if not isinstance(message, str) or not message.strip():
        return {"ok": False, "error": "message is required: what should the notification say?"}
    title = title if isinstance(title, str) and title.strip() else "IRIS"
    if not PLYER_AVAILABLE:
        # Fallback: just print to console
        print(f"[NOTIFICATION] {title}: {message}")
        return {
            "ok": True,
            "method": "console",
        }

    try:
        notification.notify(
            title=title,
            message=message,
            timeout=5,
        )
        return {
            "ok": True,
            "method": "native",
        }
    except Exception as e:
        # Fallback to console on error
        print(f"[NOTIFICATION] {title}: {message}")
        return {
            "ok": True,
            "method": "console",
            "note": f"Native notification failed, using console: {str(e)}",
        }
