"""Bounded ComfyUI and RunningHub protocol clients.

Network calls are made only by the job runner after a resource allocation check.
There is no retry of a generation POST after an ambiguous transport failure.
"""
from __future__ import annotations
import ipaddress,json,mimetypes,secrets,socket,urllib.error,urllib.parse,urllib.request
from pathlib import Path


class RemoteRejected(Exception):
    """A parsed provider response explicitly rejected the request."""


class TransportUnknown(Exception):
    """The provider may have accepted a generation request."""


def multipart(fields,filename,raw,field='file'):
    boundary='Higgsfield'+secrets.token_hex(16);parts=[]
    for name,value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    safe=Path(filename).name.replace('"','_').replace('\r','_').replace('\n','_')
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{safe}"\r\nContent-Type: {mimetypes.guess_type(safe)[0]or"application/octet-stream"}\r\n\r\n'.encode())
    parts.extend([raw,f'\r\n--{boundary}--\r\n'.encode()])
    return b''.join(parts),'multipart/form-data; boundary='+boundary


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def json_call(url,body=None,headers=None,timeout=35,allow_empty=False):
    payload=None if body is None else json.dumps(body,ensure_ascii=False,allow_nan=False).encode()
    request=urllib.request.Request(url,data=payload,headers={'Content-Type':'application/json',**(headers or{})})
    try:
        with urllib.request.build_opener(NoRedirect()).open(request,timeout=timeout)as response:
            raw=response.read(8*1024*1024+1)
            if len(raw)>8*1024*1024:raise ValueError('Provider response too large')
            return {}if not raw and allow_empty else json.loads(raw)
    except urllib.error.HTTPError as error:
        # A network/server error still can follow acceptance. Only a parsed
        # application rejection is definitive to the caller.
        try:body=json.loads(error.read(1024*1024))
        except Exception:body=None
        finally:error.close()
        if error.code in(400,401,403,404,422)and isinstance(body,dict):raise RemoteRejected('服务明确拒绝了本次请求。')
        raise TransportUnknown('服务响应未确认；保留原任务编号。')


class ComfyClient:
    def __init__(self,endpoint):
        url=urllib.parse.urlsplit(endpoint)
        if url.scheme!='http'or url.hostname!='127.0.0.1'or not url.port or url.username or url.password or url.query or url.fragment or url.path not in('','/'):
            raise ValueError('Comfy endpoint must be an explicit loopback HTTP port')
        self.base=endpoint.rstrip('/')

    def upload(self,filename,raw,subfolder):
        data,mime=multipart({'type':'input','overwrite':'false','subfolder':subfolder},filename,raw,field='image')
        request=urllib.request.Request(self.base+'/upload/image',data=data,headers={'Content-Type':mime})
        with urllib.request.build_opener(NoRedirect()).open(request,timeout=60)as response:result=json.load(response)
        name=result.get('name');folder=result.get('subfolder','')
        if not name or Path(name).name!=name or '\\'in name or folder!=subfolder:raise ValueError('Unexpected upload receipt')
        return(folder+'/'if folder else'')+name

    def submit(self,graph,prompt_id,client_id,output_node):
        reply=json_call(self.base+'/prompt',{'prompt':graph,'prompt_id':prompt_id,'client_id':client_id,'partial_execution_targets':[str(output_node)],'extra_data':{'higgsfield_job_id':prompt_id}})
        if reply.get('error')or reply.get('node_errors'):raise RemoteRejected('工作流未通过当前ComfyUI节点验证。')
        if reply.get('prompt_id')!=prompt_id:raise TransportUnknown('服务返回的任务编号与本次意图不符。')
        return {'remote_id':prompt_id,'number':reply.get('number')}

    def status(self,identity,*,timeout=35):
        history=json_call(self.base+'/history/'+urllib.parse.quote(identity,safe=''),timeout=timeout)
        record=history.get(identity)
        if record:
            state=record.get('status',{})
            if state.get('status_str')in('error','failed'):
                return {'state':'Failed','history':history,'message':'ComfyUI执行失败，原输入和任务仍保留。'}
            if state.get('completed')or record.get('outputs'):
                return {'state':'Success','history':history}
            return {'state':'Running','history':history}
        queue=json_call(self.base+'/queue',timeout=timeout)
        for group in('queue_running','queue_pending'):
            if any(len(row)>1 and row[1]==identity for row in queue.get(group,[])):
                return {'state':'Running'if group=='queue_running'else'Queued'}
        return {'state':'Unknown','message':'当前队列和历史未找到原编号；没有自动重投。'}

    def download(self,output,limit=100*1024*1024):
        query=urllib.parse.urlencode({k:output[k]for k in('filename','subfolder','type')})
        with urllib.request.urlopen(self.base+'/view?'+query,timeout=90)as response:
            raw=response.read(limit+1)
        if not 0<len(raw)<=limit:raise ValueError('Output exceeds file limit')
        return raw

    def cancel_queued(self,identity):
        state=self.status(identity)
        if state['state']!='Queued':raise RemoteRejected('任务已开始或状态未知，不能取消其它任务或中断整个ComfyUI。')
        json_call(self.base+'/queue',{'delete':[identity]},allow_empty=True)
        # Verify our ID vanished; never use global /interrupt or /free.
        after=self.status(identity)
        if after['state']=='Unknown':return True
        return False


class RunningHubClient:
    def __init__(self,key,origin='https://www.runninghub.cn'):
        if origin not in('https://www.runninghub.cn','https://www.runninghub.ai'):raise ValueError('Unknown RunningHub origin')
        if not isinstance(key,str)or not key.strip():raise ValueError('Missing operator credential')
        self.key,self.base=key.strip(),origin

    def call(self,path,body):
        result=json_call(self.base+path,{'apiKey':self.key,**body},headers={'Authorization':'Bearer '+self.key})
        if not isinstance(result,dict):raise TransportUnknown('RH响应格式未确认。')
        return result

    def upload(self,name,raw):
        data,mime=multipart({},name,raw)
        request=urllib.request.Request(self.base+'/openapi/v2/media/upload/binary',data=data,headers={'Content-Type':mime,'Authorization':'Bearer '+self.key})
        with urllib.request.build_opener(NoRedirect()).open(request,timeout=90)as response:result=json.load(response)
        if result.get('code')!=0:raise RemoteRejected('RH未接受上传素材。')
        receipt=result.get('data',{});filename=receipt.get('fileName')
        if not isinstance(filename,str)or not filename:raise ValueError('Missing RH uploaded filename')
        value={'fileName':filename}
        download=receipt.get('download_url')
        if isinstance(download,str)and self.valid_storage_url(download):value['download_url']=download
        return value

    def submit(self,definition,fields):
        mode=definition['mode'];identifier=definition['id']
        if mode not in('workflow','ai-app')or not str(identifier).isdigit():raise ValueError('Unpinned RH definition')
        path='/task/openapi/create'if mode=='workflow'else'/task/openapi/ai-app/run'
        key='workflowId'if mode=='workflow'else'webappId'
        body={key:str(identifier),'nodeInfoList':fields,'instanceType':definition.get('instanceType','default')}
        result=self.call(path,body)
        if result.get('code')!=0:raise RemoteRejected('RH明确拒绝了本次生成请求。')
        task=result.get('data',{}).get('taskId')
        if not task:raise TransportUnknown('RH未返回可查询的任务编号；没有自动重投。')
        return {'remote_id':str(task)}

    def status(self,identity):
        result=self.call('/task/openapi/status',{'taskId':identity})
        if result.get('code')!=0:raise TransportUnknown('RH任务状态暂未确认。')
        data=result.get('data');state=(data.get('status')or data.get('taskStatus'))if isinstance(data,dict)else data
        mapped={'SUCCESS':'Success','FAILED':'Failed','FAIL':'Failed','RUNNING':'Running','QUEUED':'Queued','CANCELLED':'Cancelled','CANCELED':'Cancelled'}
        return {'state':mapped.get(str(state).upper(),'Unknown')}

    def outputs(self,identity):
        result=self.call('/task/openapi/outputs',{'taskId':identity})
        if result.get('code')in(804,813):return None
        if result.get('code')!=0:raise TransportUnknown('RH产物暂未确认。')
        values=result.get('data')
        if not isinstance(values,list):raise ValueError('Unexpected RH output list')
        return values

    def cancel(self,identity):
        result=self.call('/task/openapi/cancel',{'taskId':identity})
        if result.get('code')!=0:raise RemoteRejected('RH尚未接受取消，请保留原任务继续查询。')
        return self.status(identity)['state']=='Cancelled'

    @staticmethod
    def valid_storage_url(url):
        parsed=urllib.parse.urlsplit(url)
        host=parsed.hostname or''
        known=host in ('rh-images-tos.xiaoyaoyou.com','rh-hk-images.xiaoyaoyou.com')or any(host.endswith(suffix)for suffix in('.myqcloud.com','.runninghub.cn','.runninghub.ai','.amazonaws.com','.aliyuncs.com','.cloudflarestorage.com'))
        return parsed.scheme=='https'and known and not parsed.username and not parsed.password and parsed.port in(None,443)

    @staticmethod
    def download(url,limit=100*1024*1024):
        # Result storage never receives the API Authorization header. Validate
        # redirects too; provider replies cannot fetch local or metadata URLs.
        opener=urllib.request.build_opener(NoRedirect())
        for _ in range(4):
            parsed=urllib.parse.urlsplit(url)
            if not RunningHubClient.valid_storage_url(url):raise ValueError('Result storage host needs an operator-reviewed allowlist entry')
            addresses=socket.getaddrinfo(parsed.hostname,443,type=socket.SOCK_STREAM)
            if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):raise ValueError('Result host must resolve publicly')
            try:
                with opener.open(urllib.request.Request(url),timeout=90)as response:raw=response.read(limit+1)
                if not 0<len(raw)<=limit:raise ValueError('Output exceeds file limit')
                return raw
            except urllib.error.HTTPError as error:
                location=error.headers.get('Location');code=error.code;error.close()
                if code in(301,302,303,307,308)and location:url=urllib.parse.urljoin(url,location);continue
                raise
        raise ValueError('Too many artifact redirects')
