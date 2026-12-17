"""Static files must stay readable by the web process (it runs as a non-root user).

FILE_UPLOAD_PERMISSIONS = 0o640 keeps uploaded student documents private, but Django applies it
to every FileSystemStorage that has no mode of its own, including the static files storage used
by collectstatic at image build time (as root). The web container then failed with
"Permission denied: /app/staticfiles/staticfiles.json" (deploy of 17 Dec 2026).
"""
import os
import stat
import tempfile

from django.conf import settings
from django.contrib.staticfiles.storage import StaticFilesStorage
from django.core.files.base import ContentFile
from django.test import SimpleTestCase


class StaticFilePermissionsTests(SimpleTestCase):
    def test_static_storage_has_its_own_world_readable_mode(self):
        options = settings.STORAGES["staticfiles"].get("OPTIONS", {})
        self.assertEqual(0o644, options.get("file_permissions_mode"))
        self.assertEqual(0o755, options.get("directory_permissions_mode"))

    def test_collected_files_are_readable_by_others_despite_private_uploads(self):
        self.assertEqual(0o640, settings.FILE_UPLOAD_PERMISSIONS)  # uploads stay private
        options = settings.STORAGES["staticfiles"]["OPTIONS"]
        with tempfile.TemporaryDirectory() as root:
            storage = StaticFilesStorage(location=root, base_url="/static/", **options)
            name = storage.save("css/site.css", ContentFile(b"body{}"))
            if os.name == "posix":
                mode = stat.S_IMODE(os.stat(storage.path(name)).st_mode)
                self.assertTrue(mode & stat.S_IROTH, oct(mode))
            self.assertEqual(0o644, storage.file_permissions_mode)
