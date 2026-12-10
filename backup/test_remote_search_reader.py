import unittest
from unittest.mock import call, patch

from remote_search_reader import browse


class SearchRoutingTests(unittest.TestCase):
    routes = {"index": ["index-reader"], "files": ["backup-reader"]}

    @patch("remote_search_reader.forward")
    def test_default_and_saved_bookmark_use_same_index(self, forward):
        for collection in ("1", "wider"):
            request = {"op": "collection-search", "collection": collection}
            browse(request, self.routes)
            forward.assert_called_with(self.routes["index"], request)

    @patch("remote_search_reader.forward")
    def test_only_selected_snapshot_is_read(self, forward):
        request = {"op": "collection-preview", "path": "/session", "pin": "digest", "chunk": 2}
        location = {"op": "preview", "repo": "agent-conversation-archive", "snapshot": "snapshot",
                    "path": "/immutable-member", "chunk": 2}
        forward.side_effect = [{"resolve": location}, {"kind": "text"}]
        self.assertEqual(browse(request, self.routes), {"kind": "text"})
        self.assertEqual(forward.call_args_list,
                         [call(self.routes["index"], request), call(self.routes["files"], location)])

    @patch("remote_search_reader.forward")
    def test_other_repositories_keep_their_file_reader(self, forward):
        request = {"op": "versions", "repo": "another-backup"}
        browse(request, self.routes)
        forward.assert_called_once_with(self.routes["files"], request)

    @patch("remote_search_reader.forward")
    def test_index_cannot_redirect_to_another_repository(self, forward):
        forward.return_value = {"resolve": {"op": "preview", "repo": "another-backup"}}
        with self.assertRaises(ValueError):
            browse({"op": "collection-preview"}, self.routes)
        self.assertEqual(forward.call_count, 1)
