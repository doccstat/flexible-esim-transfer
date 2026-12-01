import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

import release


def record(tag, draft=False, **fields):
    return dict(tag_name=tag, draft=draft, **fields)


class PublicationStatusTests(unittest.TestCase):
    def test_new_version_and_draft_retry(self):
        self.assertEqual(release.publication_status("14-0.5.6", []), "new")
        pages = [[record("13-0.5.5")], [record("14-0.5.6", draft=True)]]
        self.assertEqual(release.publication_status("14-0.5.6", pages), "draft")
        self.assertEqual(release.publication_status("15-0.5.7", pages), "new")

    def test_published_release_is_always_left_intact(self):
        for immutable in (True, False):
            pages = [[record("15-0.5.7")], [record("13-0.5.5", immutable=immutable)]]
            self.assertEqual(release.publication_status("13-0.5.5", pages), "published")

    def test_code_must_exceed_all_published_releases_including_prereleases(self):
        pages = [[record("12-0.5.4")], [record("14-0.5.6", prerelease=True)]]
        for tag in ("13-0.5.5", "14-0.5.7"):
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, "Increase versionCode"):
                release.publication_status(tag, pages)

    def test_version_name_cannot_be_reused(self):
        with self.assertRaisesRegex(ValueError, "versionName"):
            release.publication_status("14-0.5.5", [[record("13-0.5.5")]])

    def test_invalid_tag_or_history_fails_closed(self):
        for tag in ("0-0.5.5", "14-0.5.6-test", "2147483648-0.5.6"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                release.publication_status(tag, [])
        for pages in ({}, [record("13-0.5.5")], [[{}]], [[record("v0.5.5")]],
                      [[record("14-0.5.6"), record("14-0.5.6")]]):
            with self.subTest(pages=pages), self.assertRaises(ValueError):
                release.publication_status("14-0.5.6", pages)


# Execute the real workflow shell with GitHub replaced by a command-recording stub.
GH_STUB = '''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ["GH_CALLS"]).open("a") as log:
    log.write(json.dumps(args) + "\\n")
fixture = json.loads(os.environ["GH_FIXTURE"])
if args[0] == "api":
    path = next(arg for arg in args if arg.startswith("repos/"))
    if "/releases?" in path:
        if fixture.get("api_failure"): sys.exit(1)
        print(json.dumps(fixture["pages"]))
    elif path.endswith("/commits/main"):
        print(fixture.get("head", "build-sha"))
    elif "/git/matching-refs/" in path:
        print(json.dumps([{"ref": "refs/tags/" + fixture["tag"]}] if fixture.get("tag_sha") else []))
    elif "/commits/refs/tags/" in path:
        print(fixture["tag_sha"])
    elif path.endswith("/git/refs") and "POST" in args:
        print("{}")
    else:
        raise AssertionError(args)
elif args[:2] == ["release", "upload"] and fixture.get("upload_failure"):
    sys.exit(1)
elif args[:2] not in (["release", "create"], ["release", "upload"],
                      ["release", "edit"], ["workflow", "run"]):
    raise AssertionError(args)
'''


@unittest.skipUnless(os.name != "nt" and shutil.which("bash") and shutil.which("jq"),
                     "Bash and jq are required for workflow execution tests")
class PublicationWorkflowTests(unittest.TestCase):
    def execute(self, workflow, pages, **options):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            gh = root / "gh"
            gh.write_text("#!" + sys.executable + "\n" + GH_STUB)
            gh.chmod(0o755)
            tag = release.metadata()["tag"]
            (root / "release-tag").write_text(tag + "\n")
            (root / "release-title").write_text(release.metadata()["name"] + "\n")
            (root / "release-notes.md").write_text("Release notes\n")
            log = root / "calls.jsonl"
            script = (release.ROOT / ".github/workflows" / workflow).read_text().rsplit("        run: |\n", 1)[1]
            environment = dict(os.environ, PATH=str(root) + os.pathsep + os.environ["PATH"],
                               GH_CALLS=str(log), GH_FIXTURE=json.dumps(dict(pages=pages, tag=tag, **options)),
                               GITHUB_REPOSITORY="example/source", LISTING_REPOSITORY="example/listing",
                               GITHUB_SHA="build-sha", RUNNER_TEMP=str(root), PYTHONDONTWRITEBYTECODE="1")
            result = subprocess.run(["bash", "-c", textwrap.dedent(script)], cwd=release.ROOT,
                                    env=environment, capture_output=True, text=True, timeout=20)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            return result, calls

    def writes(self, calls):
        return [call for call in calls if call[0] == "release" or "--method" in call]

    def test_published_versions_never_write_assets_or_tags(self):
        for workflow in ("release.yml", "distribute-release.yml"):
            for immutable in (True, False):
                with self.subTest(workflow=workflow, immutable=immutable):
                    result, calls = self.execute(workflow, [[record(release.metadata()["tag"], immutable=immutable)]])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.writes(calls), [])
                    self.assertIn("already published", result.stdout)
                    if workflow == "release.yml":
                        self.assertEqual(calls[-1][:3], ["workflow", "run", "distribute-release.yml"])

    def test_new_release_uploads_all_four_assets_before_publishing(self):
        for workflow in ("release.yml", "distribute-release.yml"):
            with self.subTest(workflow=workflow):
                result, calls = self.execute(workflow, [])
                self.assertEqual(result.returncode, 0, result.stderr)
                commands = [call for call in calls if call[0] == "release"]
                self.assertEqual([call[1] for call in commands], ["create", "upload", "edit"])
                self.assertIn("--draft", commands[0])
                self.assertIn("--draft=false", commands[-1])
                self.assertEqual([Path(arg).name for arg in commands[1] if "/" in arg and not arg.startswith("example/")],
                                 [release.APK_NAME, release.APK_NAME + ".sha256",
                                  release.ZIP_NAME, release.ZIP_NAME + ".sha256"])
                self.assertFalse(any("PATCH" in call or "force=true" in call for call in calls))

    def test_draft_retry_only_reuploads_unpublished_assets(self):
        for workflow in ("release.yml", "distribute-release.yml"):
            with self.subTest(workflow=workflow):
                pages = [[record(release.metadata()["tag"], draft=True, target_commitish="build-sha")]]
                result, calls = self.execute(workflow, pages, tag_sha="build-sha")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([call[1] for call in self.writes(calls)], ["upload", "edit"])

    def test_upload_failure_never_publishes_or_dispatches(self):
        for workflow in ("release.yml", "distribute-release.yml"):
            with self.subTest(workflow=workflow):
                result, calls = self.execute(workflow, [], upload_failure=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(call[:2] in (["release", "edit"], ["workflow", "run"]) for call in calls))

    def test_code_reuse_regression_name_reuse_and_api_failure_never_write(self):
        version = release.metadata()
        for workflow in ("release.yml", "distribute-release.yml"):
            for pages, options in (
                ([[record(version["code"] + "-999.0")]], {}),
                ([[], [record(str(int(version["code"]) + 1) + "-999.0", prerelease=True)]], {}),
                ([[record(str(int(version["code"]) - 1) + "-" + version["name"])]], {}),
                ([], {"api_failure": True}),
            ):
                with self.subTest(workflow=workflow, pages=pages, options=options):
                    result, calls = self.execute(workflow, pages, **options)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(self.writes(calls), [])

    def test_source_tag_and_draft_commit_mismatches_never_write(self):
        for pages, options in (
            ([], {"tag_sha": "other-sha"}),
            ([[record(release.metadata()["tag"], draft=True, target_commitish="other-sha")]], {}),
        ):
            with self.subTest(pages=pages, options=options):
                result, calls = self.execute("release.yml", pages, **options)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.writes(calls), [])

    def test_superseded_source_build_does_not_publish(self):
        result, calls = self.execute("release.yml", [], head="newer-sha")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.writes(calls), [])
        self.assertFalse(any(call[0] == "workflow" for call in calls))


if __name__ == "__main__":
    unittest.main()
