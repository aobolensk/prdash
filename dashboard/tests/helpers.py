from unittest.mock import create_autospec

from dashboard.client import Client


def mock_dashboard_client(get_client):
    client = create_autospec(Client, instance=True, spec_set=True)
    client.get_username.return_value = 'testuser'
    client.get_all_user_prs.return_value = []
    client.errors = []
    client.warnings = []
    get_client.return_value = client
    return client
