from baseskiff.models import Connection
from baseskiff.ui.redis_modules import QtRedisModulesDialog


class Service:
    def __init__(self):
        self.calls = []
    def redis_module_capabilities(self, connection_id, database=None):
        return {'modules':{'json':{'available':None,'errors':{'COMMAND':'ACL denied'}}},'errors':{}}
    def redis_module_execute(self, connection_id,module,operation,key='',options=None,database=None):
        self.calls.append((connection_id,module,operation,key,options,database))
        return {'success':True,'module':module,'operation':operation,'raw':b'{"a":1}', 'rows':[]}


def test_input_changes_do_not_query_and_execution_captures_database(qtbot):
    service = Service()
    connection = Connection(name='redis',kind='Redis',database='3')
    dialog = QtRedisModulesDialog(service,connection,database=7,language='en')
    qtbot.addWidget(dialog)
    dialog.key.setText('document')
    dialog.path.setText('$.profile')
    assert service.calls == []
    connection.database = '9'
    dialog.execute_button.click()
    assert service.calls[0] == (connection.id,'json','get','document',{'path':'$.profile'},7)
    assert dialog.tree.topLevelItemCount() == 1


def test_readonly_allows_forms_but_disables_write_execution(qtbot):
    service = Service()
    dialog = QtRedisModulesDialog(service,Connection(name='redis',kind='Redis',read_only=True),language='en')
    qtbot.addWidget(dialog)
    dialog.operation.setCurrentIndex(dialog.operation.findData('set'))
    dialog.key.setText('key')
    dialog.value.setPlainText('{"a":2}')
    assert dialog.value.isEnabled()
    assert not dialog.execute_button.isEnabled()
    assert service.calls == []


def test_unknown_capability_does_not_disable_manual_retry(qtbot):
    service = Service()
    dialog = QtRedisModulesDialog(service,Connection(name='redis',kind='Redis'),language='en')
    qtbot.addWidget(dialog)
    assert dialog.execute_button.isEnabled()
    assert 'unknown' in dialog.capability.text().lower()
