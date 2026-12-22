# SPDX-License-Identifier: GPL-3.0-only
"""Windows taskbar progress, optional when Explorer is absent."""

import ctypes
from ctypes import wintypes

from comtypes import COMMETHOD, COMError, GUID, HRESULT, IUnknown
from comtypes.client import CreateObject

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget


class ITaskbarList3(IUnknown):
    _iid_ = GUID("{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEA84}")
    _methods_ = [
        COMMETHOD([], HRESULT, "HrInit"),
        *(
            COMMETHOD([], HRESULT, name, (["in"], wintypes.HWND, "window"))
            for name in ("AddTab", "DeleteTab", "ActivateTab", "SetActiveAlt")
        ),
        COMMETHOD(
            [],
            HRESULT,
            "MarkFullscreenWindow",
            (["in"], wintypes.HWND, "window"),
            (["in"], wintypes.BOOL, "fullscreen"),
        ),
        COMMETHOD(
            [],
            HRESULT,
            "SetProgressValue",
            (["in"], wintypes.HWND, "window"),
            (["in"], ctypes.c_ulonglong, "done"),
            (["in"], ctypes.c_ulonglong, "total"),
        ),
        COMMETHOD([], HRESULT, "SetProgressState", (["in"], wintypes.HWND, "window"), (["in"], ctypes.c_uint, "state")),
    ]


class Taskbar:
    def __init__(self):
        self._bar = None
        self._last = None

    def update(self, window: QWidget, percent: int | None, active: bool, error: bool) -> None:
        if QGuiApplication.platformName() != "windows" or not window.isVisible():
            return
        state = 4 if error else 0 if not active else 1 if percent is None else 2
        value = (int(window.winId()), state, percent)
        if value == self._last or (not state and self._bar is None):
            return
        self._last = value
        try:
            if self._bar is None:
                self._bar = CreateObject(GUID("{56FDF344-FD6D-11D0-958A-006097C9A090}"), interface=ITaskbarList3)
                self._bar.HrInit()
            self._bar.SetProgressState(value[0], state)
            if state in (2, 4):
                self._bar.SetProgressValue(value[0], percent if percent is not None else 100, 100)
        except (COMError, OSError):
            self._bar = None
