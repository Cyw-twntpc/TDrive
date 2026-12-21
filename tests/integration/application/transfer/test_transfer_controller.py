import pytest
import time

from core_app.application.transfer.transfer_controller import TransferController


@pytest.mark.asyncio
class TestTransferControllerE2E:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.controller = TransferController()
        self.queue_repo = self.controller.queue_repo

    async def test_traffic_accumulation_in_memory(self):
        await self.controller.update_transferred_bytes(1000)
        await self.controller.update_transferred_bytes(2000)

        traffic = self.controller.get_today_traffic()
        assert traffic >= 3000

    async def test_traffic_threshold_persists(self):
        self.controller._traffic_save_threshold = 100

        await self.controller.update_transferred_bytes(60)

        traffic = self.controller.get_today_traffic()
        assert traffic >= 60

    async def test_zombie_task_reset(self):
        task_data = {
            "task_id": "zombie-task",
            "type": "upload",
            "is_folder": False,
            "status": "transferring",
            "total_size": 1024,
            "created_at": time.time(),
            "updated_at": time.time(),
            "local_path": "/tmp/zombie.txt",
            "remote_id": 1,
        }
        self.queue_repo.create_main_task(task_data)

        self.controller.reset_zombie_tasks()

        status = self.queue_repo.get_main_task_status("zombie-task")
        assert status == "paused"

    async def test_zombie_reset_no_tasks(self):
        self.controller.reset_zombie_tasks()

    async def test_traffic_stats_persistence(self):
        await self.controller.update_transferred_bytes(250)

        self.controller.save_pending_traffic_stats()

        date_str = self.controller._get_today_str()
        traffic = self.queue_repo.get_traffic_by_date(date_str)
        assert traffic >= 250
