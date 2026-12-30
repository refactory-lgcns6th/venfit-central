"""Only enable in a separate historical replay environment."""

import os
import unittest

enabled = os.environ.get("VENFIT_ARCHIVE_TESTS") == "1"
archive_only = unittest.skipUnless(enabled, "requires historical inputs or v5.x schema")
