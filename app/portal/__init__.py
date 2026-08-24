"""User portal (brief Phase 5).

The self-serve half of the platform: a consumer signs in, sees the endpoints
their keys can reach, reads documentation generated from the endpoint config
itself, tries a query in the browser, and manages their own API keys.

- ``app.portal.docs``   — turns stored endpoint config into a documentation model
- ``app.portal.api``    — JSON API under ``/portal/api``
- ``app.portal.views``  — server-rendered HTML under ``/portal``

Nothing here can widen access: every screen is scoped to the caller's own keys
and grants, and the playground runs the ordinary query pipeline.
"""
