"""Offline workspace evidence, using real files, links and raster decoders."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from mcp import types
from PIL import Image

from bridge_mcp import workspace
from bridge_mcp.errors import LaneError


def record(name, data, kind="added"):
    return {"path": name, "kind": kind, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def raster(fmt):
    image = Image.frombytes("RGB", (512, 512), random.Random(42).randbytes(512 * 512 * 3))
    output = io.BytesIO()
    image.save(output, fmt, quality=97)
    return output.getvalue()


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "project"
        self.root.mkdir()
        self.outside = self.root.parent / "outside"
        self.outside.mkdir()
        (self.outside / "note.txt").write_bytes(b"DO NOT EXPOSE")

    def put(self, name, data):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
        return path

    def denied(self, name, limit=100):
        with self.assertRaises(LaneError) as failure:
            workspace.read_file(self.root, name, limit)
        self.assertEqual(failure.exception.code, "invalid_workspace_file")
        self.assertEqual(str(failure.exception), "작업 폴더의 파일을 확인할 수 없습니다.")

    def test_relative_reads_limits_and_fixed_errors(self):
        path = self.put("src/code.txt", b"abc\x00")
        self.put("empty", b"")
        self.assertEqual(workspace.read_file(self.root, "src/code.txt", 4), b"abc\x00")
        self.assertEqual(workspace.read_file(self.root, "empty", 0), b"")
        for limit in (3, -1, None, True):
            self.denied("src/code.txt", limit)
        for name in (None, 1, "", ".", "..", "src", "missing.txt", "./src/code.txt", "src//code.txt",
                     "src/../src/code.txt", "../outside/note.txt", "src/code.txt/", "src/code.txt:stream",
                     str(path), path.as_posix(), "C:/tmp/x", "C:file", "//host/path", r"src\code.txt",
                     "\x00", "\ud800", "a\nb", "x" * 1025):
            with self.subTest(name=name):
                self.denied(name)

    def test_skip_caches_and_private_paths_at_all_depths(self):
        before = workspace.snapshot(self.root)
        for name in (".git/config", "src/.env.local", "src/.bridge-state/info", ".private", "a/credentials.JSON",
                     "Credentials/dir/file", "Auth.json", "id_ed25519", "client_secret.json", "token.json",
                     "service-account.json", "config.env", "keys/private.PEM", "private.key", "secrets/a.py",
                     "node_modules/module/x", "__pycache__/x", "src/target/x", "venv/x"):
            self.put(name, b"PRIVATE")
            self.denied(name)
        result = workspace.changes(self.root, before)
        self.assertEqual((result["files"], result["diff"]), ([], ""))
        self.assertTrue(result["incomplete"])
        self.assertGreater(result["excluded"]["after"], 0)
        self.assertEqual(result["excluded"]["before"], 0)
        self.assertNotIn("credentials", json.dumps(result).lower())

    def test_source_names_and_project_dotfiles_are_not_credentials(self):
        names = ("src/tokens.py", "env.ts", "password_reset.py", "lib/token.test.js", "auth/cookies.go",
                 ".github/workflows/check.yml", ".gitignore", "vendor/package/main.py")
        for name in names:
            self.put(name, b"old\n")
        before = workspace.snapshot(self.root)
        for name in names:
            self.put(name, b"new\n")
        result = workspace.changes(self.root, before)
        self.assertEqual([f["path"] for f in result["files"]], sorted(names))
        self.assertFalse(result["incomplete"])
        for name in names:
            self.assertEqual(workspace.read_file(self.root, name, 4), b"new\n")
            self.assertIn(f"+++ b/{name}\n", result["diff"])

    def test_protected_files_stay_private_and_skips_are_visible(self):
        for name in (".github/.env.test", "private.pem.py", "credentials.json.bak", "id_rsa.bak",
                     "data/token.txt", "auth.json.py", ".npmrc", ".codex/config.toml", ".ssh/config"):
            self.put(name, b"PRIVATE")
            self.denied(name)
        before = workspace.snapshot(self.root)
        self.put("data/token.txt", b"DIFFERENT")
        result = workspace.changes(self.root, before)
        self.assertTrue(result["incomplete"])
        self.assertGreater(result["excluded"]["before"], 0)
        self.assertEqual(result["files"], [])
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertNotIn("token.txt", json.dumps(result))

    def test_actual_edit_add_delete_noop_and_binary(self):
        edited = self.put("src/main.py", b"def f():\n    return 1\n")
        previous = edited.stat()
        deleted = self.put("old.txt", b"goodbye\n")
        same = self.put("same.txt", b"same")
        before = workspace.snapshot(self.root)
        same.write_bytes(b"same")
        edited.write_bytes(b"def f():\n    return 2\n")
        os.utime(edited, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        deleted.unlink()
        self.put("new.txt", "안녕\n".encode())
        self.put("bytes.bin", b"BINARY\0")
        self.put("opaque.bin", b"\xffBINARY")
        result = workspace.changes(self.root, before)
        self.assertFalse(result["incomplete"])
        self.assertEqual(result["files"], [record("bytes.bin", b"BINARY\0"), record("new.txt", "안녕\n".encode()),
                                          {"path": "old.txt", "kind": "deleted"}, record("opaque.bin", b"\xffBINARY"),
                                          record("src/main.py", edited.read_bytes(), "modified")])
        self.assertEqual(result["diff"], "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+안녕\n"
                         "--- a/old.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-goodbye\n"
                         "--- a/src/main.py\n+++ b/src/main.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 1\n+    return 2\n")
        self.assertNotIn(str(self.root), json.dumps(result))
        with self.assertRaises(LaneError):
            workspace.changes(self.outside, before)

    def test_metadata_only_and_stale_or_nonchange_rejection(self):
        old = self.put("edit.txt", b"old")
        before = workspace.snapshot(self.root)
        old.write_bytes(b"new")
        self.put("src/page.html", b"<script>alert(1)</script>")
        self.put("image.svg", b"<svg onload='bad'/>")
        result = workspace.changes(self.root, before)
        self.assertIn("-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n", result["diff"])
        for item in result["files"]:
            tool = workspace.artifact(self.root, {**item, "extra": "untrusted"})
            self.assertIsInstance(tool, types.CallToolResult)
            self.assertEqual([part.type for part in tool.content], ["text"])
            self.assertEqual(json.loads(tool.content[0].text), item)
            self.assertEqual(tool.structured_content, item)
        edit = result["files"][0]
        for bad in (None, {}, {"path": "edit.txt"}, {**edit, "kind": "unchanged"}, {**edit, "kind": "deleted"},
                    {**edit, "bytes": 4}, {**edit, "sha256": None}, {**edit, "path": "../outside/note.txt"}):
            with self.assertRaises(LaneError):
                workspace.artifact(self.root, bad)
        old.write_bytes(b"bad")
        with self.assertRaises(LaneError):
            workspace.artifact(self.root, edit)

    def test_real_images_beyond_inline_answer_limit(self):
        before = workspace.snapshot(self.root)
        images = {"a.PNG": ("image/png", raster("PNG")), "b.jpg": ("image/jpeg", raster("JPEG")),
                  "c.webp": ("image/webp", raster("WEBP"))}
        for name, (_, data) in images.items():
            self.assertGreater(len(data), 192 * 1024)
            self.put(name, data)
        result = workspace.changes(self.root, before)
        self.assertEqual(len(result["files"]), 3)
        self.assertEqual(result["diff"], "")
        self.assertFalse(result["incomplete"])
        for item in result["files"]:
            mime, expected = images[item["path"]]
            text, image = workspace.artifact(self.root, item).content
            self.assertEqual(json.loads(text.text), record(item["path"], expected))
            self.assertIsInstance(image, types.ImageContent)
            self.assertEqual(image.mime_type, mime)
            self.assertEqual(base64.b64decode(image.data, validate=True), expected)

    def test_caches_have_counts_without_hiding_project_changes(self):
        for name in ('.venv/pyvenv.cfg', 'src/__pycache__/x.pyc', 'node_modules/module/a.js', '.DS_Store'):
            self.put(name, b'cache')
            self.denied(name)
        before = workspace.snapshot(self.root)
        self.put('.husky/pre-commit', b'check\n')
        self.put('src/app.py', b'pass\n')
        result = workspace.changes(self.root, before)
        self.assertFalse(result['incomplete'])
        self.assertEqual(result['excluded'], {'before': 4, 'after': 4})
        self.assertEqual([f['path'] for f in result['files']], ['.husky/pre-commit', 'src/app.py'])
        self.put('src/.unclassified', b'do not report')
        self.assertTrue(workspace.changes(self.root, before)['incomplete'])

    def test_build_outputs_and_editor_changes_are_reported(self):
        before = workspace.snapshot(self.root)
        png = raster('PNG')
        self.put('dist/app.png', png)
        self.put('build/out.js', b'new()\n')
        self.put('.vscode/tasks.json', b'{}\n')
        result = workspace.changes(self.root, before)
        self.assertEqual([item['path'] for item in result['files']],
                         ['.vscode/tasks.json', 'build/out.js', 'dist/app.png'])
        self.assertFalse(result['incomplete'])
        preview = workspace.artifact(self.root, result['files'][2])
        self.assertEqual(base64.b64decode(preview.content[1].data), png)

    def test_bad_image_or_oversize_never_previewed(self):
        before = workspace.snapshot(self.root)
        self.put("fake.jpeg", raster("PNG"))
        self.put("truncated.png", raster("PNG")[:-3])
        self.put("bad.webp", b"<html>NOT AN IMAGE")
        size = 8 * 1024 * 1024 + 1
        with (self.root / "huge.png").open("wb") as stream:
            stream.truncate(size)
        result = workspace.changes(self.root, before)
        self.assertTrue(result["incomplete"])
        self.assertIn({"path": "huge.png", "kind": "added", "bytes": size}, result["files"])
        self.assertEqual(len(result["files"]), 4)
        for item in result["files"]:
            with self.assertRaises(LaneError):
                workspace.artifact(self.root, item)
        self.denied("huge.png", size - 1)

    def test_hardlinks_are_not_files_or_deletions(self):
        p = self.put("regular.txt", b"abc")
        before = workspace.snapshot(self.root)
        os.link(p, self.root / "copy.txt")
        os.link(self.outside / "note.txt", self.root / "external.txt")
        for name in ("regular.txt", "copy.txt", "external.txt"):
            self.denied(name)
        self.assertEqual(workspace.changes(self.root, before)["files"], [])
        with self.assertRaises(LaneError):
            workspace.artifact(self.root, record("regular.txt", b"abc"))

    @unittest.skipUnless(os.name == "nt", "NTFS reparse point")
    def test_windows_junction_component_and_root(self):
        import _winapi
        before = workspace.snapshot(self.root)
        link = self.root / "junction"
        _winapi.CreateJunction(str(self.outside), str(link))
        self.denied("junction/note.txt")
        self.assertEqual(workspace.changes(self.root, before)["files"], [])
        with self.assertRaises(LaneError):
            workspace.snapshot(link)
        with self.assertRaises(LaneError):
            workspace.read_file(link, "note.txt", 100)

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks and FIFO")
    def test_no_symlink_or_special_file_reads(self):
        before = workspace.snapshot(self.root)
        (self.root / "dir").symlink_to(self.outside, target_is_directory=True)
        (self.root / "note.txt").symlink_to(self.outside / "note.txt")
        os.mkfifo(self.root / "pipe")
        for name in ("dir/note.txt", "note.txt", "pipe"):
            self.denied(name)
        self.assertEqual(workspace.changes(self.root, before)["files"], [])
        with self.assertRaises(LaneError):
            workspace.snapshot(self.root / "dir")

    @unittest.skipUnless(os.name == "posix", "POSIX openat race")
    def test_directory_and_leaf_swaps_between_stat_and_open(self):
        real_open = os.open
        for target in ("dir", "leaf"):
            self.put(f"{target}/note.txt", b"original")
            victim = self.root / target
            dest = self.outside
            if target == "leaf":
                victim /= "note.txt"
                dest /= "note.txt"
            def swap(path, flags, *args, **kwargs):
                if path == victim.name:
                    self.assertIsInstance(kwargs["dir_fd"], int)
                    self.assertTrue(flags & os.O_NOFOLLOW)
                    victim.rename(victim.with_name("saved"))
                    victim.symlink_to(dest, target_is_directory=target == "dir")
                return real_open(path, flags, *args, **kwargs)
            with patch.object(os, "open", side_effect=swap):
                self.denied(f"{target}/note.txt")
            self.assertTrue(victim.is_symlink())

    def test_change_limits_and_no_false_deletions_after_truncation(self):
        before = workspace.snapshot(self.root)
        for i in range(130):
            self.put(f"{i:03}.txt", b"test\n")
        result = workspace.changes(self.root, before)
        self.assertEqual(len(result["files"]), 128)
        self.assertTrue(result["incomplete"])
        self.assertNotIn("129.txt", result["diff"])
        self.assertLess(len(json.dumps(result)), 128 * 1024)
        full = workspace.snapshot(self.root)
        with patch.object(workspace, "_MAX_ENTRIES", 2):
            partial = workspace.changes(self.root, full)
            self.assertEqual(partial, {"files": [], "diff": "", "incomplete": True})

    def test_diff_limit_keeps_whole_hunks_and_scan_budget_limits_hashing(self):
        before = workspace.snapshot(self.root)
        self.put("large.txt", b"x" * 60000)
        self.put("small.txt", b"ok\n")
        result = workspace.changes(self.root, before)
        self.assertEqual(len(result["files"]), 2)
        self.assertTrue(result["incomplete"])
        self.assertEqual(result["diff"], "--- /dev/null\n+++ b/small.txt\n@@ -0,0 +1 @@\n+ok\n")
        with patch.object(workspace, "_SCAN_BYTES", 3):
            result = workspace.changes(self.root, before)
            self.assertTrue(result["incomplete"])
            self.assertNotIn("sha256", result["files"][0])
            self.assertEqual(result["files"][1], record("small.txt", b"ok\n"))
