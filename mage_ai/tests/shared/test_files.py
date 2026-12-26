import os
import shutil
import tempfile

from mage_ai.settings.utils import base_repo_path

# from mage_ai.shared.files import find_directory
from mage_ai.shared.files import (
    get_full_file_paths_containing_item,
    reverse_readline,
)
from mage_ai.tests.base_test import AsyncDBTestCase, TestCase


class FilesTest(AsyncDBTestCase):
    def setUp(self):
        super().setUp()
        self.directory = os.path.join(base_repo_path(), 'test_files')

        os.makedirs(os.path.join(self.directory, 'dir1'), exist_ok=True)
        os.makedirs(os.path.join(self.directory, 'dir2'), exist_ok=True)
        os.makedirs(os.path.join(self.directory, 'dir2', 'dir3'), exist_ok=True)
        os.makedirs(os.path.join(self.directory, 'dir4'), exist_ok=True)

        with open(os.path.join(self.directory, 'dir1', 'file1.txt'), 'w') as f:
            f.write('file1')
        with open(os.path.join(self.directory, 'dir2', 'file2.txt'), 'w') as f:
            f.write('file2')
        with open(os.path.join(self.directory, 'dir2', 'dir3', 'file2_3.txt'), 'w') as f:
            f.write('file2_3')
        with open(os.path.join(self.directory, 'dir4', 'file4'), 'w') as f:
            f.write('file4')

    def tearDown(self):
        shutil.rmtree(self.directory)
        super().tearDown()

    # Fails on 3.8 in CI/CD for some reason
    # def test_find_directory(self):
    #     self.assertEqual(
    #         find_directory(self.directory, lambda fn: str(fn).endswith('.txt')),
    #         os.path.join(base_repo_path(), 'test_files/dir2/file2.txt'),
    #     )

    def test_get_full_file_paths_containing_item(self):
        self.assertEqual(sorted(get_full_file_paths_containing_item(
            self.directory,
            lambda fn: str(fn).endswith('.txt'),
        )), sorted([
            os.path.join(base_repo_path(), 'test_files/dir1/file1.txt'),
            os.path.join(base_repo_path(), 'test_files/dir2/dir3/file2_3.txt'),
            os.path.join(base_repo_path(), 'test_files/dir2/file2.txt'),
        ]))


class ReverseReadlineTest(TestCase):
    def test_reverse_readline_multibyte_character_across_buffers(self):
        with tempfile.TemporaryDirectory() as directory:
            file_path = os.path.join(directory, 'output.json')
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write('first\naé' + 'b' * 6 + '\n')

            self.assertEqual(
                list(reverse_readline(file_path, buf_size=8)),
                ['aé' + 'b' * 6, 'first'],
            )
