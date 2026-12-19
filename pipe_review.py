import os
import time
import re
from rv import rvtypes, commands, qtutils
from PySide2 import QtWidgets, QtCore, QtGui

class PipeReviewUI(QtWidgets.QDialog):
    def __init__(self, parent=None):
        super(PipeReviewUI, self).__init__(parent)
        self.setWindowTitle("Pipeline Review Manager")
        self.resize(750, 600)
        self.setLayout(QtWidgets.QVBoxLayout())
        
        # UI Header
        info_label = QtWidgets.QLabel("Double-click any sequence to load it into the RV Timeline.")
        info_label.setStyleSheet("color: #aaaaaa;")
        self.layout().addWidget(info_label)

        # Tree Widget setup
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderLabels(["Thumbnail", "Version / Details", "Date Created"])
        self.tree.setColumnWidth(0, 120)
        self.tree.setColumnWidth(1, 400)
        self.tree.setIconSize(QtCore.QSize(100, 56))
        self.tree.setStyleSheet("""
            QTreeWidget { background-color: #2b2b2b; color: #eeeeee; font-size: 13px; }
            QTreeWidget::item:hover { background-color: #3a3a3a; }
            QTreeWidget::item:selected { background-color: #d7821b; color: white; }
        """)
        self.tree.itemDoubleClicked.connect(self.load_item)
        self.layout().addWidget(self.tree)
        
        # Refresh Button
        refresh_btn = QtWidgets.QPushButton("Refresh Project Directory")
        refresh_btn.setStyleSheet("background-color: #3b5a75; padding: 6px; font-weight: bold;")
        refresh_btn.clicked.connect(self.populate)
        self.layout().addWidget(refresh_btn)
        
        self.populate()

    def populate(self):
        self.tree.clear()
        project_path = os.environ.get('VFX_PROJECT')
        
        if not project_path or not os.path.exists(project_path):
            QtWidgets.QTreeWidgetItem(self.tree, ["", "No VFX_PROJECT environment found. Launch RV from the VFX Launcher.", ""])
            return

        # Scan Sequences
        for seq in os.listdir(project_path):
            seq_path = os.path.join(project_path, seq).replace('\\', '/')
            if not os.path.isdir(seq_path) or seq.startswith('.'):
                continue

            seq_item = QtWidgets.QTreeWidgetItem(self.tree, ["", f"Sequence: {seq}", ""])
            seq_item.setFont(1, QtGui.QFont("SansSerif", 11, QtGui.QFont.Bold))
            seq_item.setForeground(1, QtGui.QColor("#d7821b"))

            # Scan Shots
            for shot in os.listdir(seq_path):
                shot_path = os.path.join(seq_path, shot).replace('\\', '/')
                if not os.path.isdir(shot_path) or shot == "sequence_ref_edit":
                    continue

                shot_item = QtWidgets.QTreeWidgetItem(seq_item, ["", f"Shot: {shot}", ""])
                shot_item.setFont(1, QtGui.QFont("SansSerif", 10, QtGui.QFont.Bold))
                shot_item.setForeground(1, QtGui.QColor("#5c85d6"))

                # Scan standard pipeline media folders
                fbook_dir = os.path.join(shot_path, "Houdini", "fbook").replace('\\', '/')
                render_dir = os.path.join(shot_path, "nuke", "render").replace('\\', '/')
                
                self.add_versions(shot_item, fbook_dir, "Flipbook")
                self.add_versions(shot_item, render_dir, "Nuke Render")

        self.tree.expandAll()

    def add_versions(self, parent_item, base_path, type_name):
        if not os.path.exists(base_path):
            return
            
        # Recursively walk to find sequence folders (v01, v02, etc.)
        for root, dirs, files in os.walk(base_path):
            img_files = [f for f in files if f.lower().endswith(('.jpg', '.png', '.exr', '.mov', '.mp4'))]
            if not img_files:
                continue
                
            img_files.sort()
            first_file = img_files[0]
            first_file_path = os.path.join(root, first_file).replace('\\', '/')

            rel_path = os.path.relpath(root, base_path).replace('\\', '/')
            display_name = f"[{type_name}] {rel_path}"

            # Fetch Date Created/Modified
            mtime = os.path.getmtime(first_file_path)
            date_str = time.strftime('%Y-%m-%d  %I:%M %p', time.localtime(mtime))

            # Generate RV Sequence Path
            rv_path = self.get_rv_sequence_path(root, img_files)

            item = QtWidgets.QTreeWidgetItem(parent_item, ["", display_name, date_str])
            item.setData(0, QtCore.Qt.UserRole, rv_path)

            # Generate Thumbnail
            pixmap = QtGui.QPixmap(first_file_path)
            if not pixmap.isNull():
                item.setIcon(0, QtGui.QIcon(pixmap.scaled(100, 56, QtCore.Qt.KeepAspectRatioByExpanding)))
            else:
                item.setIcon(0, QtGui.QIcon()) # Fallback for EXRs which Qt can't always natively thumbnail

    def get_rv_sequence_path(self, root, files):
        if len(files) == 1:
            return os.path.join(root, files[0]).replace('\\', '/')
            
        first = files[0]
        # Match padding logic (e.g. shot_v01_0001.jpg)
        match = re.match(r'^(.*?)(\d+)(\.[a-zA-Z0-9]+)$', first)
        if match:
            prefix, padding, ext = match.groups()
            # RV uses the '@' symbol natively to denote a frame sequence
            seq_file = f"{prefix}@{ext}"
            return os.path.join(root, seq_file).replace('\\', '/')
        return os.path.join(root, first).replace('\\', '/')

    def load_item(self, item, column):
        path = item.data(0, QtCore.Qt.UserRole)
        if path:
            # Adds the selected sequence into the active RV Timeline
            commands.addSourceVerbose([path])

# ---------------------------------------------------------
# RV MINOR MODE (PLUGIN) INITIALIZATION
# ---------------------------------------------------------
class PipeReviewMode(rvtypes.MinorMode):
    def __init__(self):
        rvtypes.MinorMode.__init__(self)
        self.init("Pipe_Review", None, None, [
            # This injects the "Pipe" tab into the RV top menu bar
            ("Pipe", [
                ("Project Review Manager...", self.show_ui, None, None)
            ])
        ])
        self.ui = None

    def show_ui(self, event=None):
        if self.ui is None:
            # Parent the UI to the main RV window so it stays on top
            self.ui = PipeReviewUI(qtutils.sessionWindow())
        self.ui.show()
        self.ui.raise_()

def createMode():
    return PipeReviewMode()

