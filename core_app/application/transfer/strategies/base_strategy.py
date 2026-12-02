from abc import ABC, abstractmethod
from typing import Dict, Any

class TransferStrategy(ABC):
    def __init__(self, service_context):
        """
        :param service_context: Reference to TransferService to access shared resources 
                                (db, shared_state, controller, etc.)
        """
        self.context = service_context

    def _sync_sleep_inhibition(self) -> None:
        """Notify TransferService (if present on context) to refresh OS sleep inhibition."""
        sync_fn = getattr(self.context, "sync_sleep_inhibition", None)
        if callable(sync_fn):
            sync_fn()

    @abstractmethod
    async def start(self, *args, **kwargs):
        pass

    @abstractmethod
    async def cleanup(self, task_info: Dict[str, Any]):
        pass
