import ctypes
import unittest
from ctypes import wintypes
from unittest.mock import Mock

from app.services.console_mode import disable_quick_edit


class ConsoleModeTests(unittest.TestCase):
    def test_disables_only_quick_edit_and_keeps_other_flags(self):
        def read_mode(handle, pointer):
            ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD))[0] = 0x0040 | 0x0001 | 0x0002
            return 1

        kernel = type("Kernel", (), {})()
        kernel.GetStdHandle = Mock(return_value=123)
        kernel.GetConsoleMode = Mock(side_effect=read_mode)
        kernel.SetConsoleMode = Mock(return_value=1)
        self.assertTrue(disable_quick_edit(kernel))
        kernel.SetConsoleMode.assert_called_once_with(123, 0x0080 | 0x0001 | 0x0002)

    def test_ignores_redirected_or_unavailable_console(self):
        kernel = type("Kernel", (), {})()
        kernel.GetStdHandle = Mock(return_value=123)
        kernel.GetConsoleMode = Mock(return_value=0)
        kernel.SetConsoleMode = Mock()
        self.assertFalse(disable_quick_edit(kernel))
        kernel.SetConsoleMode.assert_not_called()


if __name__ == "__main__":
    unittest.main()
