from contextlib import contextmanager

import pytest

from baseskiff.models import Connection
from baseskiff.redis_modules import RedisModuleTools


class Client:
    def __init__(self):
        self.calls = []
    def execute_command(self, *args):
        self.calls.append(args)
        if args[:2] == ('COMMAND','INFO'):
            if args[2].startswith('CF.'):
                raise RuntimeError('NOPERM secret-password')
            return [None] if args[2].startswith('TS.') else [[args[2].encode()]]
        if args[0] == 'TS.RANGE':
            return [[1,b'1.25'],[2,b'2.5']]
        if args[0] == 'FT.SEARCH':
            return [4,b'doc:1',[b'value',b'\xff']]
        return b'OK'


class Adapter:
    def __init__(self, client, read_only=False):
        self.connection = Connection(name='redis',kind='Redis',database='3',password='secret-password',read_only=read_only)
        self.client = client
    @contextmanager
    def session(self):
        yield self.client


def tools(read_only=False):
    client = Client()
    adapter = Adapter(client,read_only)
    scopes = []
    def resolver(connection_id, *, database=None):
        scopes.append((connection_id,database))
        return adapter
    return RedisModuleTools(resolver), client, scopes


def test_capability_unknown_acl_is_not_missing_and_secrets_redacted():
    module, client, _ = tools()
    capabilities = module.capabilities('id',database=3)
    assert capabilities['modules']['json']['available'] is True
    assert capabilities['modules']['timeseries']['available'] is False
    assert capabilities['modules']['cuckoo']['available'] is None
    assert 'secret-password' not in str(capabilities)


def test_whitelist_readonly_prevents_any_command():
    module, client, _ = tools(True)
    with pytest.raises(PermissionError):
        module.execute('id','json','set','key',{'value':'{"a":1}'})
    with pytest.raises(ValueError):
        module.execute('id','json','FLUSHALL','key')
    assert client.calls == []


def test_bloom_add_never_implicitly_creates_and_keeps_binary_items():
    module, client, scopes = tools()
    result = module.execute('id','bloom','add',b'key',{'items':[b'\xff','literal']},database=5)
    assert result['success']
    assert client.calls == [('BF.INSERT',b'key','NOCREATE','ITEMS',b'\xff','literal')]
    assert scopes == [('id',5)]


def test_search_and_timeseries_have_bounded_typed_rows():
    module, client, _ = tools()
    result = module.execute('id','search','search','index',{'query':'@x:{literal}','count':100,'offset':0})
    assert result['rows'][0]['fields'] == [b'value',b'\xff']
    assert result['truncated']
    series = module.execute('id','timeseries','range','series',{'from':'-','to':'+','count':2})
    assert series['rows'] == [{'timestamp':1,'value':1.25},{'timestamp':2,'value':2.5}]
    with pytest.raises(ValueError):
        module.execute('id','search','search','index',{'count':1001})


def test_json_payload_validation_and_xx_default():
    module, client, _ = tools()
    with pytest.raises(ValueError):
        module.execute('id','json','set','doc',{'value':'NaN'})
    assert client.calls == []
    module.execute('id','json','set','doc',{'path':'$.profile','value':'{"$numberDecimal":"1.20"}'})
    assert client.calls[0] == ('JSON.SET','doc','$.profile','{"$numberDecimal":"1.20"}','XX')


def test_timeseries_add_requires_existing_key_and_watches_creation_races():
    module, client, _ = tools()
    class Pipe:
        def __enter__(self):
            return self
        def __exit__(self,*args):
            pass
        def watch(self,key):
            client.calls.append(('WATCH',key))
        def exists(self,key):
            return False
        def multi(self):
            pytest.fail('missing series must not enter a write transaction')
    client.pipeline = lambda transaction=True: Pipe()
    result = module.execute('id','timeseries','add','missing',{'timestamp':'*','value':'1.5'})
    assert not result['success']
    assert 'create' in result['error']
    assert client.calls == [('WATCH','missing')]


def test_timeseries_create_labels_and_retention_are_explicit_and_finite():
    module, client, _ = tools()
    module.execute('id','timeseries','create','series',{'retention':60000,'labels':{'host':'one'}})
    assert client.calls == [('TS.CREATE','series','RETENTION',60000,'LABELS','host','one')]
    with pytest.raises(ValueError):
        module.execute('id','timeseries','add','series',{'value':'nan'})
    assert len(client.calls) == 1


def test_module_command_errors_are_redacted():
    module, client, _ = tools()
    def fail(*args):
        raise RuntimeError('AUTH secret-password denied')
    client.execute_command = fail
    result = module.execute('id','json','get','key')
    assert not result['success']
    assert result['error'] == 'AUTH [redacted] denied'
