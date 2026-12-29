from collections.abc import Callable

from a2a.server.context import ServerCallContext


# Definition
# The owner scopes access to stored data, so derive it from authenticated
# values. `ServerCallContext.tenant` is client-supplied unless the context
# builder sets it.
OwnerResolver = Callable[[ServerCallContext], str]


# Example Default Implementation
def resolve_user_scope(context: ServerCallContext) -> str:
    """Resolves the owner scope based on the user in the context."""
    return context.user.user_name
