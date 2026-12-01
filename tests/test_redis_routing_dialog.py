import json

import pytest
from PySide6.QtWidgets import QLineEdit

from baseskiff.models import Connection
from baseskiff.ui.dialogs import ConnectionDialog


def make(qtbot, connection=None, language='en'):
    widget = ConnectionDialog(connection=connection, kind='Redis', language=language)
    qtbot.addWidget(widget)
    widget.name_edit.setText('Redis routing')
    return widget


def mode(widget, value):
    widget.redis_mode_combo.setCurrentIndex(widget.redis_mode_combo.findData(value))


def test_old_connection_defaults_to_standalone_and_preserves_database(qtbot):
    widget = make(qtbot, Connection('old', kind='Redis', database='7'))
    assert widget.redis_mode_combo.currentData() == 'standalone'
    assert widget.redis_seeds_edit.isHidden()
    value = widget._validated_connection()
    assert value.database == '7' and value.redis_mode == 'standalone'
    assert value.redis_seed_nodes == []
    assert widget.database_edit.isHidden()


def test_cluster_parses_seed_nodes_ipv6_and_forces_db_zero(qtbot):
    widget = make(qtbot, Connection('old', kind='Redis', database='7'))
    mode(widget, 'cluster')
    widget.redis_seeds_edit.setPlainText('redis-a:7000\n[::1]:7001\nredis-b:7002')
    value = widget._validated_connection()
    assert value.redis_seed_nodes == [['redis-a', 7000], ['::1', 7001], ['redis-b', 7002]]
    assert value.database == '0' and value.redis_mode == 'cluster'
    assert widget.redis_sentinel_master_edit.isHidden()


@pytest.mark.parametrize('entry', ['', 'host', 'host:0', 'host:65536', 'host:no', ':6379', '::1:7000', '[::1:7000'])
def test_invalid_seed_addresses_fail_without_saving(qtbot, entry):
    widget = make(qtbot)
    mode(widget, 'cluster')
    widget.redis_seeds_edit.setPlainText(entry)
    with pytest.raises(ValueError, match='seed|Seed|IPv6'):
        widget._validated_connection()


def test_sentinel_credentials_separate_and_blank_edit_keeps_saved_secret(qtbot, tmp_path):
    from baseskiff.service import DatabaseService
    service = DatabaseService(tmp_path)
    saved = service.save_connection(Connection('sentinel', kind='Redis', password='data-secret',
        redis_mode='sentinel', redis_seed_nodes=[['127.0.0.1', 26379]],
        redis_sentinel_master='primary', redis_sentinel_username='sentinel-user',
        redis_sentinel_password='sentinel-secret', redis_sentinel_ssl=True))
    assert saved.redis_sentinel_password == ''
    widget = make(qtbot, saved)
    assert widget.redis_sentinel_password_edit.echoMode() == QLineEdit.EchoMode.Password
    assert widget.redis_sentinel_password_edit.text() == ''
    assert widget.redis_sentinel_password_edit.placeholderText()
    value = widget._validated_connection()
    assert value.redis_sentinel_username == 'sentinel-user'
    assert value.redis_sentinel_ssl and value.redis_sentinel_master == 'primary'
    service.save_connection(value)
    private = service._connection(saved.id)
    assert private.redis_sentinel_password == 'sentinel-secret' and private.password == 'data-secret'
    assert 'sentinel-secret' not in json.dumps(service.list_connections(), default=vars)


def test_sentinel_requires_master_and_multinode_ssh_blocks_save(qtbot):
    widget = make(qtbot)
    mode(widget, 'sentinel')
    widget.redis_seeds_edit.setPlainText('127.0.0.1:26379')
    with pytest.raises(ValueError, match='master'):
        widget._validated_connection()
    widget.redis_sentinel_master_edit.setText('primary')
    widget.ssh_enabled_check.setChecked(True)
    assert not widget.save_button.isEnabled() and not widget.test_button.isEnabled()
    assert 'SSH' in widget.redis_routing_hint.text()
    with pytest.raises(ValueError, match='SSH'):
        widget._validated_connection()
    mode(widget, 'standalone')
    assert widget.save_button.isEnabled()


@pytest.mark.parametrize('language', ['zh', 'en'])
def test_sentinel_form_shows_own_auth_and_preserves_data_auth(qtbot, language):
    widget = make(qtbot, language=language)
    widget.username_edit.setText('data-user')
    widget.password_edit.setText('data-password')
    widget.ssl_check.setChecked(True)
    mode(widget, 'sentinel')
    widget.redis_seeds_edit.setPlainText('sentinel-a:26379')
    widget.redis_sentinel_master_edit.setText('primary')
    widget.redis_sentinel_username_edit.setText('sentinel-user')
    widget.redis_sentinel_password_edit.setText('sentinel-password')
    widget.redis_sentinel_ssl_check.setChecked(False)
    assert not widget.redis_sentinel_master_edit.isHidden()
    value = widget._validated_connection()
    assert value.username == 'data-user' and value.password == 'data-password' and value.ssl
    assert value.redis_sentinel_username == 'sentinel-user'
    assert value.redis_sentinel_password == 'sentinel-password' and not value.redis_sentinel_ssl
    assert widget.host_edit.isHidden() and widget.port_spin.isHidden()


def test_seed_limit_and_nonredis_routing_fields_hidden(qtbot):
    widget = make(qtbot)
    mode(widget, 'cluster')
    widget.redis_seeds_edit.setPlainText('\n'.join(f'node-{i}:7000' for i in range(65)))
    with pytest.raises(ValueError, match='64'):
        widget._validated_connection()
    sql = ConnectionDialog(kind='PostgreSQL', language='en')
    qtbot.addWidget(sql)
    assert sql.redis_mode_combo.isHidden() and sql.redis_seeds_edit.isHidden()
    assert not sql.host_edit.isHidden()
