#!/usr/bin/env python3
"""Test for nzbget-to-management daemon script handling dot-prefixed input root.
The script should discover video files even when the input root is under a hidden directory.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name('nzbget-to-management.sh')

class DotRootTest(unittest.TestCase):
    def setUp(self):
        # Temporary workspace
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        # Create fake HandBrakeCLI that just copies input to output
        self.bin_dir = self.work / 'bin'
        self.bin_dir.mkdir()
        handbrake = (self.bin_dir / 'HandBrakeCLI')
        handbrake.write_text('#!/usr/bin/env bash\n'
                             'while [[ $# -gt 0 ]]; do\n'
                             '  case $1 in\n'
                             '    -i) INPUT=$2; shift 2;;\n'
                             '    -o) OUTPUT=$2; shift 2;;\n'
                             '    *) shift;;\n'
                             '  esac\n'
                             'done\n'
                             'cp "$INPUT" "$OUTPUT"\n')
        handbrake.chmod(0o755)
        # Prepare directories
        self.input_root = self.work / '.dot' / 'td' / 'input'
        self.input_root.mkdir(parents=True)
        self.transcode_dir = self.work / 'transcode'
        self.transcode_dir.mkdir()
        self.final_dir = self.work / 'final'
        self.final_dir.mkdir()
        self.registry = self.work / 'registry.log'
        self.registry.touch()
        # Create a dummy mp4 file
        self.video_file = self.input_root / 'sample.mp4'
        self.video_file.write_bytes(b'FAKEVIDEO')
        # Empty preset file
        self.preset_file = self.work / 'preset.json'
        self.preset_file.write_text('{}')
        # Set environment for the script
        self.env = dict(os.environ,
                        PATH=str(self.bin_dir) + ':' + os.environ.get('PATH', ''),
                        INPUT_ROOT=str(self.input_root),
                        TRANSCODE_DIR=str(self.transcode_dir),
                        FINAL_DIR=str(self.final_dir),
                        PRESET_FILE=str(self.preset_file),
                        PRESET_NAME='dummy',
                        REGISTRY_FILE=str(self.registry),
                        MAX_PASSES='1')

    def tearDown(self):
        self.tmp.cleanup()

    def test_dot_root_processed(self):
        # Run the daemon script
        result = subprocess.run(['bash', str(SCRIPT)], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        # Expected output file in final_dir with .webm extension
        expected = self.final_dir / 'sample.webm'
        self.assertTrue(expected.is_file(), msg='Transcoded file not found in final dir')
        # Registry should contain the original input path
        registry_contents = self.registry.read_text()
        self.assertIn(str(self.video_file), registry_contents)

if __name__ == '__main__':
    unittest.main()
