"""Forward database package mirroring share_db architecture for zero-traffic Telegram forwarding."""

from .forward_database import ForwardDatabaseConnection
from .forward_repository import ForwardRepository, compute_forward_key

__all__ = ["ForwardDatabaseConnection", "ForwardRepository", "compute_forward_key"]
