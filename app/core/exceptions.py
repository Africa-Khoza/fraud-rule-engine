class DomainError(Exception):
    """Base class for errors that map to a well-defined API response."""


class ConflictError(DomainError):
    """The request conflicts with state that already exists."""
