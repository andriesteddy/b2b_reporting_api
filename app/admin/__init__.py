"""Admin portal (brief Phase 4).

Two surfaces over one set of service functions:

- ``app.admin.api``   — JSON API under ``/admin/api`` (also what a future React
  frontend would consume if the framework decision goes that way).
- ``app.admin.views`` — server-rendered HTML under ``/admin`` (Jinja2 + HTMX,
  no build step).

Operator identity is resolved by ``app.admin.auth``, which is deliberately
provider-agnostic while the SSO question (brief Section 11.1) is open.
"""
