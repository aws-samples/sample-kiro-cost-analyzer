"""Authentication and authorization for the Backend API.

Three modules, each with one job:

- ``scope``    -- maps a caller's Identity Center group membership to a named
                  data-visibility scope. The single place an authorization
                  decision is made.
- ``identity`` -- resolves a federated sign-in to an Identity Center user id
                  and that user's group membership.
- ``session``  -- the server-side records backing the opaque session cookie
                  and the single-use OAuth ``state``.
"""
