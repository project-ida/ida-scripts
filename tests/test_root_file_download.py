"""Exercise indexed downloads without production credentials or a NAS mount."""

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, text


class RootFileDownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine("sqlite://")
        credentials = types.ModuleType("psql_credentials")
        for key in ("PGUSER", "PGPASSWORD", "PGHOST", "PGDATABASE"):
            setattr(credentials, key, "unused")
        credentials.PGPORT = 5432
        path = Path(__file__).resolve().parents[1] / "app_plot_waveforms.py"
        spec = importlib.util.spec_from_file_location("waveform_download_test_app", path)
        cls.module = importlib.util.module_from_spec(spec)
        # The application creates an engine on import; substitute a temporary
        # SQLite index before any production credentials or driver are loaded.
        previous_credentials = sys.modules.get("psql_credentials")
        sys.modules["psql_credentials"] = credentials
        try:
            with patch("sqlalchemy.create_engine", return_value=cls.engine):
                spec.loader.exec_module(cls.module)
        finally:
            if previous_credentials is None:
                sys.modules.pop("psql_credentials", None)
            else:
                sys.modules["psql_credentials"] = previous_credentials
        cls.module.app.config.update(TESTING=True)
        with cls.engine.begin() as connection:
            connection.execute(text("CREATE TABLE root_files (computer TEXT, dir TEXT, file TEXT)"))

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name) / "Computers"
        self.base.mkdir()
        self.module.ROOT_BASE_DIR = str(self.base)
        self.client = self.module.app.test_client()
        self.row = {"computer": "acquisition", "dir": "run folder/data", "file": "CH4@test.root"}
        with self.engine.begin() as connection:
            connection.execute(text("DELETE FROM root_files"))

    def index(self, row=None):
        row = self.row if row is None else row
        with self.engine.begin() as connection:
            connection.execute(text("INSERT INTO root_files (computer, dir, file) VALUES (:computer, :dir, :file)"), row)

    def make_file(self):
        path = self.base / self.row["computer"] / self.row["dir"] / self.row["file"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"root\x00original-bytes")
        return path

    def get(self, row=None, **kwargs):
        response = self.client.get("/root-files/download", query_string=self.row if row is None else row, **kwargs)
        self.addCleanup(response.close)
        return response

    def test_serves_original_indexed_file_without_visitor_credentials(self):
        self.index()
        path = self.make_file()
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, path.read_bytes())
        self.assertEqual(response.headers["Content-Length"], str(path.stat().st_size))
        self.assertIn("attachment", response.headers["Content-Disposition"])

    def test_supports_partial_downloads(self):
        self.index()
        self.make_file()
        response = self.get(headers={"Range": "bytes=0-3"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.data, b"root")
        self.assertTrue(response.headers["Content-Range"].startswith("bytes 0-3/"))

    def test_serves_indexed_root2_files_without_changing_filename(self):
        for extension in (".root2", ".ROOT2"):
            with self.subTest(extension=extension):
                self.row["file"] = "CH4@test" + extension
                self.index()
                path = self.make_file()
                response = self.get()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, path.read_bytes())
                self.assertIn(self.row["file"], response.headers["Content-Disposition"])

    def test_unindexed_file_is_not_served(self):
        self.make_file()
        self.assertEqual(self.get().status_code, 404)

    def test_missing_indexed_file_returns_404(self):
        self.index()
        self.assertEqual(self.get().status_code, 404)

    def test_missing_parameter_returns_400(self):
        for key in self.row:
            params = self.row.copy()
            params.pop(key)
            with self.subTest(key=key):
                self.assertEqual(self.get(params).status_code, 400)

    def test_windows_directory_separators(self):
        self.make_file()
        self.row["dir"] = self.row["dir"].replace("/", "\\")
        self.index()
        self.assertEqual(self.get().status_code, 200)

    def test_path_traversal_is_rejected_even_if_indexed(self):
        self.row["dir"] = "../../outside"
        self.index()
        self.assertEqual(self.get().status_code, 400)

    def test_symlink_outside_mount_is_rejected(self):
        path = self.make_file()
        outside = Path(self.directory.name) / "outside.root"
        outside.write_bytes(b"root-outside")
        path.unlink()
        path.symlink_to(outside)
        self.index()
        self.assertEqual(self.get().status_code, 400)

    def test_non_root_file_is_not_served(self):
        for filename in ("notes.txt", "test.root3", "test.root2.txt"):
            with self.subTest(filename=filename):
                self.row["file"] = filename
                self.make_file()
                self.index()
                self.assertEqual(self.get().status_code, 404)

    def test_lookup_uses_exact_bound_values(self):
        self.index()
        self.make_file()
        params = dict(self.row, computer="' OR 1=1 --")
        self.assertEqual(self.get(params).status_code, 404)


if __name__ == "__main__":
    unittest.main()
