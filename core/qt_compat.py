"""PyQt6 / PySide6 compatibility shim."""

import sys

try:
    from PyQt6 import QtCore, QtGui, QtWidgets

    Signal = QtCore.pyqtSignal
except ImportError:
    try:
        from PySide6 import QtCore, QtGui, QtWidgets  # type: ignore[no-redef]

        Signal = QtCore.Signal
    except ImportError:
        print("Error: Requires PyQt6 or PySide6 (e.g.: sudo pacman -S python-pyqt6)")
        sys.exit(1)

__all__ = ["QtCore", "QtGui", "QtWidgets", "Signal"]
