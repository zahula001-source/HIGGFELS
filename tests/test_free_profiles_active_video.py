import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.api import system, video


class FreeProfilesActiveVideoTests(unittest.TestCase):
    def test_listing_free_profiles_preserves_active_video_and_reservations(self):
        active = {
            "status": "running", "created_at_ts": 1,
            "message": "Đang tạo video", "params": {"profile_id": "active"},
        }
        pending = {"status": "pending", "params": {"profile_id": "pending"}}
        profiles = [
            SimpleNamespace(id=profile_id)
            for profile_id in ("active", "pending", "reserved", "open", "free")
        ]
        with (
            patch.dict(system.video_tasks, {"a": active, "b": pending}, clear=True),
            patch.dict(video._video_workers, {"reserved": "worker"}, clear=True),
            patch.object(system, "list_running", return_value={"open": {}}),
            patch.object(system.manager, "list_profiles", return_value=profiles),
            patch.object(system, "save_video_tasks_cache") as save,
        ):
            self.assertEqual(system.get_free_profile(), {"free_profiles": ["free"]})
            self.assertEqual(active["status"], "running")
            self.assertEqual(active["message"], "Đang tạo video")
            self.assertEqual(pending["status"], "pending")
            save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
