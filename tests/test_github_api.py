"""Tests for GitHub API interactions."""

from unittest.mock import patch, MagicMock

import pytest

from github_runners_for_repo.config import RunnerConfig
from github_runners_for_repo.github_api import (
    GitHubAPIError,
    _check_access,
    _headers,
    add_runner_labels,
    get_registration_token,
    list_runner_labels,
    list_runners,
    remove_runner,
    remove_runner_label,
    set_runner_labels,
)


@pytest.fixture
def config():
    return RunnerConfig(
        github_access_token="ghp_test123",
        github_repository="owner/repo",
    )


@pytest.fixture
def org_config():
    return RunnerConfig(
        github_access_token="ghp_test123",
        github_org="r3dlex",
    )


class TestHeaders:
    def test_creates_auth_header(self):
        h = _headers("ghp_abc")
        assert h["Authorization"] == "token ghp_abc"
        assert "application/vnd.github.v3+json" in h["Accept"]


class TestCheckAccess:
    @patch("github_runners_for_repo.github_api.requests.get")
    def test_success(self, mock_get, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_get.return_value = mock_resp
        _check_access(config)  # should not raise

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_repo_not_found(self, mock_get, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_get.return_value = mock_resp
        with pytest.raises(GitHubAPIError, match="not found"):
            _check_access(config)

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_auth_failure(self, mock_get, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_get.return_value = mock_resp
        with pytest.raises(GitHubAPIError, match="Authentication failed"):
            _check_access(config)

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_org_check_access_success(self, mock_get, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_get.return_value = mock_resp
        _check_access(org_config)
        called_url = mock_get.call_args[0][0]
        assert called_url == "https://api.github.com/orgs/r3dlex"

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_org_check_access_not_found(self, mock_get, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_get.return_value = mock_resp
        with pytest.raises(GitHubAPIError) as excinfo:
            _check_access(org_config)
        assert "admin:org" in str(excinfo.value)

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_org_check_access_auth_failure(self, mock_get, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_get.return_value = mock_resp
        with pytest.raises(GitHubAPIError, match="Authentication failed"):
            _check_access(org_config)

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_repo_check_access_uses_repo_url(self, mock_get, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_get.return_value = mock_resp
        _check_access(config)
        called_url = mock_get.call_args[0][0]
        assert called_url == "https://api.github.com/repos/owner/repo"


class TestGetRegistrationToken:
    @patch("github_runners_for_repo.github_api.requests.post")
    @patch("github_runners_for_repo.github_api._check_access")
    def test_success(self, mock_check, mock_post, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_resp.json.return_value = {"token": "AABBC123"}
        mock_post.return_value = mock_resp

        token = get_registration_token(config)
        assert token == "AABBC123"
        mock_check.assert_called_once_with(config)
        mock_post.assert_called_once()
        called_url = mock_post.call_args[0][0]
        assert (
            called_url
            == "https://api.github.com/repos/owner/repo/actions/runners/registration-token"
        )

    @patch("github_runners_for_repo.github_api.requests.post")
    @patch("github_runners_for_repo.github_api._check_access")
    def test_api_failure(self, mock_check, mock_post, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "Forbidden"
        mock_post.return_value = mock_resp

        with pytest.raises(GitHubAPIError, match="403"):
            get_registration_token(config)

    @patch("github_runners_for_repo.github_api.requests.post")
    @patch("github_runners_for_repo.github_api._check_access")
    def test_missing_token_in_response(self, mock_check, mock_post, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_resp.json.return_value = {}
        mock_post.return_value = mock_resp

        with pytest.raises(GitHubAPIError, match="missing"):
            get_registration_token(config)

    @patch("github_runners_for_repo.github_api.requests.post")
    @patch("github_runners_for_repo.github_api._check_access")
    def test_org_success(self, mock_check, mock_post, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_resp.json.return_value = {"token": "ORGTKN"}
        mock_post.return_value = mock_resp

        token = get_registration_token(org_config)
        assert token == "ORGTKN"
        mock_check.assert_called_once_with(org_config)
        called_url = mock_post.call_args[0][0]
        assert called_url == "https://api.github.com/orgs/r3dlex/actions/runners/registration-token"

    @patch("github_runners_for_repo.github_api.requests.post")
    @patch("github_runners_for_repo.github_api._check_access")
    def test_org_api_failure_403(self, mock_check, mock_post, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "Forbidden"
        mock_post.return_value = mock_resp

        with pytest.raises(GitHubAPIError) as excinfo:
            get_registration_token(org_config)
        assert "admin:org" in str(excinfo.value)

    @patch("github_runners_for_repo.github_api.requests.post")
    @patch("github_runners_for_repo.github_api._check_access")
    def test_repo_api_failure_403_mentions_repo(self, mock_check, mock_post, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "Forbidden"
        mock_post.return_value = mock_resp

        with pytest.raises(GitHubAPIError) as excinfo:
            get_registration_token(config)
        msg = str(excinfo.value)
        # Repo-scope hint should mention 'repo' scope (or fine-grained permission)
        assert "Administration" in msg or "repo" in msg


class TestListRunners:
    @patch("github_runners_for_repo.github_api.requests.get")
    def test_success(self, mock_get, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "runners": [{"id": 1, "name": "runner-1", "status": "online"}]
        }
        mock_get.return_value = mock_resp

        runners = list_runners(config)
        assert len(runners) == 1
        assert runners[0]["name"] == "runner-1"
        called_url = mock_get.call_args[0][0]
        assert called_url == "https://api.github.com/repos/owner/repo/actions/runners"

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_non_200_raises(self, mock_get, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "boom"
        mock_get.return_value = mock_resp

        with pytest.raises(GitHubAPIError, match="500"):
            list_runners(config)

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_org_success(self, mock_get, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "runners": [{"id": 9, "name": "org-runner", "status": "online"}]
        }
        mock_get.return_value = mock_resp

        runners = list_runners(org_config)
        assert len(runners) == 1
        assert runners[0]["name"] == "org-runner"
        called_url = mock_get.call_args[0][0]
        assert called_url == "https://api.github.com/orgs/r3dlex/actions/runners"
        assert mock_get.call_args[1]["params"] == {"per_page": 100, "page": 1}

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_paginates_multiple_pages(self, mock_get, org_config):
        page1 = MagicMock()
        page1.status_code = 200
        page1.json.return_value = {
            "runners": [{"id": i, "name": f"r-{i}", "status": "online"} for i in range(100)]
        }
        page2 = MagicMock()
        page2.status_code = 200
        page2.json.return_value = {"runners": [{"id": 100, "name": "r-100", "status": "online"}]}
        mock_get.side_effect = [page1, page2]

        runners = list_runners(org_config)
        assert len(runners) == 101
        assert runners[-1]["name"] == "r-100"
        assert mock_get.call_count == 2
        assert mock_get.call_args_list[0][1]["params"] == {"per_page": 100, "page": 1}
        assert mock_get.call_args_list[1][1]["params"] == {"per_page": 100, "page": 2}


class TestRemoveRunner:
    @patch("github_runners_for_repo.github_api.requests.delete")
    def test_success(self, mock_delete, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 204
        mock_delete.return_value = mock_resp

        remove_runner(config, runner_id=42)
        mock_delete.assert_called_once()
        called_url = mock_delete.call_args[0][0]
        assert called_url == "https://api.github.com/repos/owner/repo/actions/runners/42"

    @patch("github_runners_for_repo.github_api.requests.delete")
    def test_failure(self, mock_delete, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_resp.text = "Not Found"
        mock_delete.return_value = mock_resp

        with pytest.raises(GitHubAPIError, match="404"):
            remove_runner(config, runner_id=999)

    @patch("github_runners_for_repo.github_api.requests.delete")
    def test_org_success(self, mock_delete, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 204
        mock_delete.return_value = mock_resp

        remove_runner(org_config, runner_id=77)
        mock_delete.assert_called_once()
        called_url = mock_delete.call_args[0][0]
        assert called_url == "https://api.github.com/orgs/r3dlex/actions/runners/77"


class TestRunnerLabelsAPI:
    @patch("github_runners_for_repo.github_api.requests.get")
    def test_list_runner_labels_success(self, mock_get, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "total_count": 2,
            "labels": [
                {"name": "self-hosted", "type": "read-only"},
                {"name": "r3dlex-org", "type": "custom"},
            ],
        }
        mock_get.return_value = mock_resp

        result = list_runner_labels(org_config, runner_id=233)
        assert [lbl["name"] for lbl in result] == ["self-hosted", "r3dlex-org"]
        assert (
            mock_get.call_args[0][0]
            == "https://api.github.com/orgs/r3dlex/actions/runners/233/labels"
        )

    @patch("github_runners_for_repo.github_api.requests.get")
    def test_list_runner_labels_failure(self, mock_get, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_resp.text = "Not Found"
        mock_get.return_value = mock_resp

        with pytest.raises(GitHubAPIError, match="404"):
            list_runner_labels(config, runner_id=99)

    @patch("github_runners_for_repo.github_api.requests.post")
    def test_add_runner_labels_success(self, mock_post, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "labels": [{"name": "ubuntu-latest"}, {"name": "r3dlex-x64-docker"}]
        }
        mock_post.return_value = mock_resp

        result = add_runner_labels(org_config, runner_id=233, labels=["r3dlex-x64-docker"])
        assert len(result) == 2
        assert (
            mock_post.call_args[0][0]
            == "https://api.github.com/orgs/r3dlex/actions/runners/233/labels"
        )
        assert mock_post.call_args[1]["json"] == {"labels": ["r3dlex-x64-docker"]}

    @patch("github_runners_for_repo.github_api.requests.post")
    def test_add_runner_labels_failure(self, mock_post, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 422
        mock_resp.text = "Validation Failed"
        mock_post.return_value = mock_resp

        with pytest.raises(GitHubAPIError, match="422"):
            add_runner_labels(config, runner_id=12, labels=["bad"])

    @patch("github_runners_for_repo.github_api.requests.put")
    def test_set_runner_labels_success(self, mock_put, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"labels": [{"name": "self-hosted"}, {"name": "gpu"}]}
        mock_put.return_value = mock_resp

        result = set_runner_labels(config, runner_id=5, labels=["gpu"])
        assert [lbl["name"] for lbl in result] == ["self-hosted", "gpu"]
        assert (
            mock_put.call_args[0][0]
            == "https://api.github.com/repos/owner/repo/actions/runners/5/labels"
        )
        assert mock_put.call_args[1]["json"] == {"labels": ["gpu"]}

    @patch("github_runners_for_repo.github_api.requests.put")
    def test_set_runner_labels_failure(self, mock_put, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = "Forbidden"
        mock_put.return_value = mock_resp

        with pytest.raises(GitHubAPIError, match="403"):
            set_runner_labels(org_config, runner_id=233, labels=["ubuntu-latest"])

    @patch("github_runners_for_repo.github_api.requests.delete")
    def test_remove_runner_label_success_and_url_encoding(self, mock_delete, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"labels": [{"name": "self-hosted"}]}
        mock_delete.return_value = mock_resp

        result = remove_runner_label(org_config, runner_id=233, label="team/x64 label")
        assert result == [{"name": "self-hosted"}]
        assert (
            mock_delete.call_args[0][0]
            == "https://api.github.com/orgs/r3dlex/actions/runners/233/labels/team%2Fx64%20label"
        )

    @patch("github_runners_for_repo.github_api.requests.delete")
    def test_remove_runner_label_failure(self, mock_delete, org_config):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_resp.text = "Label not found"
        mock_delete.return_value = mock_resp

        with pytest.raises(GitHubAPIError, match="404"):
            remove_runner_label(org_config, runner_id=233, label="r3dlex-org")

    @patch("github_runners_for_repo.github_api.requests.delete")
    def test_remove_runner_label_repo_scope_and_special_chars(self, mock_delete, config):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"labels": [{"name": "self-hosted"}]}
        mock_delete.return_value = mock_resp

        result = remove_runner_label(config, runner_id=5, label="a%b?c#d/über")
        assert result == [{"name": "self-hosted"}]
        assert (
            mock_delete.call_args[0][0]
            == "https://api.github.com/repos/owner/repo/actions/runners/5/labels/a%25b%3Fc%23d%2F%C3%BCber"
        )

    @pytest.mark.parametrize("bad_label", ["", "   ", ".", "..", " .. "])
    @patch("github_runners_for_repo.github_api.requests.delete")
    def test_remove_runner_label_rejects_empty_and_dot_segments(
        self, mock_delete, org_config, bad_label
    ):
        with pytest.raises(GitHubAPIError, match="Invalid runner label name"):
            remove_runner_label(org_config, runner_id=233, label=bad_label)
        mock_delete.assert_not_called()
