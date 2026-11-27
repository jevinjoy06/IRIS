"""Built-in OAuth 2.0 Device Authorization Grant (RFC 8628) with rotating refresh tokens.

See docs/AUTH.md. Modules: ``store`` (SQLite schema + queries), ``tokens`` (hub secret,
signed access tokens), ``service`` (the flow), ``routes`` (HTTP), ``approval_page`` (HTML),
``live`` (open-socket registry for instant revocation), ``cli`` (``python -m hub auth``).
"""
