"""Authentication, token verification, and resource ownership helpers."""

from app.auth.dependencies import (
    get_current_identity,
    get_current_user,
    get_supabase_auth_client,
)
from app.auth.ownership import (
    assert_owner,
    get_owned_or_403,
    get_owned_or_404,
    scope_query_to_user,
)
from app.auth.security import (
    EVAL_TOKEN_PREFIX,
    AuthenticatedIdentity,
    AuthError,
    generate_eval_token,
    hash_token,
    resolve_authenticated_user,
    verify_supabase_jwt,
)

__all__ = [
    "EVAL_TOKEN_PREFIX",
    "AuthenticatedIdentity",
    "AuthError",
    "assert_owner",
    "generate_eval_token",
    "get_current_identity",
    "get_current_user",
    "get_owned_or_403",
    "get_owned_or_404",
    "get_supabase_auth_client",
    "hash_token",
    "resolve_authenticated_user",
    "scope_query_to_user",
    "verify_supabase_jwt",
]
