"""Accounts: who is asking (docs/DESIGN.md, "Accounts and stored conversations").

A person signs in through Google Cloud Identity Platform, by a link sent to their email
address or with their Google account. The server makes every call to the provider; the
browser is never given one of its tokens, and nothing is kept in the browser's storage.
What the browser holds is a session cookie that scripts cannot read, and what the database
holds of it is a hash.

- `identity`: the provider (sending a link, completing a sign-in, checking a signed token).
- `sessions`: the account rows and the sessions, in PostgreSQL.
- `sealed`: short-lived signed values for the two cookies a sign-in needs on its way.
- `routes`: the HTTP endpoints, added to the API only when accounts are switched on.

Off unless AUTH_ENABLED is set: the API is then exactly what it was, tokens and all.
"""
