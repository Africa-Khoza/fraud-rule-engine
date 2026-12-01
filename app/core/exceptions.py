class ConflictError(Exception):
    """The request conflicts with state that already exists (mapped to 409)."""


class InvalidQueryError(ValueError):
    """A search/list query is malformed (mapped to 422)."""
