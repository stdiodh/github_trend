import io
import json
import unittest
from contextlib import redirect_stderr
from datetime import date
from unittest.mock import patch
from urllib.error import HTTPError

from scripts import update_trending as trending


class GitHubRequestTests(unittest.TestCase):
    def request_error(self, status, body):
        return HTTPError(
            "https://api.github.com/repos/owner/blocked",
            status,
            "request failed",
            {},
            io.BytesIO(body),
        )

    def test_blocked_tracked_repository_does_not_stop_collection(self):
        blocked = self.request_error(
            403, b'{"message":"Repository access blocked","block":{"reason":"tos"}}'
        )
        available = {
            "full_name": "owner/healthy",
            "stargazers_count": 100,
            "default_branch": "main",
            "pushed_at": "2026-11-30T00:00:00Z",
            "archived": False,
            "fork": False,
        }
        response = io.BytesIO(json.dumps(available).encode())
        repositories = {}
        warnings = io.StringIO()

        with patch.object(trending, "urlopen", side_effect=[blocked, response]):
            with redirect_stderr(warnings):
                trending.fetch_missing_tracked_repositories(
                    "token", repositories, {"owner/blocked", "owner/healthy"}
                )

        self.assertEqual(set(repositories), {"owner/healthy"})
        self.assertIn("owner/blocked", warnings.getvalue())

    def test_blocked_tree_is_skipped(self):
        error = self.request_error(403, b'{"message":"Repository access blocked"}')
        with patch.object(trending, "urlopen", side_effect=error):
            with redirect_stderr(io.StringIO()):
                entries = trending.get_repository_tree(
                    "token", {"full_name": "owner/blocked", "default_branch": "main"}
                )
        self.assertIsNone(entries)

    def test_other_forbidden_responses_still_fail(self):
        bodies = (
            b'{"message":"API rate limit exceeded"}',
            b'{"message":"Resource not accessible by integration"}',
            b"not JSON",
            b"[]",
        )
        for body in bodies:
            with self.subTest(body=body):
                error = self.request_error(403, body)
                with patch.object(trending, "urlopen", side_effect=error):
                    with self.assertRaises(trending.GitHubAPIError):
                        trending.fetch_missing_tracked_repositories(
                            "token", {}, {"owner/blocked"}
                        )

    def test_unavailable_tracked_repository_is_skipped(self):
        for status in (404, 451):
            with self.subTest(status=status):
                error = self.request_error(status, b"{}")
                with patch.object(trending, "urlopen", side_effect=error):
                    repositories = {}
                    trending.fetch_missing_tracked_repositories(
                        "token", repositories, {"owner/blocked"}
                    )
                self.assertEqual(repositories, {})

    def test_search_does_not_ignore_access_errors(self):
        for status in (403, 451):
            with self.subTest(status=status):
                error = self.request_error(status, b'{"message":"Repository access blocked"}')
                with patch.object(trending, "urlopen", side_effect=error):
                    with self.assertRaises(trending.GitHubAPIError):
                        trending.search_repositories("stars:>=10", "token")

    def test_authentication_and_server_errors_still_fail(self):
        for status in (401, 429, 500):
            with self.subTest(status=status):
                error = self.request_error(status, b"{}")
                with patch.object(trending, "urlopen", side_effect=error):
                    with self.assertRaises(trending.GitHubAPIError):
                        trending.fetch_missing_tracked_repositories(
                            "token", {}, {"owner/blocked"}
                        )


class RepositoryTreeTests(unittest.TestCase):
    def fetch_tree(self, result):
        with patch.object(trending, "github_get", return_value=result):
            return trending.get_repository_tree(
                "token", {"full_name": "owner/repo", "default_branch": "main"}
            )

    def test_tree_preserves_blobs_and_ignores_directories_and_unsafe_paths(self):
        blob = {"type": "blob", "mode": "100644", "path": "SKILL.md", "sha": "a" * 40, "size": 12}
        entries = self.fetch_tree({
            "truncated": False,
            "tree": [
                {"type": "tree", "path": "skills"},
                {**blob, "path": "../SKILL.md"},
                {**blob, "path": "/SKILL.md"},
                {**blob, "path": "a" * 513},
                blob,
            ],
        })
        self.assertEqual(entries, [{key: value for key, value in blob.items() if key != "type"}])

    def test_truncated_tree_is_skipped(self):
        warnings = io.StringIO()
        with redirect_stderr(warnings):
            self.assertIsNone(self.fetch_tree({"truncated": True, "tree": []}))
        self.assertIn("truncated tree for owner/repo", warnings.getvalue())

    def test_empty_tree_is_valid(self):
        self.assertEqual(self.fetch_tree({"truncated": False, "tree": []}), [])

    def test_invalid_tree_responses_fail(self):
        responses = (
            [],
            {"truncated": False},
            {"truncated": "false", "tree": []},
            {"truncated": False, "tree": [None]},
            {"truncated": False, "tree": [{"type": "blob", "path": "SKILL.md"}]},
        )
        for response in responses:
            with self.subTest(response=response):
                with self.assertRaises(trending.GitHubAPIError):
                    self.fetch_tree(response)

    def test_unavailable_trees_are_skipped(self):
        for status in (404, 409, 451):
            with self.subTest(status=status):
                error = HTTPError("https://api.github.com", status, "unavailable", {}, io.BytesIO(b"{}"))
                with patch.object(trending, "urlopen", side_effect=error):
                    with redirect_stderr(io.StringIO()):
                        self.assertIsNone(trending.get_repository_tree(
                            "token", {"full_name": "owner/repo", "default_branch": "main"}
                        ))


class SkillChartTests(unittest.TestCase):
    today = date(2026, 12, 17)
    records = {
        "Owner/repo": {
            "default_branch": "release/v2",
            "markdown_paths": [
                "skills/code-review/SKILL.md",
                "skills/QA tools/test/SKILL.md",
                "another/test/SKILL.md",
                "other/guide/README.md",
            ],
        }
    }

    def test_matches_repository_and_skill_folder_and_orders_by_installs(self):
        skill = {"source": "owner/repo", "skillId": "test", "installs": 2000}
        leaderboard = [
            {**skill, "skillId": "code-review", "installs": 100},
            {**skill, "source": "other/repo"},
            {**skill, "skillId": "guide"},
            {**skill, "skillId": "review"},
            {**skill, "installs": True},
            {**skill, "installs": -1},
            skill,
            skill,
        ]
        rankings = trending.rank_skills(self.records, leaderboard)
        self.assertEqual(
            [(item["slug"], item["installs"]) for item in rankings],
            [("test", 2000), ("code-review", 100)],
        )
        self.assertEqual(rankings[0]["artifact_path"], "skills/QA tools/test/SKILL.md")

    def test_public_leaderboard_updates_only_the_skills_region(self):
        skills = [{
            "source": "owner/repo",
            "skillId": "test",
            "installs": 2000,
            "weeklyInstalls": list(range(8)),
        }]
        data = json.dumps({"initialSkills": skills})
        page = "".join(
            f"<script>self.__next_f.push({json.dumps([1, part])})</script>"
            for part in (data[:25], data[25:])
        )
        old = trending.render_section([], [], [], self.today)
        with patch.object(trending, "urlopen", return_value=io.BytesIO(page.encode())) as fetch:
            updated = trending.update_skills_readme(old, self.records, self.today)
        self.assertFalse(fetch.call_args.args[0].has_header("Authorization"))
        self.assertTrue(updated.startswith(old))
        self.assertIn("Owner/repo/blob/release%2Fv2/skills/QA%20tools/test/SKILL.md", updated)
        self.assertIn("[2,000](https://www.skills.sh/owner/repo/test) | 28 | `▁▂▃▄▅▆▇█`", updated)
        with patch.object(trending, "fetch_skill_leaderboard", return_value=skills):
            self.assertEqual(trending.update_skills_readme(updated, self.records, self.today), updated)
        refreshed = trending.update_readme(updated, old)
        refreshed = trending.update_ai_markdown_readme(refreshed, trending.render_ai_markdown_region([]))
        self.assertEqual(refreshed, updated)

    def test_missing_or_invalid_weekly_data_keeps_total(self):
        for weekly in (None, [], [1] * 7, [-1] * 8, [True] * 8):
            self.assertEqual(trending.format_weekly_installs(weekly), ("-", "-"))
        self.assertEqual(trending.format_weekly_installs([5] * 8), ("40", "`▁▁▁▁▁▁▁▁`"))

    def test_failed_or_empty_fetch_preserves_last_chart_and_date(self):
        previous = trending.render_skills_section([], date(2026, 12, 16))
        responses = [
            TimeoutError(),
            io.BytesIO(b"<html>missing leaderboard</html>"),
            io.BytesIO(b"<script>self.__next_f.push([1,null])</script>"),
            io.BytesIO(b'<script>self.__next_f.push([1,"{\\"initialSkills\\":[]}"])</script>'),
        ]
        with patch.object(trending, "urlopen", side_effect=responses):
            for response in responses:
                with self.subTest(response=response), redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        trending.update_skills_readme(previous, self.records, self.today),
                        previous,
                    )


if __name__ == "__main__":
    unittest.main()
