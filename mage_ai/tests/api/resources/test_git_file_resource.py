import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

from mage_ai.api.resources.GitFileResource import GitFileResource


class GitFileResourceContainmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        (self.repo / 'inside.py').write_text('inside sentinel')
        (self.repo / 'inside-link.py').symlink_to(self.repo / 'inside.py')

        self.sibling = self.root / 'repo_secret'
        self.sibling.mkdir()
        (self.sibling / '.env').write_text('sibling secret')

        self.outside = self.root / 'outside.txt'
        self.outside.write_text('outside secret')
        (self.repo / 'escape-link.txt').symlink_to(self.outside)

        fake_git = SimpleNamespace(
            repo_path=str(self.repo),
            modified_files=[],
            current_branch='main',
        )
        patcher = patch(
            'mage_ai.api.resources.GitFileResource.Git.get_manager',
            return_value=fake_git,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_sibling_prefix_traversal_rejected(self):
        with self.assertRaisesRegex(Exception, 'Attempted path traversal'):
            await GitFileResource.member(quote('../repo_secret/.env', safe=''), None)

    async def test_parent_and_absolute_traversal_rejected(self):
        for path in ['../outside.txt', str(self.outside)]:
            with self.subTest(path=path):
                with self.assertRaisesRegex(Exception, 'Attempted path traversal'):
                    await GitFileResource.member(quote(path, safe=''), None)

    async def test_symlink_escape_outside_repo_rejected(self):
        with self.assertRaisesRegex(Exception, 'Attempted path traversal'):
            await GitFileResource.member(quote('escape-link.txt', safe=''), None)

    async def test_in_repo_file_and_symlink_allowed(self):
        for path in ['inside.py', 'inside-link.py']:
            with self.subTest(path=path):
                resource = await GitFileResource.member(quote(path, safe=''), None)
                self.assertEqual(resource.model['content'], 'inside sentinel')
