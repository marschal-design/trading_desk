"""Tests for scripts.enable_autotrading — the window-picker predicate (MUSTDO #8).

The live UI-automation flow needs a real desktop (not CI). What IS unit-testable is the
predicate that distinguishes the MT5 MAIN window from the login dialog / helper windows —
the bug that made the first attempt send Ctrl+E to the 'Inloggen' popup.
"""

from __future__ import annotations

from scripts.enable_autotrading import is_main_window


class TestIsMainWindow:
    def test_real_main_window_title(self) -> None:
        # the actual title we observed when it worked
        assert (
            is_main_window("52861947 - ICMarketsEU-Demo: Demo Account - Hedge - IC Marke") is True
        )

    def test_login_dialog_rejected(self) -> None:
        assert is_main_window("Inloggen") is False
        assert is_main_window("Login") is False

    def test_helper_windows_rejected(self) -> None:
        assert is_main_window("Default IME") is False
        assert is_main_window("GDI+ Window (terminal64.exe)") is False
        assert is_main_window("MSCTFIME UI") is False

    def test_empty_and_short_rejected(self) -> None:
        assert is_main_window("") is False
        assert is_main_window("   ") is False
        assert is_main_window("M") is False  # the stray 'M' window we saw

    def test_metatrader_titled_window_accepted(self) -> None:
        assert is_main_window("MetaTrader 5 - IC Markets") is True

    def test_case_insensitive_login_match(self) -> None:
        assert is_main_window("INLOGGEN - account") is False
        assert is_main_window("Open an Account") is False
