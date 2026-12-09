"""Current interface speed of every project, read with the service token."""

import json

import pytest

from apps.integrations.zadara import resources
from apps.integrations.zadara.exceptions import ZadaraError


def test_a_last_sample_is_one_row_per_project(monkeypatch):
    def fake(path, token):
        assert token == 'service-token'
        assert '/api/v2/metrics/queries' in path
        query = json.loads(path.split('queries=', 1)[1])
        assert query['tenantTx'][0] == 'query_last'
        assert 'entity_ids' not in query['tenantTx'][1]

        return {
            'tenantTx': [['proj-a', 2000], ['proj-b', 500.5]],
            'tenantRx': [['proj-b', 9000], ['proj-a', 1000]],
            'clusterTx': [['cluster', 2600]],
            'clusterRx': [['cluster', 10100.25]],
        }

    monkeypatch.setattr(resources, '_authed_get', fake)

    traffic = resources.get_network_traffic('service-token')

    by_id = {row['projectId']: row for row in traffic['projects']}
    assert by_id['proj-a'] == {'projectId': 'proj-a', 'txKbps': 2000.0, 'rxKbps': 1000.0}
    assert by_id['proj-b']['txKbps'] == 500.5
    assert by_id['proj-b']['rxKbps'] == 9000.0
    assert traffic['cluster'] == {'txKbps': 2600.0, 'rxKbps': 10100.25}


def test_history_asks_for_the_mean_over_the_chosen_window(monkeypatch):
    def fake(path, token):
        query = json.loads(path.split('queries=', 1)[1])
        assert query['txKbps'][0] == 'query_history_group_by_time'
        body = query['txKbps'][1]
        assert body['entity_ids'] == ['known']
        assert body['statistic'] == 'mean'
        assert body['time_type'] == 'minutes'
        return {
            'txKbps': [{'points': [[1_700_000_000, 2000], [1_700_000_600, None]]}],
            'rxKbps': [{'points': [[1_700_000_000, 1000]]}],
        }

    monkeypatch.setattr(resources, '_authed_get', fake)

    history = resources.get_traffic_history('service-token', '1h', 'known')

    assert history['scope'] == 'project'
    assert history['series']['txKbps'] == [[1_700_000_000, 2000.0]]
    assert history['intervalMinutes'] == 3


def test_an_unknown_window_is_refused_before_the_cloud_is_called(monkeypatch):
    monkeypatch.setattr(resources, '_authed_get', lambda *a, **k: pytest.fail('must not be called'))

    with pytest.raises(ZadaraError) as caught:
        resources.get_traffic_history('service-token', '99y')

    assert caught.value.code == 'invalid_request'


def test_a_metric_the_cluster_does_not_collect_is_empty(monkeypatch):
    monkeypatch.setattr(
        resources,
        '_authed_get',
        lambda *a, **k: {'tenantTx': 'ERROR: metric does not exist', 'tenantRx': [], 'clusterTx': [], 'clusterRx': None},
    )

    traffic = resources.get_network_traffic('service-token')

    assert traffic['projects'] == []
    assert traffic['cluster'] == {'txKbps': None, 'rxKbps': None}


@pytest.mark.urls('config.urls_admin')
def test_the_panel_names_each_project_from_the_directory(platform_client, client, monkeypatch):
    platform_client()
    monkeypatch.setattr('apps.platform_admin.views.zadara_service.get_service_token', lambda force=False: 'service-token')
    monkeypatch.setattr(
        'apps.platform_admin.views.zadara_resources.get_network_traffic',
        lambda token: {
            'takenAt': '2026-12-02T04:00:00+00:00',
            'cluster': {'txKbps': 3000, 'rxKbps': 4000},
            'projects': [
                {'projectId': 'known', 'txKbps': 2000, 'rxKbps': 1000},
                {'projectId': 'untitled', 'txKbps': 50, 'rxKbps': 70},
            ],
        },
    )
    monkeypatch.setattr(
        'apps.platform_admin.views.zadara_resources.get_traffic_history',
        lambda token, period, project_id=None: {
            'period': period,
            'scope': 'project' if project_id else 'cluster',
            'projectId': project_id,
            'series': {'txKbps': [[1, 10]], 'rxKbps': [[1, 20]]},
        },
    )
    monkeypatch.setattr(
        'apps.platform_admin.views.zadara_service.list_domains',
        lambda: [{'id': 'dom-1', 'name': 'Sobi'}],
    )
    monkeypatch.setattr(
        'apps.platform_admin.views.zadara_service.list_domain_project_details',
        lambda domain_id: [{'id': 'known', 'name': 'Main'}],
    )

    body = client.get('/api/v1/platform/traffic').json()['data']

    named, unnamed = body['projects']
    assert body['history']['label'] == 'Облако'
    assert body['history']['period'] == '24h'
    assert named['account'] == 'Sobi'
    assert named['project'] == 'Main'
    assert named['accountId'] == 'dom-1'
    assert unnamed['projectId'] == 'untitled'
    assert 'account' not in unnamed


@pytest.mark.urls('config.urls_admin')
def test_a_cloud_failure_is_an_upstream_error(platform_client, client, monkeypatch):
    platform_client()
    def down(force=False):
        raise ZadaraError('upstream_error', 'down', 502)

    monkeypatch.setattr('apps.platform_admin.views.zadara_service.get_service_token', down)

    response = client.get('/api/v1/platform/traffic')

    assert response.status_code == 502
    assert response.json()['error']['code'] == 'upstream_error'
