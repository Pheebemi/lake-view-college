"""Switches for features that are built but not in use yet."""
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect


def require_staff_result_upload(destination, message):
    """Block a view while STAFF_RESULT_UPLOAD_ENABLED is off (nothing is changed or saved).

    destination: URL name, or a function taking the request and returning a URL name.
    """
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not settings.STAFF_RESULT_UPLOAD_ENABLED:
                messages.info(request, message)
                return redirect(destination(request) if callable(destination) else destination)
            return view(request, *args, **kwargs)
        return wrapped
    return decorator
