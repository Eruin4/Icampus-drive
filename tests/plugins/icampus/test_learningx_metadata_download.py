"""Missing filename labels do not hide a valid authenticated file download."""
import unittest
from unittest.mock import MagicMock, Mock

from plugins.icampus.icampus import CollectionError
from plugins.icampus import nb_files


class LearningXMetadataDownloadTests(unittest.TestCase):
    def setup_viewer(self, target='https://lcms.skku.edu/download/fixture'):
        page = MagicMock()
        frame = Mock(url='https://canvas.skku.edu/learningx/lti/view/fixture')
        filename, container = Mock(), Mock()
        filename.count.return_value = container.count.return_value = 1
        filename.first.is_visible.return_value = False
        container.first.is_visible.return_value = True
        frame.locator.side_effect = lambda selector: filename if selector == '.xnbc-file-name' else container
        frame.evaluate.return_value = {'status': 200, 'url': target}
        page.frames = [frame]
        event = Mock(url=target)
        page.expect_download.return_value.__enter__.return_value.value = event
        handlers = {}
        page.on.side_effect = lambda name, callback: handlers.update({name: callback})
        def navigate(url, **kwargs):
            if url == target:
                handlers['download'](event)
                raise RuntimeError('navigation aborted by download')
        page.goto.side_effect = navigate
        context, session = Mock(), Mock()
        context.cookies.return_value = []
        meta = {'course_id': '101', 'module_item_id': '5', 'learningx_content_id': 'content-fixture'}
        return page, frame, filename, event, context, session, meta

    def test_inventory_keeps_content_identity_without_a_filename(self):
        data = {'items': [{'kind': 'learning', 'content_type': 'file', 'course_id': 101,
            'id': '101:learning:5', 'title': 'Lecture', 'content': {'content_id': 'content-fixture'}}]}
        rows, skipped = nb_files.iter_new_files(data, {})
        self.assertEqual(skipped, [])
        self.assertEqual(rows[0]['learningx_content_id'], 'content-fixture')

    def test_hidden_filename_uses_metadata_and_actual_browser_download(self):
        page, frame, filename, event, context, session, meta = self.setup_viewer()
        target = nb_files._learningx_download_url(meta, (context, page, session))
        self.assertEqual(target, event.url)
        self.assertIs(meta['_browser_download'], event)
        filename.first.click.assert_not_called()
        self.assertEqual(frame.evaluate.call_args.args[1]['contentId'], 'content-fixture')
        self.assertEqual(page.goto.call_args.kwargs['referer'], frame.url)
        page.remove_listener.assert_any_call('download', unittest.mock.ANY)

    def test_unexpected_metadata_host_is_rejected_before_navigation(self):
        page, frame, filename, event, context, session, meta = self.setup_viewer('https://outside.example/fixture')
        with self.assertRaises(CollectionError):
            nb_files._learningx_download_url(meta, (context, page, session))
        self.assertEqual(page.goto.call_count, 1)
        page.expect_download.assert_not_called()
        self.assertNotIn('_browser_download', meta)

    def test_failed_navigation_without_a_download_event_cannot_succeed(self):
        page, frame, filename, event, context, session, meta = self.setup_viewer()
        page.goto.side_effect = None
        page.expect_download.return_value.__exit__.side_effect = TimeoutError('private url')
        with self.assertRaises(CollectionError) as caught:
            nb_files._learningx_download_url(meta, (context, page, session))
        self.assertNotIn('private url', str(caught.exception))
        self.assertNotIn('_browser_download', meta)
