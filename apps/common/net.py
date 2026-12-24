"""The address a request came from."""


def client_ip(request) -> str:
    """The client's address, as the front proxy saw it.

    nginx sets X-Real-IP to the address that connected to it, overwriting
    anything the client sent; the app's port is bound to localhost, so nothing
    reaches it without passing nginx. X-Forwarded-For is not used: nginx only
    appends to it, so its leftmost entry is whatever the client chose to write.
    Without a proxy (development, tests) the socket's own address is used.
    """
    return (request.META.get('HTTP_X_REAL_IP') or request.META.get('REMOTE_ADDR') or '').strip()
