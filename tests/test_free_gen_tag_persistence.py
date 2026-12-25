import json
import tempfile
import threading
import unittest
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from app.manager import ProfileManager
from app.models import Profile

class FreeGenTagPersistenceTests(unittest.TestCase):
    def test_missing_controls_allow_seedance_offer_to_replace_old_tag(self):
        import app.api.profiles as api
        page = Mock(url="https://higgsfield.ai/ai/video?model=genjutsu")
        with patch.object(api, "manager") as manager, \
             patch.object(api, "navigate_higgsfield", side_effect=lambda page, url, **kwargs: setattr(page, "url", url)), \
             patch.object(api, "read_free_gens", return_value=None), \
             patch.object(api, "has_seedance_free_seconds_offer", return_value=True) as gift:
            manager.get_profile.return_value.notes = "free gen 1 720p"
            manager.update_notes.return_value = True
            self.assertEqual(api.check_free_gen_full_flow(page, "test"), api.SEEDANCE_FREE_SECONDS_TAG)
            gift.assert_called_once()
            manager.update_notes.assert_called_once_with("test", api.SEEDANCE_FREE_SECONDS_TAG)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="test_pm_")
        self.data_dir = Path(self.temp_dir.name)
        self.profiles_file = self.data_dir / "profiles.json"
        
        # Tạo sẵn 1 profile mẫu
        sample_profile = {
            "id": "test-p1",
            "name": "User 1",
            "os": "windows",
            "browser": "chromium",
            "proxy": None,
            "notes": "",
            "fingerprint": {"screen": "1920x1080"},
            "user_data_dir": str(self.data_dir / "profile_test-p1"),
            "created_at": "2026-10-25T00:00:00",
            "status": "idle"
        }
        self.profiles_file.write_text(json.dumps([sample_profile]), encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_update_notes_persists_to_disk_and_memory(self):
        with patch("app.manager.PROFILES_FILE", self.profiles_file), \
             patch("app.manager.DATA_DIR", self.data_dir), \
             patch("app.manager.BROWSERS_DIR", self.data_dir / "browsers"):
            pm = ProfileManager()
            
            # Cập nhật tag Free Gen
            ok = pm.update_notes("test-p1", "free gen 1 720p")
            self.assertTrue(ok)
            
            # Kiểm tra trong bộ nhớ
            p = pm.get_profile("test-p1")
            self.assertIsNotNone(p)
            self.assertEqual(p.notes, "free gen 1 720p")
            
            # Kiểm tra trực tiếp trên đĩa (file profiles.json)
            disk_data = json.loads(self.profiles_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_data[0]["notes"], "free gen 1 720p")

    def test_update_notes_not_overwritten_by_concurrent_list_profiles(self):
        with patch("app.manager.PROFILES_FILE", self.profiles_file), \
             patch("app.manager.DATA_DIR", self.data_dir), \
             patch("app.manager.BROWSERS_DIR", self.data_dir / "browsers"):
            pm = ProfileManager()
            
            # Giả lập tình huống: Frontend gọi list_profiles() liên tục
            # trong khi background thread thực hiện check Free Gen và update_notes
            stop_event = threading.Event()
            
            def poll_list():
                while not stop_event.is_set():
                    pm.list_profiles()
            
            t = threading.Thread(target=poll_list, daemon=True)
            t.start()
            
            try:
                # Thực hiện cập nhật tag nhiều lần
                for i in range(10):
                    pm.update_notes("test-p1", f"free gen {i} 720p")
                    p = pm.get_profile("test-p1")
                    self.assertEqual(p.notes, f"free gen {i} 720p")
            finally:
                stop_event.set()
                t.join(timeout=2)
            
            # Sau khi dừng, kiểm tra lại đĩa
            disk_data = json.loads(self.profiles_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_data[0]["notes"], "free gen 9 720p")

    def test_check_free_gen_full_flow_updates_notes_and_saves(self):
        import importlib
        import app.api.profiles as profiles_api
        
        with patch("app.manager.PROFILES_FILE", self.profiles_file), \
             patch("app.manager.DATA_DIR", self.data_dir), \
             patch("app.manager.BROWSERS_DIR", self.data_dir / "browsers"):
            pm = ProfileManager()
            
            with patch.object(profiles_api, "manager", pm):
                # Mock page và các hàm phụ trợ
                mock_page = Mock()
                mock_page.url = "https://higgsfield.ai/ai/video?model=genjutsu"
                
                with patch.object(profiles_api, "read_free_gens", return_value={"count": 1, "disabled": False}), \
                     patch.object(profiles_api, "has_seedance_free_seconds_offer", return_value=True) as gift, \
                     patch.object(profiles_api, "read_quality", return_value="720p"):
                    
                    res = profiles_api.check_free_gen_full_flow(mock_page, "test-p1")
                    self.assertEqual(res, "free gen 1 720p")
                    gift.assert_not_called()
                    mock_page.reload.assert_not_called()
                    
                    # Kiểm tra notes đã được lưu vào profile trên đĩa
                    disk_data = json.loads(self.profiles_file.read_text(encoding="utf-8"))
                    self.assertEqual(disk_data[0]["notes"], "free gen 1 720p")
                    
                    # Kiểm tra get_profile cũng ra đúng
                    p = pm.get_profile("test-p1")
                    self.assertEqual(p.notes, "free gen 1 720p")

    def test_check_free_gen_full_flow_fast_first_step_timeouts(self):
        import app.api.profiles as profiles_api
        
        with patch("app.manager.PROFILES_FILE", self.profiles_file), \
             patch("app.manager.DATA_DIR", self.data_dir), \
             patch("app.manager.BROWSERS_DIR", self.data_dir / "browsers"):
            pm = ProfileManager()
            
            with patch.object(profiles_api, "manager", pm):
                mock_page = Mock()
                mock_page.url = "https://higgsfield.ai/ai/video?model=genjutsu"
                
                # Giả lập:
                # 1. genjutsu Lần 1: None
                # 2. genjutsu Lần 2: None
                # 3. happy-wan: đọc nhanh và tìm thấy free gen
                with patch.object(profiles_api, "read_free_gens", side_effect=[
                    None, None, {"count": 2, "disabled": False},
                ]) as mock_read, \
                     patch.object(profiles_api, "has_seedance_free_seconds_offer", return_value=False), \
                     patch.object(profiles_api, "read_quality", return_value="720p"), \
                     patch.object(profiles_api, "navigate_higgsfield", side_effect=lambda page, url, **kwargs: setattr(page, "url", url)) as navigate:
                    
                    res = profiles_api.check_free_gen_full_flow(
                        mock_page, "test-p1", timeout_ms=15000, fast_first_step_ms=4000
                    )
                    self.assertTrue(res)
                    self.assertEqual([call.args[1] for call in navigate.call_args_list], [
                        "https://higgsfield.ai/ai/video?model=happy-wan",
                    ])
                    
                    # Kiểm tra các lần gọi read_free_gens:
                    # Lần 1 genjutsu: 4000ms
                    # Lần 2 genjutsu: 15000ms
                    # happy-wan: đọc nhanh một lần
                    calls = mock_read.call_args_list
                    self.assertEqual(len(calls), 3)
                    self.assertEqual(calls[0].kwargs["timeout_ms"], 11000)
                    self.assertEqual(calls[1].kwargs["timeout_ms"], 15000)
                    self.assertEqual(calls[2].kwargs["timeout_ms"], profiles_api.FREE_GEN_OTHER_READ_MS)
                    self.assertTrue(all(call.kwargs["enable"] is False for call in calls))
                    self.assertEqual(calls[0].kwargs["negative_grace_ms"], profiles_api.FREE_GEN_GENJUTSU_NEGATIVE_GRACE_MS)
                    self.assertEqual(calls[2].kwargs["negative_grace_ms"], profiles_api.FREE_GEN_OTHER_GRACE_MS)
                    
                    p = pm.get_profile("test-p1")
                    self.assertEqual(p.notes, "free gen 2 720p happy-wan")

if __name__ == "__main__":
    unittest.main()

