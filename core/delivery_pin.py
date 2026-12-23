"""Silent pins scoped to one confirmed delivery per task and destination."""
from contextvars import ContextVar

_target = ContextVar("delivery_pin_target", default=None)


def allowed(chat_id, message_id):
    return _target.get() == (chat_id, message_id)


def first(tg, state, destination, message_id):
    if not message_id:
        return None
    destination, message_id = int(destination), int(message_id)
    key = str(destination)
    receipts = state.setdefault("first_delivery_ids", {})
    if key in receipts:
        return None
    # A denied pin must never shift to a later post or cause a resend.
    receipts[key] = message_id
    token = _target.set((destination, message_id))
    try:
        result = tg("pinChatMessage", {
            "chat_id": destination, "message_id": message_id, "disable_notification": True,
        })
        if isinstance(result, dict) and result.get("ok"):
            return True
        error = (result or {}).get("description") or "pin rejected"
    except Exception as exc:
        error = type(exc).__name__
    finally:
        _target.reset(token)
    print(f"DELIVERY PIN FAILED destination={destination} message={message_id}: {error}", flush=True)
    state.setdefault("pin_failures", {})[key] = message_id
    return False
