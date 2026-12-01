"""Explicit, bounded Redis module operations through the selected DB route."""
import json
import math

from .adapters import require_writable
from .redis_operations import _error, session

_COMMANDS = {
    'json': {'get':'JSON.GET','set':'JSON.SET','create':'JSON.SET'},
    'bloom': {'info':'BF.INFO','check':'BF.MEXISTS','add':'BF.INSERT','create':'BF.RESERVE'},
    'cuckoo': {'info':'CF.INFO','check':'CF.MEXISTS','add':'CF.INSERT','create':'CF.RESERVE'},
    'search': {'list':'FT._LIST','info':'FT.INFO','search':'FT.SEARCH'},
    'timeseries': {'info':'TS.INFO','range':'TS.RANGE','add':'TS.ADD','create':'TS.CREATE'},
}
_WRITES = {'set','add','create'}


def _integer(value, label, minimum=0, maximum=2**63-1):
    if isinstance(value,bool) or not isinstance(value,int) or not minimum <= value <= maximum:
        raise ValueError(f'{label} must be an integer from {minimum} to {maximum}.')
    return value


def _text(value, label, maximum=65536):
    if not isinstance(value,(str,bytes)) or len(value.encode('utf-8') if isinstance(value,str) else value) > maximum:
        raise ValueError(f'{label} must be text or bytes of at most {maximum} bytes.')
    return value


def _items(options):
    items = options.get('items')
    if not isinstance(items,(list,tuple)) or not 1 <= len(items) <= 1000:
        raise ValueError('Provide between 1 and 1000 items.')
    result = [_text(value,'Item') for value in items]
    if sum(len(value.encode() if isinstance(value,str) else value) for value in result) > 1024*1024:
        raise ValueError('Items exceed 1 MiB.')
    return result


def _finite(value):
    if isinstance(value,bool):
        raise ValueError('TimeSeries value must be a finite number.')
    try:
        number = float(value)
    except (TypeError,ValueError,OverflowError):
        raise ValueError('TimeSeries value must be a finite number.') from None
    if not math.isfinite(number):
        raise ValueError('TimeSeries value must be a finite number.')
    return str(value)


def _timestamp(value, *, range_bound=False, auto=False):
    if value in ('-','+') and range_bound or value == '*' and auto:
        return value
    return _integer(value,'Timestamp')


def _labels(options):
    labels = options.get('labels',{})
    if not isinstance(labels,dict) or len(labels) > 100:
        raise ValueError('Labels must contain at most 100 name/value pairs.')
    return [part for name,value in labels.items() for part in (_text(name,'Label name',1000),_text(value,'Label value',1000))]


class RedisModuleTools:
    def __init__(self, adapter_resolver):
        self._resolver = adapter_resolver

    def capabilities(self, connection_id, database=None):
        adapter = self._resolver(connection_id,database=database)
        result = {'modules':{},'errors':{},'connection_id':connection_id,'database':int(adapter.connection.database or 0)}
        for module, operations in _COMMANDS.items():
            result['modules'][module] = {'available':None,'commands':{command:None for command in sorted(set(operations.values()))},'errors':{}}
        try:
            with session(adapter) as client:
                # redis-py's generic COMMAND parser cannot handle [nil] for
                # unavailable commands. This operation owns its client, so use
                # the raw RESP2 reply to distinguish missing from ACL failure.
                if hasattr(client,'set_response_callback'):
                    client.set_response_callback('COMMAND',lambda response, **kwargs:response)
                for module, details in result['modules'].items():
                    for command in details['commands']:
                        try:
                            value = client.execute_command('COMMAND','INFO',command)
                            if isinstance(value,dict):
                                available = bool(value)
                            elif isinstance(value,(list,tuple)):
                                available = any(item is not None for item in value)
                            else:
                                available = None
                            details['commands'][command] = available
                        except Exception as error:
                            details['errors'][command] = _error(error,adapter)
                    availability = list(details['commands'].values())
                    details['available'] = True if any(value is True for value in availability) else False if all(value is False for value in availability) else None
        except Exception as error:
            result['errors']['connection'] = _error(error,adapter)
        return result

    def execute(self, connection_id, module, operation, key='', options=None, database=None):
        if module not in _COMMANDS or operation not in _COMMANDS[module]:
            raise ValueError('Unsupported Redis module operation.')
        if options is None:
            options = {}
        if not isinstance(options,dict):
            raise ValueError('Module options must be an object.')
        adapter = self._resolver(connection_id,database=database)
        if operation in _WRITES:
            require_writable(adapter.connection)
        command = _COMMANDS[module][operation]
        if operation != 'list':
            _text(key,'Key or index')
            if not key:
                raise ValueError('Enter an explicit key or index name.')
        args = [command]
        if module == 'json':
            path = _text(options.get('path','$'),'JSON path',4096)
            if not path:
                raise ValueError('Enter an explicit JSON path.')
            args += [key,path]
            if operation in {'set','create'}:
                value = options.get('value')
                if not isinstance(value,str) or len(value.encode('utf-8')) > 1024*1024:
                    raise ValueError('JSON value must be JSON text of at most 1 MiB.')
                try:
                    json.loads(value,parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Nonfinite JSON number')))
                except (ValueError,RecursionError):
                    raise ValueError('Enter valid JSON without NaN or Infinity.') from None
                if operation == 'create' and path not in ('$','.'):
                    raise ValueError('Create requires the root JSON path.')
                args += [value,'NX' if operation == 'create' else 'XX']
        elif module in {'bloom','cuckoo'}:
            args.append(key)
            if operation == 'check':
                args += _items(options)
            elif operation == 'add':
                args += ['NOCREATE','ITEMS',*_items(options)]
            elif operation == 'create':
                capacity = _integer(options.get('capacity',10000),'Capacity',1,1000000000)
                if module == 'bloom':
                    rate = options.get('error_rate',0.01)
                    if isinstance(rate,bool) or not isinstance(rate,(int,float)) or not math.isfinite(rate) or not 0 < rate < 1:
                        raise ValueError('Bloom error rate must be between 0 and 1.')
                    args += [str(rate),capacity]
                else:
                    args += [capacity]
        elif module == 'search':
            if operation != 'list':
                args.append(key)
            if operation == 'search':
                query = _text(options.get('query','*'),'Search query',65536)
                offset = _integer(options.get('offset',0),'Search offset',0,10000)
                count = _integer(options.get('count',100),'Search count',1,1000)
                args += [query,'LIMIT',offset,count]
        else:
            args.append(key)
            if operation == 'range':
                start = _timestamp(options.get('from','-'),range_bound=True)
                end = _timestamp(options.get('to','+'),range_bound=True)
                count = _integer(options.get('count',100),'Range count',1,1000)
                if isinstance(start,int) and isinstance(end,int) and start > end:
                    raise ValueError('Range start must not exceed its end.')
                args += [start,end,'COUNT',count]
            elif operation == 'add':
                args += [_timestamp(options.get('timestamp','*'),auto=True),_finite(options.get('value'))]
                labels = _labels(options)
                if labels:
                    args += ['LABELS',*labels]
            elif operation == 'create':
                if 'retention' in options:
                    args += ['RETENTION',_integer(options['retention'],'Retention')]
                labels = _labels(options)
                if labels:
                    args += ['LABELS',*labels]
        result = {'module':module,'operation':operation,'connection_id':connection_id,
                  'database':int(adapter.connection.database or 0),'key':key,'command':command,'success':False}
        try:
            with session(adapter) as client:
                if module == 'timeseries' and operation == 'add':
                    # TS.ADD otherwise auto-creates a missing series. WATCH and
                    # transactional execution reject deletion/expiry races.
                    with client.pipeline(transaction=True) as pipe:
                        pipe.watch(key)
                        if not pipe.exists(key):
                            raise ValueError('TimeSeries does not exist; create it explicitly first.')
                        pipe.multi()
                        pipe.execute_command(*args)
                        values = pipe.execute()
                        raw = values[0]
                else:
                    raw = client.execute_command(*args)
            result.update(success=True,raw=raw)
            if module == 'json' and operation in {'set','create'}:
                result['changed'] = raw is not None
            if module == 'search' and operation == 'search':
                if not isinstance(raw,(list,tuple)) or not raw or not isinstance(raw[0],int):
                    result['normalization_error'] = 'Unexpected Search response; raw value retained.'
                else:
                    rows = [{'id':raw[index],'fields':raw[index+1]} for index in range(1,len(raw)-1,2)][:count]
                    result.update(rows=rows,total=raw[0],offset=offset,truncated=raw[0] > offset+len(rows))
            elif module == 'search' and operation == 'list' and isinstance(raw,(list,tuple)):
                result.update(raw=raw[:1000],truncated=len(raw)>1000)
            elif module == 'timeseries' and operation == 'range':
                rows = []
                for item in raw[:count]:
                    try:
                        timestamp,value = int(item[0]),float(item[1])
                        if not math.isfinite(value):
                            raise ValueError('Nonfinite sample')
                        rows.append({'timestamp':timestamp,'value':value})
                    except (ValueError,TypeError,IndexError,OverflowError):
                        result['normalization_error'] = 'Some samples cannot be charted; raw values retained.'
                result.update(rows=rows,limit=count,limited=len(raw)>=count)
        except Exception as error:
            result['error'] = _error(error,adapter)
        return result
