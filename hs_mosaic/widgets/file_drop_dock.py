"""A pyqtgraph Dock that also takes files dragged in from the file manager."""
from __future__ import annotations

from PyQt5 import QtCore
from pyqtgraph.dockarea import Dock

from hs_mosaic.widgets.preset_files import accept_drop_as_copy, local_files_with_extension


class FileDropDock(Dock):
    """Dock that accepts local files with one of ``drop_extensions``.

    Rearranging docks by dragging a title bar keeps working: drags that come
    from a dock, or carry no matching local file, go to pyqtgraph's own
    handlers, which take docks only. File drags the dock ignores continue to
    the main window, so TIFF stacks and session presets still load there.

    ``filesDropped`` is emitted with the matching paths after the drop has
    returned to the drag source, so a slow import or a dialog never blocks
    Explorer. Drops are always taken as a copy (see ``accept_drop_as_copy``).
    ``file_drop_blocked`` is a callable; while it returns True, file drags
    are refused (e.g. while seeds are being built).
    """

    filesDropped = QtCore.pyqtSignal(list)

    def __init__(self, *args, drop_extensions=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.drop_extensions = tuple(ext.lower() for ext in drop_extensions)
        self.file_drop_blocked = lambda: False

    def _dropped_files(self, event) -> list[str]:
        source = event.source()
        if source is not None and hasattr(source, "implements") and source.implements("dock"):
            return []
        return local_files_with_extension(event.mimeData(), self.drop_extensions)

    def _accept_file_drag(self, event) -> None:
        if self.file_drop_blocked():
            event.ignore()
        else:
            accept_drop_as_copy(event)

    def dragEnterEvent(self, event):
        if self._dropped_files(event):
            self._accept_file_drag(event)
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        if self._dropped_files(event):
            self._accept_file_drag(event)
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event):
        paths = self._dropped_files(event)
        if not paths:
            super().dropEvent(event)
            return
        if self.file_drop_blocked() or not accept_drop_as_copy(event):
            event.ignore()
            return
        QtCore.QTimer.singleShot(0, lambda: self.filesDropped.emit(paths))
