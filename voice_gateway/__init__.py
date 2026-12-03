"""Voice gateway (TEL 01). Runs next to the SIP/PBX and media services and talks to Django only
through signed HTTP. It holds no business logic: routing, admission, functions and records live in Django.
Supabase is not used by this package."""
